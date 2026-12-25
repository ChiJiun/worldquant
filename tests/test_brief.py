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
    assert [item["summary"] for item in brief["recent_lessons"]] == [f"lesson {index}" for index in range(11, 6, -1)]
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
    assert brief["recent_families"] == []
    assert brief["research_notes"] == {"count": 0, "newest": []}
    assert brief["research_gate"]["invalid_fields"] == []
    assert brief["research_gate"]["family_simulation_budget"] == 8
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


def test_brief_maps_submitted_rows_through_family_memory_and_expression(tmp_path):
    research = tmp_path / "research"
    pv = _family(1.2)
    pv["best_candidate"]["result_id"] = "alpha-mem"
    fund = _family(1.1)
    fund["recent_candidates"] = [{"candidate_id": "F1", "result_id": "alpha-f1", "expression": "rank( assets )", "metrics": {}}]
    shared_a = _family(1.0)
    shared_a["recent_candidates"] = [{"candidate_id": "S1", "result_id": "alpha-s1", "expression": "rank(low)", "metrics": {}}]
    shared_b = _family(0.9)
    shared_b["recent_candidates"] = [{"candidate_id": "S2", "result_id": "alpha-s2", "expression": "rank(low)", "metrics": {}}]
    mocked = _family(5.0, mock=True)
    mocked["best_candidate"]["result_id"] = "alpha-mock"
    _write_memory(research, {"pv": pv, "fund": fund, "shared_a": shared_a, "shared_b": shared_b, "mocked": mocked})
    _write_csv(
        research / "submissions" / "submitted_alphas.csv",
        [
            "expression,result_id,sharpe",
            '"rank(close) * 2",alpha-mem,1.3',  # id known only to family memory
            '"rank(assets)",alpha-other,1.3',  # id unknown, expression matches without whitespace
            '"rank(low)",alpha-x,1.2',  # expression shared by two families
            '"rank(high)",alpha-mock,1.2',  # only a mock snapshot carries this id
            '"rank(vwap)",alpha-none,1.1',
        ],
    )

    brief = build_research_brief(research)

    saturated = {item["family"]: item["submitted"] for item in brief["saturated_families"]}
    assert saturated == {"pv": 1, "fund": 1, "shared_a": 1, "shared_b": 1, "submitted": 2}


def test_brief_blocks_at_exactly_the_select_alphas_threshold_and_drops_nan(tmp_path):
    research = tmp_path / "research"
    _write_memory(research, {"pv": _family(1.2)})
    header = "recorded_at,candidate_id,family,expression,result_id,sharpe,fitness,returns,drawdown,turnover,decision"
    _write_csv(
        research / "logs" / "passed_alphas.csv",
        [
            header,
            '2026-05-10T00:00:00Z,A1,pv,"rank(close)",alpha-1,1.3,1.1,0.10,0.05,0.20,validate_best_candidate',
            '2026-05-10T00:00:00Z,A2,nanfam,"rank(open)",alpha-2,1.3,1.1,0.10,0.05,0.20,validate_best_candidate',
        ],
    )
    _write_csv(research / "submissions" / "submitted_alphas.csv", ["expression,result_id", '"rank(open)",alpha-2'])
    save_correlation_cache(
        research / "state" / "alpha_correlations.json",
        {"alpha-1": {"self": {"max_correlation": 0.7}}, "alpha-2": {"self": {"max_correlation": "nan"}}},
    )

    brief = build_research_brief(research)

    saturated = {item["family"]: item for item in brief["saturated_families"]}
    assert saturated["pv"]["self_corr_blocked"] == 1
    assert saturated["nanfam"]["max_self_corr"] is None
    json.loads(json.dumps(brief), parse_constant=lambda name: pytest.fail(f"non-JSON constant {name}"))


def test_brief_lists_most_tested_stopped_families_when_cut(tmp_path):
    research = tmp_path / "research"
    families = {}
    for index in range(60):
        family = _family(0.5, status="stopped")
        family["tested_variants"] = index
        families[f"s{index:03d}"] = family
    _write_memory(research, families)

    brief = build_research_brief(research)

    assert brief["stopped_family_count"] == 60
    listed = [item["family"] for item in brief["stopped_families"]]
    assert len(listed) == 50
    assert listed[0] == "s059"
    assert "s000" not in listed


