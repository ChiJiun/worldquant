import json
from pathlib import Path

from app.cli import main
from app.models import AlphaCandidate
from app.research_gate import (
    FAMILY_SIMULATION_BUDGET,
    check_candidates,
    family_usage,
    known_invalid_tokens,
    ts_windows,
)

HYPOTHESIS = "# h\n- Mechanism: slow diffusion\n- Proxy: est_eps / close\n- Direction: long high yield\n"


def _row(family, index, *, sharpe=1.0, source="live", error=None):
    row = {"recorded_at": f"2026-12-01T00:{index:02d}:00Z", "candidate_id": f"{family}_{index}", "family": family, "source": source}
    if error:
        row["error"] = error
        row["decision"] = "record_failure"
    else:
        row["metrics"] = {"sharpe": sharpe, "fitness": 1.0}
    return row


def _setup(tmp_path, rows, notes=None, windows=(5, 20, 60, 120, 252)):
    decisions = tmp_path / "research" / "logs" / "experiment_decisions.jsonl"
    decisions.parent.mkdir(parents=True)
    decisions.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    notes_dir = tmp_path / "research" / "notes"
    notes_dir.mkdir(parents=True)
    for name, text in (notes or {}).items():
        (notes_dir / name).write_text(text, encoding="utf-8")
    fields = tmp_path / "fields.json"
    fields.write_text(json.dumps({"windows": list(windows)}), encoding="utf-8")
    return decisions, notes_dir, fields


def _check(tmp_path, rows, candidates, notes=None):
    decisions, notes_dir, fields = _setup(tmp_path, rows, notes)
    return check_candidates(candidates, decisions, notes_dir, fields)


def test_known_family_with_budget_left_passes(tmp_path):
    rows = [_row("eps_yield", 1, sharpe=1.2)]
    assert _check(tmp_path, rows, [AlphaCandidate("rank(ts_rank(est_eps / close, 252))", "E2", "eps_yield")]) == []


def test_field_brain_rejected_is_blocked_in_any_family(tmp_path):
    error = "Simulation failed with status=error payload={'message': 'Attempted to use unknown variable \"target_price\"'}"
    rows = [_row("target_a", 1, error=error)]
    notes = {"target_b_hypothesis.md": HYPOTHESIS}

    reasons = _check(tmp_path, rows, [AlphaCandidate("rank(target_price / close)", "T2", "target_b")], notes)

    assert len(reasons) == 1
    assert "'target_price'" in reasons[0] and "target_a" in reasons[0]


def test_rejected_operator_and_invalid_data_field_are_parsed():
    rows = [
        _row("f", 1, error="payload={'message': 'Attempted to use inaccessible or unknown operator \"regression_neut\"'}"),
        _row("f", 2, error="payload={'message': 'Invalid data field mdl109_vlc'}"),
        _row("f", 3, error="unknown variable \"only_in_mock\"", source="mock"),
    ]
    found = known_invalid_tokens(rows)
    assert sorted(found["operators"]) == ["regression_neut"]
    assert sorted(found["fields"]) == ["mdl109_vlc"]


def test_a_name_that_later_worked_is_not_blocked():
    rejected = _row("old", 1, error="payload={'message': 'Attempted to use unknown variable \"est_eps\"'}")
    worked = dict(_row("new", 2, sharpe=1.8), expression="rank(ts_rank(est_eps / close, 252))")
    worked_in_csv = {"source": "", "expression": "rank(relevance)", "sharpe": "0.4", "fitness": ""}
    csv_rejected = {"source": "", "error": "unknown variable \"relevance\"", "candidate_id": "R1"}
    mock_worked = dict(_row("m", 3, sharpe=1.0, source="mock"), expression="rank(target_price)")
    mock_rejected_target = _row("t", 4, error="unknown variable \"target_price\"")

    found = known_invalid_tokens([rejected, worked, csv_rejected, worked_in_csv, mock_worked, mock_rejected_target])

    assert sorted(found["fields"]) == ["target_price"]


