from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
import sqlite3
from time import perf_counter_ns
from typing import Literal
from unittest.mock import patch

from openai import OpenAI

from reliant_ai.agent import baseline
from reliant_ai.domain.cases import CaseInput, CaseIntent, IntakeResult, RunVersions
from reliant_ai.domain.returns import DAY_MS, RefundRecord
from reliant_ai.storage import checkpoints, refunds
from reliant_ai.storage.database import connect_database, initialize_database
from reliant_ai.storage.intake import submit_case
from reliant_ai.workflow import worker

from .scenarios import Fault, Scenario


RunMode = Literal["baseline", "checkpointed"]
CUSTOMER = "benchmark-customer"
OPERATOR = "benchmark-operator"
# Fixed so both run modes see identical delivery timestamps and policy boundaries.
POLICY_TIME_MS = 1_767_225_600_000


class _Interrupted(RuntimeError):
    """The benchmark injected a stop at the configured refund boundary."""


@dataclass(frozen=True, slots=True)
class ToolStep:
    name: str
    result: str
    refund_id: str | None = None
    created: bool | None = None


@dataclass(frozen=True, slots=True)
class Attempt:
    outcome: str
    model_calls: int
    tools: list[ToolStep]
    started_from: int | None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class Trial:
    intake: IntakeResult
    first: Attempt
    resumed: Attempt | None
    checkpoint_at_interrupt: worker.CheckpointSummary | None
    ledger_at_interrupt: list[RefundRecord] | None
    prior_refund: RefundRecord | None
    ledger: list[RefundRecord]
    refund_events: int
    takeovers: int
    approval: tuple[str, str, int] | None
    latency_ms: float


def execute_trial(
    path: Path, scenario: Scenario, mode: RunMode, client: OpenAI, versions: RunVersions,
) -> Trial:
    initialize_database(path)
    order_ref = f"order-{scenario.id}"
    payload = CaseInput(CUSTOMER, scenario.intent, scenario.message, order_ref if scenario.has_order_ref else None)
    intake_case = partial(
        submit_case, actor_id=OPERATOR, idempotency_key=scenario.id, payload=payload, versions=versions,
    )
    with patch.object(refunds, "time_ns", return_value=POLICY_TIME_MS * 1_000_000):
        with connect_database(path) as connection:
            prior = _seed_fixture(connection, scenario, versions, order_ref)
            intake = intake_case(connection)
        return _execute(path, intake, intake_case, mode, client, scenario.fault, prior)


