"""``robustness-check``: re-simulate one recorded alpha under changed settings before it may be submitted.

An alpha tuned on one universe and one neutralization can owe its Sharpe to that setup. The check
re-runs the same expression on a different universe and a different neutralization and passes only
when every variant keeps at least ``ROBUSTNESS_MIN_RATIO`` of the original Sharpe. Reports are appended
to ``research/logs/robustness_reports.jsonl``; ``select-alphas`` rejects an alpha whose latest report
failed. Variant runs are not research rounds: they are not written to the decisions log or family
memory, so they do not count toward the family budget.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional
import json

from app.api import BrainClient, MockBrainClient
from app.api.clients import _candidate_settings_override
from app.config import Settings
from app.models import AlphaCandidate, utc_now_iso
from app.research_gate import read_decision_rows
from app.research_paths import research_paths
from app.simulator import SimulateRunner

ROBUSTNESS_MIN_RATIO = 0.7
PASS = "pass"
FAIL = "fail"


def robustness_variants(base_settings: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Two variants: another universe and another neutralization than the alpha was simulated with."""
    universe = str(base_settings.get("universe") or "").upper()
    neutralization = str(base_settings.get("neutralization") or "").upper()
    return [
        {"name": "universe", "settings": {"universe": "TOP3000" if universe == "TOP1000" else "TOP1000"}},
        {"name": "neutralization", "settings": {"neutralization": "INDUSTRY" if neutralization == "SECTOR" else "SECTOR"}},
    ]


def find_recorded_alpha(research_dir: Path, candidate_id: str, result_id: Optional[str] = None) -> Dict[str, Any]:
    """The newest live decision row for ``candidate_id`` (and ``result_id`` when given) that has a Sharpe."""
    rows, _skipped = read_decision_rows(research_paths(research_dir).experiment_decisions)
    for row in reversed(rows):
        if row.get("source") == "mock" or str(row.get("candidate_id") or "") != candidate_id:
            continue
        if result_id and str(row.get("result_id") or "") != result_id:
            continue
        metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
        if _number(metrics.get("sharpe")) is None or not row.get("expression"):
            continue
        return row
    target = f"{candidate_id} (result_id={result_id})" if result_id else candidate_id
    raise KeyError(f"no live decision row with a Sharpe for {target}")


def run_robustness_check(
    settings: Settings,
    client: BrainClient,
    candidate_id: str,
    *,
    result_id: Optional[str] = None,
) -> Dict[str, Any]:
    row = find_recorded_alpha(settings.research_dir, candidate_id, result_id)
    metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
    base_sharpe = float(metrics["sharpe"])
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    override = _candidate_settings_override(metadata)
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
        entry: Dict[str, Any] = {"name": variant["name"], "settings": variant["settings"]}
        try:
            handle, terminal = runner.submit_and_wait(candidate)
            alpha = str(terminal.get("alpha") or terminal.get("alpha_id") or handle.simulation_id)
            result = client.fetch_result(alpha).as_dict()
            entry.update({name: result.get(name) for name in ("alpha_id", "sharpe", "fitness", "turnover")})
            sharpe = _number(result.get("sharpe"))
            entry["sharpe_ratio"] = round(sharpe / base_sharpe, 4) if sharpe is not None and base_sharpe else None
        except Exception as exc:  # one failed variant fails the check; the report keeps why
            entry.update({"error_type": exc.__class__.__name__, "error": str(exc)[:1000], "sharpe_ratio": None})
        variants.append(entry)

    passed = base_sharpe > 0 and all(
        entry.get("sharpe_ratio") is not None and entry["sharpe_ratio"] >= ROBUSTNESS_MIN_RATIO for entry in variants
    )
    report = {
        "recorded_at": utc_now_iso(),
        "candidate_id": candidate_id,
        "family": row.get("family"),
        "result_id": row.get("result_id"),
        "alpha_id": metrics.get("alpha_id") or row.get("result_id"),
        "base_sharpe": base_sharpe,
        "base_settings": {key: base_settings.get(key) for key in ("universe", "neutralization")},
        "min_sharpe_ratio": ROBUSTNESS_MIN_RATIO,
        "variants": variants,
        "verdict": PASS if passed else FAIL,
        "source": "mock" if isinstance(client, MockBrainClient) else "live",
    }
    path = research_paths(settings.research_dir).robustness_reports
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(report, ensure_ascii=False, sort_keys=True) + "\n")
    report["report_path"] = str(path)
    return report


def latest_robustness_verdicts(research_dir: Path) -> Dict[str, Dict[str, Any]]:
    """Newest live report per alpha id (``alpha_id`` and ``result_id`` both map to it)."""
    path = research_paths(research_dir).robustness_reports
    verdicts: Dict[str, Dict[str, Any]] = {}
    rows, _skipped = read_decision_rows(path)
    for report in rows:
        if report.get("source") == "mock":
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