def test_rejected_token_matches_whole_words_only(tmp_path):
    error = "unknown variable \"eps\""
    rows = [_row("f", 0), _row("f", 1, error=error)]
    assert _check(tmp_path, rows, [AlphaCandidate("rank(est_eps / close)", "C", "f")]) == []


def test_family_budget_counts_errors_and_the_batch_but_not_mock_rows(tmp_path):
    rows = [_row("fam", i) for i in range(FAMILY_SIMULATION_BUDGET - 1)]
    rows.append(_row("fam", 50, source="mock"))
    first = AlphaCandidate("rank(close)", "C1", "fam")
    second = AlphaCandidate("rank(open)", "C2", "fam")

    assert _check(tmp_path / "one", rows, [first]) == []
    reasons = _check(tmp_path / "two", rows, [first, second])
    assert len(reasons) == 1 and "C2" in reasons[0] and f"of its {FAMILY_SIMULATION_BUDGET}" in reasons[0]


def test_weak_root_blocks_further_tuning_but_a_strong_negative_root_does_not(tmp_path):
    weak = _check(tmp_path / "weak", [_row("fam", 1, sharpe=0.3), _row("fam", 2, sharpe=1.5)], [AlphaCandidate("rank(close)", "C", "fam")])
    assert len(weak) == 1 and "fam_1" in weak[0] and "no signal" in weak[0]
    negative = _check(tmp_path / "neg", [_row("fam", 1, sharpe=-0.9)], [AlphaCandidate("rank(-close)", "C", "fam")])
    assert negative == []


def test_root_is_the_first_row_with_metrics_not_an_error_row():
    rows = [_row("fam", 1, error="Simulation failed with status=error payload={}"), _row("fam", 2, sharpe=0.1)]
    assert family_usage(rows)["fam"] == {"simulations": 2, "root_sharpe": 0.1, "root_candidate_id": "fam_2"}


def test_budget_counts_only_simulations_brain_ran_or_rejected():
    outage = [
        _row("fam", 1, error="Login failed across auth modes: basic: 401"),
        _row("fam", 2, error="HTTPSConnectionPool(host='x'): Max retries exceeded (ConnectionError)"),
        _row("fam", 3, error="Simulation abc timed out after 60 polls. last_payload={}"),
        _row("fam", 4, error="Simulation submit failed: status=503 body=busy"),
    ]
    outage += [
        _row("fam", 11, error="Simulation submit failed: status=401 body=unauthorized"),
        _row("fam", 12, error="Simulation submit failed: status=403 body=forbidden"),
        _row("fam", 13, error="Simulation submit failed: status=429 body=too many requests"),
        _row("fam", 14, error="Simulation failed with status=cancelled payload={}"),
    ]
    assert family_usage(outage)["fam"]["simulations"] == 0
    verdicts = [
        _row("fam", 5, error="Simulation failed with status=error payload={'status': 'ERROR'}"),
        _row("fam", 6, error="Simulation submit failed: status=400 body=bad expression"),
        dict(_row("fam", 7, error="anything"), error_type="SimulationRejected"),
        _row("fam", 8, error="Simulation submit failed: status=422 body=bad settings"),
        _row("fam", 9, error="Simulation failed with status=FAIL payload={}"),
    ]
    assert family_usage(outage + verdicts)["fam"]["simulations"] == 5


def test_invalid_data_field_needs_the_name_to_end_the_message():
    rows = [
        _row("f", 1, error="payload={'message': 'Invalid data field target_price_mean. <linkToCommonErrorMessages>'}"),
        _row("f", 2, error="Invalid data field in expression rank(x)"),
    ]
    assert sorted(known_invalid_tokens(rows)["fields"]) == ["target_price_mean"]


def test_an_outage_never_uses_up_a_family_budget(tmp_path):
    rows = [_row("fam", 0)] + [_row("fam", i, error="Login failed across auth modes: 401") for i in range(1, 20)]
    assert _check(tmp_path, rows, [AlphaCandidate("rank(close)", "C", "fam")]) == []


