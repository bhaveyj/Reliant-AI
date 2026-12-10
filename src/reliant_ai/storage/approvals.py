from dataclasses import dataclass, replace
import json
import sqlite3

from reliant_ai.domain.approvals import ApprovalNotFound, ApprovalReview, DecisionConflict, ReviewDecision, Reviewer

from .checkpoints import Checkpoint, WorkflowError, current_time_ms, insert_checkpoint
from .database import write_transaction
from .events import append_run_event


@dataclass(frozen=True, slots=True)
class DecisionResult:
    case_id: str
    run_id: str
    run_status: str
    approval: ApprovalReview
    recorded: bool


def record_decision(
    connection: sqlite3.Connection,
    *,
    case_id: str,
    approval_id: str,
    reviewer: Reviewer,
    decision: ReviewDecision,
    note: str | None = None,
) -> DecisionResult:
    decision = ReviewDecision(decision)
    if note is not None and len(note) > 1000:
        raise ValueError("A reviewer note must be at most 1000 characters.")
    normalized_note = (note or "").strip() or None
    status = "approved" if decision == ReviewDecision.APPROVE else "denied"

    with write_transaction(connection):
        row = connection.execute(
            """
            SELECT a.*, r.status AS run_status
            FROM approvals AS a JOIN runs AS r ON r.id = a.run_id
            WHERE a.id = ? AND r.case_id = ?
            """,
            (approval_id, case_id),
        ).fetchone()
        if row is None:
            raise ApprovalNotFound("Approval was not found for this case.")
        run_id = row["run_id"]
        approval = ApprovalReview(
            row["id"], row["order_ref"], row["amount_cents"], row["status"],
            row["requested_at_ms"], row["decided_at_ms"], row["decided_by"], row["decision_note"],
        )
        if approval.status != "pending":
            if (approval.status, approval.decided_by, approval.decision_note) != (
                status, reviewer.id, normalized_note,
            ):
                raise DecisionConflict("This approval already has a different reviewer decision.")
            return DecisionResult(case_id, run_id, row["run_status"], approval, recorded=False)
        if row["run_status"] != "awaiting_approval":
            raise WorkflowError("This run is not awaiting an approval decision.")

        checkpoint = connection.execute(
            """
            SELECT sequence, phase, snapshot_json FROM checkpoints
            WHERE run_id = ? ORDER BY sequence DESC LIMIT 1
            """,
            (run_id,),
        ).fetchone()
        if checkpoint is None or checkpoint["phase"] != "approval_pending":
            raise WorkflowError("The approval has no pending checkpoint.")
        snapshot = json.loads(checkpoint["snapshot_json"])
        if snapshot.get("approval_id") != approval_id:
            raise WorkflowError("The pending checkpoint belongs to a different approval.")

        now = current_time_ms()
        connection.execute(
            """
            UPDATE approvals SET status = ?, decided_at_ms = ?, decided_by = ?, decision_note = ?
            WHERE id = ?
            """,
            (status, now, reviewer.id, normalized_note, approval_id),
        )
        if decision == ReviewDecision.APPROVE:
            run_status, phase = "queued", "tool_planned"
            connection.execute(
                "UPDATE runs SET status = 'queued', available_at_ms = ?, updated_at_ms = ? WHERE id = ?",
                (now, now, run_id),
            )
        else:
            run_status, phase = "escalated", "done"
            snapshot["planned_tool"] = None
            connection.execute(
                """
                UPDATE runs SET status = 'escalated', outcome = 'referred',
                    resolution_code = 'approval_denied', reply = ?, updated_at_ms = ?, finished_at_ms = ?
                WHERE id = ?
                """,
                ("The refund was denied and the case was referred to support.", now, now, run_id),
            )

        next_checkpoint = Checkpoint(checkpoint["sequence"] + 1, phase, snapshot)
        insert_checkpoint(connection, run_id, next_checkpoint, now)
        append_run_event(
            connection, run_id, kind=f"approval.{status}", actor_type="operator", actor_id=reviewer.id,
            details={"approval_id": approval_id, "checkpoint": next_checkpoint.sequence},
            occurred_at_ms=now,
        )
        if decision == ReviewDecision.DENY:
            append_run_event(
                connection, run_id, kind="case.escalated", actor_type="operator", actor_id=reviewer.id,
                details={"reason": "approval_denied", "approval_id": approval_id},
                occurred_at_ms=now,
            )

    updated = replace(approval, status=status, decided_at_ms=now, decided_by=reviewer.id, decision_note=normalized_note)
    return DecisionResult(case_id, run_id, run_status, updated, recorded=True)
