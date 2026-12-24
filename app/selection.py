from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
import csv
import json
import re

from app.correlations import (
    SELF_CORRELATION_THRESHOLD,
    has_self_correlation,
    load_correlation_cache,
    oldest_fetched_at,
    self_correlation_between,
    self_correlation_fetched_at,
    self_correlation_max,
    top_self_correlated,
)
from app.models import utc_now_iso
from app.research import is_mock_source
from app.research_paths import existing_or_new, research_paths
from app.robustness import latest_robustness_verdicts


REGISTRY_FIELDS = [
    "alpha_id",
    "candidate_id",
    "expression",
    "parent_alpha_id",
    "workflow_type",
    "family",
    "core_signal",
    "fields",
    "operators",
    "lookbacks",
    "direction",
    "sharpe",
    "fitness",
    "returns",
    "turnover",
    "drawdown",
    "margin",
    "sub_universe_status",
    "weight_concentration_status",
    "self_corr_status",
    "quality_score",
    "status",
]

REJECTED_FIELDS = REGISTRY_FIELDS + ["cluster_id", "replaced_by", "reject_reason"]
BEST_FIELDS = REGISTRY_FIELDS + ["cluster_id"]
QUEUE_FIELDS = BEST_FIELDS + ["submit_score"]
# Structural (expression fingerprint) similarity is only a proxy, so it needs a high bar.
CORRELATION_THRESHOLD = 0.85
# BRAIN's SELF_CORRELATION submission check fails at 0.7, so platform numbers use that bar.
PLATFORM_CORRELATION_THRESHOLD = SELF_CORRELATION_THRESHOLD
PLATFORM_REASON = "platform_self_corr"

KNOWN_FIELDS = [
    "adv20",
    "adv60",
    "adv5",
    "assets",
    "cashflow",
    "close",
    "debt",
    "ebitda",
    "enterprise_value",
    "est_eps",
    "est_fcf",
    "forward_price_90",
    "high",
    "historical_volatility_180",
    "historical_volatility_20",
    "inventory",
    "low",
    "news_eod_vwap",
    "news_max_up_ret",
    "open",
    "option_breakeven_30",
    "pcr_vol_60",
    "returns",
    "rp_css_assets",
    "sales",
    "scl12_sentiment",
    "snt1_cored1_score",
    "snt1_d1_earningsrevision",
    "snt1_d1_netrecpercent",
    "volume",
    "vwap",
]

KNOWN_OPERATORS = [
    "abs",
    "add",
    "group_backfill",
    "hump",
    "rank",
    "signed_power",
    "trade_when",
    "ts_backfill",
    "ts_decay_linear",
    "ts_delta",
    "ts_mean",
    "ts_std_dev",
    "zscore",
]


@dataclass
class AlphaRecord:
    alpha_id: str
    candidate_id: str
    expression: str
    parent_alpha_id: str
    workflow_type: str
    family: str
    core_signal: str
    fields: List[str]
    operators: List[str]
    lookbacks: List[int]
    direction: str
    sharpe: Optional[float]
    fitness: Optional[float]
    returns: Optional[float]
    turnover: Optional[float]
    drawdown: Optional[float]
    margin: Optional[float] = None
    sub_universe_status: str = "unknown"
    weight_concentration_status: str = "unknown"
    self_corr_status: str = "pending"
    quality_score: float = 0.0
    status: str = "candidate"
    cluster_id: str = ""
    replaced_by: str = ""
    reject_reason: str = ""
    fingerprint: Dict[str, Any] = field(default_factory=dict)
    economic_meaning_status: str = "unchecked"

    def as_row(self, include_cluster: bool = False) -> Dict[str, Any]:
        row = {
            "alpha_id": self.alpha_id,
            "candidate_id": self.candidate_id,
            "expression": self.expression,
            "parent_alpha_id": self.parent_alpha_id,
            "workflow_type": self.workflow_type,
            "family": self.family,
            "core_signal": self.core_signal,
            "fields": "|".join(self.fields),
            "operators": "|".join(self.operators),
            "lookbacks": "|".join(str(value) for value in self.lookbacks),
            "direction": self.direction,
            "sharpe": _format_number(self.sharpe),
            "fitness": _format_number(self.fitness),
            "returns": _format_number(self.returns),
            "turnover": _format_number(self.turnover),
            "drawdown": _format_number(self.drawdown),
            "margin": _format_number(self.margin),
            "sub_universe_status": self.sub_universe_status,
            "weight_concentration_status": self.weight_concentration_status,
            "self_corr_status": self.self_corr_status,
            "quality_score": _format_number(self.quality_score),
            "status": self.status,
        }
        if include_cluster:
            row["cluster_id"] = self.cluster_id
        return row


