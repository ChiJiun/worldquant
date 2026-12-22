"""Pre-submit research gate for ``simulate``: rules that stop blind tuning before a simulation is spent.

The researcher workflow already asks for a hypothesis per family, few variants and coarse parameters,
but only in prose; an unattended researcher hill-climbs Fitness anyway (one family reached about 30
variants). These checks run in ``simulate`` before anything is sent to BRAIN and refuse the whole batch
when any candidate breaks one of them:

- the expression uses a field or operator BRAIN already rejected as unknown or inaccessible
  (read from the error rows of ``experiment_decisions.jsonl``, so history counts without a new state file);
- the family already used ``FAMILY_SIMULATION_BUDGET`` live simulations;
- the family's first simulation with metrics was too weak (``|Sharpe| < ROOT_MIN_ABS_SHARPE``),
  so the idea is not rescued by tuning;
- a new family has no hypothesis note ``research/notes/<family>_hypothesis.md`` naming the mechanism,
  proxy and expected direction;
- a ``ts_*`` lookback window is not one of the ``windows`` in ``config/fields.json``.

Mock rows (``source=mock``) never count toward the budget or the root check.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
import json
import math
import re

from app.models import AlphaCandidate

FAMILY_SIMULATION_BUDGET = 8
ROOT_MIN_ABS_SHARPE = 0.5
HYPOTHESIS_SUFFIX = "_hypothesis.md"
HYPOTHESIS_KEYWORDS = ("mechanism", "proxy", "direction")
# Same shape the VM tool guard accepts for research/notes/<name>.md, so the researcher can write the note.
FAMILY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")

_FIELD_PATTERNS = (
    re.compile(r"unknown variable\s+\\?[\"']([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(r"Invalid data field\s+\\?[\"']?([A-Za-z_][A-Za-z0-9_]*)"),
)
_OPERATOR_PATTERNS = (re.compile(r"unknown operator\s+\\?[\"']([A-Za-z_][A-Za-z0-9_]*)"),)
_TS_CALL = re.compile(r"\b(ts_[A-Za-z0-9_]+)\s*\(")


def read_decision_rows(path: Path) -> Tuple[List[Dict[str, Any]], int]:
    """Every decision row in file order, and how many non-blank lines were not JSON objects."""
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
    return rows, skipped


def known_invalid_tokens(rows: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Fields and operators BRAIN rejected, from the ``error`` text of live decision rows.

    Returns ``{"fields": {name: {...}}, "operators": {name: {...}}}``; each entry keeps the first
    rejection's ``candidate_id`` / ``family`` / ``recorded_at`` and how many rows hit it.
    """
    found: Dict[str, Dict[str, Dict[str, Any]]] = {"fields": {}, "operators": {}}
    for row in rows:
        if row.get("source") == "mock":
            continue
        text = str(row.get("error") or "")
        if not text:
            continue
        for kind, patterns in (("fields", _FIELD_PATTERNS), ("operators", _OPERATOR_PATTERNS)):
            for pattern in patterns:
                for name in pattern.findall(text):
                    entry = found[kind].setdefault(
                        name,
                        {
                            "first_candidate_id": row.get("candidate_id"),
                            "first_family": row.get("family"),
                            "first_recorded_at": row.get("recorded_at"),
                            "rows": 0,
                        },
                    )
                    entry["rows"] += 1
    return found


