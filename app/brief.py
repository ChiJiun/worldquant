"""Compact research brief for the researcher's per-round state read.

``family_memory.json`` and ``experiment_decisions.jsonl`` grow without bound (hundreds of families,
megabytes of JSON), which is more than a researcher can read every round. ``build_research_brief``
condenses them, together with the passed / submitted alpha registries and the BRAIN correlation cache,
into one bounded JSON object: the strongest families, the families that are saturated (already submitted
or blocked by platform self-correlation), stopped families, the latest decisions and the latest lessons,
plus the families tried most recently (whatever their status) and the newest research notes, so a
researcher can see which ideas were already tried before opening a new family.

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
from app.ga import summarize_ga_runs
from app.models import utc_now_iso
from app.research import _existing_family_memory_path, _is_mock_candidate, _load_memory
from app.research_gate import budget_left, family_usage, gate_summary, read_decision_rows, read_failed_rows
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
# Upper bound for --top / --recent, so the brief stays a bounded read.
MAX_LIMIT = 100
# Longer expressions and lesson texts are cut to this many characters (and marked) in the brief.
MAX_TEXT = 2000
# Family ``load_submitted_alpha_records`` gives a submitted_alphas.csv row without a family column.
UNKNOWN_SUBMITTED_FAMILY = "submitted"
METRIC_NAMES = ("sharpe", "fitness", "returns", "drawdown", "turnover")
# Families tried most recently (newest first) and research notes (newest first) listed in the brief.
MAX_RECENT_FAMILIES = 50
MAX_NOTES_LISTED = 50
# Expressions in ``recent_families`` are cut shorter than MAX_TEXT: the list is for spotting repeats.
RECENT_FAMILY_TEXT = 300
# Upper bound for the rendered brief (``render_brief``). Claude Code puts a Bash output longer than about
# 30,000 characters (its default) in a file and shows the model only a preview; the VM tool guard does
# not let the unattended researcher read that file, so a longer brief is a brief it never sees.
MAX_BRIEF_CHARS = 20000
# Room kept for the truncation record itself.
TRUNCATION_RESERVE = 600
# Key of the truncation record: the leading underscore sorts it before every other key, so it is at the
# start of the printed (key-sorted) JSON.
TRUNCATED_KEY = "_truncated"
# When the brief is too long, every longer text (expressions, lessons) is first cut to this many characters.
SHORT_TEXT = 300
# What ``fit_brief`` cuts next, in order: (path to a list, entries kept at least). Entries are cut from the
# end of each list: the oldest for ``recent_*``, ``research_notes`` and ``ga.runs``, the lowest-ranked for
# ``top_families`` / ``stopped_families`` / ``saturated_families``, the last names alphabetically for the
# gate's blocklists (the gate itself still checks every name).
TRIM_STEPS: Tuple[Tuple[Tuple[str, ...], int], ...] = (
    (("recent_families",), 20),
    (("research_notes", "newest"), 10),
    (("stopped_families",), 10),
    (("ga", "runs"), 3),
    (("research_gate", "invalid_fields"), 30),
    (("research_gate", "invalid_operators"), 30),
    (("recent_lessons",), 5),
    (("recent_decisions",), 5),
    (("saturated_families",), 3),
    (("top_families",), 3),
    (("recent_families",), 5),
)
# Kept when even emptying every list above is not enough.
SKELETON_KEYS = ("generated_at", "family_count", "status_counts", "saturated_family_count", "stopped_family_count")


def build_research_brief(research_dir: Path, *, top: int = DEFAULT_TOP, recent: int = DEFAULT_RECENT) -> Dict[str, Any]:
    if not (1 <= top <= MAX_LIMIT and 1 <= recent <= MAX_LIMIT):
        raise ValueError(f"--top and --recent must be between 1 and {MAX_LIMIT}")
    paths = research_paths(research_dir)
    memory = _load_memory(_existing_family_memory_path(research_dir, paths.family_memory))
    families = memory.get("families") if isinstance(memory.get("families"), dict) else {}
    families = {str(name): family for name, family in families.items() if isinstance(family, dict)}

    saturation, cache_status, cached = _saturation_by_family(research_dir, paths.alpha_correlations, families)
    rows, skipped_lines = read_decision_rows(paths.experiment_decisions)
    decisions = [_compact_decision(row) for row in reversed(rows[-recent:])]

    ranked = sorted(families.items(), key=lambda item: _rank_key(item[1]), reverse=True)
    # Most-tested stopped families first: when more than MAX_STOPPED_LISTED are stopped, the ones cut
    # are the ones the least research went into (family_memory.json itself is sorted by name).
    stopped = sorted(
        ((name, family) for name, family in families.items() if family.get("status") == "stopped"),
        key=lambda item: (-(_number(item[1].get("tested_variants")) or 0.0), item[0]),
    )
    saturated = sorted(
        saturation.items(),
        key=lambda item: (item[1]["self_corr_blocked"], item[1]["submitted"], item[1]["max_self_corr"] or 0.0, item[0]),
        reverse=True,
    )
    lessons = memory.get("lessons") if isinstance(memory.get("lessons"), list) else []
    usage = family_usage(rows)
    recent_families = _recent_families(rows, families)
    for entry in recent_families:
        entry["budget_left"] = budget_left(usage.get(entry["family"], {}))

    brief = {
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
        "recent_lessons": [_compact_lesson(item) for item in reversed(lessons[-recent:]) if isinstance(item, dict)],
        "recent_families": recent_families,
        "research_gate": gate_summary(rows, read_failed_rows(paths.failed_alphas)),
        "research_notes": _research_notes(paths.notes_dir),
        "correlation_cache": {
            "status": cache_status,
            "cached_alphas": cached,
            "self_corr_threshold": SELF_CORRELATION_THRESHOLD,
        },
        "ga": summarize_ga_runs(research_dir),
    }
    return fit_brief(brief)


def render_brief(brief: Dict[str, Any]) -> str:
    """The brief as ``research-brief`` prints it: compact JSON, keys sorted."""
    return json.dumps(brief, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fit_brief(brief: Dict[str, Any], max_chars: int = MAX_BRIEF_CHARS) -> Dict[str, Any]:
    """Cut the brief until ``render_brief`` fits in ``max_chars``; the result always fits, whatever the input.

    In order: the expressions in ``recent_families`` go (``top_families`` keeps its own), then entries are
    cut from the end of each list in ``TRIM_STEPS`` order, never below that step's minimum. Only if that is
    still too long is every string value longer than ``SHORT_TEXT`` shortened (dict keys are not), so the
    expressions a researcher may copy stay whole whenever cutting entries is enough. If it still does not
    fit, ``over_budget`` is true and the same lists are cut again in the same order, now below their minimums
    (down to empty), only until the brief fits. If it still does not fit, only ``SKELETON_KEYS`` are kept,
    then ``status_counts`` becomes the number of distinct statuses, and as a last resort the brief is
    emptied. What was cut is recorded under ``_truncated``; a brief that fits is returned unchanged.
    """
    if max_chars <= TRUNCATION_RESERVE:
        raise ValueError(f"max_chars must be above {TRUNCATION_RESERVE}")
    if len(render_brief(brief)) <= max_chars:
        return brief
    limit = max_chars - TRUNCATION_RESERVE
    truncated: Dict[str, Any] = {"max_chars": max_chars}
    dropped_expressions = False
    for entry in brief.get("recent_families") or []:
        if isinstance(entry, dict) and isinstance(entry.get("best"), dict) and "expression" in entry["best"]:
            del entry["best"]["expression"]
            dropped_expressions = True
    if dropped_expressions:
        truncated["recent_families_expressions_dropped"] = True
    for path, keep in TRIM_STEPS:
        _cut(brief, path, keep, limit, truncated)
    if len(render_brief(brief)) > limit and _shorten_texts(brief, SHORT_TEXT):
        truncated["texts_shortened_to"] = SHORT_TEXT
    over_budget = len(render_brief(brief)) > limit
    if over_budget:
        for path, _keep in TRIM_STEPS:
            _cut(brief, path, 0, limit, truncated)
        if len(render_brief(brief)) > limit:
            brief = {key: brief[key] for key in SKELETON_KEYS if key in brief}
            truncated["skeleton_only"] = True
        if len(render_brief(brief)) > limit and isinstance(brief.get("status_counts"), dict):
            # Status names are dict keys, which _shorten_texts leaves alone, and their number is unbounded.
            brief["status_counts"] = {"distinct_statuses": len(brief["status_counts"])}
            truncated["status_counts_summarized"] = True
        if len(render_brief(brief)) > limit:
            brief = {}
            truncated["emptied"] = True
    truncated["over_budget"] = over_budget
    brief[TRUNCATED_KEY] = truncated
    return brief


def _cut(brief: Dict[str, Any], path: Tuple[str, ...], keep: int, limit: int, truncated: Dict[str, Any]) -> None:
    items = _list_at(brief, path)
    dropped = 0
    while items is not None and len(items) > keep:
        excess = len(render_brief(brief)) - limit
        if excess <= 0:
            break
        # Drop the fewest tail entries whose rendered size (plus a comma each) covers the excess.
        count, freed = 0, 0
        while count < len(items) - keep and freed < excess:
            count += 1
            freed += len(render_brief(items[-count])) + 1
        del items[-count:]
        dropped += count
    if dropped:
        key = ".".join(path)
        truncated[key] = truncated.get(key, 0) + dropped


def _shorten_texts(value: Any, limit: int) -> bool:
    """Cut every string longer than ``limit`` in place (marked like ``_text``); true if any was cut.

    A string is left whole when the marked version would not be shorter than it.
    """
    changed = False
    items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    for key, item in list(items):
        if isinstance(item, str) and len(item) > limit:
            shortened = f"{item[:limit]}...[truncated {len(item) - limit} chars]"
            if len(shortened) < len(item):
                value[key] = shortened
                changed = True
        elif isinstance(item, (dict, list)):
            changed = _shorten_texts(item, limit) or changed
    return changed


def _list_at(brief: Dict[str, Any], path: Tuple[str, ...]) -> Optional[List[Any]]:
    value: Any = brief
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, list) else None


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
        "tested_variants": _number(family.get("tested_variants")),
        "consecutive_no_improvement": _number(family.get("consecutive_no_improvement")),
        "top_failure_modes": _top_failure_modes(family, 3),
        "best": _compact_candidate(family.get("best_candidate")),
        "latest_lesson": _compact_lesson(latest_lesson) if latest_lesson else None,
        "saturation": saturation,
    }


def _stopped_summary(name: str, family: Dict[str, Any]) -> Dict[str, Any]:
    modes = _top_failure_modes(family, 1)
    return {
        "family": name,
        "tested_variants": _number(family.get("tested_variants")),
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
        "expression": _text(candidate.get("expression")),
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
        "summary": _text(lesson.get("summary")),
        "next_use": _text(lesson.get("next_use")),
    }


def _recent_families(rows: List[Dict[str, Any]], families: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The ``MAX_RECENT_FAMILIES`` families with the newest live decision rows, newest first.

    A family the researcher gave up on after two or three rounds keeps a non-``stopped`` status (the
    recorder stops a family only after five rounds without improvement) and a weak one never reaches
    ``top_families``, so without this list it vanishes from the brief once it leaves ``recent_decisions``.
    """
    summary: Dict[str, Dict[str, Any]] = {}
    for index, row in enumerate(rows):
        if row.get("source") == "mock" or not row.get("family"):
            continue
        name = str(row["family"])
        entry = summary.setdefault(name, {"family": name, "rounds": 0, "errors": 0, "best": None, "_best_fitness": None})
        entry["rounds"] += 1
        entry["last_recorded_at"] = row.get("recorded_at")
        entry["last_decision"] = row.get("decision")
        entry["_order"] = index
        metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
        fitness = _number(metrics.get("fitness"))
        if fitness is None:
            if _number(metrics.get("sharpe")) is None:
                entry["errors"] += 1
            continue
        if entry["_best_fitness"] is None or fitness > entry["_best_fitness"]:
            entry["_best_fitness"] = fitness
            expression = row.get("expression")
            if isinstance(expression, str) and len(expression) > RECENT_FAMILY_TEXT:
                expression = f"{expression[:RECENT_FAMILY_TEXT]}...[truncated {len(expression) - RECENT_FAMILY_TEXT} chars]"
            entry["best"] = {
                "candidate_id": row.get("candidate_id"),
                "expression": expression,
                "metrics": {name: _number(metrics.get(name)) for name in ("sharpe", "fitness", "turnover")},
            }
    newest = sorted(summary.values(), key=lambda entry: entry["_order"], reverse=True)[:MAX_RECENT_FAMILIES]
    result = []
    for entry in newest:
        family = families.get(entry["family"], {})
        result.append(
            {
                "family": entry["family"],
                "status": family.get("status"),
                "rounds": entry["rounds"],
                "errors": entry["errors"],
                "last_recorded_at": entry.get("last_recorded_at"),
                "last_decision": entry.get("last_decision"),
                "best": entry["best"],
            }
        )
    return result