def test_brief_reports_vs_parent_status_and_truncates_long_text(tmp_path):
    research = tmp_path / "research"
    long_expression = "rank(close)" * 500
    family = _family(1.5)
    family["best_candidate"]["expression"] = long_expression
    _write_memory(research, {"f_high": family}, lessons=[{"summary": "x" * 5000, "next_use": "short"}])
    row = {"candidate_id": "C1", "family": "f_high", "latest_vs_parent": {"status": "no_parent_recorded"}, "metrics": {}}
    _write_csv(research / "logs" / "experiment_decisions.jsonl", [json.dumps(row)])

    brief = build_research_brief(research)

    assert brief["recent_decisions"][0]["vs_parent"] == "no_parent_recorded"
    expression = brief["top_families"][0]["best"]["expression"]
    assert expression.startswith(long_expression[:2000])
    assert expression.endswith(f"...[truncated {len(long_expression) - 2000} chars]")
    assert brief["recent_lessons"][0]["summary"].endswith("...[truncated 3000 chars]")
    assert brief["recent_lessons"][0]["next_use"] == "short"


def test_brief_rejects_limits_above_the_cap(tmp_path):
    with pytest.raises(ValueError):
        build_research_brief(tmp_path / "research", recent=101)


def test_research_brief_cli_reports_corrupt_family_memory(settings, monkeypatch, capsys):
    monkeypatch.chdir(settings.candidate_file.parent.parent)
    state = Path("research") / "state"
    state.mkdir(parents=True)
    (state / "family_memory.json").write_text("{not json", encoding="utf-8")

    assert main(["research-brief"]) == 1
    assert "corrupt" in capsys.readouterr().err


def _decision(index, family, fitness=None, *, source="live", expression="rank(close)"):
    row = {"recorded_at": f"2026-12-0{index // 10 + 1}T00:{index % 10:02d}:00Z", "candidate_id": f"{family}_{index}", "family": family, "decision": "fix_validation_failure", "expression": expression, "source": source}
    row["metrics"] = {} if fitness is None else {"fitness": fitness, "sharpe": fitness * 2, "turnover": 0.1}
    return json.dumps(row)


def test_brief_lists_recently_tried_families_whatever_their_status(tmp_path):
    research = tmp_path / "research"
    families = {"old_strong": _family(2.0)}
    families["asset_growth_a"] = _family(0.07, status="development")
    _write_memory(research, families)
    rows = [
        _decision(1, "asset_growth_a", 0.05),
        _decision(2, "asset_growth_a", 0.07, expression="rank(-ts_delta(assets, 252) / assets)"),
        _decision(3, "probe", None),
        _decision(4, "mocked", 3.0, source="mock"),
        _decision(5, "deleveraging", 0.02),
        _decision(6, "asset_growth_a", 0.01),
    ]
    _write_csv(research / "logs" / "experiment_decisions.jsonl", rows)

    brief = build_research_brief(research, top=1, recent=1)

    assert [item["family"] for item in brief["top_families"]] == ["old_strong"]
    recent = brief["recent_families"]
    assert [item["family"] for item in recent] == ["asset_growth_a", "deleveraging", "probe"]
    assert recent[0] == {
        "family": "asset_growth_a",
        "status": "development",
        "rounds": 3,
        "errors": 0,
        "last_recorded_at": "2026-12-01T00:06:00Z",
        "last_decision": "fix_validation_failure",
        "best": {"candidate_id": "asset_growth_a_2", "expression": "rank(-ts_delta(assets, 252) / assets)", "metrics": {"sharpe": 0.14, "fitness": 0.07, "turnover": 0.1}},
        "budget_left": 5,
    }
    assert recent[2]["errors"] == 1 and recent[2]["best"] is None and recent[2]["status"] is None


def test_brief_caps_recent_families_and_notes_and_cuts_long_expressions(tmp_path):
    import os

    from app.brief import MAX_NOTES_LISTED, MAX_RECENT_FAMILIES, RECENT_FAMILY_TEXT

    research = tmp_path / "research"
    _write_memory(research, {})
    rows = [_decision(index, f"f{index}", 0.1) for index in range(MAX_RECENT_FAMILIES + 4)]
    rows.append(_decision(MAX_RECENT_FAMILIES + 4, f"f{MAX_RECENT_FAMILIES + 4}", 0.1, expression="x" * (RECENT_FAMILY_TEXT + 5)))
    _write_csv(research / "logs" / "experiment_decisions.jsonl", rows)
    notes = research / "notes"
    notes.mkdir(parents=True)
    for index in range(MAX_NOTES_LISTED + 3):
        path = notes / f"note_{index:03d}_stop.md"
        path.write_text("stopped", encoding="utf-8")
        os.utime(path, (1_000_000 + index, 1_000_000 + index))
    (notes / "ignored.txt").write_text("x", encoding="utf-8")

    brief = build_research_brief(research)

    recent = brief["recent_families"]
    assert len(recent) == MAX_RECENT_FAMILIES and recent[0]["family"] == f"f{MAX_RECENT_FAMILIES + 4}"
    assert recent[0]["best"]["expression"].endswith("...[truncated 5 chars]")
    assert brief["research_notes"]["count"] == MAX_NOTES_LISTED + 3
    assert len(brief["research_notes"]["newest"]) == MAX_NOTES_LISTED
    assert brief["research_notes"]["newest"][0] == f"note_{MAX_NOTES_LISTED + 2:03d}_stop.md"