def family_usage(rows: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Per family: live simulations used (errors included) and the first Sharpe BRAIN returned."""
    usage: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        if row.get("source") == "mock" or not row.get("family"):
            continue
        entry = usage.setdefault(str(row["family"]), {"simulations": 0, "root_sharpe": None, "root_candidate_id": None})
        entry["simulations"] += 1
        if entry["root_candidate_id"] is None:
            metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
            sharpe = _number(metrics.get("sharpe"))
            if sharpe is not None:
                entry["root_sharpe"] = sharpe
                entry["root_candidate_id"] = row.get("candidate_id")
    return usage


def gate_summary(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """The gate's limits and blocklists, for ``research-brief``."""
    invalid = known_invalid_tokens(rows)
    return {
        "family_simulation_budget": FAMILY_SIMULATION_BUDGET,
        "root_min_abs_sharpe": ROOT_MIN_ABS_SHARPE,
        "hypothesis_note": f"research/notes/<family>{HYPOTHESIS_SUFFIX}",
        "invalid_fields": sorted(invalid["fields"]),
        "invalid_operators": sorted(invalid["operators"]),
    }


def budget_left(usage: Dict[str, Any]) -> int:
    return max(FAMILY_SIMULATION_BUDGET - int(usage.get("simulations") or 0), 0)


def check_candidates(
    candidates: Sequence[AlphaCandidate],
    decisions_path: Path,
    notes_dir: Path,
    fields_config: Optional[Path] = None,
) -> List[str]:
    """Every reason the batch must not be simulated; an empty list means it may go."""
    rows, _skipped = read_decision_rows(decisions_path)
    invalid = known_invalid_tokens(rows)
    usage = family_usage(rows)
    windows = _allowed_windows(fields_config)
    reasons: List[str] = []
    batch_counts: Dict[str, int] = {}
    for candidate in candidates:
        label = candidate.candidate_id or candidate.expression[:40]
        family = candidate.family
        for kind, names in (("field", invalid["fields"]), ("operator", invalid["operators"])):
            for name in sorted(names):
                if _uses_token(candidate.expression, name):
                    first = names[name]
                    reasons.append(
                        f"{label}: BRAIN already rejected {kind} {name!r} as unknown or inaccessible "
                        f"(first by {first.get('first_candidate_id')} in family {first.get('first_family')}); do not use it again"
                    )
        if FAMILY_NAME.fullmatch(family) is None:
            reasons.append(f"{label}: family name {family!r} must use only letters, digits, _ and - so its notes can be written")
            continue
        entry = usage.get(family, {"simulations": 0, "root_sharpe": None, "root_candidate_id": None})
        used = int(entry["simulations"]) + batch_counts.get(family, 0)
        batch_counts[family] = batch_counts.get(family, 0) + 1
        if used >= FAMILY_SIMULATION_BUDGET:
            reasons.append(
                f"{label}: family {family} already used {used} of its {FAMILY_SIMULATION_BUDGET} simulations; "
                "stop it and test a different mechanism"
            )
        root_sharpe = entry.get("root_sharpe")
        if root_sharpe is not None and abs(root_sharpe) < ROOT_MIN_ABS_SHARPE:
            reasons.append(
                f"{label}: family {family} root {entry.get('root_candidate_id')} had Sharpe {root_sharpe:g} "
                f"(|Sharpe| < {ROOT_MIN_ABS_SHARPE:g}); the idea has no signal, so do not tune it - stop the family"
            )
        if used == 0:
            note_reason = _hypothesis_note_reason(notes_dir / f"{family}{HYPOTHESIS_SUFFIX}")
            if note_reason:
                reasons.append(f"{label}: new family {family} {note_reason}")
        if windows:
            for operator, window in ts_windows(candidate.expression):
                if window not in windows:
                    reasons.append(
                        f"{label}: {operator} window {window} is not one of the coarse windows {sorted(windows)} "
                        "in config/fields.json; fine-tuned lookbacks overfit"
                    )
    return reasons


def ts_windows(expression: str) -> List[Tuple[str, int]]:
    """``(operator, window)`` for every ``ts_*`` call whose last top-level argument is an integer."""
    found: List[Tuple[str, int]] = []
    for match in _TS_CALL.finditer(expression):
        args = _call_arguments(expression, match.end())
        if len(args) < 2:
            continue
        last = args[-1].strip()
        if re.fullmatch(r"\d+", last):
            found.append((match.group(1), int(last)))
    return found


def _call_arguments(text: str, start: int) -> List[str]:
    """Top-level comma-separated arguments of the call whose ``(`` ends just before ``start``."""
    depth = 0
    args: List[str] = []
    current: List[str] = []
    for char in text[start:]:
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                args.append("".join(current))
                return args
            depth -= 1
        elif char == "," and depth == 0:
            args.append("".join(current))
            current = []
            continue
        current.append(char)
    return []


def _uses_token(expression: str, name: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", expression) is not None


def _hypothesis_note_reason(path: Path) -> str:
    if not path.is_file():
        return f"needs a hypothesis note {path.as_posix()} (mechanism, proxy, expected direction) before its first simulation"
    text = path.read_text(encoding="utf-8", errors="replace").lower()
    missing = [word for word in HYPOTHESIS_KEYWORDS if word not in text]
    if missing:
        return f"hypothesis note {path.as_posix()} does not name: {', '.join(missing)}"
    return ""


def _allowed_windows(fields_config: Optional[Path]) -> set:
    if fields_config is None or not fields_config.is_file():
        return set()
    try:
        payload = json.loads(fields_config.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    windows = payload.get("windows") if isinstance(payload, dict) else None
    if not isinstance(windows, list):
        return set()
    return {int(value) for value in windows if isinstance(value, int) and not isinstance(value, bool)}


def _number(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None
