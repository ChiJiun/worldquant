from pathlib import Path

import json

import pytest

from app.brief import build_research_brief
from app.cli import main
from app.correlations import save_correlation_cache


def _family(fitness, *, status="development", mock=False, failure_modes=None, lessons=None):
    metrics = {"fitness": fitness, "sharpe": 1.0, "turnover": 0.2}
    if mock:
        metrics.update({"alpha_id": "mock-x", "raw": {"mode": "mock"}})
    family = {
        "status": status,
        "tested_variants": 3,
        "consecutive_no_improvement": 1,
        "failure_modes": failure_modes or {},
        "best_candidate": None if fitness is None else {
            "candidate_id": f"C_{fitness}",
            "expression": "rank(close)",
            "result_id": f"r{fitness}",
            "decision": "test_formula",
            "metrics": metrics,
        },
        "recent_candidates": [{"candidate_id": "old", "expression": "x" * 500}] * 20,
    }
    if lessons is not None:
        family["lessons"] = lessons
    return family


def _write_memory(research_dir: Path, families, lessons=None):
    state = research_dir / "state"
    state.mkdir(parents=True, exist_ok=True)
    memory = {"families": families, "global_best": families.get("f_high", {}).get("best_candidate"), "lessons": lessons or []}
    (state / "family_memory.json").write_text(json.dumps(memory), encoding="utf-8")