def test_brief_lists_fields_and_operators_brain_rejected(tmp_path):
    research = tmp_path / "research"
    _write_memory(research, {})
    rejected = {
        "recorded_at": "2026-12-07T01:23:00Z",
        "candidate_id": "TGT_1",
        "family": "target_upside",
        "decision": "record_failure",
        "source": "live",
        "error": "Simulation failed with status=error payload={'status': 'ERROR', 'message': 'Attempted to use unknown variable \"target_price\"'}",
    }
    operator = dict(rejected, candidate_id="OP_1", error="payload={'message': 'Attempted to use inaccessible or unknown operator \"regression_neut\"'}")
    mocked = dict(rejected, candidate_id="M_1", source="mock", error="unknown variable \"mock_field\"")
    _write_csv(research / "logs" / "experiment_decisions.jsonl", [json.dumps(rejected), json.dumps(operator), json.dumps(mocked)])

    gate = build_research_brief(research)["research_gate"]

    assert gate["invalid_fields"] == ["target_price"]
    assert gate["invalid_operators"] == ["regression_neut"]


def test_brief_fits_the_character_budget_by_cutting_oldest_entries_first(tmp_path):
    from app.brief import MAX_BRIEF_CHARS, TRUNCATED_KEY, render_brief

    research = tmp_path / "research"
    _write_memory(research, {})
    rows = [_decision(index, f"family_{index:03d}", 0.1, expression="rank(close) * " + "x" * 280) for index in range(80)]
    _write_csv(research / "logs" / "experiment_decisions.jsonl", rows)

    brief = build_research_brief(research, recent=100)

    rendered = render_brief(brief)
    assert len(rendered) <= MAX_BRIEF_CHARS and rendered.startswith('{"' + TRUNCATED_KEY + '"')
    truncated = brief[TRUNCATED_KEY]
    assert truncated["recent_families_expressions_dropped"] is True and truncated["over_budget"] is False
    recent = brief["recent_families"]
    assert recent[0]["family"] == "family_079" and "expression" not in recent[0]["best"]
    assert len(recent) + truncated.get("recent_families", 0) == 50
    assert brief["recent_decisions"][0]["candidate_id"] == "family_079_79"


def test_small_brief_is_not_truncated(tmp_path):
    from app.brief import TRUNCATED_KEY

    research = tmp_path / "research"
    _write_memory(research, {})
    assert TRUNCATED_KEY not in build_research_brief(research)


def test_fit_brief_cuts_entries_before_shortening_texts():
    from app.brief import TRUNCATED_KEY, fit_brief

    expression = "rank(" + "x" * 600 + ")"
    brief = {"top_families": [{"family": f"f{i}", "best": {"expression": expression}} for i in range(10)]}
    fitted = fit_brief(brief, max_chars=3000)
    assert len(fitted["top_families"]) == 3  # cut to the step minimum ...
    assert all(item["best"]["expression"] == expression for item in fitted["top_families"])  # ... texts whole
    assert "texts_shortened_to" not in fitted[TRUNCATED_KEY]


def test_fit_brief_shortens_texts_when_cutting_entries_is_not_enough():
    from app.brief import SHORT_TEXT, TRUNCATED_KEY, fit_brief

    brief = {"top_families": [{"family": f"f{i}", "latest_lesson": {"summary": "s" * 1500}} for i in range(10)]}
    fitted = fit_brief(brief, max_chars=2000)
    assert len(fitted["top_families"]) == 3
    assert fitted["top_families"][0]["latest_lesson"]["summary"].endswith("...[truncated 1200 chars]")
    assert fitted[TRUNCATED_KEY]["texts_shortened_to"] == SHORT_TEXT and fitted[TRUNCATED_KEY]["over_budget"] is False


def test_shorten_texts_leaves_strings_the_marker_would_not_shorten():
    from app.brief import SHORT_TEXT, _shorten_texts

    value = {"near": "n" * (SHORT_TEXT + 1), "far": "f" * (SHORT_TEXT + 100)}
    assert _shorten_texts(value, SHORT_TEXT) is True
    assert value["near"] == "n" * (SHORT_TEXT + 1)
    assert value["far"].endswith("...[truncated 100 chars]")
    assert _shorten_texts({"near": "n" * (SHORT_TEXT + 1)}, SHORT_TEXT) is False


