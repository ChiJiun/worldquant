"""Template genetic algorithm that keeps BRAIN simulating (``python -m app ga-run``).

A template is a FASTEXPR string with ``<placeholder>`` slots plus a ``gene_pool`` that lists the
values each slot may take (optional ``settings`` override the simulation settings)::

    {"template": "<sign> * rank(ts_delta(<field>, <days>))",
     "gene_pool": {"<sign>": ["1", "-1"], "<field>": ["close", "volume"], "<days>": ["5", "20"]}}

A genome picks one value per slot. Each generation has ``population`` children; generation 1 is
random, later ones cross two parents slot by slot and mutate each slot with ``mutation_rate``. Every
child is simulated one at a time (under ``app.sim_lock``) and scored by its Fitness, minus one per
failed BRAIN check. The best ``parents`` distinct expressions of a generation breed the next one.
A run ends after ``generations`` generations, or ``patience`` generations without a better mean
score (``--forever`` then starts the next run), or when a whole generation has nothing unseen left
to try (``exhausted``: the loop ends there, because a new run of the same template would find nothing
new). Breeding falls back to a random unseen genome when crossover and mutation keep producing seen
ones, so with a search space of at most ``ENUMERATE_LIMIT`` genomes ``exhausted`` means every genome
has a result.

Everything a run does lives under ``research/ga/<run>/`` (``config.json``, ``generation-<g>.json``,
``results.jsonl``, ``state.json``) and is append-only, so a killed run resumes where it stopped.
Only results that pass the pass-alpha gate (``app.research.passes_alpha_gate``) are copied to
``research/logs/passed_alphas.csv`` with ``source=ga`` (``mock`` under the mock client) and
``family=ga:<run>``. GA never touches family memory or the decisions log. A child whose expression
already has a result in any GA run under the same effective simulation settings (the ``.env``
settings with the template's ``settings`` on top) is not simulated again. Errors come in two kinds:
BRAIN rejecting the simulation itself (``SimulationRejected``: a 400/422 submit, or ERROR / FAIL when
polled) counts against that child, which is given up after ``MAX_ERRORS_PER_KEY`` rejections and then
counts as seen without a score; anything else (login, network, 5xx, poll timeout) counts towards
``max_consecutive_errors``, which writes ``research/ga/STOP``. Rejections also count towards that
limit until one simulation of the current template (its text under the current effective settings)
has succeeded in some GA run, so a broken template or settings BRAIN refuses outright still stop the
run.
Only one ``ga-run`` works on ``research/ga`` at a time (``research/ga/.lock``, POSIX only).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
import hashlib
import itertools
import json
import logging
import random
import re
import time

from app.api import BrainClient, MockBrainClient, SimulationRejected
from app.api.clients import _candidate_settings_override
from app.config import Settings
from app.models import AlphaCandidate, utc_now_iso
from app.research import PASSED_FIELDS, SOURCE_GA, SOURCE_MOCK, _append_csv, _checks_failed, passes_alpha_gate
from app.research_paths import ensure_research_layout
from app.sim_lock import lock_or_fail
from app.simulator import SimulateRunner

LOGGER = logging.getLogger(__name__)

PLACEHOLDER = re.compile(r"<[A-Za-z0-9_]+>")
RUN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
STOP_NAME = "STOP"
BREED_ATTEMPTS = 50
# Above this many genomes the unseen-genome fallback does not enumerate the search space.
ENUMERATE_LIMIT = 200_000
# An expression (under the same settings) that BRAIN rejected this many times is not sent again.
MAX_ERRORS_PER_KEY = 2
RUN_LOCK_NAME = ".lock"
THROTTLE_BASE_SECONDS = 60.0
THROTTLE_MAX_SECONDS = 1800.0
CHECK_PENALTY = 1.0
# Only a throttled *submit* is retried: nothing was queued yet. A 429 while polling or fetching
# comes after BRAIN accepted the simulation, so retrying the submit would simulate it twice.
THROTTLED_SUBMIT = "Simulation submit failed: status=429"
# A failure after BRAIN accepted the simulation (poll timeout, poll error) may leave it running;
# wait this long before the next submit so two are not in flight at once.
IN_FLIGHT_PAUSE_SECONDS = 600.0


@dataclass(frozen=True)
class GaParams:
    population: int = 60
    parents: int = 15
    generations: int = 20
    mutation_rate: float = 0.1
    patience: int = 3
    seed: int = 1

    def validate(self) -> None:
        if self.population < 2:
            raise ValueError("population must be at least 2")
        if not 2 <= self.parents <= self.population:
            raise ValueError("parents must be between 2 and population")
        if self.generations < 1:
            raise ValueError("generations must be at least 1")
        if not 0.0 <= self.mutation_rate <= 1.0:
            raise ValueError("mutation_rate must be between 0 and 1")
        if self.patience < 1:
            raise ValueError("patience must be at least 1")


@dataclass(frozen=True)
class Template:
    text: str
    gene_pool: Dict[str, List[str]]
    settings: Dict[str, Any]

    def expression(self, genome: Dict[str, str]) -> str:
        return PLACEHOLDER.sub(lambda match: genome[match.group(0)], self.text)

    def search_space(self) -> int:
        size = 1
        for values in self.gene_pool.values():
            size *= len(values)
        return size


class GaStopped(Exception):
    """The STOP file appeared, or the simulation budget of this invocation ran out."""


def load_template(path: Path) -> Template:
    """Read and check a template JSON: every slot in the text has a non-empty pool and vice versa."""
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: a template file must hold a JSON object")
    text = data.get("template")
    pool = data.get("gene_pool")
    settings = data.get("settings")
    settings = {} if settings is None else settings
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"{path}: 'template' must be a non-empty string")
    if not isinstance(pool, dict) or not pool:
        raise ValueError(f"{path}: 'gene_pool' must be a non-empty object")
    if not isinstance(settings, dict):
        raise ValueError(f"{path}: 'settings' must be an object")
    slots = set(PLACEHOLDER.findall(text))
    keys = set(pool)
    if slots != keys:
        raise ValueError(
            f"{path}: template slots and gene_pool keys differ (only in template: {sorted(slots - keys)}, "
            f"only in gene_pool: {sorted(keys - slots)})"
        )
    gene_pool: Dict[str, List[str]] = {}
    for key, values in pool.items():
        if not isinstance(values, list) or not values:
            raise ValueError(f"{path}: gene_pool[{key!r}] must be a non-empty list")
        cleaned = [str(value) for value in values]
        if any(PLACEHOLDER.search(value) for value in cleaned):
            raise ValueError(f"{path}: gene_pool[{key!r}] values must not contain <placeholders>")
        gene_pool[key] = sorted(set(cleaned), key=cleaned.index)
    return Template(text=text, gene_pool=gene_pool, settings=settings)


def expression_key(expression: str) -> str:
    """Same id the rest of the project uses for an expression: md5 of the text, first 12 hex digits."""
    return hashlib.md5(expression.encode("utf-8")).hexdigest()[:12]


def settings_key(simulation_settings: Dict[str, Any]) -> str:
    return hashlib.md5(json.dumps(simulation_settings, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def template_key(template_text: str, simulation_settings: Dict[str, Any]) -> str:
    """A template's text under its effective settings: rejections stop counting as errors once one
    child of this key has succeeded, so editing the template text starts the check over."""
    canonical = json.dumps({"template": template_text, "settings": simulation_settings}, sort_keys=True, ensure_ascii=False)
    return hashlib.md5(canonical.encode("utf-8")).hexdigest()


def dedupe_key(expression: str, simulation_settings: Dict[str, Any]) -> str:
    """What makes two GA children the same simulation: the expression and the effective settings."""
    canonical = json.dumps({"expression": expression, "settings": simulation_settings}, sort_keys=True, ensure_ascii=False)
    return hashlib.md5(canonical.encode("utf-8")).hexdigest()


def score_of(metrics: Dict[str, Any]) -> Optional[float]:
    """Fitness minus ``CHECK_PENALTY`` per failed BRAIN check; ``None`` without a Fitness."""
    fitness = metrics.get("fitness")
    if not isinstance(fitness, (int, float)) or isinstance(fitness, bool) or fitness != fitness:
        return None
    # Same failed-check count as the pass-alpha gate (explicit count, else raw["checks"]).
    return float(fitness) - CHECK_PENALTY * _checks_failed(metrics)


class GaRunner:
    def __init__(
        self,
        settings: Settings,
        client: BrainClient,
        *,
        sleep: Callable[[float], None] = time.sleep,
        max_consecutive_errors: int = 10,
    ) -> None:
        self.settings = settings
        self.client = client
        self.sleep = sleep
        self.max_consecutive_errors = max_consecutive_errors
        self.ga_dir = settings.research_dir / "ga"
        self.simulator = SimulateRunner(settings, client)
        self.source = SOURCE_MOCK if isinstance(client, MockBrainClient) else SOURCE_GA
        self._error_counts: Dict[str, int] = {}

    # ---- public -------------------------------------------------------------------------------

    def run(
        self,
        run_name: str,
        template_path: Optional[Path],
        params: GaParams,
        *,
        max_simulations: Optional[int] = None,
        forever: bool = False,
    ) -> Dict[str, Any]:
        """Run (or resume) ``run_name``; with ``forever`` keep starting ``<run_name>-2``, ``-3`` ...
        Returns a summary dict. Stops early on the STOP file or after ``max_simulations``."""
        if not RUN_NAME.match(run_name):
            raise ValueError("run name must be 1-64 letters, digits, '_' or '-', starting with a letter or digit")
        self.ga_dir.mkdir(parents=True, exist_ok=True)
        # Two ga-run processes would breed and simulate the same children of the same run.
        with lock_or_fail(self.ga_dir / RUN_LOCK_NAME):
            return self._run_locked(run_name, template_path, params, max_simulations, forever)

    def _run_locked(
        self, run_name: str, template_path: Optional[Path], params: GaParams, max_simulations: Optional[int], forever: bool
    ) -> Dict[str, Any]:
        budget = {"left": max_simulations}
        summaries: List[Dict[str, Any]] = []
        name = self._latest_run_name(run_name) if forever else run_name
        inherited: Optional[Dict[str, Any]] = None
        while True:
            summary = self._run_one(name, template_path, params, budget, inherited)
            summaries.append(summary)
            if not forever or summary["status"] not in {"finished", "early_stopped"}:
                break
            # The next run takes this invocation's options but continues the seed of the run that
            # ended, so a resumed loop does not repeat a seed it already used; without --template it
            # also keeps that run's template.
            inherited = json.loads((self.ga_dir / name / "config.json").read_text(encoding="utf-8"))
            name = _next_run_name(run_name, name)
            params = GaParams(**{**asdict(params), "seed": int(inherited["params"]["seed"]) + 1})
        return {"runs": summaries, "simulations": sum(item["simulations"] for item in summaries)}

    # ---- one run ------------------------------------------------------------------------------

    def _run_one(
        self,
        name: str,
        template_path: Optional[Path],
        params: GaParams,
        budget: Dict[str, Optional[int]],
        inherited: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        run_dir = self.ga_dir / name
        template, params = self._load_or_create_run(run_dir, template_path, params, inherited)
        state = self._load_state(run_dir)
        if state.get("status") in {"finished", "early_stopped", "exhausted"}:
            return {"run": name, "status": state["status"], "generation": state.get("generation", 0), "simulations": 0}
        effective = self._effective_settings(template)
        self._settings_key = settings_key(effective)
        self._template_key = template_key(template.text, effective)

        def key_of(expression: str) -> str:
            return dedupe_key(expression, effective)

        seen = self._seen_scores()
        simulations = 0
        status = "running"
        try:
            generation = int(state.get("generation", 0)) + 1
            while generation <= params.generations:
                parents = self._parents(run_dir, generation - 1, params) if generation > 1 else []
                genomes = self._generation_genomes(run_dir, generation, template, params, parents, seen, key_of)
                done = self._done_indexes(run_dir, generation)
                for index, genome in enumerate(genomes):
                    if index in done:
                        continue
                    expression = template.expression(genome)
                    key = key_of(expression)
                    if key in seen:
                        self._append_result(run_dir, self._reused_row(name, generation, index, genome, expression, key, seen[key]))
                    else:
                        self._check_budget(budget)
                        row = self._simulate(name, generation, index, genome, expression, key, template)
                        # results.jsonl first: a run killed before the CSV write re-simulates nothing
                        # and only misses that one passed row, never writes it twice.
                        self._append_result(run_dir, row)
                        simulations += 1
                        if budget["left"] is not None:
                            budget["left"] -= 1
                        if row.get("error_type"):
                            if row.get("rejected"):
                                self._error_counts[key] = self._error_counts.get(key, 0) + 1
                                if self._error_counts[key] >= MAX_ERRORS_PER_KEY:
                                    seen.setdefault(key, None)
                            self._after_error(row)
                        else:
                            seen[key] = row.get("score")
                            if row.get("passed"):
                                self._record_passed(row)
                    done.add(index)
                state = self._finish_generation(run_dir, generation, state)
                fresh = sum(1 for row in self._results(run_dir) if row.get("generation") == generation and not row.get("reused"))
                if fresh == 0:
                    # Breeding found nothing that was not simulated before: the search space is used up.
                    status = "exhausted"
                    break
                if self._early_stop(state, params):
                    status = "early_stopped"
                    break
                generation += 1
            else:
                status = "finished"
        except GaStopped as stop:
            LOGGER.info("ga-run %s paused: %s", name, stop)
            return {"run": name, "status": "paused", "reason": str(stop), "generation": state.get("generation", 0), "simulations": simulations}
        state["status"] = status
        self._write_state(run_dir, state)
        return {"run": name, "status": status, "generation": state.get("generation", 0), "simulations": simulations}

    def _load_or_create_run(
        self, run_dir: Path, template_path: Optional[Path], params: GaParams, inherited: Optional[Dict[str, Any]]
    ) -> Tuple[Template, GaParams]:
        config_path = run_dir / "config.json"
        if config_path.exists():
            config = json.loads(config_path.read_text(encoding="utf-8"))
            return _stored_template(config), GaParams(**config["params"])
        params.validate()
        if template_path is not None:
            template = load_template(template_path)
            template_file = str(template_path)
        elif inherited is not None:
            template = _stored_template(inherited)
            template_file = inherited.get("template_file")
        else:
            raise ValueError(f"{run_dir.name} does not exist yet; pass --template to start it")
        run_dir.mkdir(parents=True, exist_ok=True)
        config = {
            "created_at": utc_now_iso(),
            "template_file": template_file,
            "template": template.text,
            "gene_pool": template.gene_pool,
            "settings": template.settings,
            "params": asdict(params),
            "search_space": template.search_space(),
        }
        _write_json_atomic(config_path, config, indent=2)
        return template, params

    def _effective_settings(self, template: Template) -> Dict[str, Any]:
        """The settings BRAIN gets for this template's children (same merge as RequestsBrainClient)."""
        payload = self.settings.simulation_settings_payload()
        payload.update(_candidate_settings_override({"simulation_settings": template.settings}))
        return payload

    def _generation_genomes(
        self,
        run_dir: Path,
        generation: int,
        template: Template,
        params: GaParams,
        parents: List[Dict[str, str]],
        seen: Dict[str, Optional[float]],
        key_of: Callable[[str], str],
    ) -> List[Dict[str, str]]:
        """The children of ``generation``, bred once and saved so a resumed run simulates the same ones."""
        path = run_dir / f"generation-{generation}.json"
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        rng = random.Random(f"{params.seed}:{generation}")
        children: List[Dict[str, str]] = []
        planned: set = set()
        unseen: Optional[List[Dict[str, str]]] = None
        for _ in range(params.population):
            child = self._breed(rng, template, params, parents)
            for _attempt in range(BREED_ATTEMPTS):
                key = key_of(template.expression(child))
                if key not in seen and key not in planned:
                    break
                child = self._breed(rng, template, params, parents)
            key = key_of(template.expression(child))
            if key in seen or key in planned:
                # Crossover and mutation keep landing on seen genomes: take an unseen one at random.
                if unseen is None:
                    unseen = self._unseen_genomes(template, key_of, seen)
                    rng.shuffle(unseen)
                while unseen:
                    candidate = unseen.pop()
                    candidate_key = key_of(template.expression(candidate))
                    if candidate_key not in planned:
                        child, key = candidate, candidate_key
                        break
            planned.add(key)
            children.append(child)
        _write_json_atomic(path, children)
        return children

    @staticmethod
    def _unseen_genomes(template: Template, key_of: Callable[[str], str], seen: Dict[str, Optional[float]]) -> List[Dict[str, str]]:
        if template.search_space() > ENUMERATE_LIMIT:
            return []
        slots = list(template.gene_pool)
        genomes = (dict(zip(slots, values)) for values in itertools.product(*(template.gene_pool[slot] for slot in slots)))
        return [genome for genome in genomes if key_of(template.expression(genome)) not in seen]

    @staticmethod
    def _breed(rng: random.Random, template: Template, params: GaParams, parents: List[Dict[str, str]]) -> Dict[str, str]:
        if len(parents) < 2:
            return {slot: rng.choice(values) for slot, values in template.gene_pool.items()}
        mother, father = rng.sample(parents, 2)
        child = {slot: (mother if rng.random() < 0.5 else father).get(slot, rng.choice(values)) for slot, values in template.gene_pool.items()}
        for slot, values in template.gene_pool.items():
            if child[slot] not in values or rng.random() < params.mutation_rate:
                child[slot] = rng.choice(values)
        return child

    def _parents(self, run_dir: Path, generation: int, params: GaParams) -> List[Dict[str, str]]:
        """The ``parents`` best distinct expressions of ``generation`` (scored rows only)."""
        best: Dict[str, Tuple[float, Dict[str, str]]] = {}
        for row in self._results(run_dir):
            if row.get("generation") != generation or row.get("score") is None:
                continue
            key = str(row.get("result_id"))
            if key not in best or row["score"] > best[key][0]:
                best[key] = (float(row["score"]), row["genome"])
        ranked = sorted(best.values(), key=lambda item: item[0], reverse=True)
        return [genome for _score, genome in ranked[: params.parents]]

    def _simulate(self, name: str, generation: int, index: int, genome: Dict[str, str], expression: str, key: str, template: Template) -> Dict[str, Any]:
        candidate = AlphaCandidate(
            expression=expression,
            candidate_id=f"GA_{name}_g{generation}_{index}",
            family=f"ga:{name}",
            metadata={"simulation_settings": template.settings} if template.settings else {},
        )
        row: Dict[str, Any] = {
            "recorded_at": utc_now_iso(),
            "run": name,
            "generation": generation,
            "index": index,
            "candidate_id": candidate.candidate_id,
            "genome": genome,
            "expression": expression,
            "result_id": expression_key(expression),
            "dedupe_key": key,
            "settings_key": self._settings_key,
            "template_key": self._template_key,
            "reused": False,
        }
        in_flight = {"value": False}

        def submitted(_handle: Any) -> None:
            in_flight["value"] = True

        try:
            handle, terminal = self._submit_with_backoff(candidate, submitted)
            in_flight["value"] = False
            alpha_id = str(terminal.get("alpha") or terminal.get("alpha_id") or handle.simulation_id)
            metrics = self.client.fetch_result(alpha_id).as_dict()
        except GaStopped:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad child must not end the run
            self._failed_in_flight = in_flight["value"]
            row.update({"score": None, "error_type": exc.__class__.__name__, "error": str(exc)[:1000]})
            if isinstance(exc, SimulationRejected):
                row["rejected"] = True
            return row
        self._consecutive_errors = 0
        self._template_ok = True
        # Judge before dropping ``raw``: the failed-check count may come from raw["checks"].
        score = score_of(metrics)
        passed = passes_alpha_gate(metrics)
        if not _is_mock(metrics):
            metrics.pop("raw", None)  # the whole BRAIN alpha payload; the fields above are enough
        row.update({"alpha_id": metrics.get("alpha_id"), "metrics": metrics, "score": score})
        if passed:
            row["passed"] = True
        return row

    def _submit_with_backoff(self, candidate: AlphaCandidate, on_submitted: Callable[[Any], None]):
        delay = THROTTLE_BASE_SECONDS
        while True:
            try:
                return self.simulator.submit_and_wait(candidate, on_submitted)
            except RuntimeError as exc:
                if not str(exc).startswith(THROTTLED_SUBMIT):
                    raise
                LOGGER.warning("BRAIN throttled the GA submit; retrying in %.0fs", delay)
                self._check_stop()
                self.sleep(delay)
                delay = min(delay * 2, THROTTLE_MAX_SECONDS)

    _consecutive_errors = 0
    _failed_in_flight = False
    _template_ok = False
    _settings_key = ""
    _template_key = ""

    def _after_error(self, row: Dict[str, Any]) -> None:
        """Called once the error row is in results.jsonl: stop after too many errors in a row, and after
        a failure that may have left the simulation running on BRAIN wait before submitting again.
        A rejection is the child's own fault and does not count once this template has worked."""
        message = f"{row['error_type']}: {row['error']}"
        rejected = bool(row.get("rejected"))
        if not rejected or not self._template_ok:
            self._consecutive_errors += 1
        LOGGER.warning(
            "ga-run simulation %s (%d/%d consecutive errors): %s",
            "rejected" if rejected else "error",
            self._consecutive_errors,
            self.max_consecutive_errors,
            message[:500],
        )
        if self._consecutive_errors >= self.max_consecutive_errors:
            reason = f"{self._consecutive_errors} consecutive simulation errors (last: {message[:300]}); fix the cause, then delete this file"
            (self.ga_dir / STOP_NAME).write_text(reason + "\n", encoding="utf-8")
            raise RuntimeError(f"ga-run stopped: {reason}")
        if not rejected and self._failed_in_flight:
            LOGGER.warning("BRAIN may still be running the failed simulation; waiting %.0fs", IN_FLIGHT_PAUSE_SECONDS)
            self._check_stop()
            self.sleep(IN_FLIGHT_PAUSE_SECONDS)

    def _record_passed(self, row: Dict[str, Any]) -> None:
        metrics = row["metrics"]
        paths = ensure_research_layout(self.settings.research_dir)
        _append_csv(
            paths.passed_alphas,
            PASSED_FIELDS,
            [
                {
                    "recorded_at": row["recorded_at"],
                    "candidate_id": row["candidate_id"],
                    "family": f"ga:{row['run']}",
                    "expression": row["expression"],
                    "result_id": metrics.get("alpha_id") or row["result_id"],
                    "sharpe": metrics.get("sharpe"),
                    "fitness": metrics.get("fitness"),
                    "returns": metrics.get("returns"),
                    "drawdown": metrics.get("drawdown"),
                    "turnover": metrics.get("turnover"),
                    "decision": "validate_best_candidate",
                    "source": SOURCE_MOCK if _is_mock(metrics) else self.source,
                }
            ],
        )

    @staticmethod
    def _reused_row(name: str, generation: int, index: int, genome: Dict[str, str], expression: str, key: str, score: Optional[float]) -> Dict[str, Any]:
        return {
            "recorded_at": utc_now_iso(),
            "run": name,
            "generation": generation,
            "index": index,
            "genome": genome,
            "expression": expression,
            "result_id": expression_key(expression),
            "dedupe_key": key,
            "score": score,
            "reused": True,
        }

    # ---- bookkeeping --------------------------------------------------------------------------

    def _check_budget(self, budget: Dict[str, Optional[int]]) -> None:
        self._check_stop()
        if budget["left"] is not None and budget["left"] <= 0:
            raise GaStopped("simulation budget of this invocation used up")

    def _check_stop(self) -> None:
        stop = self.ga_dir / STOP_NAME
        if stop.exists():
            raise GaStopped(f"{stop} exists: {stop.read_text(encoding='utf-8', errors='replace')[:200].strip()}")

    def _finish_generation(self, run_dir: Path, generation: int, state: Dict[str, Any]) -> Dict[str, Any]:
        scores = [row["score"] for row in self._results(run_dir) if row.get("generation") == generation and row.get("score") is not None]
        mean = sum(scores) / len(scores) if scores else None
        history = list(state.get("mean_scores", []))
        history.append(mean)
        state = {**state, "generation": generation, "mean_scores": history, "status": "running", "updated_at": utc_now_iso()}
        self._write_state(run_dir, state)
        return state

    @staticmethod
    def _early_stop(state: Dict[str, Any], params: GaParams) -> bool:
        """True when none of the last ``patience`` generations beat the best mean before them."""
        history = [value for value in state.get("mean_scores", []) if value is not None]
        if len(history) <= params.patience:
            return False
        best_before = max(history[: -params.patience])
        return max(history[-params.patience :]) <= best_before

    def _latest_run_name(self, base: str) -> str:
        """For ``--forever``: the newest of ``base``, ``base-2``, ... that exists, else ``base``."""
        name = base
        while (self.ga_dir / _next_run_name(base, name) / "config.json").exists():
            name = _next_run_name(base, name)
        return name

    def _seen_scores(self) -> Dict[str, Optional[float]]:
        """``dedupe_key`` -> score over every GA run; keys BRAIN rejected ``MAX_ERRORS_PER_KEY`` times
        and never simulated map to ``None``. Also refreshes ``_error_counts`` (rejections per key) and
        ``_template_ok`` (a child of the current ``template_key`` has succeeded)."""
        seen: Dict[str, Optional[float]] = {}
        errors: Dict[str, int] = {}
        self._template_ok = False
        if self.ga_dir.exists():
            for results in sorted(self.ga_dir.glob("*/results.jsonl")):
                for row in _read_jsonl(results):
                    key = row.get("dedupe_key")
                    if row.get("reused") or not key:
                        continue
                    if row.get("error_type"):
                        if row.get("rejected"):
                            errors[str(key)] = errors.get(str(key), 0) + 1
                    else:
                        seen[str(key)] = row.get("score")
                        if row.get("template_key") == self._template_key:
                            self._template_ok = True
        self._error_counts = errors
        for key, count in errors.items():
            if count >= MAX_ERRORS_PER_KEY:
                seen.setdefault(key, None)
        return seen

    def _done_indexes(self, run_dir: Path, generation: int) -> set:
        return {row["index"] for row in self._results(run_dir) if row.get("generation") == generation and isinstance(row.get("index"), int)}

    @staticmethod
    def _results(run_dir: Path) -> List[Dict[str, Any]]:
        return list(_read_jsonl(run_dir / "results.jsonl"))

    @staticmethod
    def _append_result(run_dir: Path, row: Dict[str, Any]) -> None:
        with (run_dir / "results.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")

    @staticmethod
    def _load_state(run_dir: Path) -> Dict[str, Any]:
        path = run_dir / "state.json"
        if not path.exists():
            return {"generation": 0, "mean_scores": [], "status": "running"}
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def _write_state(run_dir: Path, state: Dict[str, Any]) -> None:
        _write_json_atomic(run_dir / "state.json", state, indent=2)


