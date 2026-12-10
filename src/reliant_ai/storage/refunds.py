from dataclasses import dataclass
import sqlite3
from time import time_ns
from uuid import uuid4

from reliant_ai.domain.cases import CaseIntent
from reliant_ai.domain.returns import (
    DecisionCode,
    Order,
    RefundRecord,
    RefundResult,
    ReturnDecision,
    evaluate_return,
)

from .checkpoints import Claim, require_live_claim
from .database import write_transaction
from .events import append_run_event


@dataclass(frozen=True, slots=True)
class _RunContext:
    intent: str
    policy_version: str
    order: Order | None

    def decision(self, code: DecisionCode) -> ReturnDecision:
        return ReturnDecision(
            code=code,
            policy_version=self.policy_version,
            order_ref=self.order.order_ref if self.order else None,
            amount_cents=self.order.total_cents if self.order else None,
        )


def _load_context(connection: sqlite3.Connection, run_id: str) -> _RunContext:
    row = connection.execute(
        """
        SELECT s.intent, r.policy_version, o.order_ref, o.status AS order_status,
               o.delivered_at_ms, o.returnable, o.total_cents
        FROM runs AS r
        JOIN support_cases AS s ON s.id = r.case_id
        LEFT JOIN orders AS o ON o.order_ref = s.order_ref AND o.customer_ref = s.customer_ref
        WHERE r.id = ?
        """,
        (run_id,),
    ).fetchone()
    if row is None:
        raise ValueError("Unknown run ID.")

    order = None
    if row["order_ref"] is not None:
        order = Order(
            order_ref=row["order_ref"],
            status=row["order_status"],
            delivered_at_ms=row["delivered_at_ms"],
            returnable=bool(row["returnable"]),
            total_cents=row["total_cents"],
        )
    return _RunContext(row["intent"], row["policy_version"], order)


def _order_refund(connection: sqlite3.Connection, order_ref: str) -> RefundRecord | None:
    row = connection.execute(
        """
        SELECT id, operation_key, order_ref, run_id, amount_cents, created_at_ms, approval_id
        FROM refunds WHERE order_ref = ?
        """,
        (order_ref,),
    ).fetchone()
    return RefundRecord(**dict(row)) if row is not None else None


def lookup_order(connection: sqlite3.Connection, run_id: str) -> Order | None:
    return _load_context(connection, run_id).order


def check_return_policy(
    connection: sqlite3.Connection, run_id: str, *, now_ms: int | None = None
) -> ReturnDecision:
    context = _load_context(connection, run_id)
    if context.order and _order_refund(connection, context.order.order_ref) is not None:
        return context.decision(DecisionCode.ALREADY_REFUNDED)
    timestamp = time_ns() // 1_000_000 if now_ms is None else now_ms
    return context.decision(evaluate_return(context.order, policy_version=context.policy_version, now_ms=timestamp))


def request_refund(
    connection: sqlite3.Connection,
    run_id: str,
    *,
    now_ms: int | None = None,
    approval_id: str | None = None,
    claim: Claim | None = None,
) -> RefundResult:
    with write_transaction(connection):
        if claim is not None:
            require_live_claim(connection, run_id, claim)
        context = _load_context(connection, run_id)
        order = context.order
        if order is None:
            return RefundResult(context.decision(DecisionCode.ORDER_UNAVAILABLE))
        if context.intent != CaseIntent.REFUND_REQUEST:
            return RefundResult(context.decision(DecisionCode.REFUND_INTENT_REQUIRED))

        operation_key = f"refund:{run_id}:{order.order_ref}"
        existing = _order_refund(connection, order.order_ref)
        if existing is not None:
            if existing.operation_key == operation_key:
                return RefundResult(
                    ReturnDecision(
                        DecisionCode.ELIGIBLE, context.policy_version,
                        existing.order_ref, existing.amount_cents,
                    ),
                    refund=existing,
                )
            return RefundResult(context.decision(DecisionCode.ALREADY_REFUNDED))

        approval = connection.execute(
            "SELECT id, order_ref, amount_cents, status FROM approvals WHERE run_id = ?", (run_id,),
        ).fetchone()
        if approval is not None and approval["status"] == "denied":
            return RefundResult(context.decision(DecisionCode.APPROVAL_DENIED))
        if approval_id is not None:
            if approval is None or (approval["id"], approval["order_ref"], approval["amount_cents"]) != (
                approval_id, order.order_ref, order.total_cents,
            ):
                return RefundResult(context.decision(DecisionCode.APPROVAL_MISMATCH))
            if approval["status"] != "approved":
                return RefundResult(context.decision(DecisionCode.APPROVAL_REQUIRED))

        timestamp = time_ns() // 1_000_000 if now_ms is None else now_ms
        decision = context.decision(evaluate_return(order, policy_version=context.policy_version, now_ms=timestamp))
        if decision.code == DecisionCode.APPROVAL_REQUIRED and approval_id is not None:
            decision = context.decision(DecisionCode.ELIGIBLE)
        if decision.code == DecisionCode.ELIGIBLE and approval is not None and approval_id is None:
            decision = context.decision(DecisionCode.APPROVAL_REQUIRED)
        if decision.code != DecisionCode.ELIGIBLE:
            return RefundResult(decision)

        refund = RefundRecord(
            id=str(uuid4()),
            operation_key=operation_key,
            order_ref=order.order_ref,
            run_id=run_id,
            amount_cents=order.total_cents,
            created_at_ms=timestamp,
            approval_id=approval_id,
        )
        _record_refund(connection, refund)
        return RefundResult(decision, refund=refund, created=True)


def _record_refund(connection: sqlite3.Connection, refund: RefundRecord) -> None:
    connection.execute(
        """
        INSERT INTO refunds (id, operation_key, order_ref, run_id, amount_cents, created_at_ms, approval_id)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            refund.id, refund.operation_key, refund.order_ref, refund.run_id,
            refund.amount_cents, refund.created_at_ms, refund.approval_id,
        ),
    )
    details = {"refund_id": refund.id, "order_ref": refund.order_ref, "amount_cents": refund.amount_cents}
    if refund.approval_id is not None:
        details["approval_id"] = refund.approval_id
    append_run_event(
        connection,
        refund.run_id,
        kind="refund.recorded",
        actor_type="system",
        details=details,
        occurred_at_ms=refund.created_at_ms,
    )


def list_refunds(connection: sqlite3.Connection) -> list[RefundRecord]:
    rows = connection.execute(
        """
        SELECT id, operation_key, order_ref, run_id, amount_cents, created_at_ms, approval_id
        FROM refunds ORDER BY created_at_ms, id
        """,
    )
    return [RefundRecord(**dict(row)) for row in rows]