def test_fit_brief_always_fits_even_with_huge_unbounded_sections():
    from app.brief import TRUNCATED_KEY, fit_brief, render_brief

    def huge():
        return {
            "generated_at": "2026-12-25T00:00:00Z",
            "family_count": 9,
            "global_best": {"expression": "e" * 2000},
            "research_gate": {"invalid_fields": [f"field_{i:04d}" for i in range(3000)], "invalid_operators": ["op"] * 500},
            "ga": {"runs": [{"best": [{"expression": "g" * 2000}] * 3} for _ in range(10)]},
            "top_families": [{"family": f"f{i}", "best": {"expression": "t" * 2000}} for i in range(10)],
            "notes": "n" * 300,
            "unlisted": [{"k": "v" * 200} for _ in range(200)],
        }

    for max_chars in (20000, 3000):
        fitted = fit_brief(huge(), max_chars=max_chars)
        assert len(render_brief(fitted)) <= max_chars
        assert fitted[TRUNCATED_KEY]["over_budget"] is True
    skeleton = fit_brief(huge(), max_chars=3000)
    assert skeleton[TRUNCATED_KEY]["skeleton_only"] is True and skeleton["family_count"] == 9


def test_fit_brief_respects_minimums_and_does_not_claim_dropped_expressions():
    from app.brief import TRUNCATED_KEY, fit_brief

    brief = {"recent_families": [{"family": f"f{i}", "best": None} for i in range(60)], "pad": "z" * 250}
    fitted = fit_brief(brief, max_chars=1500)
    truncated = fitted[TRUNCATED_KEY]
    assert "recent_families_expressions_dropped" not in truncated
    assert truncated["over_budget"] is False and len(fitted["recent_families"]) >= 5


def test_research_brief_cli_prints_one_line_of_compact_json(settings, monkeypatch, capsys):
    from app.cli import main

    monkeypatch.chdir(settings.candidate_file.parent.parent)
    settings.ensure_directories()
    assert main(["research-brief"]) == 0
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and ", " not in out and json.loads(out)["family_count"] == 0


def test_fit_brief_fits_even_when_status_counts_are_huge():
    from app.brief import TRUNCATED_KEY, fit_brief, render_brief

    for statuses in ({"s" * 30000: 1}, {f"status_{i:05d}": 1 for i in range(3000)}):
        fitted = fit_brief({"family_count": 1, "status_counts": statuses, "recent_families": [{"family": "f"}] * 50})
        assert len(render_brief(fitted)) <= 20000
        assert fitted["status_counts"] == {"distinct_statuses": len(statuses)}
        assert fitted[TRUNCATED_KEY]["status_counts_summarized"] is True and fitted["family_count"] == 1


def test_fit_brief_empties_the_brief_as_a_last_resort():
    from app.brief import TRUNCATED_KEY, fit_brief, render_brief

    fitted = fit_brief({"generated_at": "g" * 5000}, max_chars=700)
    assert len(render_brief(fitted)) <= 700
    assert set(fitted) == {TRUNCATED_KEY} and fitted[TRUNCATED_KEY]["emptied"] is True


def test_fit_brief_rejects_a_budget_below_the_truncation_reserve():
    from app.brief import TRUNCATION_RESERVE, fit_brief

    with pytest.raises(ValueError):
        fit_brief({}, max_chars=TRUNCATION_RESERVE)


def test_over_budget_cuts_below_minimums_only_until_it_fits():
    from app.brief import TRUNCATED_KEY, fit_brief, render_brief

    brief = {
        "recent_families": [{"family": f"recent_{i:02d}", "pad": "r" * 60} for i in range(30)],
        "top_families": [{"family": f"top_{i}", "pad": "t" * 60} for i in range(3)],
    }
    fitted = fit_brief(brief, max_chars=1000)
    assert len(render_brief(fitted)) <= 1000
    assert fitted[TRUNCATED_KEY]["over_budget"] is True
    assert len(fitted["recent_families"]) < 5  # below its minimum
    assert len(fitted["top_families"]) == 3  # later in the cut order, left whole


def test_cut_drops_only_as_many_entries_as_the_excess_needs():
    from app.brief import TRUNCATED_KEY, fit_brief, render_brief

    # Big entries first, small ones at the tail: sizing the cut by the last entry used to drop dozens.
    families = [{"family": f"big_{i:02d}", "pad": "b" * 250} for i in range(20)] + [{"family": f"s{i}"} for i in range(5)]
    brief = {"top_families": families}
    max_chars = len(render_brief(brief)) - 20  # 20 + TRUNCATION_RESERVE characters over the cut target
    fitted = fit_brief(brief, max_chars=max_chars)
    assert len(render_brief(fitted)) <= max_chars
    dropped = fitted[TRUNCATED_KEY]["top_families"]
    # ~620 characters to free: the 5 small tail entries (16 each with the comma), then 2 big ones (279 each).
    assert dropped == 7 and len(fitted["top_families"]) == 18