def _research_notes(notes_dir: Path) -> Dict[str, Any]:
    """File names of the newest Markdown notes in ``research/notes/`` (names only, newest first)."""
    if not notes_dir.is_dir():
        return {"count": 0, "newest": []}
    notes = [path for path in notes_dir.glob("*.md") if path.is_file()]
    notes.sort(key=lambda path: (path.stat().st_mtime, path.name), reverse=True)
    return {"count": len(notes), "newest": [path.name for path in notes[:MAX_NOTES_LISTED]]}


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
        # The recorder writes {"status": "no_parent_recorded" | "parent_not_found"} when it could not compare.
        "vs_parent": (vs_parent.get("verdict") or vs_parent.get("status")) if isinstance(vs_parent, dict) else None,
        "source": row.get("source"),
        "metrics": {name: _number(metrics.get(name)) for name in ("sharpe", "fitness", "turnover")},
    }


def _saturation_by_family(
    research_dir: Path, cache_path: Path, families: Dict[str, Dict[str, Any]]
) -> Tuple[Dict[str, Dict[str, Any]], str, int]:
    """Per family: live passed alphas, submitted alphas and passed alphas BRAIN self-correlation blocks.

    A family is listed once it has a submitted alpha or a passed alpha whose cached self-correlation max
    reaches ``SELF_CORRELATION_THRESHOLD`` (the same gate ``select-alphas`` applies). Passed alphas
    without a cached correlation are counted in ``passed`` only.

    ``submitted_alphas.csv`` is hand-maintained and usually has no ``family`` column. Such a row is
    matched by alpha id against ``passed_alphas.csv`` and the live candidates in family memory (best and
    recent); failing that, by its expression with all whitespace removed. A row that matches several
    families counts toward each of them; a row that matches none stays under ``submitted``.
    """
    cache_status, _ = inspect_correlation_cache(cache_path)
    cache = load_correlation_cache(cache_path)
    stats: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"passed": 0, "submitted": 0, "self_corr_blocked": 0, "max_self_corr": None}
    )
    families_by_id: Dict[str, set] = defaultdict(set)
    families_by_expression: Dict[str, set] = defaultdict(set)
    for name, family in families.items():
        for snapshot in _family_snapshots(family):
            _index_candidate(families_by_id, families_by_expression, name, snapshot.get("result_id"), snapshot.get("expression"))

    seen: set = set()
    for record in load_passed_alpha_records(passed_alphas_path(research_dir)):
        _index_candidate(families_by_id, families_by_expression, record.family, record.alpha_id, record.expression)
        key = (record.family, record.alpha_id)
        if key in seen:
            continue
        seen.add(key)
        entry = stats[record.family]
        entry["passed"] += 1
        value = _number(self_correlation_max(cache, record.alpha_id)) if cache else None
        if value is None:
            continue
        entry["max_self_corr"] = value if entry["max_self_corr"] is None else max(entry["max_self_corr"], value)
        if value >= SELF_CORRELATION_THRESHOLD:
            entry["self_corr_blocked"] += 1

    for record in load_submitted_alpha_records(submitted_alphas_path(research_dir)):
        targets = {record.family}
        if record.family == UNKNOWN_SUBMITTED_FAMILY:
            targets = (
                families_by_id.get(record.alpha_id)
                or families_by_expression.get(_expression_key(record.expression))
                or {UNKNOWN_SUBMITTED_FAMILY}
            )
        for family in targets:
            stats[family]["submitted"] += 1
    saturated = {
        family: dict(entry)
        for family, entry in stats.items()
        if entry["submitted"] > 0 or entry["self_corr_blocked"] > 0
    }
    return saturated, cache_status, len(cache)


def _family_snapshots(family: Dict[str, Any]) -> List[Dict[str, Any]]:
    recent = family.get("recent_candidates") if isinstance(family.get("recent_candidates"), list) else []
    snapshots = [family.get("best_candidate"), *recent]
    return [item for item in snapshots if isinstance(item, dict) and not _is_mock_candidate(item)]


def _index_candidate(by_id: Dict[str, set], by_expression: Dict[str, set], family: str, alpha_id: Any, expression: Any) -> None:
    alpha_key = str(alpha_id or "").strip()
    if alpha_key:
        by_id[alpha_key].add(family)
    expression_key = _expression_key(expression)
    if expression_key:
        by_expression[expression_key].add(family)


def _expression_key(expression: Any) -> str:
    return "".join(str(expression or "").split())


def _text(value: Any) -> Any:
    """Cut a long string to MAX_TEXT characters and say how much was dropped; other values pass through."""
    if not isinstance(value, str) or len(value) <= MAX_TEXT:
        return value
    return f"{value[:MAX_TEXT]}...[truncated {len(value) - MAX_TEXT} chars]"


def _number(value: Any) -> Optional[float]:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) else None
