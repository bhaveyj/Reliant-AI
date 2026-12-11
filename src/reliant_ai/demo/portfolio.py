from dataclasses import asdict, dataclass
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID

from reliant_ai.agent.baseline import DEFAULT_MODEL_ID, DEFAULT_PROMPT_VERSION
from reliant_ai.api.views import read_trace
from reliant_ai.domain.cases import CaseInput, CaseIntent, RunVersions
from reliant_ai.domain.returns import DEFAULT_POLICY_VERSION, RefundRecord
from reliant_ai.evals.scripted import scripted_client
from reliant_ai.storage import checkpoints
from reliant_ai.storage.checkpoints import WorkflowError
from reliant_ai.storage.database import connect_database, initialize_database
from reliant_ai.storage.demo import seed_demo_orders
from reliant_ai.storage.intake import submit_case
from reliant_ai.storage.refunds import list_refunds
from reliant_ai.workflow.worker import inspect_run, work_once

from .crash import WorkerTermination, terminate_refund_worker


ORDER_REF = "order-205"
AMOUNT_CENTS = 6500
DATABASE_FILENAME = "store.sqlite3"


@dataclass(frozen=True, slots=True)
class CrashState:
    status: str
    checkpoint: int
    phase: str
    planned_tool: str
    lease_version: int
    lease_until_ms: int
    ledger: list[RefundRecord]


@dataclass(frozen=True, slots=True)
class Takeover:
    pid: int
    blocked_before_expiry: bool
    clock_advanced_to_ms: int
    started_from_checkpoint: int
    lease_version: int
    recoveries: int


@dataclass(frozen=True, slots=True)
class FinalState:
    status: str
    outcome: str
    checkpoint: int
    refund_replayed: bool
    ledger: list[RefundRecord]


@dataclass(frozen=True, slots=True)
class PortfolioRun:
    case_id: str
    run_id: str
    order_ref: str
    crash: WorkerTermination
    at_crash: CrashState
    takeover: Takeover
    final: FinalState
    trace: list[dict[str, Any]]

    def report(self) -> dict:
        return {"schema_version": 1, "provider": "scripted", **asdict(self)}


def run_portfolio_demo(directory: Path) -> PortfolioRun:
    path = directory / DATABASE_FILENAME
    with path.open("xb"):
        pass
    initialize_database(path)
    with connect_database(path) as db:
        seed_demo_orders(db)
        intake = submit_case(
            db, actor_id="portfolio-operator", idempotency_key="crash-recovery",
            payload=CaseInput("customer-101", CaseIntent.REFUND_REQUEST, "Please refund my order.", ORDER_REF),
            versions=RunVersions(DEFAULT_MODEL_ID, DEFAULT_PROMPT_VERSION, DEFAULT_POLICY_VERSION),
        )

    run_id = intake.run_id
    crash = terminate_refund_worker(path, run_id, "after_commit")
    with connect_database(path) as db:
        stopped = inspect_run(db, run_id)
        saved = stopped.checkpoints[-1]
        before = list_refunds(db)
        expiry = stopped.lease_until_ms
        if (
            stopped.status != "running" or stopped.outcome is not None or stopped.recoveries != 0
            or expiry is None or saved.phase != "tool_planned" or saved.planned_tool != "request_refund"
            or len(before) != 1 or (before[0].run_id, before[0].order_ref, before[0].amount_cents)
            != (run_id, ORDER_REF, AMOUNT_CENTS)
        ):
            raise WorkflowError("The interrupted run did not leave a planned refund and exactly one committed receipt.")
        at_crash = CrashState(
            stopped.status, saved.sequence, saved.phase, saved.planned_tool, stopped.lease_version, expiry, before,
        )
        with patch.object(checkpoints, "current_time_ms", return_value=expiry - 1):
            blocked = work_once(db, run_id=run_id)
        if blocked is None or blocked.started_from is not None or blocked.steps != 0:
            raise WorkflowError("Another worker acquired the run before the active lease expired.")

    with connect_database(path) as db, scripted_client() as client, patch.object(
        checkpoints, "current_time_ms", return_value=expiry,
    ):
        resumed = work_once(db, run_id=run_id, client=client)
        ledger = list_refunds(db)
        trace = read_trace(db, UUID(intake.case_id), after=0, limit=25)
    if (
        resumed is None or resumed.started_from != saved.sequence
        or resumed.progress.lease_version != stopped.lease_version + 1 or resumed.progress.recoveries != 1
        or resumed.progress.status != "completed" or resumed.progress.outcome != "refunded"
        or resumed.progress.checkpoints[-1].phase != "done" or ledger != before
    ):
        raise WorkflowError("The replacement worker did not complete the saved case with its original receipt.")
    if trace is None or trace.next_after is not None:
        raise WorkflowError("The demo case did not produce a complete audit trace.")

    commits = [event for event in trace.items if event.kind == "refund.recorded"]
    takeovers = [event for event in trace.items if event.kind == "run.recovered"]
    replay = [
        event for event in trace.items
        if event.kind == "tool.completed" and event.details.get("tool") == "request_refund"
    ]
    receipt_id = ledger[0].id
    if (
        len(commits) != 1 or len(takeovers) != 1 or len(replay) != 1
        or not commits[0].sequence < takeovers[0].sequence < replay[0].sequence
        or takeovers[0].details.get("previous_lease_version") != stopped.lease_version
        or takeovers[0].details.get("lease_version") != resumed.progress.lease_version
        or commits[0].details.get("refund_id") != receipt_id
        or replay[0].details.get("refund_id") != receipt_id or replay[0].details.get("refund_replayed") is not True
    ):
        raise WorkflowError("The audit trace did not confirm one committed refund and one receipt replay after takeover.")

    return PortfolioRun(
        intake.case_id, run_id, ORDER_REF, crash, at_crash,
        Takeover(
            os.getpid(), True, expiry, resumed.started_from, resumed.progress.lease_version, resumed.progress.recoveries,
        ),
        FinalState("completed", "refunded", resumed.progress.checkpoints[-1].sequence, True, ledger),
        [event.model_dump(mode="json") for event in trace.items],
    )
