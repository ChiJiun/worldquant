"""``robustness-check``: re-simulate one recorded alpha under changed settings before it may be submitted.

An alpha tuned on one universe and one stretch of history can owe its Sharpe to that setup. The check
re-runs the same expression on a different universe, and once more with BRAIN's ``testPeriod`` set so
BRAIN reports the most recent two years separately (the ``test`` block of the result). It passes only
when the universe variant keeps at least ``ROBUSTNESS_MIN_RATIO`` of the original Sharpe and the Sharpe
of the recent years is at least ``RECENT_MIN_RATIO`` of it: two years and a lower bar because a Sharpe
estimated from one year has a standard error of about 1, which would fail many alphas that did not decay.
The recent years are not truly out of sample, since the alpha was chosen on the full period, but a signal
whose Sharpe comes from the early years shows up here. A neutralization variant
used to be the second check; it tested nothing for expressions that already call ``group_neutralize``
by industry or subindustry, because the setting is applied on top of an already neutral signal. The baseline settings
are the ones BRAIN reported for the original result (``metrics.raw.settings``), so CLI overrides used at
``simulate`` time carry over; without them the candidate's ``simulation_settings`` on top of the current
settings are used. A variant BRAIN rejects fails the check; a variant that never got a verdict (login,
network, timeout) makes the report ``incomplete``, which blocks nothing. Reports are appended to
``research/logs/robustness_reports.jsonl``; ``select-alphas`` rejects an alpha whose latest report
failed. Variant runs are not research rounds: they are not written to the decisions log or family
memory, so they do not count toward the family budget.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional
import json

from app.api import BrainClient, MockBrainClient, SimulationRejected
from app.api.clients import _candidate_settings_override
from app.config import Settings
from app.models import AlphaCandidate, utc_now_iso
from app.research_gate import read_decision_rows
from app.research_paths import research_paths
from app.simulator import SimulateRunner

ROBUSTNESS_MIN_RATIO = 0.7
RECENT_TEST_PERIOD = "P2Y"
RECENT_MIN_RATIO = 0.5
PASS = "pass"
FAIL = "fail"
INCOMPLETE = "incomplete"


def robustness_variants(base_settings: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Two variants: another universe, and the most recent two years held out as BRAIN's test period.

    A variant with ``stats`` is judged on that block of the BRAIN result (``raw[stats]``) instead of the
    in-sample metrics, which ``testPeriod`` leaves unchanged; ``min_ratio`` is the share of the base
    Sharpe the variant must keep.
    """
    universe = str(base_settings.get("universe") or "").upper()
    return [
        {
            "name": "universe",
            "settings": {"universe": "TOP3000" if universe == "TOP1000" else "TOP1000"},
            "min_ratio": ROBUSTNESS_MIN_RATIO,
        },
        {
            "name": "recent_years",
            "settings": {"testPeriod": RECENT_TEST_PERIOD},
            "stats": "test",
            "min_ratio": RECENT_MIN_RATIO,
        },
    ]


def find_recorded_alpha(
    research_dir: Path, candidate_id: str, result_id: Optional[str] = None, *, include_mock: bool = False
) -> Dict[str, Any]:
    """The newest decision row for ``candidate_id`` (and ``result_id`` when given) that has a Sharpe.

    Mock rows are skipped unless ``include_mock`` is set (a ``--allow-mock`` smoke run checks its own rows).
    """
    rows, _skipped = read_decision_rows(research_paths(research_dir).experiment_decisions)
    for row in reversed(rows):
        if (row.get("source") == "mock" and not include_mock) or str(row.get("candidate_id") or "") != candidate_id:
            continue
        if result_id and str(row.get("result_id") or "") != result_id:
            continue
        metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
        if _number(metrics.get("sharpe")) is None or not row.get("expression"):
            continue
        return row
    target = f"{candidate_id} (result_id={result_id})" if result_id else candidate_id
    kind = "decision row" if include_mock else "live decision row"
    raise KeyError(f"no {kind} with a Sharpe for {target}")