def run_selection_pipeline(
    research_dir: Path,
    output_dir: Path,
    *,
    finalize: bool = False,
    candidate_file: Optional[Path] = None,
    clear_candidates: bool = False,
) -> Dict[str, Any]:
    paths = research_paths(research_dir)
    passed_path = passed_alphas_path(research_dir)
    records = load_passed_alpha_records(passed_path)
    mock_rows_skipped = count_mock_alpha_rows(passed_path)
    submitted = load_submitted_alpha_records(submitted_alphas_path(research_dir))
    output_dir.mkdir(parents=True, exist_ok=True)

    correlation_cache = load_correlation_cache(paths.alpha_correlations)
    for record in records:
        apply_platform_self_correlation_status(record, correlation_cache)
    for record in records + submitted:
        populate_fingerprint(record)

    edges, correlation_matrix = detect_correlation_edges(records, correlation_cache)
    clusters = connected_components(records, edges)
    best, rejected = select_cluster_representatives(clusters)
    meaning_rejected = reject_economic_meaning_drift(best)
    robustness_rejected = reject_failed_robustness(best, latest_robustness_verdicts(research_dir))
    submitted_rejected = reject_submitted_correlations(best, submitted, correlation_cache)
    rejected.extend(meaning_rejected)
    rejected.extend(robustness_rejected)
    rejected.extend(submitted_rejected)
    queue = build_submit_queue([record for record in best if record.status == "best"])

    candidate_alphas_path = output_dir / "candidate_alphas.csv"
    alpha_registry_path = output_dir / "alpha_registry.csv"
    best_alphas_path = output_dir / "best_alphas.csv"
    submit_queue_path = output_dir / "submit_queue.csv"
    correlation_report_path = output_dir / "correlation_report.md"
    final_recommendations_path = output_dir / "final_alpha_recommendations.md"

    _write_csv(candidate_alphas_path, REGISTRY_FIELDS, [record.as_row() for record in records])
    _write_csv(alpha_registry_path, REGISTRY_FIELDS, [record.as_row() for record in records])
    _write_json(output_dir / "alpha_fingerprints.json", {record.alpha_id: record.fingerprint for record in records + submitted})
    _write_json(output_dir / "alpha_family_memory.json", family_memory(records, clusters))
    _write_csv(output_dir / "alpha_correlation_matrix.csv", ["alpha_id"] + [record.alpha_id for record in records], correlation_matrix)
    _write_json(output_dir / "alpha_clusters.json", serialize_clusters(clusters))
    _write_csv(best_alphas_path, BEST_FIELDS, [record.as_row(include_cluster=True) for record in best])
    _write_csv(output_dir / "rejected_high_corr_alphas.csv", REJECTED_FIELDS, [_rejected_row(record) for record in rejected])
    _write_csv(submit_queue_path, QUEUE_FIELDS, [_queue_row(record) for record in queue])
    _write_report(correlation_report_path, records, submitted, clusters, best, rejected, queue, correlation_cache, edges, mock_rows_skipped)
    _write_recommendations(final_recommendations_path, queue, submitted, rejected, correlation_cache)

    platform_alpha_count = sum(1 for record in records if has_self_correlation(correlation_cache, record.alpha_id))
    report = {
        "record_count": len(records),
        "mock_rows_skipped": mock_rows_skipped,
        "submitted_count": len(submitted),
        "cluster_count": len(clusters),
        "best_count": len(best),
        "rejected_high_corr_count": len(rejected),
        "submit_queue_count": len(queue),
        "platform_correlation_alpha_count": platform_alpha_count,
        "platform_correlation_edge_count": sum(1 for _l, _r, reason in edges if reason.startswith(PLATFORM_REASON)),
        "correlation_cache": str(paths.alpha_correlations),
        "correlation_cache_oldest_fetched_at": oldest_fetched_at(correlation_cache),
        "outputs": {
            "candidate_alphas": str(candidate_alphas_path),
            "alpha_registry": str(alpha_registry_path),
            "best_alphas": str(best_alphas_path),
            "submit_queue": str(submit_queue_path),
            "correlation_report": str(correlation_report_path),
            "final_recommendations": str(final_recommendations_path),
        },
    }
    if finalize:
        final_state = build_final_selection_state(report, queue, rejected)
        _write_json(paths.latest_final_selection_report, final_state)
        _append_jsonl(paths.final_selection_reports_jsonl, [final_state])
        report["finalized"] = True
        report["final_state"] = str(paths.latest_final_selection_report)
        report["final_state_log"] = str(paths.final_selection_reports_jsonl)
    if clear_candidates:
        if candidate_file is None:
            raise ValueError("candidate_file is required when clear_candidates=True")
        candidate_file.parent.mkdir(parents=True, exist_ok=True)
        candidate_file.write_text("", encoding="utf-8")
        report["candidates_cleared"] = str(candidate_file)
    return report


def passed_alphas_path(research_dir: Path) -> Path:
    """``research/logs/passed_alphas.csv`` with the legacy flat / ``old`` locations as read fallbacks."""
    paths = research_paths(research_dir)
    return existing_or_new(paths.passed_alphas, research_dir / "passed_alphas.csv", research_dir / "old" / "passed_alphas.csv")


def submitted_alphas_path(research_dir: Path) -> Path:
    paths = research_paths(research_dir)
    return existing_or_new(paths.submitted_alphas, research_dir / "submitted_alphas.csv", research_dir / "old" / "submitted_alphas.csv")