def _write_csv(path: Path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_brief_ranks_families_by_live_fitness_and_limits_lists(tmp_path):
    research = tmp_path / "research"
    families = {f"f_{index}": _family(1.0 + index / 100) for index in range(15)}
    families["f_high"] = _family(2.5, lessons=[{"family": "f_high", "summary": "decay_5_to_10: improved fitness", "next_use": "keep"}])
    families["f_mock"] = _family(9.9, mock=True)
    families["f_none"] = _family(None, status="exploration")
    families["f_stop"] = _family(0.4, status="stopped", failure_modes={"turnover_too_high": 4, "sharpe_too_low": 2})
    _write_memory(research, families, lessons=[{"family": "f_high", "summary": f"lesson {index}"} for index in range(12)])

    brief = build_research_brief(research, top=3, recent=5)

    assert brief["family_count"] == 19
    assert [item["family"] for item in brief["top_families"]] == ["f_high", "f_14", "f_13"]
    top = brief["top_families"][0]
    assert top["best"]["metrics"]["fitness"] == 2.5
    assert top["latest_lesson"]["summary"] == "decay_5_to_10: improved fitness"
    assert "recent_candidates" not in top
    assert brief["global_best"]["candidate_id"] == "C_2.5"
    assert brief["stopped_family_count"] == 1
    assert brief["stopped_families"] == [{"family": "f_stop", "tested_variants": 3, "dominant_failure": "turnover_too_high"}]
    assert brief["status_counts"]["stopped"] == 1
    assert [item["summary"] for item in brief["recent_lessons"]] == [f"lesson {index}" for index in range(7, 12)]
    # the brief must stay far smaller than the memory it summarises
    memory_size = (research / "state" / "family_memory.json").stat().st_size
    assert len(json.dumps(brief)) < memory_size / 5


def test_brief_never_ranks_a_mock_best_above_live_results(tmp_path):
    research = tmp_path / "research"
    _write_memory(research, {"f_live": _family(1.1), "f_mock": _family(9.9, mock=True)})

    brief = build_research_brief(research, top=2)

    assert [item["family"] for item in brief["top_families"]] == ["f_live", "f_mock"]
    assert brief["top_families"][1]["best"]["source"] == "mock"
    assert "source" not in brief["top_families"][0]["best"]


def test_brief_reads_recent_decisions_newest_first_and_skips_non_json_lines(tmp_path):
    research = tmp_path / "research"
    _write_memory(research, {})
    rows = [
        json.dumps({
            "recorded_at": f"2026-06-0{index}T00:00:00Z",
            "candidate_id": f"C{index}",
            "family": "f",
            "decision": "test_formula",
            "metadata": {"metadata": {"changed_dimension": f"dim{index}", "parent_candidate_id": f"C{index - 1}"}},
            "latest_vs_parent": {"verdict": "improved"},
            "metrics": {"fitness": index, "sharpe": "nan", "turnover": 0.1},
            "source": "live",
        })
        for index in range(1, 5)
    ]
    # a hand-written, pretty-printed entry spans several lines that are not JSON on their own
    _write_csv(research / "logs" / "experiment_decisions.jsonl", ["{", '  "candidate_id": "manual"', "}", "[1, 2]", "", *rows])

    brief = build_research_brief(research, recent=2)

    assert [item["candidate_id"] for item in brief["recent_decisions"]] == ["C4", "C3"]
    latest = brief["recent_decisions"][0]
    assert latest["changed_dimension"] == "dim4"
    assert latest["parent_candidate_id"] == "C3"
    assert latest["vs_parent"] == "improved"
    assert latest["metrics"] == {"sharpe": None, "fitness": 4.0, "turnover": 0.1}
    assert brief["decisions_skipped_lines"] == 4


def test_brief_flags_saturated_families_from_correlations_and_submissions(tmp_path):
    research = tmp_path / "research"
    _write_memory(research, {"pv": _family(1.2), "fund": _family(1.1)})
    header = "recorded_at,candidate_id,family,expression,result_id,sharpe,fitness,returns,drawdown,turnover,decision,source"
    _write_csv(
        research / "logs" / "passed_alphas.csv",
        [
            header,
            '2026-05-10T00:00:00Z,A1,pv,"rank(close)",alpha-1,1.3,1.1,0.10,0.05,0.20,validate_best_candidate,live',
            '2026-05-10T00:00:00Z,A1,pv,"rank(close)",alpha-1,1.3,1.1,0.10,0.05,0.20,validate_best_candidate,live',
            '2026-05-10T00:00:00Z,A2,pv,"rank(open)",alpha-2,1.3,1.1,0.10,0.05,0.20,validate_best_candidate,live',
            '2026-05-10T00:00:00Z,A3,fund,"rank(assets)",alpha-3,1.3,1.1,0.10,0.05,0.20,validate_best_candidate,live',
            '2026-05-10T00:00:00Z,M1,mocked,"rank(vwap)",mock-1,1.3,1.1,0.10,0.05,0.20,validate_best_candidate,mock',
        ],
    )
    _write_csv(
        research / "submissions" / "submitted_alphas.csv",
        ["expression,result_id,sharpe", '"rank(assets)",alpha-3,1.3', '"rank(low)",alpha-9,1.2'],
    )
    save_correlation_cache(
        research / "state" / "alpha_correlations.json",
        {
            "alpha-1": {"self": {"max_correlation": 0.82}},
            "alpha-2": {"self": {"max_correlation": 0.41}},
            "mock-1": {"self": {"max_correlation": 0.99}},
        },
    )

    brief = build_research_brief(research)

    saturated = {item["family"]: item for item in brief["saturated_families"]}
    assert saturated["pv"] == {"family": "pv", "passed": 2, "submitted": 0, "self_corr_blocked": 1, "max_self_corr": 0.82}
    # a submitted row without a family column takes the family of the passed alpha with the same id
    assert saturated["fund"]["submitted"] == 1
    assert saturated["submitted"]["submitted"] == 1
    assert "mocked" not in saturated
    assert brief["saturated_family_count"] == 3
    assert brief["correlation_cache"] == {"status": "ok", "cached_alphas": 3, "self_corr_threshold": 0.7}
    assert {item["family"]: item["saturation"] for item in brief["top_families"]}["pv"]["self_corr_blocked"] == 1


def test_brief_on_empty_research_dir_reads_only(tmp_path):
    research = tmp_path / "research"

    brief = build_research_brief(research)

    assert brief["family_count"] == 0
    assert brief["top_families"] == []
    assert brief["recent_decisions"] == []
    assert brief["correlation_cache"]["status"] == "missing"
    assert not research.exists()


def test_brief_rejects_non_positive_limits(tmp_path):
    with pytest.raises(ValueError):
        build_research_brief(tmp_path / "research", top=0)


def test_research_brief_cli_prints_json_and_reports_bad_limits(settings, monkeypatch, capsys):
    monkeypatch.chdir(settings.candidate_file.parent.parent)
    _write_memory(Path("research"), {"f_high": _family(2.5)})

    assert main(["research-brief", "--top", "1", "--recent", "1"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["top_families"][0]["family"] == "f_high"

    assert main(["research-brief", "--recent", "0"]) == 1
    assert "error:" in capsys.readouterr().err