def run_robustness_check(
    settings: Settings,
    client: BrainClient,
    candidate_id: str,
    *,
    result_id: Optional[str] = None,
) -> Dict[str, Any]:
    mock = isinstance(client, MockBrainClient)
    row = find_recorded_alpha(settings.research_dir, candidate_id, result_id, include_mock=mock)
    metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
    base_sharpe = float(metrics["sharpe"])
    raw = metrics.get("raw") if isinstance(metrics.get("raw"), dict) else {}
    if isinstance(raw.get("settings"), dict):
        override = _candidate_settings_override({"simulation_settings": raw["settings"]})
        settings_from = "brain_result"
    else:
        metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        override = _candidate_settings_override(metadata)
        settings_from = "candidate_metadata"
    base_settings = {**settings.simulation_settings_payload(), **override}
    runner = SimulateRunner(settings, client)
    variants: List[Dict[str, Any]] = []
    for variant in robustness_variants(base_settings):
        variant_settings = {**override, **variant["settings"]}
        candidate = AlphaCandidate(
            expression=str(row["expression"]),
            candidate_id=f"{candidate_id}__robust_{variant['name']}",
            family=str(row.get("family") or "manual"),
            metadata={"simulation_settings": variant_settings},
        )
        entry: Dict[str, Any] = {"name": variant["name"], "settings": variant["settings"], "min_ratio": variant["min_ratio"]}
        try:
            handle, terminal = runner.submit_and_wait(candidate)
            alpha = str(terminal.get("alpha") or terminal.get("alpha_id") or handle.simulation_id)
            result = client.fetch_result(alpha).as_dict()
            entry["alpha_id"] = result.get("alpha_id")
            stats = result
            if variant.get("stats"):
                raw_result = result.get("raw") if isinstance(result.get("raw"), dict) else {}
                stats = raw_result.get(variant["stats"]) if isinstance(raw_result.get(variant["stats"]), dict) else {}
                if _number(stats.get("sharpe")) is None:
                    raise RuntimeError(f"BRAIN returned no {variant['stats']} block with a Sharpe for {alpha}")
                entry["period_start"] = stats.get("startDate")
            entry.update({name: stats.get(name) for name in ("sharpe", "fitness", "turnover")})
            sharpe = _number(stats.get("sharpe"))
            entry["sharpe_ratio"] = round(sharpe / base_sharpe, 4) if sharpe is not None and base_sharpe else None
        except Exception as exc:  # the report keeps why; BRAIN rejections fail, anything else is incomplete
            entry.update(
                {
                    "error_type": exc.__class__.__name__,
                    "error": str(exc)[:1000],
                    "sharpe_ratio": None,
                    "rejected_by_brain": isinstance(exc, SimulationRejected),
                }
            )
        variants.append(entry)

    verdict = _verdict(base_sharpe, variants)
    report = {
        "recorded_at": utc_now_iso(),
        "candidate_id": candidate_id,
        "family": row.get("family"),
        "result_id": row.get("result_id"),
        "alpha_id": metrics.get("alpha_id") or row.get("result_id"),
        "base_sharpe": base_sharpe,
        "base_settings": {key: base_settings.get(key) for key in ("universe", "neutralization")},
        "base_settings_from": settings_from,
        "min_sharpe_ratio": ROBUSTNESS_MIN_RATIO,
        "variants": variants,
        "verdict": verdict,
        "source": "mock" if mock else "live",
    }
    path = research_paths(settings.research_dir).robustness_reports
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(report, ensure_ascii=False, sort_keys=True) + "\n")
    report["report_path"] = str(path)
    return report


def _verdict(base_sharpe: float, variants: List[Dict[str, Any]]) -> str:
    if base_sharpe <= 0 or any(entry.get("rejected_by_brain") for entry in variants):
        return FAIL
    ratios = [entry.get("sharpe_ratio") for entry in variants]
    if any(
        entry.get("sharpe_ratio") is not None and entry["sharpe_ratio"] < entry.get("min_ratio", ROBUSTNESS_MIN_RATIO)
        for entry in variants
    ):
        return FAIL
    if any(ratio is None for ratio in ratios):
        return INCOMPLETE
    return PASS


def latest_robustness_verdicts(research_dir: Path) -> Dict[str, Dict[str, Any]]:
    """Newest live ``pass`` / ``fail`` report per alpha id (``alpha_id`` and ``result_id`` both map to it).

    ``incomplete`` reports are skipped, so a re-run that lost its connection cannot lift an earlier ``fail``.
    """
    path = research_paths(research_dir).robustness_reports
    verdicts: Dict[str, Dict[str, Any]] = {}
    rows, _skipped = read_decision_rows(path)
    for report in rows:
        if report.get("source") == "mock" or report.get("verdict") not in (PASS, FAIL):
            continue
        for key in {str(report.get("alpha_id") or ""), str(report.get("result_id") or "")}:
            if key:
                verdicts[key] = report
    return verdicts


def _number(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