def summarize_ga_runs(research_dir: Path, *, limit: int = 10, best: int = 3) -> Dict[str, Any]:
    """Read-only digest of ``research/ga`` for ``research-brief``: newest runs first."""
    ga_dir = research_dir / "ga"
    if not ga_dir.exists():
        return {"run_count": 0, "runs": [], "stop_file": False}
    runs = []
    for config in ga_dir.glob("*/config.json"):
        run_dir = config.parent
        rows = [row for row in _read_jsonl(run_dir / "results.jsonl") if not row.get("reused")]
        state_path = run_dir / "state.json"
        try:
            state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        except (OSError, ValueError):
            LOGGER.warning("cannot read %s", state_path)
            state = {"status": "unreadable"}
        scored = sorted((row for row in rows if row.get("score") is not None), key=lambda row: row["score"], reverse=True)
        runs.append(
            {
                "run": run_dir.name,
                "status": state.get("status", "running"),
                "generation": state.get("generation", 0),
                "simulations": len(rows),
                "errors": sum(1 for row in rows if row.get("error_type")),
                "passed": sum(1 for row in rows if row.get("passed")),
                "best": [
                    {
                        "candidate_id": row.get("candidate_id"),
                        "alpha_id": row.get("alpha_id"),
                        "score": row.get("score"),
                        "expression": _truncate(row.get("expression")),
                        "sharpe": (row.get("metrics") or {}).get("sharpe"),
                        "fitness": (row.get("metrics") or {}).get("fitness"),
                        "turnover": (row.get("metrics") or {}).get("turnover"),
                    }
                    for row in scored[:best]
                ],
                "updated_at": state.get("updated_at"),
                "_mtime": (run_dir / "results.jsonl").stat().st_mtime if (run_dir / "results.jsonl").exists() else config.stat().st_mtime,
            }
        )
    runs.sort(key=lambda run: run["_mtime"], reverse=True)
    for run in runs:
        run.pop("_mtime")
    return {"run_count": len(runs), "runs": runs[:limit], "stop_file": (ga_dir / STOP_NAME).exists()}


def _write_json_atomic(path: Path, data: Any, *, indent: Optional[int] = None) -> None:
    """Write through a temporary file in the same directory, so a killed run never leaves half a file."""
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, indent=indent, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)


def _stored_template(config: Dict[str, Any]) -> Template:
    return Template(text=config["template"], gene_pool=config["gene_pool"], settings=config.get("settings") or {})


def _truncate(value: Any, limit: int = 2000) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + f"...[truncated {len(value) - limit} chars]"
    return value


def _next_run_name(base: str, current: str) -> str:
    if current == base:
        return f"{base}-2"
    suffix = current[len(base) + 1 :]
    return f"{base}-{int(suffix) + 1}"


def _is_mock(metrics: Dict[str, Any]) -> bool:
    raw = metrics.get("raw")
    return (isinstance(raw, dict) and raw.get("mode") == "mock") or str(metrics.get("alpha_id") or "").startswith("mock-")


def _read_jsonl(path: Path) -> Iterable[Dict[str, Any]]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            LOGGER.warning("skipping a line of %s that is not JSON", path)
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows
