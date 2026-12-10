import json
import sqlite3
from time import time_ns
from uuid import uuid4

from reliant_ai.domain.cases import (
    INTAKE_KEY,
    CaseInput,
    IdempotencyConflict,
    IntakeResult,
    RunVersions,
)

from .database import write_transaction


def submit_case(
    connection: sqlite3.Connection,
    *,
    actor_id: str,
    idempotency_key: str,
    payload: CaseInput,
    versions: RunVersions,
) -> IntakeResult:
    if not actor_id.strip():
        raise ValueError("actor_id must identify an operator.")
    if not INTAKE_KEY.fullmatch(idempotency_key):
        raise ValueError("idempotency key must contain 1–128 letters, digits, dots, underscores, or hyphens.")

    request = payload.normalized()
    fingerprint = request.fingerprint()
    with write_transaction(connection):
        existing = connection.execute(
            """
            SELECT support_cases.id AS case_id, intake_hash, created_at_ms,
                   runs.id AS run_id, runs.status
            FROM support_cases
            JOIN runs ON runs.case_id = support_cases.id
            WHERE actor_id = ? AND intake_key = ?
            """,
            (actor_id, idempotency_key),
        ).fetchone()

        if existing is not None:
            if existing["intake_hash"] != fingerprint:
                raise IdempotencyConflict("This intake key already belongs to a different request.")
            return IntakeResult(
                case_id=existing["case_id"],
                run_id=existing["run_id"],
                status=existing["status"],
                created_at_ms=existing["created_at_ms"],
                created=False,
            )

        case_id = str(uuid4())
        run_id = str(uuid4())
        created_at = time_ns() // 1_000_000
        connection.execute(
            """
            INSERT INTO support_cases (
                id, actor_id, intake_key, intake_hash, customer_ref,
                order_ref, intent, message, created_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                case_id, actor_id, idempotency_key, fingerprint, request.customer_ref,
                request.order_ref, request.intent, request.message, created_at,
            ),
        )
        connection.execute(
            """
            INSERT INTO runs (
                id, case_id, status, model_id, prompt_version, policy_version,
                available_at_ms, updated_at_ms
            ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?)
            """,
            (
                run_id, case_id, versions.model_id, versions.prompt_version,
                versions.policy_version, created_at, created_at,
            ),
        )
        connection.execute(
            """
            INSERT INTO checkpoints (run_id, sequence, phase, snapshot_json, created_at_ms)
            VALUES (?, 1, 'need_model', ?, ?)
            """,
            (
                run_id,
                json.dumps({"version": 1, "items": [], "tool_calls": 0, "retry_attempts": 0}),
                created_at,
            ),
        )
        connection.execute(
            """
            INSERT INTO run_events (
                run_id, sequence, kind, actor_type, actor_id, details_json, occurred_at_ms
            ) VALUES (?, 1, 'case.created', 'operator', ?, ?, ?)
            """,
            (run_id, actor_id, json.dumps({"intent": request.intent}), created_at),
        )

    return IntakeResult(
        case_id=case_id,
        run_id=run_id,
        status="queued",
        created_at_ms=created_at,
        created=True,
    )
