from dataclasses import dataclass
import json
import sqlite3
from time import time_ns
from typing import Any
from uuid import uuid4

from reliant_ai.domain.approvals import ApprovalProposal
from reliant_ai.domain.returns import refund_reply

from .database import write_transaction
from .events import append_run_event


LEASE_MS = 120_000
LIVE_CLAIM = "id = ? AND status = 'running' AND lease_owner = ? AND lease_version = ? AND lease_until_ms > ?"


class WorkflowError(RuntimeError):
    """The run cannot make progress in its current stored state."""


class LeaseLost(WorkflowError):
    """The worker no longer has a live claim on the run."""


@dataclass(frozen=True, slots=True)
class Claim:
    run_id: str
    owner: str
    version: int


@dataclass(frozen=True, slots=True)
class Checkpoint:
    sequence: int
    phase: str
    snapshot: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Resolution:
    status: str
    outcome: str
    code: str
    reply: str


def current_time_ms() -> int:
    return time_ns() // 1_000_000


def claim_ready_run(
    connection: sqlite3.Connection, run_id: str | None
) -> tuple[Claim, Checkpoint] | None:
    with write_transaction(connection):
        now = current_time_ms()
        row = connection.execute(
            """
            SELECT r.id, r.status, r.lease_version, c.sequence, c.phase, c.snapshot_json
            FROM runs AS r
            LEFT JOIN checkpoints AS c ON c.run_id = r.id AND c.sequence = (
                SELECT max(sequence) FROM checkpoints WHERE run_id = r.id
            )
            WHERE (
                (r.status = 'queued' AND r.available_at_ms <= ?)
                OR (r.status = 'running' AND r.lease_until_ms <= ?)
            ) AND (? IS NULL OR r.id = ?)
            ORDER BY CASE WHEN r.status = 'running' THEN r.lease_until_ms ELSE r.available_at_ms END, r.id LIMIT 1
            """,
            (now, now, run_id, run_id),
        ).fetchone()
        if row is None:
            return None
        if row["sequence"] is None:
            raise WorkflowError("The runnable case has no checkpoint.")
        checkpoint = Checkpoint(row["sequence"], row["phase"], json.loads(row["snapshot_json"]))
        claim = Claim(row["id"], str(uuid4()), row["lease_version"] + 1)
        recovered = row["status"] == "running"
        connection.execute(
            """
            UPDATE runs SET status = 'running', lease_owner = ?, lease_until_ms = ?,
                            lease_version = ?, updated_at_ms = ?, recoveries = recoveries + ?
            WHERE id = ?
            """,
            (claim.owner, now + LEASE_MS, claim.version, now, int(recovered), claim.run_id),
        )
        if recovered:
            kind = "run.recovered"
            details = {"previous_lease_version": row["lease_version"]}
        else:
            kind = "run.claimed" if claim.version == 1 else "run.resumed"
            details = {}
        _record_worker_event(connection, claim, checkpoint, kind, details, now)
        return claim, checkpoint


def require_live_claim(connection: sqlite3.Connection, run_id: str, claim: Claim) -> None:
    """Check worker ownership inside the transaction that writes the side effect."""
    if claim.run_id != run_id or connection.execute(
        f"SELECT 1 FROM runs WHERE {LIVE_CLAIM}", _claim_parameters(claim, current_time_ms()),
    ).fetchone() is None:
        raise LeaseLost("The worker no longer owns a live lease on this run.")


def _claim_parameters(claim: Claim, now: int) -> tuple[str, str, int, int]:
    return claim.run_id, claim.owner, claim.version, now


def save_step(
    connection: sqlite3.Connection,
    claim: Claim,
    checkpoint: Checkpoint,
    *,
    kind: str,
    details: dict[str, Any],
    resolution: Resolution | None = None,
    retry_at_ms: int | None = None,
    proposal: ApprovalProposal | None = None,
) -> None:
    with write_transaction(connection):
        now = current_time_ms()
        if resolution is not None and resolution.status in ("failed", "escalated"):
            # A refund may have committed while the worker was between checkpoints.
            refund = connection.execute(
                "SELECT id, order_ref, amount_cents FROM refunds WHERE run_id = ?", (claim.run_id,),
            ).fetchone()
            if refund is not None:
                resolution = Resolution(
                    "completed", "refunded", "refunded", refund_reply(refund["order_ref"], refund["amount_cents"]),
                )
                kind = "run.finished"
                details = {**details, "outcome": "refunded", "reconciled_refund_id": refund["id"]}
        if resolution is not None:
            status = resolution.status
        elif proposal is not None:
            status = "awaiting_approval"
        else:
            status = "queued" if retry_at_ms is not None else "running"
        _update_owned_run(connection, claim, status, now, retry_at_ms, resolution)
        if proposal is not None:
            connection.execute(
                """
                INSERT INTO approvals (id, run_id, order_ref, amount_cents, status, requested_at_ms)
                VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (proposal.id, claim.run_id, proposal.order_ref, proposal.amount_cents, now),
            )
        insert_checkpoint(connection, claim.run_id, checkpoint, now)
        _record_worker_event(connection, claim, checkpoint, kind, details, now)


def insert_checkpoint(
    connection: sqlite3.Connection, run_id: str, checkpoint: Checkpoint, now: int
) -> None:
    connection.execute(
        """
        INSERT INTO checkpoints (run_id, sequence, phase, snapshot_json, created_at_ms)
        VALUES (?, ?, ?, ?, ?)
        """,
        (run_id, checkpoint.sequence, checkpoint.phase, json.dumps(checkpoint.snapshot), now),
    )


def pause_run(connection: sqlite3.Connection, claim: Claim, checkpoint: Checkpoint) -> None:
    with write_transaction(connection):
        now = current_time_ms()
        _update_owned_run(connection, claim, "queued", now, None, None)
        _record_worker_event(connection, claim, checkpoint, "run.paused", {}, now)


def _update_owned_run(
    connection: sqlite3.Connection,
    claim: Claim,
    status: str,
    now: int,
    retry_at_ms: int | None,
    resolution: Resolution | None,
) -> None:
    active = status == "running"
    result = connection.execute(
        f"""
        UPDATE runs SET status = ?, available_at_ms = ?, updated_at_ms = ?,
                        lease_owner = ?, lease_until_ms = ?, finished_at_ms = ?,
                        outcome = ?, resolution_code = ?, reply = ?
        WHERE {LIVE_CLAIM}
        """,
        (
            status, now if retry_at_ms is None else retry_at_ms, now,
            claim.owner if active else None, now + LEASE_MS if active else None,
            now if resolution else None, resolution.outcome if resolution else None,
            resolution.code if resolution else None, resolution.reply if resolution else None,
            *_claim_parameters(claim, now),
        ),
    )
    if result.rowcount != 1:
        raise LeaseLost("The worker no longer owns a live lease on this run.")


def _record_worker_event(
    connection: sqlite3.Connection,
    claim: Claim,
    checkpoint: Checkpoint,
    kind: str,
    details: dict[str, Any],
    now: int,
) -> None:
    append_run_event(
        connection, claim.run_id, kind=kind, actor_type="worker", actor_id=claim.owner,
        details={"checkpoint": checkpoint.sequence, "phase": checkpoint.phase, "lease_version": claim.version, **details},
        occurred_at_ms=now,
    )