def count_mock_alpha_rows(path: Path) -> int:
    """Rows of a passed/failed alpha CSV tagged ``source=mock`` (rows without the column count as live)."""
    if not path.exists():
        return 0
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return sum(1 for row in csv.DictReader(handle) if is_mock_source(row.get("source")))


def load_passed_alpha_records(path: Path, *, include_mock: bool = False) -> List[AlphaRecord]:
    """Passed alphas as selection records.

    Rows whose ``source`` column is ``mock`` (written by a ``simulate --allow-mock`` smoke run) are
    skipped unless ``include_mock`` is set: their ``result_id`` is not a BRAIN alpha id and their metrics
    are synthetic, so they must never reach the submit queue. Rows without the column (written before it
    existed) are treated as live.
    """
    if not path.exists():
        return []
    records: List[AlphaRecord] = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            if not include_mock and is_mock_source(row.get("source")):
                continue
            expression = str(row.get("expression") or "").strip()
            alpha_id = str(row.get("result_id") or row.get("candidate_id") or "").strip()
            if not expression or not alpha_id:
                continue
            record = AlphaRecord(
                alpha_id=alpha_id,
                candidate_id=str(row.get("candidate_id") or alpha_id),
                expression=expression,
                parent_alpha_id=_infer_parent_id(row),
                workflow_type=_infer_workflow_type(str(row.get("candidate_id") or "")),
                family=str(row.get("family") or "manual"),
                core_signal="unknown",
                fields=[],
                operators=[],
                lookbacks=[],
                direction="unknown",
                sharpe=_float(row.get("sharpe")),
                fitness=_float(row.get("fitness")),
                returns=_float(row.get("returns")),
                turnover=_float(row.get("turnover")),
                drawdown=_float(row.get("drawdown")),
                status="candidate",
            )
            record.quality_score = quality_score(record)
            records.append(record)
    return records


def load_submitted_alpha_records(path: Path) -> List[AlphaRecord]:
    if not path.exists():
        return []
    records: List[AlphaRecord] = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            expression = str(row.get("expression") or row.get("regular") or "").strip()
            alpha_id = str(row.get("alpha_id") or row.get("result_id") or row.get("candidate_id") or "").strip()
            if not expression or not alpha_id:
                continue
            record = AlphaRecord(
                alpha_id=alpha_id,
                candidate_id=str(row.get("candidate_id") or alpha_id),
                expression=expression,
                parent_alpha_id=str(row.get("parent_alpha_id") or ""),
                workflow_type="submitted",
                family=str(row.get("family") or "submitted"),
                core_signal="unknown",
                fields=[],
                operators=[],
                lookbacks=[],
                direction="unknown",
                sharpe=_float(row.get("sharpe")),
                fitness=_float(row.get("fitness")),
                returns=_float(row.get("returns")),
                turnover=_float(row.get("turnover")),
                drawdown=_float(row.get("drawdown")),
                status="submitted",
            )
            records.append(record)
    return records


def populate_fingerprint(record: AlphaRecord) -> None:
    record.fingerprint = build_fingerprint(record.expression, record.family, record.parent_alpha_id)
    record.core_signal = str(record.fingerprint["core_signal"])
    record.fields = list(record.fingerprint["fields"])
    record.operators = list(record.fingerprint["operators"])
    record.lookbacks = list(record.fingerprint["lookbacks"])
    record.direction = str(record.fingerprint["direction"])
    record.economic_meaning_status = economic_meaning_status(record)
    record.quality_score = quality_score(record)


def build_fingerprint(expression: str, family: str = "", parent_alpha_id: str = "") -> Dict[str, Any]:
    fields = _extract_known_tokens(expression, KNOWN_FIELDS)
    operators = _extract_known_tokens(expression, KNOWN_OPERATORS)
    lookbacks = sorted({int(value) for value in re.findall(r"\b\d+\b", expression) if int(value) <= 252})
    direction = _infer_direction(expression)
    core_signal = _infer_core_signal(fields, family, expression)
    return {
        "core_signal": core_signal,
        "fields": fields,
        "operators": operators,
        "lookbacks": lookbacks,
        "direction": direction,
        "parent_alpha_id": parent_alpha_id,
    }


def quality_score(record: AlphaRecord) -> float:
    hard_fail_count = sum(
        1 for status in [record.weight_concentration_status, record.sub_universe_status, record.self_corr_status]
        if status == "fail"
    )
    fitness = record.fitness or 0.0
    sharpe = record.sharpe or 0.0
    returns = record.returns or 0.0
    drawdown = record.drawdown or 0.0
    drawdown_penalty = max(drawdown - 0.10, 0.0) * 10
    return round(fitness + 0.25 * sharpe + 0.10 * returns - 0.10 * drawdown_penalty - 0.50 * hard_fail_count, 6)


