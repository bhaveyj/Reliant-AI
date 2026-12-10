from dataclasses import dataclass
import json
import sqlite3
from time import time_ns
from typing import Any
from uuid import uuid4

from reliant_ai.domain.approvals import ApprovalProposal

from .database import write_transaction
from .events import append_run_event


LEASE_MS = 120_000


class WorkflowError(RuntimeError):
    """The run cannot make progress in its current stored state."""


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
            SELECT r.id, r.lease_version, c.sequence, c.phase, c.snapshot_json
            FROM runs AS r
            LEFT JOIN checkpoints AS c ON c.run_id = r.id AND c.sequence = (
                SELECT max(sequence) FROM checkpoints WHERE run_id = r.id
            )
            WHERE r.status = 'queued' AND r.available_at_ms <= ? AND (? IS NULL OR r.id = ?)
            ORDER BY r.available_at_ms, r.id LIMIT 1
            """,
            (now, run_id, run_id),
        ).fetchone()
        if row is None:
            return None
        if row["sequence"] is None:
            raise WorkflowError("The queued run has no checkpoint.")
        checkpoint = Checkpoint(row["sequence"], row["phase"], json.loads(row["snapshot_json"]))
        claim = Claim(row["id"], str(uuid4()), row["lease_version"] + 1)
        connection.execute(
            """
            UPDATE runs SET status = 'running', lease_owner = ?, lease_until_ms = ?,
                            lease_version = ?, updated_at_ms = ?
            WHERE id = ?
            """,
            (claim.owner, now + LEASE_MS, claim.version, now, claim.run_id),
        )
        _record_worker_event(
            connection, claim, checkpoint,
            "run.claimed" if claim.version == 1 else "run.resumed", {}, now,
        )
        return claim, checkpoint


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
        """
        UPDATE runs SET status = ?, available_at_ms = ?, updated_at_ms = ?,
                        lease_owner = ?, lease_until_ms = ?, finished_at_ms = ?,
                        outcome = ?, resolution_code = ?, reply = ?
        WHERE id = ? AND status = 'running' AND lease_owner = ? AND lease_version = ?
        """,
        (
            status, now if retry_at_ms is None else retry_at_ms, now,
            claim.owner if active else None, now + LEASE_MS if active else None,
            now if resolution else None, resolution.outcome if resolution else None,
            resolution.code if resolution else None, resolution.reply if resolution else None,
            claim.run_id, claim.owner, claim.version,
        ),
    )
    if result.rowcount != 1:
        raise WorkflowError("The worker no longer owns this run.")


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
        details={"checkpoint": checkpoint.sequence, "phase": checkpoint.phase, **details},
        occurred_at_ms=now,
    )
