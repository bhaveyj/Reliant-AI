from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import sqlite3
from threading import Barrier
from uuid import UUID

import pytest

from reliant_ai.domain.cases import CaseInput, IdempotencyConflict, RunVersions
from reliant_ai.domain.returns import DAY_MS
from reliant_ai.storage import database as storage
from reliant_ai.storage.demo import seed_demo_orders
from reliant_ai.storage.intake import submit_case


REQUEST = CaseInput(
    customer_ref="customer-101",
    intent="refund_request",
    message="Please refund this order.",
    order_ref="order-205",
)
VERSIONS = RunVersions("fixture-test", "prompt-test", "policy-test")


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "store" / "intake.sqlite3"
    storage.initialize_database(path)
    return path


def submit(connection, *, actor_id="test-operator", payload=REQUEST, versions=VERSIONS):
    return submit_case(
        connection,
        actor_id=actor_id,
        idempotency_key="case-1",
        payload=payload,
        versions=versions,
    )


def intake_row_counts(connection):
    return tuple(
        connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("support_cases", "runs", "checkpoints", "run_events")
    )


def test_initialization_and_demo_seeding_preserve_existing_data(db_path):
    now = 1_800_000_000_000
    with storage.connect_database(db_path) as connection:
        assert seed_demo_orders(connection, now_ms=now) == 6
        case = submit(connection)

    storage.initialize_database(db_path)

    with storage.connect_database(db_path) as connection:
        assert seed_demo_orders(connection, now_ms=now + DAY_MS) == 0
        order = connection.execute(
            "SELECT total_cents, delivered_at_ms FROM orders WHERE order_ref = 'order-204'",
        ).fetchone()
        assert tuple(order) == (12_000, now - 7 * DAY_MS)
        assert submit(connection) == replace(case, created=False)


def test_concurrent_initializers_apply_the_migration_once(tmp_path):
    path = tmp_path / "fresh.sqlite3"
    start = Barrier(4)

    def initialize_at_once(_):
        start.wait(timeout=10)
        storage.initialize_database(path)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(initialize_at_once, range(4)))

    with storage.connect_database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_intake_commits_case_run_checkpoint_and_audit(db_path):
    with storage.connect_database(db_path) as connection:
        result = submit(connection)
        assert UUID(result.case_id)
        assert UUID(result.run_id)
        assert result.created and result.status == "queued"
        assert intake_row_counts(connection) == (1, 1, 1, 1)

        case = connection.execute("SELECT * FROM support_cases").fetchone()
        run = connection.execute("SELECT * FROM runs").fetchone()
        checkpoint = connection.execute("SELECT * FROM checkpoints").fetchone()
        event = connection.execute("SELECT * FROM run_events").fetchone()
        assert (case["id"], case["order_ref"], case["message"]) == (
            result.case_id, REQUEST.order_ref, REQUEST.message,
        )
        assert (run["id"], run["case_id"], run["status"]) == (result.run_id, result.case_id, "queued")
        assert (run["model_id"], run["prompt_version"], run["policy_version"]) == (
            VERSIONS.model_id, VERSIONS.prompt_version, VERSIONS.policy_version,
        )
        assert (checkpoint["run_id"], checkpoint["sequence"], checkpoint["phase"]) == (
            result.run_id, 1, "need_model",
        )
        assert json.loads(checkpoint["snapshot_json"]) == {
            "version": 1, "items": [], "tool_calls": 0, "retry_attempts": 0,
        }
        assert (event["run_id"], event["kind"], event["actor_type"], event["actor_id"]) == (
            result.run_id, "case.created", "operator", "test-operator",
        )
        assert json.loads(event["details_json"]) == {"intent": "refund_request"}
        assert run["available_at_ms"] == checkpoint["created_at_ms"] == event["occurred_at_ms"]


def test_retry_uses_normalized_request_and_returns_current_run_status(db_path):
    with storage.connect_database(db_path) as connection:
        first = submit(connection)
        connection.execute(
            """
            UPDATE runs SET status = 'escalated', outcome = 'referred',
                            resolution_code = 'review_needed', finished_at_ms = ?
            WHERE id = ?
            """,
            (first.created_at_ms, first.run_id),
        )

        replay = submit(
            connection,
            payload=replace(REQUEST, message=f"  {REQUEST.message}\n"),
            versions=RunVersions("new-model", "new-prompt", "new-policy"),
        )
        assert replay == replace(first, status="escalated", created=False)
        assert connection.execute("SELECT model_id FROM runs").fetchone()[0] == VERSIONS.model_id
        assert intake_row_counts(connection) == (1, 1, 1, 1)


def test_key_conflict_and_operator_scope(db_path):
    with storage.connect_database(db_path) as connection:
        first = submit(connection, payload=replace(REQUEST, order_ref=None))
        with pytest.raises(IdempotencyConflict):
            submit(connection, payload=REQUEST)

        second = submit(connection, actor_id="different-operator")
        assert first.case_id != second.case_id
        assert intake_row_counts(connection) == (2, 2, 2, 2)


@pytest.mark.parametrize(
    "changes",
    [
        {"customer_ref": "customer/101"},
        {"order_ref": ""},
        {"intent": "approve"},
        {"message": "  \n\t"},
        {"message": "x" * 4001},
    ],
)
def test_invalid_request_does_not_write(db_path, changes):
    with storage.connect_database(db_path) as connection:
        with pytest.raises(ValueError):
            submit(connection, payload=replace(REQUEST, **changes))
        assert intake_row_counts(connection) == (0, 0, 0, 0)


def test_audit_write_failure_rolls_back_the_entire_intake(db_path):
    with storage.connect_database(db_path) as connection:
        connection.executescript(
            """
            CREATE TRIGGER reject_audit BEFORE INSERT ON run_events
            BEGIN
                SELECT RAISE(ABORT, 'simulated audit failure');
            END;
            """,
        )
        with pytest.raises(sqlite3.IntegrityError, match="simulated audit failure"):
            submit(connection)

    with storage.connect_database(db_path) as connection:
        assert intake_row_counts(connection) == (0, 0, 0, 0)
        connection.execute("DROP TRIGGER reject_audit")
        assert submit(connection).created


def test_concurrent_submissions_share_one_case_and_run(db_path):
    participants = 4
    start = Barrier(participants)

    def submit_at_once(_):
        with storage.connect_database(db_path) as connection:
            start.wait(timeout=10)
            return submit(connection)

    with ThreadPoolExecutor(max_workers=participants) as pool:
        results = list(pool.map(submit_at_once, range(participants)))

    assert sum(result.created for result in results) == 1
    assert len({(result.case_id, result.run_id) for result in results}) == 1
    with storage.connect_database(db_path) as connection:
        assert intake_row_counts(connection) == (1, 1, 1, 1)