def apply_platform_self_correlation_status(record: AlphaRecord, cache: Dict[str, Dict[str, Any]]) -> None:
    """Translate the cached BRAIN self-correlation max into the record's self_corr_status."""
    platform_max = self_correlation_max(cache, record.alpha_id)
    if platform_max is None:
        return
    record.self_corr_status = "fail" if platform_max >= PLATFORM_CORRELATION_THRESHOLD else "pass"


def pairwise_similarity(left: AlphaRecord, right: AlphaRecord, cache: Optional[Dict[str, Dict[str, Any]]] = None) -> Tuple[float, float, Optional[float]]:
    """Return (score, threshold, platform_corr) for a pair.

    The pair is linked when either signal crosses its own threshold: a BRAIN self-correlation between
    the two alphas (``|corr| >= 0.7``) or the expression-structure proxy (``>= 0.85``). The platform
    number is preferred when it crosses; the structural proxy is the safety net for a stale or partial
    cache (BRAIN only lists alphas already submitted, so two unsubmitted candidates rarely appear in each
    other's self-correlation). Below both thresholds the structural score is returned, so the
    correlation matrix stays on one scale; the platform number only appears when it did the linking.
    """
    platform = self_correlation_between(cache or {}, left.alpha_id, right.alpha_id)
    structural = structural_similarity(left, right)
    if platform is not None and platform >= PLATFORM_CORRELATION_THRESHOLD:
        return platform, PLATFORM_CORRELATION_THRESHOLD, platform
    return structural, CORRELATION_THRESHOLD, None