def test_fields_rejected_in_failed_alphas_csv_are_blocked_too(tmp_path):
    decisions, notes_dir, fields = _setup(tmp_path, [_row("fam", 1)])
    failed = tmp_path / "failed_alphas.csv"
    failed.write_text(
        "recorded_at,candidate_id,family,expression,source,error\n"
        '2026-05-20,OLD_1,old,"rank(relevance)",,"payload={\'message\': \'Attempted to use unknown variable ""relevance""\'}"\n'
        '2026-05-21,MOCK_1,old,"rank(close)",mock,"unknown variable ""close"""\n',
        encoding="utf-8-sig",
    )
    reasons = check_candidates(
        [AlphaCandidate("rank(relevance) + rank(close)", "C", "fam")], decisions, notes_dir, fields, failed
    )
    assert len(reasons) == 1 and "'relevance'" in reasons[0] and "OLD_1" in reasons[0]


def test_window_one_and_decay_linear_decays_are_allowed(tmp_path):
    decisions, notes_dir, _fields = _setup(tmp_path, [_row("fam", 1)])
    fields = tmp_path / "fields2.json"
    fields.write_text(json.dumps({"windows": [5, 20], "decays": [3, 10]}), encoding="utf-8")
    ok = AlphaCandidate("ts_decay_linear(ts_delta(close, 1), 10)", "C", "fam")
    assert check_candidates([ok], decisions, notes_dir, fields) == []
    bad = AlphaCandidate("ts_mean(close, 10)", "D", "fam")
    assert len(check_candidates([bad], decisions, notes_dir, fields)) == 1


def test_new_family_needs_a_hypothesis_note_naming_mechanism_proxy_direction(tmp_path):
    candidate = AlphaCandidate("rank(close)", "N1", "new_idea")
    missing = _check(tmp_path / "a", [], [candidate])
    assert len(missing) == 1 and "new_idea_hypothesis.md" in missing[0]
    partial = _check(tmp_path / "b", [], [candidate], {"new_idea_hypothesis.md": "Mechanism only"})
    assert len(partial) == 1 and "proxy, direction" in partial[0]
    assert _check(tmp_path / "c", [], [candidate], {"new_idea_hypothesis.md": HYPOTHESIS}) == []


def test_family_name_must_fit_a_note_file_name(tmp_path):
    reasons = _check(tmp_path, [], [AlphaCandidate("rank(close)", "N1", "eps.yield")])
    assert len(reasons) == 1 and "letters, digits" in reasons[0]


def test_ts_window_outside_the_coarse_grid_is_blocked(tmp_path):
    rows = [_row("fam", 1)]
    reasons = _check(tmp_path, rows, [AlphaCandidate("rank(ts_rank(est_eps / close, 40)) + ts_delta(eps, 20)", "C", "fam")])
    assert len(reasons) == 1 and "ts_rank window 40" in reasons[0]


def test_ts_windows_reads_the_window_argument_of_nested_calls():
    expression = "group_neutralize(ts_zscore(ts_delta(est_eps, 5) / close, 252), industry) + ts_mean(close, x)"
    assert ts_windows(expression) == [("ts_zscore", 252), ("ts_delta", 5)]


def test_ts_windows_reads_the_lookback_slot_of_each_operator():
    assert ts_windows("ts_regression(returns, close, 20, 0, 2)") == [("ts_regression", 20)]
    assert ts_windows("ts_moment(close, 20, 3)") == [("ts_moment", 20)]
    assert ts_windows("ts_corr(close, volume, 60)") == [("ts_corr", 60)]
    assert ts_windows("ts_rank(close, 10, constant=0)") == [("ts_rank", 10)]
    assert ts_windows("ts_mean(close, 10.0)") == [("ts_mean", 10)]
    assert ts_windows("ts_rank(close, lookback)") == []
    assert ts_windows("ts_regression(returns, close, d, 0, rettype=2)") == []
    assert ts_windows("ts_regression(returns, close, lookback, 0, 2)") == []
    assert ts_windows("ts_moment(close, d, 3)") == []
    assert ts_windows("ts_target_tvr_decay(close, 0, 1, 0.1)") == []
    assert ts_windows("ts_triple_corr(a, b, c, 20)") == [("ts_triple_corr", 20)]
    assert ts_windows("ts_moment(close, 40.5, 5)") == [("ts_moment", 40.5)]
    assert ts_windows("ts_corr(close, volume)") == []
    assert ts_windows("ts_rank(close, 10, constant = 0)") == [("ts_rank", 10)]