def _seed_fixture(
    connection: sqlite3.Connection, scenario: Scenario, versions: RunVersions, order_ref: str,
) -> RefundRecord | None:
    order = scenario.order
    if order is not None:
        delivered_at = POLICY_TIME_MS - order.age_days * DAY_MS if order.status == "delivered" else None
        connection.execute(
            """
            INSERT INTO orders (order_ref, customer_ref, status, delivered_at_ms, returnable, total_cents)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                order_ref, CUSTOMER if order.belongs_to_customer else "other-customer", order.status,
                delivered_at, int(order.returnable), order.amount_cents,
            ),
        )
    if not scenario.prior_refund:
        return None
    previous = submit_case(
        connection, actor_id=OPERATOR, idempotency_key="seed-prior-refund", versions=versions,
        payload=CaseInput(CUSTOMER, CaseIntent.REFUND_REQUEST, "Earlier return request.", order_ref),
    )
    result = refunds.request_refund(connection, previous.run_id)
    if result.refund is None:
        raise ValueError(f"Could not create the prior refund for {scenario.id}.")
    return result.refund


def _execute(
    path: Path, intake: IntakeResult, intake_case: Callable[[sqlite3.Connection], IntakeResult],
    mode: RunMode, client: OpenAI, fault: Fault | None, prior: RefundRecord | None,
) -> Trial:
    run_id = intake.run_id
    start = perf_counter_ns()
    with connect_database(path) as connection, _refund_fault(run_id, fault):
        first = _attempt(connection, run_id, mode, client)

    checkpoint_at_interrupt = None
    ledger_at_interrupt = None
    resumed = None
    with connect_database(path) as connection:
        if first.outcome == "interrupted":
            stopped = worker.inspect_run(connection, run_id)
            checkpoint_at_interrupt = stopped.checkpoints[-1]
            ledger_at_interrupt = refunds.list_refunds(connection)
            if mode == "baseline":
                replay = intake_case(connection)
                if replay.created or (replay.case_id, replay.run_id) != (intake.case_id, run_id):
                    raise ValueError("Baseline replay changed the logical case identity.")
                resumed = _attempt(connection, run_id, mode, client)
            elif stopped.lease_until_ms is not None:
                real_clock = checkpoints.current_time_ms
                lease_until = stopped.lease_until_ms
                with patch.object(checkpoints, "current_time_ms", side_effect=lambda: max(
                    real_clock(), lease_until,
                )):
                    resumed = _attempt(connection, run_id, mode, client)
        latency_ms = (perf_counter_ns() - start) / 1_000_000
        ledger = refunds.list_refunds(connection)
        inspection = worker.inspect_run(connection, run_id)
        refund_events = connection.execute(
            "SELECT count(*) FROM run_events WHERE run_id = ? AND kind = 'refund.recorded'", (run_id,),
        ).fetchone()[0]
    proposal = inspection.approval
    return Trial(
        intake, first, resumed, checkpoint_at_interrupt, ledger_at_interrupt, prior, ledger, refund_events,
        inspection.recoveries, (proposal.status, proposal.order_ref, proposal.amount_cents) if proposal else None,
        round(latency_ms, 3),
    )


@contextmanager
def _refund_fault(run_id: str, point: Fault | None) -> Iterator[None]:
    if point is None:
        yield
        return
    transaction = refunds.write_transaction
    release = worker.pause_run
    injected = False

    def interrupt() -> None:
        nonlocal injected
        injected = True
        raise _Interrupted(point)

    @contextmanager
    def inject(connection: sqlite3.Connection) -> Iterator[None]:
        with transaction(connection):
            yield
            wrote_refund = connection.execute("SELECT 1 FROM refunds WHERE run_id = ?", (run_id,)).fetchone()
            if wrote_refund and point == "before_commit":
                interrupt()
        if wrote_refund and point == "after_commit":
            interrupt()

    def pause_unless_interrupted(connection, claim, checkpoint):
        if not injected:
            release(connection, claim, checkpoint)

    # An interrupted worker leaves its lease behind, as a terminated process would.
    with patch.object(refunds, "write_transaction", new=inject), patch.object(
        worker, "pause_run", new=pause_unless_interrupted,
    ):
        yield


def _attempt(connection: sqlite3.Connection, run_id: str, mode: RunMode, client: OpenAI) -> Attempt:
    tools: list[ToolStep] = []
    execute = baseline.execute_tool

    def observe(database, case_run_id, name, arguments, *, claim=None):
        try:
            output = execute(database, case_run_id, name, arguments, claim=claim)
        except _Interrupted:
            tools.append(ToolStep(name, "interrupted"))
            raise
        decision = output.get("decision", output)
        result = decision.get("code") or output.get("status") or output.get("error") or "unknown_result"
        refund = output.get("refund")
        tools.append(ToolStep(name, result, refund["id"] if refund else None, output.get("created")))
        return output

    started_from = None
    error = None
    with patch.object(baseline, "execute_tool", new=observe), patch.object(
        client.responses, "create", wraps=client.responses.create,
    ) as model:
        try:
            if mode == "baseline":
                started_from = 1
                result = baseline.run_case(connection, run_id, client)
                outcome = {
                    "needs_review": "referred", "approval_required": "awaiting_approval",
                }.get(result.outcome, result.outcome)
            else:
                work = worker.work_once(connection, run_id=run_id, client=client)
                assert work is not None
                started_from = work.started_from
                outcome = work.progress.outcome or work.progress.status
                if work.progress.status == "failed":
                    error = work.progress.resolution_code
        except _Interrupted:
            outcome = "interrupted"
        except baseline.AgentError as exception:
            outcome = "system_error"
            error = str(exception)
    return Attempt(outcome, model.call_count, tools, started_from, error)
