from __future__ import annotations

import csv
import dataclasses
import itertools
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.api import MockBrainClient, RateLimiter, RequestsBrainClient, SimulationRejected
from app.brief import build_research_brief
from app.cli import main
from app.ga import IN_FLIGHT_PAUSE_SECONDS, MAX_ERRORS_PER_KEY, THROTTLED_SUBMIT, GaParams, GaRunner, load_template, score_of
from app.models import AlphaCandidate
from app.research import _decision_from_result, passes_alpha_gate
from app.sim_lock import LOCK_NAME, fcntl

TEMPLATE = {
    "template": "<sign> * rank(ts_delta(<field>, <days>))",
    "gene_pool": {
        "<sign>": ["1", "-1"],
        "<field>": ["close", "volume", "returns", "vwap"],
        "<days>": ["5", "10", "20", "60"],
    },
}
SMALL = GaParams(population=6, parents=3, generations=3, mutation_rate=0.2, patience=5, seed=7)


def _template(tmp_path: Path, data=None) -> Path:
    path = tmp_path / "template.json"
    path.write_text(json.dumps(data or TEMPLATE), encoding="utf-8")
    return path


class CountingClient(MockBrainClient):
    def __init__(self, fail_with=None):
        super().__init__()
        self.submitted = []
        self.fail_with = list(fail_with or [])

    def simulate(self, candidate):
        if self.fail_with:
            raise self.fail_with.pop(0)
        self.submitted.append(candidate.expression)
        return super().simulate(candidate)