def detect_correlation_edges(
    records: List[AlphaRecord],
    cache: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[List[Tuple[str, str, str]], List[Dict[str, Any]]]:
    edges: List[Tuple[str, str, str]] = []
    score_lookup: Dict[Tuple[str, str], float] = {}
    for left, right in combinations(records, 2):
        score, threshold, platform = pairwise_similarity(left, right, cache)
        score_lookup[(left.alpha_id, right.alpha_id)] = score
        score_lookup[(right.alpha_id, left.alpha_id)] = score
        if score >= threshold:
            edges.append((left.alpha_id, right.alpha_id, correlation_reason(left, right, score, platform)))

    matrix_rows: List[Dict[str, Any]] = []
    for left in records:
        row: Dict[str, Any] = {"alpha_id": left.alpha_id}
        for right in records:
            row[right.alpha_id] = 1.0 if left.alpha_id == right.alpha_id else round(score_lookup.get((left.alpha_id, right.alpha_id), 0.0), 4)
        matrix_rows.append(row)
    return edges, matrix_rows


def structural_similarity(left: AlphaRecord, right: AlphaRecord) -> float:
    if left.parent_alpha_id and left.parent_alpha_id == right.parent_alpha_id:
        return 1.0
    if left.core_signal == right.core_signal and left.direction == right.direction:
        return 0.95
    field_score = _jaccard(set(left.fields), set(right.fields))
    operator_score = _jaccard(set(left.operators), set(right.operators))
    family_bonus = 0.2 if left.family == right.family else 0.0
    return min(1.0, 0.55 * field_score + 0.35 * operator_score + family_bonus)


def correlation_reason(left: AlphaRecord, right: AlphaRecord, structural: float, platform: Optional[float] = None) -> str:
    if platform is not None:
        return f"{PLATFORM_REASON}_high"
    if left.core_signal == right.core_signal and left.direction == right.direction and left.family != right.family:
        return "same_return_source_cross_hypothesis"
    if left.parent_alpha_id and left.parent_alpha_id == right.parent_alpha_id:
        return "same_variant_family"
    if structural >= CORRELATION_THRESHOLD:
        return "structural_high"
    return "correlation_high"


def connected_components(records: List[AlphaRecord], edges: List[Tuple[str, str, str]]) -> List[List[AlphaRecord]]:
    by_id = {record.alpha_id: record for record in records}
    graph: Dict[str, Set[str]] = {record.alpha_id: set() for record in records}
    for left, right, _reason in edges:
        if left in graph and right in graph:
            graph[left].add(right)
            graph[right].add(left)

    visited: Set[str] = set()
    clusters: List[List[AlphaRecord]] = []
    for alpha_id in graph:
        if alpha_id in visited:
            continue
        stack = [alpha_id]
        component: List[AlphaRecord] = []
        visited.add(alpha_id)
        while stack:
            current = stack.pop()
            component.append(by_id[current])
            for neighbor in graph[current]:
                if neighbor not in visited:
                    visited.add(neighbor)
                    stack.append(neighbor)
        clusters.append(sorted(component, key=lambda record: record.quality_score, reverse=True))

    clusters.sort(key=lambda cluster: max(record.quality_score for record in cluster), reverse=True)
    for index, cluster in enumerate(clusters, start=1):
        cluster_id = f"C{index:03d}"
        for record in cluster:
            record.cluster_id = cluster_id
    return clusters


def select_cluster_representatives(clusters: List[List[AlphaRecord]]) -> Tuple[List[AlphaRecord], List[AlphaRecord]]:
    best: List[AlphaRecord] = []
    rejected: List[AlphaRecord] = []
    for cluster in clusters:
        winner = max(cluster, key=lambda record: record.quality_score)
        winner.status = "best"
        best.append(winner)
        for record in cluster:
            if record.alpha_id == winner.alpha_id:
                continue
            record.status = "rejected_high_corr"
            record.replaced_by = winner.alpha_id
            record.reject_reason = "same_correlation_cluster_lower_quality"
            rejected.append(record)
    return best, rejected


def reject_economic_meaning_drift(best: List[AlphaRecord]) -> List[AlphaRecord]:
    rejected: List[AlphaRecord] = []
    for record in best:
        if record.economic_meaning_status != "consistent":
            record.status = "rejected_economic_meaning"
            record.reject_reason = record.economic_meaning_status
            rejected.append(record)
    return rejected


def reject_failed_robustness(best: List[AlphaRecord], verdicts: Dict[str, Dict[str, Any]]) -> List[AlphaRecord]:
    """Reject a cluster winner whose newest ``robustness-check`` report failed; no report blocks nothing."""
    rejected: List[AlphaRecord] = []
    for record in best:
        if record.status != "best":
            continue
        report = verdicts.get(record.alpha_id)
        if report is None or report.get("verdict") != "fail":
            continue
        ratios = ",".join(f"{entry.get('name')}={entry.get('sharpe_ratio')}" for entry in report.get("variants") or [])
        record.status = "rejected_robustness"
        record.reject_reason = f"robustness_failed:{ratios}"
        rejected.append(record)
    return rejected


def reject_submitted_correlations(
    best: List[AlphaRecord],
    submitted: List[AlphaRecord],
    cache: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[AlphaRecord]:
    """Block cluster winners that BRAIN (or, failing that, the structural proxy) says duplicate a submitted alpha."""
    rejected: List[AlphaRecord] = []
    cache = cache or {}
    if not submitted and not cache:
        return rejected
    for record in best:
        if record.status != "best":
            continue
        match = best_submitted_match(record, submitted, cache)
        if match is None:
            continue
        submitted_record, score, reason = match
        threshold = PLATFORM_CORRELATION_THRESHOLD if reason.startswith(PLATFORM_REASON) else CORRELATION_THRESHOLD
        if score < threshold:
            continue
        record.status = "rejected_submitted_corr"
        record.replaced_by = submitted_record.alpha_id
        record.reject_reason = f"high_corr_with_submitted_alpha:{reason}:{score:.4f}"
        rejected.append(record)
    return rejected


def best_submitted_match(
    record: AlphaRecord,
    submitted: List[AlphaRecord],
    cache: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[Tuple[AlphaRecord, float, str]]:
    """Strongest evidence that ``record`` duplicates a submitted alpha.

    Platform self-correlation (threshold 0.7) and the structural proxy against the local submitted CSV
    (threshold 0.85) are both evaluated; whichever crosses its threshold wins, platform first. A stale
    cache therefore cannot let an expression identical to a submitted alpha through. Below both
    thresholds the platform match is reported when BRAIN covers the alpha, else the best structural one.
    """
    cache = cache or {}
    platform_match: Optional[Tuple[AlphaRecord, float, str]] = None
    platform_max = self_correlation_max(cache, record.alpha_id)
    if platform_max is not None:
        top = top_self_correlated(cache, record.alpha_id)
        other_id = str(top.get("alpha_id") or "") if top else ""
        matched = next((item for item in submitted if item.alpha_id == other_id), None) if other_id else None
        counterpart = matched or _platform_submitted_record(other_id or "platform", top or {})
        platform_match = (counterpart, platform_max, PLATFORM_REASON)
    structural_match: Optional[Tuple[AlphaRecord, float, str]] = None
    for submitted_record in submitted:
        structural = structural_similarity(record, submitted_record)
        reason = correlation_reason(record, submitted_record, structural)
        if structural_match is None or structural > structural_match[1]:
            structural_match = (submitted_record, structural, reason)
    if platform_match is not None and platform_match[1] >= PLATFORM_CORRELATION_THRESHOLD:
        return platform_match
    if structural_match is not None and structural_match[1] >= CORRELATION_THRESHOLD:
        return structural_match
    return platform_match or structural_match


def _platform_submitted_record(alpha_id: str, record: Dict[str, Any]) -> AlphaRecord:
    """Stand-in for a platform alpha that BRAIN lists in self-correlation but the local submitted CSV does not know."""
    return AlphaRecord(
        alpha_id=alpha_id,
        candidate_id=str(record.get("name") or alpha_id),
        expression=str(record.get("code") or record.get("regular") or ""),
        parent_alpha_id="",
        workflow_type="platform",
        family="submitted",
        core_signal="unknown",
        fields=[],
        operators=[],
        lookbacks=[],
        direction="unknown",
        sharpe=_float(record.get("sharpe")),
        fitness=_float(record.get("fitness")),
        returns=_float(record.get("returns")),
        turnover=_float(record.get("turnover")),
        drawdown=_float(record.get("drawdown")),
        status="submitted",
    )


def build_submit_queue(best: List[AlphaRecord]) -> List[AlphaRecord]:
    family_counts: Dict[str, int] = defaultdict(int)
    queue: List[AlphaRecord] = []
    for record in sorted(best, key=lambda item: item.quality_score, reverse=True):
        family_penalty = 0.3 * family_counts[record.family]
        setattr(record, "submit_score", round(record.quality_score - family_penalty, 6))
        family_counts[record.family] += 1
        queue.append(record)
    return sorted(queue, key=lambda item: getattr(item, "submit_score", item.quality_score), reverse=True)


def serialize_clusters(clusters: List[List[AlphaRecord]]) -> List[Dict[str, Any]]:
    payload = []
    for cluster in clusters:
        winner = max(cluster, key=lambda record: record.quality_score)
        payload.append({
            "cluster_id": winner.cluster_id,
            "winner_alpha_id": winner.alpha_id,
            "members": [
                {
                    "alpha_id": record.alpha_id,
                    "candidate_id": record.candidate_id,
                    "family": record.family,
                    "core_signal": record.core_signal,
                    "quality_score": record.quality_score,
                    "status": record.status,
                }
                for record in cluster
            ],
        })
    return payload


def family_memory(records: List[AlphaRecord], clusters: List[List[AlphaRecord]]) -> Dict[str, Any]:
    families: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"count": 0, "best_alpha_id": "", "best_quality_score": None, "clusters": []})
    for record in records:
        item = families[record.family]
        item["count"] += 1
        if item["best_quality_score"] is None or record.quality_score > item["best_quality_score"]:
            item["best_alpha_id"] = record.alpha_id
            item["best_quality_score"] = record.quality_score
    for cluster in clusters:
        for record in cluster:
            families[record.family]["clusters"].append(record.cluster_id)
    return {"updated_at": utc_now_iso(), "families": dict(families)}


def _rejected_row(record: AlphaRecord) -> Dict[str, Any]:
    row = record.as_row()
    row.update({"cluster_id": record.cluster_id, "replaced_by": record.replaced_by, "reject_reason": record.reject_reason})
    return row


def _queue_row(record: AlphaRecord) -> Dict[str, Any]:
    row = record.as_row(include_cluster=True)
    row["submit_score"] = _format_number(getattr(record, "submit_score", record.quality_score))
    return row


def _write_report(
    path: Path,
    records: List[AlphaRecord],
    submitted: List[AlphaRecord],
    clusters: List[List[AlphaRecord]],
    best: List[AlphaRecord],
    rejected: List[AlphaRecord],
    queue: List[AlphaRecord],
    cache: Optional[Dict[str, Dict[str, Any]]] = None,
    edges: Optional[List[Tuple[str, str, str]]] = None,
    mock_rows_skipped: int = 0,
) -> None:
    cache = cache or {}
    edges = edges or []
    platform_alpha_count = sum(1 for record in records if has_self_correlation(cache, record.alpha_id))
    platform_edge_count = sum(1 for _l, _r, reason in edges if reason.startswith(PLATFORM_REASON))
    lines = [
        "# Correlation Report",
        "",
        f"- generated_at: {utc_now_iso()}",
        f"- alpha_count: {len(records)}",
        f"- mock_rows_skipped: {mock_rows_skipped} (passed_alphas.csv rows with source=mock never enter selection)",
        f"- submitted_alpha_count: {len(submitted)}",
        f"- cluster_count: {len(clusters)}",
        f"- best_count: {len(best)}",
        f"- rejected_high_corr_count: {len(rejected)}",
        f"- submit_queue_count: {len(queue)}",
        f"- platform_self_correlation_alpha_count: {platform_alpha_count} (threshold {PLATFORM_CORRELATION_THRESHOLD:g}; run `python -m app fetch-correlations` to cover more alphas)",
        f"- platform_correlation_edges: {platform_edge_count}; structural threshold {CORRELATION_THRESHOLD:g} (either signal crossing its threshold links a pair)",
        f"- platform_cache_oldest_fetched_at: {oldest_fetched_at(cache) or 'n/a'} (re-run fetch-correlations --refresh after submitting new alphas)",
        "",
        "## Clusters",
        "",
    ]
    for cluster in clusters:
        winner = max(cluster, key=lambda record: record.quality_score)
        lines.append(f"### {winner.cluster_id} winner={winner.alpha_id} quality={winner.quality_score:g}")
        for record in cluster:
            lines.append(f"- {record.alpha_id} `{record.family}` source={record.core_signal}/{record.direction} quality={record.quality_score:g} status={record.status}")
        lines.append("")
    if rejected:
        lines.extend(["## Rejected", ""])
        for record in rejected:
            lines.append(f"- {record.alpha_id} status={record.status} replaced_by={record.replaced_by} reason={record.reject_reason}")
        lines.append("")
    if queue:
        lines.extend(["## Submit Queue", ""])
        for record in queue:
            lines.append(f"- {record.alpha_id} `{record.family}` source={record.core_signal}/{record.direction} submit_score={getattr(record, 'submit_score', record.quality_score):g}")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def _write_recommendations(
    path: Path,
    queue: List[AlphaRecord],
    submitted: List[AlphaRecord],
    rejected: List[AlphaRecord],
    cache: Optional[Dict[str, Dict[str, Any]]] = None,
) -> None:
    lines = [
        "# Final Alpha Recommendations",
        "",
        f"- generated_at: {utc_now_iso()}",
        f"- recommended_count: {len(queue)}",
        f"- submitted_registry_count: {len(submitted)}",
        "",
    ]
    if not queue:
        lines.extend([
            "No alpha passed all submit queue gates.",
            "",
            "The candidate may still appear in `outputs/best_alphas.csv`, but it was blocked by economic-meaning, robustness or submitted-correlation checks.",
            "",
        ])
        blocked = [
            record for record in rejected
            if record.status in {"rejected_submitted_corr", "rejected_economic_meaning", "rejected_robustness"}
        ]
        if blocked:
            lines.extend(["## Blocked Best Candidates", ""])
            for record in blocked:
                lines.extend(recommendation_block(record, submitted, blocked=True, cache=cache))
        path.write_text("\n".join(lines), encoding="utf-8")
        return

    for index, record in enumerate(queue, start=1):
        lines.extend([f"## {index}. {record.alpha_id}", ""])
        lines.extend(recommendation_block(record, submitted, blocked=False, cache=cache))
    path.write_text("\n".join(lines), encoding="utf-8")


def recommendation_block(
    record: AlphaRecord,
    submitted: List[AlphaRecord],
    *,
    blocked: bool,
    cache: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[str]:
    match = best_submitted_match(record, submitted, cache)
    match_text = "No submitted alpha registry or platform self-correlation available."
    if match is not None:
        submitted_record, score, reason = match
        source = "BRAIN self-correlation" if reason.startswith(PLATFORM_REASON) else "structural proxy"
        match_text = f"Best submitted match `{submitted_record.alpha_id}` score={score:.4f}, reason={reason} ({source})."
        fetched_at = self_correlation_fetched_at(cache or {}, record.alpha_id)
        if fetched_at:
            match_text += f" Platform self-correlation fetched_at={fetched_at}."
    status_line = f"- status: `{record.status}`"
    if blocked:
        status_line += f" reason=`{record.reject_reason}`"
    return [
        status_line,
        f"- candidate_id: `{record.candidate_id}`",
        f"- family: `{record.family}`",
        f"- cluster_id: `{record.cluster_id}`",
        f"- core_signal: `{record.core_signal}`",
        f"- direction: `{record.direction}`",
        f"- submit_score: `{_format_number(getattr(record, 'submit_score', record.quality_score))}`",
        f"- IS Sharpe: `{_format_number(record.sharpe)}`",
        f"- IS Fitness: `{_format_number(record.fitness)}`",
        f"- IS Returns: `{_format_number(record.returns)}`",
        f"- IS Turnover: `{_format_number(record.turnover)}`",
        f"- IS Drawdown: `{_format_number(record.drawdown)}`",
        f"- self_corr_status: `{record.self_corr_status}`",
        f"- economic_meaning: {economic_meaning_description(record)}",
        f"- selection_reason: {selection_reason(record)}",
        f"- OS_overfit_risk: {os_overfit_risk(record)}",
        f"- submitted_correlation: {match_text}",
        "",
        "```text",
        record.expression,
        "```",
        "",
    ]


def economic_meaning_description(record: AlphaRecord) -> str:
    return {
        "analyst_revision": "Analyst estimate/revision information is used as an observable proxy for changing expectations.",
        "social_sentiment": "Social sentiment is used as an observable proxy for investor attention or crowd sentiment.",
        "research_sentiment": "Research sentiment is used as an observable proxy for analyst/research tone.",
        "model_revision_score": "Model/analyst revision fields are used as a proxy for improving or deteriorating expectations.",
        "news_event_response": "News/event fields are used as a proxy for delayed reaction to firm-specific information.",
        "option_implied_expectation": "Option/implied expectation fields are used as a proxy for forward-looking risk or demand.",
        "fundamental_value_quality": "Fundamental ratios are used as a proxy for value, quality, or capital efficiency.",
        "price_volume_flow": "Price/volume interaction is used as a proxy for liquidity-adjusted flow or demand pressure.",
        "return_reversal": "Return history is used as a proxy for mean reversion after overextension.",
    }.get(record.core_signal, "Economic source is inferred as unknown; review the expression before submission.")


def selection_reason(record: AlphaRecord) -> str:
    return (
        "Selected as the best representative of its high-correlation cluster after quality scoring, "
        "economic-meaning consistency check, and submitted-alpha correlation gate."
    )


def os_overfit_risk(record: AlphaRecord) -> str:
    blocking_statuses = {record.self_corr_status, record.sub_universe_status, record.weight_concentration_status}
    if "fail" in blocking_statuses:
        return "high: at least one validation status is failed; do not submit without clearing it."
    if "pending" in blocking_statuses or "unknown" in blocking_statuses:
        return "medium: recommendation is based on IS metrics plus structural gates; run fetch-correlations and review OS before submitting."
    if record.drawdown is not None and record.drawdown > 0.10:
        return "medium: validation statuses are available, but drawdown is elevated."
    return "lower: available validation statuses are not blocking, but OS performance still needs final platform review."


def _extract_known_tokens(expression: str, known: List[str]) -> List[str]:
    found = []
    for token in sorted(known, key=len, reverse=True):
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])", expression):
            found.append(token)
    return sorted(set(found))