def test_comparisons_inside_arguments_are_not_keyword_arguments():
    assert ts_windows("ts_moment(if_else(close >= open, close, open), 20, 3)") == [("ts_moment", 20)]
    assert ts_windows("ts_regression(returns, if_else(volume >= 0, close, 0), 20, 0, 2)") == [("ts_regression", 20)]
    assert ts_windows("ts_rank(if_else(close >= open, close, open), 40)") == [("ts_rank", 40)]
    assert ts_windows("ts_corr(close >= open, volume, 40)") == [("ts_corr", 40)]
    assert ts_windows("ts_mean(close == open, 40)") == [("ts_mean", 40)]


def test_extra_integer_arguments_are_not_mistaken_for_windows(tmp_path):
    rows = [_row("fam", 1)]
    ok = AlphaCandidate("rank(ts_regression(returns, close, 20, 0, 2)) + ts_moment(close, 60, 3)", "C", "fam")
    assert _check(tmp_path / "ok", rows, [ok]) == []
    sneaky = AlphaCandidate("ts_rank(close, 10, constant=0) + ts_mean(close, 40.0)", "D", "fam")
    reasons = _check(tmp_path / "sneaky", rows, [sneaky])
    assert len(reasons) == 2 and "ts_rank window 10" in reasons[0] and "ts_mean window 40" in reasons[1]


def test_simulate_cli_refuses_a_gated_batch_before_sending_anything(settings, monkeypatch, capsys):
    monkeypatch.chdir(settings.candidate_file.parent.parent)
    settings.ensure_directories()
    settings.candidate_file.write_text('{"candidate_id":"N1","family":"new_idea","expression":"rank(close)"}\n', encoding="utf-8")

    assert main(["simulate", "--allow-mock", "--limit", "1", "--current-run"]) == 1

    assert "research gate: N1: new family new_idea needs a hypothesis note" in capsys.readouterr().err
    assert not (Path("research") / "logs" / "experiment_decisions.jsonl").exists()
    assert not (Path("outputs") / "current_run").exists()


def test_simulate_cli_runs_when_the_gate_passes(settings, monkeypatch, capsys):
    monkeypatch.chdir(settings.candidate_file.parent.parent)
    settings.ensure_directories()
    notes = Path("research") / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "new_idea_hypothesis.md").write_text(HYPOTHESIS, encoding="utf-8")
    settings.candidate_file.write_text('{"candidate_id":"N1","family":"new_idea","expression":"rank(close)"}\n', encoding="utf-8")

    assert main(["simulate", "--allow-mock", "--limit", "1", "--current-run"]) == 0
    assert (Path("research") / "logs" / "experiment_decisions.jsonl").exists()


def test_simulate_cli_gate_only_checks_the_candidates_the_limit_sends(settings, monkeypatch, capsys):
    monkeypatch.chdir(settings.candidate_file.parent.parent)
    settings.ensure_directories()
    notes = Path("research") / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "ok_hypothesis.md").write_text(HYPOTHESIS, encoding="utf-8")
    settings.candidate_file.write_text(
        '{"candidate_id":"A","family":"ok","expression":"rank(close)"}\n{"candidate_id":"B","family":"bad.name","expression":"rank(open)"}\n',
        encoding="utf-8",
    )

    assert main(["simulate", "--allow-mock", "--limit", "1", "--current-run"]) == 0


def test_skip_research_gate_lets_a_manual_run_through(settings, monkeypatch):
    monkeypatch.chdir(settings.candidate_file.parent.parent)
    settings.ensure_directories()
    assert main(["simulate", "--allow-mock", "--skip-research-gate", "--expression", "rank(close)", "--family", "manual", "--current-run"]) == 0
