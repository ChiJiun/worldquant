import csv
import json
from pathlib import Path

import pytest

from app.api import MockBrainClient
from app.cli import main
from app.models import SimulationHandle
from app.robustness import find_recorded_alpha, latest_robustness_verdicts, robustness_variants, run_robustness_check
from app.selection import run_selection_pipeline


class SettingsAwareMock(MockBrainClient):
    """Mock whose Sharpe depends on the universe override; ``("testPeriod", ...)`` sets the test-period Sharpe."""

    def __init__(self, sharpe_by_setting):
        super().__init__()
        self.sharpe_by_setting = sharpe_by_setting
        self.submitted = []

    def simulate(self, candidate):
        handle = super().simulate(candidate)
        override = candidate.metadata.get("simulation_settings", {})
        self.submitted.append(override)
        for key, value in override.items():
            if (key, value) in self.sharpe_by_setting and key == "testPeriod":
                self.results[handle.simulation_id].raw["test"]["sharpe"] = self.sharpe_by_setting[(key, value)]
            elif (key, value) in self.sharpe_by_setting:
                self.results[handle.simulation_id].sharpe = self.sharpe_by_setting[(key, value)]
        # Distinct ids per variant: the base mock keys results by expression only.
        new_id = f"{handle.simulation_id}-{len(self.submitted)}"
        self.results[new_id] = self.results[handle.simulation_id]
        return SimulationHandle(simulation_id=new_id, submitted_at=handle.submitted_at, metadata=handle.metadata)

    def poll(self, simulation_id):
        return {"status": "complete", "alpha": simulation_id}


def _write_decision(research_dir: Path, **overrides):
    row = {
        "recorded_at": "2026-12-20T00:00:00Z",
        "candidate_id": "EPS_4",
        "family": "eps_yield",
        "expression": "rank(est_eps / close)",
        "result_id": "alphaEPS4",
        "source": "live",
        "metrics": {"sharpe": 2.0, "fitness": 1.2, "alpha_id": "alphaEPS4"},
        "metadata": {"simulation_settings": {"decay": 5}},
    }
    row.update(overrides)
    path = research_dir / "logs" / "experiment_decisions.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def test_variants_change_universe_and_hold_out_the_recent_years():
    names = robustness_variants({"universe": "TOP3000", "neutralization": "INDUSTRY"})
    assert [v["settings"] for v in names] == [{"universe": "TOP1000"}, {"testPeriod": "P2Y"}]
    assert names[1]["stats"] == "test"
    flipped = robustness_variants({"universe": "TOP1000", "neutralization": "SECTOR"})
    assert [v["settings"] for v in flipped] == [{"universe": "TOP3000"}, {"testPeriod": "P2Y"}]