def _infer_core_signal(fields: List[str], family: str, expression: str) -> str:
    text = f"{family} {expression}".lower()
    if "socialmedia" in text:
        return "social_sentiment"
    if "sentiment" in text:
        return "research_sentiment"
    if "option" in text:
        return "option_implied_expectation"
    if "news" in text:
        return "news_event_response"
    if "model" in text:
        return "model_revision_score"
    if "analyst" in text:
        return "analyst_revision"
    if "fundamental" in text:
        return "fundamental_value_quality"
    if "price_volume" in text or "pv" in text:
        return "price_volume_flow"
    if any(field.startswith("news") or field.startswith("rp_") for field in fields):
        return "news_event_response"
    if any(field.startswith("option") or field.startswith("forward_price") or field.startswith("historical_volatility") or field.startswith("pcr_") for field in fields):
        return "option_implied_expectation"
    if any(field.startswith("snt1") for field in fields):
        return "research_sentiment"
    if any(field.startswith("scl12") for field in fields):
        return "social_sentiment"
    if any(field.startswith("est_") for field in fields):
        return "analyst_revision"
    if "analyst_revision_rank_derivative" in text:
        return "model_revision_score"
    if {"vwap", "volume", "adv20"} & set(fields):
        return "price_volume_flow"
    if {"sales", "enterprise_value", "assets"} & set(fields):
        return "fundamental_value_quality"
    if "returns" in fields:
        return "return_reversal"
    return "unknown"


