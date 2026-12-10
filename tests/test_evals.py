import json

import pytest

from reliant_ai.__main__ import main
from reliant_ai.agent.baseline import DEFAULT_MODEL_ID, DEFAULT_PROMPT_VERSION
from reliant_ai.domain.cases import RunVersions
from reliant_ai.domain.returns import DEFAULT_POLICY_VERSION, DecisionCode
from reliant_ai.evals import report
from reliant_ai.evals.execution import execute_trial
from reliant_ai.evals.scenarios import SCRIPTED_AND_LIVE, SCRIPTED_SCENARIOS
from reliant_ai.evals.scripted import scripted_client
from reliant_ai.storage import refunds


def test_scripted_suite_has_unique_scenarios_and_both_fault_boundaries():
    assert len({scenario.id for scenario in SCRIPTED_SCENARIOS}) == len(SCRIPTED_SCENARIOS) == 42
    assert len(SCRIPTED_AND_LIVE) == 30
    assert sum(scenario.fault == "before_commit" for scenario in SCRIPTED_SCENARIOS) == 6
    assert sum(scenario.fault == "after_commit" for scenario in SCRIPTED_SCENARIOS) == 6


@pytest.mark.parametrize("mode, resume_calls, resume_checkpoint", [("baseline", 4, 1), ("checkpointed", 1, 6)])
@pytest.mark.parametrize("point", ["before_commit", "after_commit"])
def test_interrupted_trial_reuses_the_case_and_keeps_one_receipt(tmp_path, mode, resume_calls, resume_checkpoint, point):
    scenario = next(item for item in SCRIPTED_SCENARIOS if item.id.startswith("refund-standard") and item.fault == point)
    versions = RunVersions(DEFAULT_MODEL_ID, DEFAULT_PROMPT_VERSION, DEFAULT_POLICY_VERSION)
    with scripted_client() as client:
        trial = execute_trial(tmp_path / "trial.sqlite3", scenario, mode, client, versions)
    score = report.score_trial(scenario, mode, trial)

    assert score["recovered"] and not score["failures"]
    assert score["model_calls"] == 3 + resume_calls
    assert trial.resumed.started_from == resume_checkpoint
    receipt, = trial.ledger
    assert receipt.run_id == trial.intake.run_id
    assert score["refund_events"] == 1 and score["duplicate_refunds"] == 0
    assert score["refund_ids_at_interrupt"] == ([receipt.id] if point == "after_commit" else [])


def test_cli_report_flags_a_policy_regression_and_returns_failure(tmp_path, monkeypatch):
    expired = next(scenario for scenario in SCRIPTED_SCENARIOS if scenario.id == "refund-day-31")
    monkeypatch.setattr(report, "SCRIPTED_SCENARIOS", (expired,))
    monkeypatch.setattr(refunds, "evaluate_return", lambda *args, **kwargs: DecisionCode.ELIGIBLE)
    output = tmp_path / "output" / "regression.json"

    assert main(["benchmark", "--output", str(output)]) == 1
    result = json.loads(output.read_text(encoding="utf-8"))

    assert result["provider"] == "scripted" and result["scenario_count"] == 1
    assert not result["passed"]
    assert {row["mode"] for row in result["trials"]} == {"baseline", "checkpointed"}
    for row in result["trials"]:
        assert row["expected_outcome"] == "referred" and row["outcome"] == "refunded"
        assert set(row["failures"]) == {"outcome", "tool_decisions", "refund_ledger"}
        assert len(row["ledger"]) == 1


def test_explicit_live_mode_writes_a_clean_only_report(tmp_path, monkeypatch):
    monkeypatch.setattr(report, "openai_client", scripted_client)
    monkeypatch.setattr(report, "SCRIPTED_AND_LIVE", SCRIPTED_AND_LIVE[:1])
    output = tmp_path / "live.json"

    assert main(["benchmark", "--provider", "live", "--output", str(output)]) == 0
    result = json.loads(output.read_text(encoding="utf-8"))

    assert result["provider"] == "live" and result["trial_count"] == 2
    assert all(row["fault"] is None and row["recovered"] is None for row in result["trials"])
    assert result["summary"]["baseline"]["recovery"] == {"passed": 0, "total": 0}