def test_robustness_passes_when_every_variant_keeps_most_of_the_sharpe(settings):
    _write_decision(settings.research_dir)
    client = SettingsAwareMock({("universe", "TOP1000"): 1.6, ("testPeriod", "P2Y"): 1.5})

    report = run_robustness_check(settings, client, "EPS_4")

    assert report["verdict"] == "pass"
    assert [v["sharpe_ratio"] for v in report["variants"]] == [0.8, 0.75]
    # The candidate's own settings carry over; only the tested setting changes.
    assert client.submitted == [{"decay": 5, "universe": "TOP1000"}, {"decay": 5, "testPeriod": "P2Y"}]
    saved = json.loads((settings.research_dir / "logs" / "robustness_reports.jsonl").read_text(encoding="utf-8"))
    assert saved["alpha_id"] == "alphaEPS4" and saved["source"] == "mock"
    decisions = (settings.research_dir / "logs" / "experiment_decisions.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(decisions) == 1  # variant runs are not research rounds


def test_robustness_fails_when_one_variant_loses_too_much(settings):
    _write_decision(settings.research_dir)
    client = SettingsAwareMock({("universe", "TOP1000"): 0.9, ("testPeriod", "P2Y"): 1.9})
    assert run_robustness_check(settings, client, "EPS_4")["verdict"] == "fail"


def test_a_variant_brain_rejects_fails_the_check(settings):
    _write_decision(settings.research_dir)

    class Rejecting(SettingsAwareMock):
        def poll(self, simulation_id):
            return {"status": "error", "message": "bad universe"}

    report = run_robustness_check(settings, Rejecting({}), "EPS_4")
    assert report["verdict"] == "fail"
    assert report["variants"][0]["error_type"] == "SimulationRejected"


def test_a_variant_without_a_brain_verdict_makes_the_report_incomplete(settings):
    _write_decision(settings.research_dir)

    class Flaky(SettingsAwareMock):
        def poll(self, simulation_id):
            raise TimeoutError("poll timed out")

    report = run_robustness_check(settings, Flaky({}), "EPS_4")
    assert report["verdict"] == "incomplete"
    assert report["variants"][0]["rejected_by_brain"] is False



def test_robustness_fails_when_the_recent_years_lose_too_much(settings):
    _write_decision(settings.research_dir)
    client = SettingsAwareMock({("universe", "TOP1000"): 1.9, ("testPeriod", "P2Y"): 0.9})
    report = run_robustness_check(settings, client, "EPS_4")
    assert report["verdict"] == "fail"
    assert report["variants"][1]["name"] == "recent_years" and report["variants"][1]["sharpe_ratio"] == 0.45


def test_the_recent_years_variant_has_a_lower_bar_than_the_universe_variant(settings):
    _write_decision(settings.research_dir)
    client = SettingsAwareMock({("universe", "TOP1000"): 1.9, ("testPeriod", "P2Y"): 1.0})
    report = run_robustness_check(settings, client, "EPS_4")
    assert report["verdict"] == "pass"  # 0.5 of the base Sharpe is enough for the recent years
    assert [v["min_ratio"] for v in report["variants"]] == [0.7, 0.5]
    # ... but not for another universe.
    _write_decision(settings.research_dir)
    client = SettingsAwareMock({("universe", "TOP1000"): 1.2, ("testPeriod", "P2Y"): 1.9})
    assert run_robustness_check(settings, client, "EPS_4")["verdict"] == "fail"


def test_a_recent_years_variant_without_a_test_block_makes_the_report_incomplete(settings):
    _write_decision(settings.research_dir)

    class NoTestBlock(SettingsAwareMock):
        def fetch_result(self, result_id):
            metrics = super().fetch_result(result_id)
            metrics.raw.pop("test", None)
            return metrics

    report = run_robustness_check(settings, NoTestBlock({("universe", "TOP1000"): 1.9}), "EPS_4")
    assert report["verdict"] == "incomplete"
    assert report["variants"][1]["error_type"] == "RuntimeError" and report["variants"][1]["rejected_by_brain"] is False


def test_the_recent_years_variant_is_judged_on_the_test_block(settings):
    _write_decision(settings.research_dir)
    client = SettingsAwareMock({("testPeriod", "P2Y"): 1.6})
    report = run_robustness_check(settings, client, "EPS_4")
    recent = report["variants"][1]
    assert recent["sharpe"] == 1.6 and recent["sharpe_ratio"] == 0.8
    assert recent["period_start"] == "mock"


def test_test_period_reaches_the_simulation_payload_under_either_spelling():
    from app.api.clients import _candidate_settings_override

    assert _candidate_settings_override({"simulation_settings": {"test_period": "P2Y"}}) == {"testPeriod": "P2Y"}
    assert _candidate_settings_override({"simulation_settings": {"testPeriod": "P2Y"}}) == {"testPeriod": "P2Y"}


def test_an_incomplete_report_does_not_lift_an_earlier_fail(tmp_path):
    research, outputs = tmp_path / "research", tmp_path / "outputs"
    _write_passed(research, "alphaEPS4")
    _report(research, "fail")
    _report(research, "incomplete")
    run_selection_pipeline(research, outputs)
    assert _queue_ids(outputs) == []


def test_an_incomplete_live_report_blocks_nothing(tmp_path):
    research, outputs = tmp_path / "research", tmp_path / "outputs"
    _write_passed(research, "alphaEPS4")
    _report(research, "incomplete")
    run_selection_pipeline(research, outputs)
    assert _queue_ids(outputs) == ["alphaEPS4"]


def test_baseline_settings_come_from_the_brain_result_when_recorded(settings):
    raw = {"settings": {"universe": "TOP1000", "neutralization": "SECTOR", "decay": 10}}
    _write_decision(settings.research_dir, metrics={"sharpe": 2.0, "alpha_id": "alphaEPS4", "raw": raw}, metadata={})
    client = SettingsAwareMock({})

    report = run_robustness_check(settings, client, "EPS_4")

    assert report["base_settings"] == {"universe": "TOP1000", "neutralization": "SECTOR"}
    assert report["base_settings_from"] == "brain_result"
    assert client.submitted == [
        {"universe": "TOP3000", "neutralization": "SECTOR", "decay": 10},
        {"universe": "TOP1000", "neutralization": "SECTOR", "decay": 10, "testPeriod": "P2Y"},
    ]


def test_find_recorded_alpha_skips_mock_and_metricless_rows_and_honours_result_id(settings):
    _write_decision(settings.research_dir, result_id="first", metrics={"sharpe": 1.0})
    _write_decision(settings.research_dir, result_id="second", metrics={"sharpe": 1.5})
    _write_decision(settings.research_dir, result_id="mocked", source="mock")
    _write_decision(settings.research_dir, result_id="error", metrics={})

    assert find_recorded_alpha(settings.research_dir, "EPS_4")["result_id"] == "second"
    assert find_recorded_alpha(settings.research_dir, "EPS_4", "first")["result_id"] == "first"
    with pytest.raises(KeyError):
        find_recorded_alpha(settings.research_dir, "OTHER")


def _write_passed(research_dir: Path, alpha_id: str):
    path = research_dir / "logs" / "passed_alphas.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "recorded_at,candidate_id,family,expression,result_id,sharpe,fitness,returns,drawdown,turnover,decision\n"
        f'2026-12-20T00:00:00Z,EPS_4,eps_yield,"rank(est_eps / close)",{alpha_id},2.0,1.2,0.1,0.05,0.2,validate_best_candidate\n',
        encoding="utf-8",
    )