def economic_meaning_status(record: AlphaRecord) -> str:
    family_signal = _infer_core_signal([], record.family, "")
    expression_signal = _infer_core_signal(record.fields, "", record.expression)
    if family_signal == "unknown" or expression_signal == "unknown":
        return "consistent"
    if family_signal != expression_signal:
        return f"hypothesis_economic_meaning_drift:{family_signal}->{expression_signal}"
    return "consistent"


def _infer_direction(expression: str) -> str:
    text = expression.lower()
    if "-ts_decay_linear(returns" in text or "rank(-ts_decay_linear(returns" in text:
        return "reversal"
    if "rank(returns" in text or "ts_delta" in text:
        return "momentum"
    return "mixed"


def _infer_parent_id(row: Dict[str, Any]) -> str:
    candidate_id = str(row.get("candidate_id") or "")
    parts = candidate_id.split("_")
    if len(parts) >= 3 and parts[0] == "IMPROVE8C":
        return f"IMPROVE8A_{parts[1]}_*"
    if len(parts) >= 3 and parts[0] == "IMPROVE8A":
        return f"SEARCH8E_{parts[1]}_*"
    return ""


def _infer_workflow_type(candidate_id: str) -> str:
    if candidate_id.startswith("IMPROVE"):
        return "improvement"
    if candidate_id.startswith("SEARCH"):
        return "mining"
    return "legacy"


