"""Compact research brief for the researcher's per-round state read.

``family_memory.json`` and ``experiment_decisions.jsonl`` grow without bound (hundreds of families,
megabytes of JSON), which is more than a researcher can read every round. ``build_research_brief``
condenses them, together with the passed / submitted alpha registries and the BRAIN correlation cache,
into one bounded JSON object: the strongest families, the families that are saturated (already submitted
or blocked by platform self-correlation), stopped families, the latest decisions and the latest lessons.

The brief only reads; it never writes to ``research/`` and never calls the BRAIN API.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import json
import math

from app.attribution import candidate_metadata
from app.correlations import (
    SELF_CORRELATION_THRESHOLD,
    inspect_correlation_cache,
    load_correlation_cache,
    self_correlation_max,
)
from app.models import utc_now_iso
from app.research import _existing_family_memory_path, _is_mock_candidate, _load_memory
from app.research_paths import research_paths
from app.selection import (
    load_passed_alpha_records,
    load_submitted_alpha_records,
    passed_alphas_path,
    submitted_alphas_path,
)

DEFAULT_TOP = 10
DEFAULT_RECENT = 10
MAX_STOPPED_LISTED = 50
# Family ``load_submitted_alpha_records`` gives a submitted_alphas.csv row without a family column.
UNKNOWN_SUBMITTED_FAMILY = "submitted"
METRIC_NAMES = ("sharpe", "fitness", "returns", "drawdown", "turnover")


def build_research_brief(research_dir: Path, *, top: int = DEFAULT_TOP, recent: int = DEFAULT_RECENT) -> Dict[str, Any]:
    if top < 1 or recent < 1:
        raise ValueError("--top and --recent must be at least 1")
    paths = research_paths(research_dir)
    memory = _load_memory(_existing_family_memory_path(research_dir, paths.family_memory))
    families = memory.get("families") if isinstance(memory.get("families"), dict) else {}
    families = {str(name): family for name, family in families.items() if isinstance(family, dict)}

    saturation, cache_status, cached = _saturation_by_family(research_dir, paths.alpha_correlations)
    decisions, skipped_lines = _recent_decisions(paths.experiment_decisions, recent)

    ranked = sorted(families.items(), key=lambda item: _rank_key(item[1]), reverse=True)
    stopped = [(name, family) for name, family in families.items() if family.get("status") == "stopped"]
    saturated = sorted(
        saturation.items(),
        key=lambda item: (item[1]["self_corr_blocked"], item[1]["submitted"], item[1]["max_self_corr"] or 0.0),
        reverse=True,
    )
    lessons = memory.get("lessons") if isinstance(memory.get("lessons"), list) else []

    return {
        "generated_at": utc_now_iso(),
        "family_count": len(families),
        "status_counts": dict(Counter(str(family.get("status") or "unknown") for family in families.values())),
        "global_best": _compact_candidate(memory.get("global_best")),
        "top_families": [_family_summary(name, family, saturation.get(name)) for name, family in ranked[:top]],
        "saturated_family_count": len(saturated),
        "saturated_families": [{"family": name, **stats} for name, stats in saturated[:top]],
        "stopped_family_count": len(stopped),
        "stopped_families": [_stopped_summary(name, family) for name, family in stopped[:MAX_STOPPED_LISTED]],
        "recent_decisions": decisions,
        "decisions_skipped_lines": skipped_lines,
        "recent_lessons": [_compact_lesson(item) for item in lessons[-recent:] if isinstance(item, dict)],
        "correlation_cache": {
            "status": cache_status,
            "cached_alphas": cached,
            "self_corr_threshold": SELF_CORRELATION_THRESHOLD,
        },
    }


def _rank_key(family: Dict[str, Any]) -> Tuple[int, float]:
    """Families with a live best fitness first, highest fitness first; mock-only bests rank with none."""
    best = family.get("best_candidate")
    if not isinstance(best, dict) or _is_mock_candidate(best):
        return (0, 0.0)
    fitness = _number(best.get("metrics", {}).get("fitness") if isinstance(best.get("metrics"), dict) else None)
    return (0, 0.0) if fitness is None else (1, fitness)


def _family_summary(name: str, family: Dict[str, Any], saturation: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    lessons = family.get("lessons") if isinstance(family.get("lessons"), list) else []
    latest_lesson = next((item for item in reversed(lessons) if isinstance(item, dict)), None)
    return {
        "family": name,
        "status": family.get("status"),
        "tested_variants": family.get("tested_variants"),
        "consecutive_no_improvement": family.get("consecutive_no_improvement"),
        "top_failure_modes": _top_failure_modes(family, 3),
        "best": _compact_candidate(family.get("best_candidate")),
        "latest_lesson": _compact_lesson(latest_lesson) if latest_lesson else None,
        "saturation": saturation,
    }


def _stopped_summary(name: str, family: Dict[str, Any]) -> Dict[str, Any]:
    modes = _top_failure_modes(family, 1)
    return {
        "family": name,
        "tested_variants": family.get("tested_variants"),
        "dominant_failure": modes[0][0] if modes else None,
    }


def _top_failure_modes(family: Dict[str, Any], limit: int) -> List[List[Any]]:
    modes = family.get("failure_modes") if isinstance(family.get("failure_modes"), dict) else {}
    counts = [(str(mode), int(_number(count))) for mode, count in modes.items() if _number(count) is not None]
    counts.sort(key=lambda item: (-item[1], item[0]))
    return [[mode, count] for mode, count in counts[:limit]]


def _compact_candidate(candidate: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(candidate, dict):
        return None
    metrics = candidate.get("metrics") if isinstance(candidate.get("metrics"), dict) else {}
    compact = {
        "candidate_id": candidate.get("candidate_id"),
        "family": candidate.get("family"),
        "result_id": candidate.get("result_id"),
        "expression": candidate.get("expression"),
        "decision": candidate.get("decision"),
        "dominant_bottleneck": candidate.get("dominant_bottleneck"),
        "metrics": {name: _number(metrics.get(name)) for name in METRIC_NAMES},
    }
    if _is_mock_candidate(candidate):
        compact["source"] = "mock"
    return compact


def _compact_lesson(lesson: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "family": lesson.get("family"),
        "candidate_id": lesson.get("candidate_id"),
        "changed_dimension": lesson.get("changed_dimension"),
        "summary": lesson.get("summary"),
        "next_use": lesson.get("next_use"),
    }


def _recent_decisions(path: Path, limit: int) -> Tuple[List[Dict[str, Any]], int]:
    """Last ``limit`` decision rows, newest first, and how many non-blank lines were not JSON objects."""
    if not path.exists():
        return [], 0
    rows: List[Dict[str, Any]] = []
    skipped = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except json.JSONDecodeError:
            skipped += 1
            continue
        if not isinstance(row, dict):
            skipped += 1
            continue
        rows.append(row)
    return [_compact_decision(row) for row in reversed(rows[-limit:])], skipped


def _compact_decision(row: Dict[str, Any]) -> Dict[str, Any]:
    metadata = candidate_metadata(row)
    metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
    vs_parent = row.get("latest_vs_parent")
    return {
        "recorded_at": row.get("recorded_at"),
        "candidate_id": row.get("candidate_id"),
        "family": row.get("family"),
        "result_id": row.get("result_id"),
        "parent_candidate_id": metadata.get("parent_candidate_id"),
        "changed_dimension": metadata.get("changed_dimension"),
        "decision": row.get("decision"),
        "dominant_bottleneck": row.get("dominant_bottleneck"),
        "vs_parent": vs_parent.get("verdict") if isinstance(vs_parent, dict) else None,
        "source": row.get("source"),
        "metrics": {name: _number(metrics.get(name)) for name in ("sharpe", "fitness", "turnover")},
    }


def _saturation_by_family(research_dir: Path, cache_path: Path) -> Tuple[Dict[str, Dict[str, Any]], str, int]:
    """Per family: live passed alphas, submitted alphas and passed alphas BRAIN self-correlation blocks.

    A family is listed once it has a submitted alpha or a passed alpha whose cached self-correlation max
    reaches ``SELF_CORRELATION_THRESHOLD`` (the same gate ``select-alphas`` applies). Passed alphas
    without a cached correlation are counted in ``passed`` only.
    """
    cache_status, _ = inspect_correlation_cache(cache_path)
    cache = load_correlation_cache(cache_path)
    stats: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"passed": 0, "submitted": 0, "self_corr_blocked": 0, "max_self_corr": None}
    )
    seen: set = set()
    family_of_alpha: Dict[str, str] = {}
    for record in load_passed_alpha_records(passed_alphas_path(research_dir)):
        family_of_alpha.setdefault(record.alpha_id, record.family)
        key = (record.family, record.alpha_id)
        if key in seen:
            continue
        seen.add(key)
        entry = stats[record.family]
        entry["passed"] += 1
        value = self_correlation_max(cache, record.alpha_id) if cache else None
        if value is None:
            continue
        entry["max_self_corr"] = value if entry["max_self_corr"] is None else max(entry["max_self_corr"], value)
        if value >= SELF_CORRELATION_THRESHOLD:
            entry["self_corr_blocked"] += 1
    for record in load_submitted_alpha_records(submitted_alphas_path(research_dir)):
        # submitted_alphas.csv is hand-maintained and often has no family column; the loader then
        # files the row under "submitted", so take the family from passed_alphas.csv when it knows the id.
        family = record.family
        if family == UNKNOWN_SUBMITTED_FAMILY:
            family = family_of_alpha.get(record.alpha_id, family)
        stats[family]["submitted"] += 1
    saturated = {
        family: dict(entry)
        for family, entry in stats.items()
        if entry["submitted"] > 0 or entry["self_corr_blocked"] > 0
    }
    return saturated, cache_status, len(cache)


def _number(value: Any) -> Optional[float]:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) else None