def _report(research_dir: Path, verdict: str, source="live"):
    path = research_dir / "logs" / "robustness_reports.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"alpha_id": "alphaEPS4", "result_id": "alphaEPS4", "verdict": verdict, "source": source, "variants": [{"name": "universe", "sharpe_ratio": 0.4}]}) + "\n")


def _queue_ids(output_dir: Path):
    with (output_dir / "submit_queue.csv").open(encoding="utf-8", newline="") as handle:
        return [row["alpha_id"] for row in csv.DictReader(handle)]


def test_select_alphas_rejects_an_alpha_whose_latest_robustness_check_failed(tmp_path):
    research, outputs = tmp_path / "research", tmp_path / "outputs"
    _write_passed(research, "alphaEPS4")
    _report(research, "pass")
    _report(research, "fail")

    run_selection_pipeline(research, outputs, finalize=True)

    assert _queue_ids(outputs) == []
    rejected = (outputs / "rejected_high_corr_alphas.csv").read_text(encoding="utf-8")
    assert "robustness_failed:universe=0.4" in rejected
    final = json.loads((research / "state" / "latest_final_selection_report.json").read_text(encoding="utf-8"))
    assert [row["alpha_id"] for row in final["blocked_best_candidates"]] == ["alphaEPS4"]
    recommendations = (outputs / "final_alpha_recommendations.md").read_text(encoding="utf-8")
    assert "rejected_robustness" in recommendations and "robustness_failed:universe=0.4" in recommendations


def test_select_alphas_keeps_alphas_without_a_report_or_with_a_newer_pass_or_only_mock_fails(tmp_path):
    research, outputs = tmp_path / "research", tmp_path / "outputs"
    _write_passed(research, "alphaEPS4")
    run_selection_pipeline(research, outputs)
    assert _queue_ids(outputs) == ["alphaEPS4"]

    _report(research, "fail", source="mock")
    run_selection_pipeline(research, outputs)
    assert _queue_ids(outputs) == ["alphaEPS4"]

    _report(research, "fail")
    _report(research, "pass")
    assert latest_robustness_verdicts(research)["alphaEPS4"]["verdict"] == "pass"
    run_selection_pipeline(research, outputs)
    assert _queue_ids(outputs) == ["alphaEPS4"]


def test_robustness_check_cli_refuses_the_mock_client_without_allow_mock(settings, monkeypatch, capsys):
    monkeypatch.chdir(settings.candidate_file.parent.parent)
    with pytest.raises(SystemExit) as exc_info:
        main(["robustness-check", "--candidate-id", "EPS_4"])
    assert exc_info.value.code == 2
    assert "needs a live BRAIN client" in capsys.readouterr().err


def test_robustness_check_cli_smoke_run_on_mock_rows(settings, monkeypatch, capsys):
    monkeypatch.chdir(settings.candidate_file.parent.parent)
    settings.ensure_directories()
    assert main(["simulate", "--allow-mock", "--skip-research-gate", "--expression", "rank(close)", "--candidate-id", "C1", "--current-run"]) == 0
    capsys.readouterr()

    assert main(["robustness-check", "--candidate-id", "C1", "--allow-mock"]) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["source"] == "mock" and report["verdict"] == "pass"


def test_robustness_check_cli_reports_an_unknown_candidate(settings, monkeypatch, capsys):
    monkeypatch.chdir(settings.candidate_file.parent.parent)
    assert main(["robustness-check", "--candidate-id", "NOPE", "--allow-mock"]) == 1
    assert "no decision row with a Sharpe for NOPE" in capsys.readouterr().err
