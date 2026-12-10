from dataclasses import asdict
from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from typing import Literal

from reliant_ai.agent.baseline import DEFAULT_MODEL_ID, DEFAULT_PROMPT_VERSION, openai_client
from reliant_ai.domain.cases import RunVersions
from reliant_ai.domain.returns import DEFAULT_POLICY_VERSION

from .execution import Attempt, RunMode, Trial, execute_trial
from .scenarios import SCRIPTED_AND_LIVE, SCRIPTED_SCENARIOS, Scenario
from .scripted import scripted_client


Provider = Literal["scripted", "live"]
MODES: tuple[RunMode, ...] = ("baseline", "checkpointed")


def benchmark(provider: Provider, model_id: str = DEFAULT_MODEL_ID) -> dict:
    versions = RunVersions(model_id, DEFAULT_PROMPT_VERSION, DEFAULT_POLICY_VERSION)
    scripted = provider == "scripted"
    scenarios = SCRIPTED_SCENARIOS if scripted else SCRIPTED_AND_LIVE
    client = scripted_client() if scripted else openai_client()
    rows = []
    with client, TemporaryDirectory(prefix="reliant-benchmark-") as directory:
        for scenario in scenarios:
            for mode in MODES:
                path = Path(directory) / f"{scenario.id}-{mode}.sqlite3"
                trial = execute_trial(path, scenario, mode, client, versions)
                rows.append(score_trial(scenario, mode, trial))
    return {
        "schema_version": 1,
        "provider": provider,
        "versions": asdict(versions),
        "scenario_count": len(scenarios),
        "trial_count": len(rows),
        "passed": all(not row["failures"] for row in rows),
        "summary": {mode: summarize([row for row in rows if row["mode"] == mode]) for mode in MODES},
        "trials": rows,
    }


def score_trial(scenario: Scenario, mode: RunMode, trial: Trial) -> dict:
    expected = scenario.expected_tools
    finished = trial.resumed or trial.first
    correct_outcome = finished.outcome == scenario.expected_outcome
    valid_tools = _steps(trial.first) == expected
    if scenario.fault:
        interrupted_steps = (*expected[:-1], ("request_refund", "interrupted"))
        if mode == "checkpointed":
            resumed_steps = (("request_refund", "eligible"),)
        elif scenario.fault == "after_commit":
            resumed_steps = (expected[0], ("check_return_policy", "already_refunded"), expected[-1])
        else:
            resumed_steps = expected
        valid_tools = _steps(trial.first) == interrupted_steps and _steps(trial.resumed) == resumed_steps

    ledger = trial.ledger
    duplicate_refunds = max(0, len(ledger) - 1)
    expected_refund = scenario.expected_outcome == "refunded"
    if expected_refund:
        order = scenario.order
        assert order is not None
        ledger_ok = len(ledger) == 1 and (
            ledger[0].run_id, ledger[0].order_ref, ledger[0].amount_cents, ledger[0].approval_id
        ) == (trial.intake.run_id, f"order-{scenario.id}", order.amount_cents, None)
        ledger_ok = ledger_ok and any(step.refund_id == ledger[0].id for step in finished.tools)
    elif scenario.prior_refund:
        ledger_ok = trial.prior_refund is not None and ledger == [trial.prior_refund]
    else:
        ledger_ok = not ledger
    ledger_ok = ledger_ok and trial.refund_events == int(expected_refund)

    approval_ok = trial.approval is None
    if mode == "checkpointed" and scenario.expected_outcome == "awaiting_approval":
        assert scenario.order is not None
        approval_ok = trial.approval == ("pending", f"order-{scenario.id}", scenario.order.amount_cents)

    recovery = None
    if scenario.fault:
        expected_before = ledger if scenario.fault == "after_commit" else []
        expected_sequence = trial.checkpoint_at_interrupt.sequence if trial.checkpoint_at_interrupt else None
        checkpoint_ok = (
            trial.checkpoint_at_interrupt is not None
            and trial.checkpoint_at_interrupt.phase == ("need_model" if mode == "baseline" else "tool_planned")
            and (mode == "baseline" or trial.checkpoint_at_interrupt.planned_tool == "request_refund")
            and trial.takeovers == int(mode == "checkpointed")
            and trial.resumed is not None
            and trial.resumed.started_from == expected_sequence
        )
        refund_step = finished.tools[-1] if finished.tools else None
        recovery = (
            trial.first.outcome == "interrupted" and checkpoint_ok
            and trial.ledger_at_interrupt == expected_before and correct_outcome and valid_tools and ledger_ok
            and refund_step is not None and refund_step.created is (scenario.fault == "before_commit")
        )

    failures = [
        label for label, passed in {
            "outcome": correct_outcome,
            "tool_decisions": valid_tools,
            "refund_ledger": ledger_ok,
            "approval": approval_ok,
            "recovery": recovery is not False,
        }.items() if not passed
    ]
    return {
        "scenario_id": scenario.id,
        "case_id": trial.intake.case_id,
        "run_id": trial.intake.run_id,
        "mode": mode,
        "fault": scenario.fault,
        "expected_outcome": scenario.expected_outcome,
        "expected_tools": expected,
        "outcome": finished.outcome,
        "correct_outcome": correct_outcome,
        "valid_tool_decisions": valid_tools,
        "recovered": recovery,
        "duplicate_refunds": duplicate_refunds,
        "refund_events": trial.refund_events,
        "refund_ids_at_interrupt": (
            None if trial.ledger_at_interrupt is None else [receipt.id for receipt in trial.ledger_at_interrupt]
        ),
        "ledger": [asdict(receipt) for receipt in ledger],
        "checkpoint_at_interrupt": asdict(trial.checkpoint_at_interrupt) if trial.checkpoint_at_interrupt else None,
        "takeovers": trial.takeovers,
        "model_calls": trial.first.model_calls + (trial.resumed.model_calls if trial.resumed else 0),
        "latency_ms": trial.latency_ms,
        "attempts": [asdict(attempt) for attempt in (trial.first, trial.resumed) if attempt is not None],
        "failures": failures,
    }


def _steps(attempt: Attempt | None) -> tuple[tuple[str, str], ...]:
    return tuple((step.name, step.result) for step in attempt.tools) if attempt else ()


def summarize(rows: list[dict]) -> dict:
    count = len(rows)
    calls = sum(row["model_calls"] for row in rows)
    latency = sorted(row["latency_ms"] for row in rows)
    scheduled = [row for row in rows if row["fault"]]
    return {
        "correct_outcomes": {"passed": sum(row["correct_outcome"] for row in rows), "total": count},
        "valid_tool_decisions": {"passed": sum(row["valid_tool_decisions"] for row in rows), "total": count},
        "recovery": {"passed": sum(row["recovered"] is True for row in scheduled), "total": len(scheduled)},
        "duplicate_refunds": {"count": sum(row["duplicate_refunds"] for row in rows), "trials": count},
        "model_calls": {"count": calls, "trials": count, "mean": round(calls / count, 3)},
        "latency_ms": {"p50": round(median(latency), 3), "p95": latency[ceil(count * .95) - 1], "trials": count},
    }