def _rows(run_dir: Path):
    return [json.loads(line) for line in (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()]


def _passed(settings):
    path = settings.research_dir / "logs" / "passed_alphas.csv"
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


@pytest.mark.parametrize(
    "data, message",
    [
        ([], "JSON object"),
        ({"template": "", "gene_pool": {"<a>": ["1"]}}, "non-empty string"),
        ({"template": "rank(<a>)", "gene_pool": {}}, "non-empty object"),
        ({"template": "rank(<a>)", "gene_pool": {"<b>": ["1"]}}, "differ"),
        ({"template": "rank(<a>)", "gene_pool": {"<a>": []}}, "non-empty list"),
        ({"template": "rank(<a>)", "gene_pool": {"<a>": ["<b>"]}}, "placeholders"),
        ({"template": "rank(<a>)", "gene_pool": {"<a>": ["1"]}, "settings": []}, "settings"),
    ],
)
def test_load_template_rejects_bad_files(tmp_path, data, message):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        load_template(path)


def test_load_template_reads_the_zip_style_format(tmp_path):
    template = load_template(_template(tmp_path))

    assert template.search_space() == 32
    assert template.expression({"<sign>": "-1", "<field>": "close", "<days>": "5"}) == "-1 * rank(ts_delta(close, 5))"


def test_a_run_simulates_every_child_once_and_records_passed_alphas(settings, tmp_path):
    client = CountingClient()

    report = GaRunner(settings, client).run("r1", _template(tmp_path), SMALL)

    run_dir = settings.research_dir / "ga" / "r1"
    rows = _rows(run_dir)
    assert report["runs"][0]["status"] in {"finished", "early_stopped", "exhausted"}
    assert len(client.submitted) == len(set(client.submitted)) == report["simulations"]
    assert {row["generation"] for row in rows} <= {1, 2, 3}
    assert json.loads((run_dir / "config.json").read_text(encoding="utf-8"))["params"]["population"] == 6
    passed = _passed(settings)
    passed_rows = [row for row in rows if row.get("passed")]
    assert len(passed) == len(passed_rows) > 0
    assert {row["family"] for row in passed} == {"ga:r1"}
    assert {row["source"] for row in passed} == {"mock"}
    # GA never writes family memory or the decisions log
    assert not (settings.research_dir / "state" / "family_memory.json").exists()
    assert not (settings.research_dir / "logs" / "experiment_decisions.jsonl").exists()


def test_a_paused_run_resumes_to_the_same_result_as_an_uninterrupted_one(settings, tmp_path):
    template = _template(tmp_path)
    whole = GaRunner(settings, CountingClient())
    whole.run("whole", template, SMALL)

    other = settings.research_dir.parent / "other"
    settings.research_dir = other
    pieces_client = CountingClient()
    statuses = []
    for _ in range(40):
        report = GaRunner(settings, pieces_client).run("whole", template, SMALL, max_simulations=2)
        statuses.append(report["runs"][0]["status"])
        if statuses[-1] != "paused":
            break

    first = [(row["generation"], row["expression"]) for row in _rows(settings.research_dir.parent / "research" / "ga" / "whole")]
    second = [(row["generation"], row["expression"]) for row in _rows(other / "ga" / "whole")]
    assert "paused" in statuses and statuses[-1] != "paused"
    assert first == second
    assert len(pieces_client.submitted) == len(set(pieces_client.submitted))


def test_an_expression_is_never_simulated_twice_across_runs(settings, tmp_path):
    template = _template(tmp_path)
    client = CountingClient()
    GaRunner(settings, client).run("a", template, SMALL)
    GaRunner(settings, client).run("b", template, GaParams(**{**SMALL.__dict__, "seed": 99}))

    assert len(client.submitted) == len(set(client.submitted))
    reused = [row for row in _rows(settings.research_dir / "ga" / "b") if row["reused"]]
    assert all(row["score"] is not None for row in reused)


def test_forever_keeps_starting_runs_until_the_search_space_is_used_up(settings, tmp_path):
    client = CountingClient()

    report = GaRunner(settings, client).run("loop", _template(tmp_path), SMALL, forever=True)

    names = [run["run"] for run in report["runs"]]
    assert names[0] == "loop" and names[1] == "loop-2"
    assert report["runs"][-1]["status"] == "exhausted"
    assert len(client.submitted) == len(set(client.submitted)) == 32

    again = GaRunner(settings, client).run("loop", None, SMALL, forever=True)
    assert again["runs"][0]["run"] == names[-1]
    assert again["simulations"] == 0


def _seed(settings, run):
    return json.loads((settings.research_dir / "ga" / run / "config.json").read_text(encoding="utf-8"))["params"]["seed"]


def test_forever_continues_the_seed_of_the_run_it_resumes(settings, tmp_path):
    first = GaRunner(settings, CountingClient()).run("s", _template(tmp_path), SMALL, forever=True, max_simulations=20)
    assert [run["run"] for run in first["runs"]] == ["s", "s-2"]
    assert first["runs"][-1]["status"] == "paused"

    GaRunner(settings, CountingClient()).run("s", None, SMALL, forever=True)

    names = sorted(path.name for path in (settings.research_dir / "ga").iterdir() if path.is_dir())
    seeds = {name: _seed(settings, name) for name in names}
    assert seeds["s"] == SMALL.seed and seeds["s-2"] == SMALL.seed + 1
    if "s-3" in seeds:
        assert seeds["s-3"] == SMALL.seed + 2


def test_the_stop_file_pauses_before_any_simulation(settings, tmp_path):
    (settings.research_dir / "ga").mkdir(parents=True)
    (settings.research_dir / "ga" / "STOP").write_text("paused\n", encoding="utf-8")
    client = CountingClient()

    report = GaRunner(settings, client).run("r", _template(tmp_path), SMALL)

    assert report["runs"][0]["status"] == "paused"
    assert "paused" in report["runs"][0]["reason"]
    assert client.submitted == []


def test_a_throttled_submit_waits_and_retries(settings, tmp_path):
    client = CountingClient(fail_with=[RuntimeError("Simulation submit failed: status=429 body=slow down")] * 2)
    sleeps = []

    GaRunner(settings, client, sleep=sleeps.append).run("t", _template(tmp_path), SMALL, max_simulations=1)

    assert sleeps == [60.0, 120.0]
    rows = _rows(settings.research_dir / "ga" / "t")
    assert len(rows) == 1 and "error_type" not in rows[0]


def test_a_throttled_poll_is_an_error_waits_and_does_not_resubmit(settings, tmp_path):
    class PollThrottled(CountingClient):
        def poll(self, simulation_id):
            raise RuntimeError("Simulation poll failed: status=429 body=slow down")

    client = PollThrottled()
    sleeps = []

    GaRunner(settings, client, sleep=sleeps.append).run("p", _template(tmp_path), SMALL, max_simulations=1)

    assert sleeps == [IN_FLIGHT_PAUSE_SECONDS] and len(client.submitted) == 1
    rows = _rows(settings.research_dir / "ga" / "p")
    assert len(rows) == 1 and rows[0]["error_type"] == "RuntimeError"


def test_a_failed_child_is_recorded_and_the_run_goes_on(settings, tmp_path):
    client = CountingClient(fail_with=[RuntimeError("Simulation submit failed: status=400 body=bad expression")])

    GaRunner(settings, client).run("e", _template(tmp_path), SMALL, max_simulations=3)

    rows = _rows(settings.research_dir / "ga" / "e")
    assert rows[0]["error_type"] == "RuntimeError" and rows[0]["score"] is None
    assert len(rows) == 3


def test_consecutive_errors_write_the_stop_file(settings, tmp_path):
    client = CountingClient(fail_with=[RuntimeError("Login failed")] * 5)

    with pytest.raises(RuntimeError, match="ga-run stopped"):
        GaRunner(settings, client, max_consecutive_errors=3).run("x", _template(tmp_path), SMALL)

    assert "3 consecutive simulation errors" in (settings.research_dir / "ga" / "STOP").read_text(encoding="utf-8")
    rows = _rows(settings.research_dir / "ga" / "x")
    assert len(rows) == 3 and all(row["error_type"] == "RuntimeError" for row in rows)


def test_same_expression_under_other_settings_is_simulated_again(settings, tmp_path):
    first = tmp_path / "a"
    second = tmp_path / "b"
    first.mkdir()
    second.mkdir()
    GaRunner(settings, CountingClient()).run("a", _template(first, {**TEMPLATE, "settings": {"decay": 0}}), SMALL)
    client = CountingClient()

    report = GaRunner(settings, client).run("b", _template(second, {**TEMPLATE, "settings": {"decay": 20, "universe": "TOP500"}}), SMALL)

    assert report["runs"][0]["status"] != "exhausted"
    assert client.submitted and not any(row["reused"] for row in _rows(settings.research_dir / "ga" / "b"))

    # Same effective settings as run b (now from .env instead of the template): nothing b simulated is sent again.
    settings.decay = 20
    settings.universe = "TOP500"
    again = CountingClient()
    GaRunner(settings, again).run("c", _template(tmp_path, TEMPLATE), SMALL)
    assert not set(again.submitted) & set(client.submitted)


def test_a_poll_timeout_waits_before_the_next_submit(settings, tmp_path):
    class PollTimesOut(CountingClient):
        def poll(self, simulation_id):
            raise TimeoutError("Simulation timed out after 1 polls")

    sleeps = []

    GaRunner(settings, PollTimesOut(), sleep=sleeps.append).run("w", _template(tmp_path), SMALL, max_simulations=2)

    assert sleeps == [IN_FLIGHT_PAUSE_SECONDS, IN_FLIGHT_PAUSE_SECONDS]


def test_a_rejected_submit_does_not_wait(settings, tmp_path):
    sleeps = []
    client = CountingClient(fail_with=[SimulationRejected("Simulation submit failed: status=400 body=bad")])

    GaRunner(settings, client, sleep=sleeps.append).run("r", _template(tmp_path), SMALL, max_simulations=2)

    assert sleeps == []


class RejectsBadField(CountingClient):
    """BRAIN refuses every expression with ``badfield``: at submit (400) or, with ``at_poll``, as a
    finished simulation with status ERROR."""

    def __init__(self, at_poll=False, **kwargs):
        super().__init__(**kwargs)
        self.at_poll = at_poll
        self.bad_ids = set()

    def simulate(self, candidate):
        if "badfield" in candidate.expression and not self.at_poll:
            self.submitted.append(candidate.expression)
            raise SimulationRejected("Simulation submit failed: status=400 body=unknown field")
        handle = super().simulate(candidate)
        if "badfield" in candidate.expression:
            self.bad_ids.add(handle.simulation_id)
        return handle

    def poll(self, simulation_id):
        if simulation_id in self.bad_ids:
            return {"status": "ERROR", "message": "unknown field"}
        return super().poll(simulation_id)


# A whole gene value BRAIN refuses: a quarter of the search space, 16 rejections in all.
BAD_FIELD_TEMPLATE = {**TEMPLATE, "gene_pool": {**TEMPLATE["gene_pool"], "<field>": ["close", "volume", "returns", "badfield"]}}


@pytest.mark.parametrize("at_poll", [False, True])
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_a_gene_value_brain_rejects_is_given_up_and_the_loop_still_ends(settings, tmp_path, at_poll, seed):
    client = RejectsBadField(at_poll=at_poll)
    sleeps = []
    params = GaParams(population=6, parents=3, generations=5, mutation_rate=0.1, patience=3, seed=seed)

    report = GaRunner(settings, client, sleep=sleeps.append).run("t", _template(tmp_path, BAD_FIELD_TEMPLATE), params, forever=True)

    assert report["runs"][-1]["status"] == "exhausted"
    assert not (settings.research_dir / "ga" / "STOP").exists()
    assert sleeps == []
    bad = [expression for expression in client.submitted if "badfield" in expression]
    assert len(set(bad)) == 8 and all(bad.count(expression) == MAX_ERRORS_PER_KEY for expression in set(bad))
    assert len(set(client.submitted)) == 32


def test_settings_brain_rejects_outright_still_stop_the_run(settings, tmp_path):
    client = CountingClient(fail_with=[SimulationRejected("Simulation submit failed: status=400 body=bad region")] * 20)

    with pytest.raises(RuntimeError, match="ga-run stopped"):
        GaRunner(settings, client).run("x", _template(tmp_path), SMALL)

    assert len(_rows(settings.research_dir / "ga" / "x")) == 10


class RejectsTypo(RejectsBadField):
    def simulate(self, candidate):
        if "rnak" in candidate.expression:
            candidate = dataclasses.replace(candidate, expression=candidate.expression.replace("rnak", "badfield"))
        return super().simulate(candidate)


@pytest.mark.parametrize("at_poll", [False, True])
def test_a_broken_template_stops_even_when_its_settings_worked_before(settings, tmp_path, at_poll):
    good = tmp_path / "good"
    good.mkdir()
    GaRunner(settings, CountingClient()).run("good", _template(good), SMALL, max_simulations=3)
    broken = {**TEMPLATE, "template": TEMPLATE["template"].replace("rank", "rnak")}
    client = RejectsTypo(at_poll=at_poll)

    with pytest.raises(RuntimeError, match="ga-run stopped"):
        GaRunner(settings, client, sleep=lambda _seconds: None).run("broken", _template(tmp_path, broken), SMALL, forever=True)

    rows = _rows(settings.research_dir / "ga" / "broken")
    assert len(rows) == 10 and all(row.get("rejected") for row in rows)


def test_errors_that_are_not_rejections_never_give_an_expression_up(settings, tmp_path):
    client = CountingClient(fail_with=[RuntimeError("Login failed across auth modes")] * 6)

    GaRunner(settings, client).run("n", _template(tmp_path), GaParams(population=6, parents=3, generations=20, mutation_rate=0.1, patience=20, seed=4), forever=True)

    rows = [row for path in (settings.research_dir / "ga").glob("*/results.jsonl") for row in _rows(path.parent)]
    simulated = {row["dedupe_key"] for row in rows if not row["reused"] and not row.get("error_type")}
    assert len(simulated) == 32
    assert all(not row.get("rejected") for row in rows)


def test_exhausted_means_every_genome_was_tried_even_without_mutation(settings, tmp_path):
    client = CountingClient()
    params = GaParams(population=6, parents=3, generations=50, mutation_rate=0.0, patience=50, seed=3)

    report = GaRunner(settings, client).run("m", _template(tmp_path), params, forever=True)

    assert report["runs"][-1]["status"] == "exhausted"
    assert len(client.submitted) == len(set(client.submitted)) == 32


def test_the_requests_client_429_message_is_what_the_backoff_looks_for(settings):
    client = RequestsBrainClient(settings, RateLimiter(0.0))
    client.logged_in = True
    client.session.post = Mock(return_value=Mock(status_code=429, text="SIMULATION_LIMIT_EXCEEDED", content=b""))

    with pytest.raises(RuntimeError) as raised:
        client.simulate(AlphaCandidate(candidate_id="c", family="f", expression="rank(close)"))

    assert str(raised.value).startswith(THROTTLED_SUBMIT)
    assert not isinstance(raised.value, SimulationRejected)


@pytest.mark.parametrize("status, rejected", [(400, True), (422, True), (403, False), (500, False), (503, False)])
def test_the_requests_client_marks_only_invalid_requests_as_rejected(settings, status, rejected):
    client = RequestsBrainClient(settings, RateLimiter(0.0))
    client.logged_in = True
    client.login = Mock()
    client.session.post = Mock(return_value=Mock(status_code=status, text="nope", content=b""))

    with pytest.raises(RuntimeError) as raised:
        client.simulate(AlphaCandidate(candidate_id="c", family="f", expression="rank(close)"))

    assert isinstance(raised.value, SimulationRejected) is rejected
    assert str(raised.value).startswith("Simulation submit failed")


@pytest.mark.parametrize("status, rejected", [("ERROR", True), ("FAIL", True), ("FAILED", True), ("CANCELLED", False)])
def test_a_failed_poll_status_is_a_rejection_only_when_brain_failed_the_alpha(settings, status, rejected):
    from app.simulator import SimulateRunner

    class Ends(MockBrainClient):
        def poll(self, simulation_id):
            return {"status": status}

    with pytest.raises(RuntimeError) as raised:
        SimulateRunner(settings, Ends()).submit_and_wait(AlphaCandidate(candidate_id="c", family="f", expression="rank(close)"))

    assert isinstance(raised.value, SimulationRejected) is rejected


def test_early_stop_needs_patience_generations_without_a_better_mean():
    runner_stop = GaRunner._early_stop
    params = GaParams(patience=2)
    assert not runner_stop({"mean_scores": [1.0, 1.2]}, params)
    assert not runner_stop({"mean_scores": [1.0, 1.1, 1.2]}, params)
    assert runner_stop({"mean_scores": [1.0, 1.3, 1.2, 1.1]}, params)
    assert not runner_stop({"mean_scores": [1.0, None, 1.3, 1.2]}, params)


def test_score_is_fitness_minus_failed_checks():
    assert score_of({"fitness": 1.5, "checks_failed": 1}) == 0.5
    assert score_of({"fitness": 1.5}) == 1.5
    assert score_of({"fitness": None}) is None
    assert score_of({"fitness": float("nan")}) is None


def test_pass_gate_matches_the_recorder_decision():
    values = {
        "fitness": [None, 0.9, 1.0, 1.21, 1.5],
        "sharpe": [None, 1.0, 1.25, 2.0],
        "turnover": [None, 0.2, 0.39, 0.45],
        "checks_failed": [0, 1],
    }
    for combo in itertools.product(*values.values()):
        metrics = dict(zip(values, combo))
        decision = _decision_from_result({"family": "f", "metrics": metrics}, {"families": {}})
        assert passes_alpha_gate(metrics) == (decision["decision"] == "validate_best_candidate"), metrics


@pytest.mark.parametrize("bad", [GaParams(population=1), GaParams(parents=1), GaParams(population=4, parents=5), GaParams(mutation_rate=1.5), GaParams(generations=0), GaParams(patience=0)])
def test_bad_parameters_are_rejected(settings, tmp_path, bad):
    with pytest.raises(ValueError):
        GaRunner(settings, CountingClient()).run("p", _template(tmp_path), bad)


def test_bad_run_names_and_missing_templates_are_rejected(settings, tmp_path):
    runner = GaRunner(settings, CountingClient())
    for name in ["", "../x", "a/b", "-x", "x" * 65]:
        with pytest.raises(ValueError, match="run name"):
            runner.run(name, _template(tmp_path), SMALL)
    with pytest.raises(ValueError, match="--template"):
        runner.run("new", None, SMALL)


def test_research_brief_summarizes_ga_runs(settings, tmp_path):
    GaRunner(settings, CountingClient()).run("r1", _template(tmp_path), SMALL)

    brief = build_research_brief(settings.research_dir)

    assert brief["ga"]["run_count"] == 1
    run = brief["ga"]["runs"][0]
    assert run["run"] == "r1" and run["simulations"] > 0 and len(run["best"]) == 3
    scores = [item["score"] for item in run["best"]]
    assert scores == sorted(scores, reverse=True)


def test_research_brief_marks_an_unreadable_state_file(settings, tmp_path):
    GaRunner(settings, CountingClient()).run("r1", _template(tmp_path), SMALL, max_simulations=2)
    (settings.research_dir / "ga" / "r1" / "state.json").write_text("{not json", encoding="utf-8")

    brief = build_research_brief(settings.research_dir)

    assert brief["ga"]["runs"][0]["status"] == "unreadable"


def test_research_brief_without_ga(tmp_path):
    assert build_research_brief(tmp_path / "research")["ga"] == {"run_count": 0, "runs": [], "stop_file": False}


@pytest.mark.skipif(fcntl is None, reason="the simulation lock is POSIX only")
def test_simulations_run_under_the_shared_lock(settings, tmp_path):
    GaRunner(settings, CountingClient()).run("l", _template(tmp_path), SMALL, max_simulations=1)

    assert (settings.log_dir / LOCK_NAME).exists()


@pytest.mark.skipif(fcntl is None, reason="the run lock is POSIX only")
def test_a_second_ga_run_on_the_same_directory_is_refused(settings, tmp_path):
    from app.sim_lock import lock_or_fail

    (settings.research_dir / "ga").mkdir(parents=True)
    with lock_or_fail(settings.research_dir / "ga" / ".lock"):
        with pytest.raises(RuntimeError, match="another process holds"):
            GaRunner(settings, CountingClient()).run("r", _template(tmp_path), SMALL)


@pytest.mark.skipif(fcntl is None, reason="the simulation lock is POSIX only")
def test_a_simulation_waits_for_another_process_holding_the_lock(settings, tmp_path):
    import subprocess
    import sys
    import time

    ready = tmp_path / "ready"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time, pathlib\n"
            "from app.sim_lock import simulation_lock\n"
            "with simulation_lock(pathlib.Path(sys.argv[1])):\n"
            "    pathlib.Path(sys.argv[2]).write_text('x')\n"
            "    time.sleep(1.5)\n",
            str(settings.log_dir),
            str(ready),
        ],
        cwd=Path(__file__).resolve().parents[1],
    )
    try:
        deadline = time.time() + 20
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert ready.exists()
        started = time.time()
        GaRunner(settings, CountingClient()).run("w", _template(tmp_path), SMALL, max_simulations=1)
        assert time.time() - started >= 1.0
    finally:
        holder.wait(timeout=20)


def test_cli_refuses_the_mock_client_without_allow_mock(settings, monkeypatch, tmp_path):
    monkeypatch.chdir(settings.candidate_file.parent.parent)
    template = _template(tmp_path)

    with pytest.raises(SystemExit) as exc:
        main(["ga-run", "--run-name", "c", "--template", str(template)])
    assert exc.value.code == 2


def test_cli_runs_with_allow_mock_and_reports_errors(settings, monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(settings.candidate_file.parent.parent)
    monkeypatch.setenv("WQ_POLL_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("WQ_RATE_LIMIT_SECONDS", "0")
    template = _template(tmp_path)

    assert main(["ga-run", "--run-name", "c", "--template", str(template), "--population", "4", "--parents", "2", "--generations", "1", "--allow-mock"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["simulations"] == 4

    assert main(["ga-run", "--run-name", "missing", "--allow-mock"]) == 1
    assert "--template" in capsys.readouterr().err

    with pytest.raises(SystemExit):
        main(["ga-run", "--run-name", "c", "--allow-mock", "--max-simulations", "0"])


def test_the_tracked_example_template_loads():
    example = Path(__file__).resolve().parents[1] / "config" / "ga_template.example.json"

    assert load_template(example).search_space() == 288