def _jaccard(left: Set[str], right: Set[str]) -> float:
    if not left and not right:
        return 0.0
    return len(left & right) / len(left | right)


def _write_csv(path: Path, fields: List[str], rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True), encoding="utf-8")


def _append_jsonl(path: Path, rows: Iterable[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def build_final_selection_state(report: Dict[str, Any], queue: List[AlphaRecord], rejected: List[AlphaRecord]) -> Dict[str, Any]:
    blocked = [
        record for record in rejected
        if record.status in {"rejected_submitted_corr", "rejected_economic_meaning", "rejected_robustness"}
    ]
    next_action = {
        "type": "submit_alpha" if queue else "continue_research",
        "reason": "Submit the top queue entry." if queue else "No alpha passed the final submitted-correlation, economic-meaning and robustness gates.",
    }
    return {
        "recorded_at": utc_now_iso(),
        "decision": "submit_ready" if queue else "no_submit_candidate",
        "next_action": next_action,
        "summary": {
            "record_count": report["record_count"],
            "submitted_count": report["submitted_count"],
            "cluster_count": report["cluster_count"],
            "submit_queue_count": report["submit_queue_count"],
            "rejected_high_corr_count": report["rejected_high_corr_count"],
        },
        "submit_queue": [_queue_row(record) for record in queue],
        "blocked_best_candidates": [_rejected_row(record) for record in blocked],
        "outputs": report.get("outputs", {}),
        "retention_policy": {
            "candidate_file": "May be cleared after finalization; it is only next-run input.",
            "passed_alphas": "Keep as cumulative selection memory; do not auto-delete because future correlation and representative selection depend on it.",
        },
    }


def _float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _format_number(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:.6g}"
    return value
