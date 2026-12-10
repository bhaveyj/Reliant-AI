from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
from threading import Barrier

import pytest

from reliant_ai.domain.cases import CaseInput, RunVersions
from reliant_ai.domain.returns import DAY_MS, DEFAULT_POLICY_VERSION, DecisionCode
from reliant_ai.storage.database import connect_database, initialize_database
from reliant_ai.storage.demo import seed_demo_orders
from reliant_ai.storage.intake import submit_case
from reliant_ai.storage.refunds import check_return_policy, list_refunds, lookup_order, request_refund


NOW_MS = 1_800_000_000_000


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "store.sqlite3"
    initialize_database(path)
    with connect_database(path) as database:
        seed_demo_orders(database, now_ms=NOW_MS)
    return path


def submit_run(database, key, order_ref="order-205", *, intent="refund_request", version=DEFAULT_POLICY_VERSION):
    return submit_case(
        database,
        actor_id="demo-operator",
        idempotency_key=key,
        payload=CaseInput("customer-101", intent, "Please check this order.", order_ref),
        versions=RunVersions("fixture", "support-v1", version),
    ).run_id


def test_lookup_returns_order_details_only_for_case_customer(db_path):
    with connect_database(db_path) as database:
        matched = submit_run(database, "owned")
        order = lookup_order(database, matched)
        assert (order.order_ref, order.status, order.total_cents) == ("order-205", "delivered", 6_500)

        unavailable = [
            submit_run(database, "different-owner", "order-209"),
            submit_run(database, "unknown", "order-missing"),
            submit_run(database, "no-ref", None),
        ]
        for run_id in unavailable:
            assert lookup_order(database, run_id) is None
            decision = check_return_policy(database, run_id, now_ms=NOW_MS)
            assert decision.code == DecisionCode.ORDER_UNAVAILABLE
            assert decision.order_ref is None and decision.amount_cents is None
            assert request_refund(database, run_id, now_ms=NOW_MS).decision == decision
        assert list_refunds(database) == []


@pytest.mark.parametrize(
    ("order_ref", "code"),
    [
        ("order-204", DecisionCode.APPROVAL_REQUIRED),
        ("order-206", DecisionCode.RETURN_WINDOW_EXPIRED),
        ("order-207", DecisionCode.NOT_DELIVERED),
        ("order-208", DecisionCode.NOT_RETURNABLE),
    ],
)
def test_ineligible_or_approval_required_orders_leave_ledger_empty(db_path, order_ref, code):
    with connect_database(db_path) as database:
        run_id = submit_run(database, "blocked", order_ref)
        decision = check_return_policy(database, run_id, now_ms=NOW_MS)
        assert decision.code == code
        outcome = request_refund(database, run_id, now_ms=NOW_MS)
        assert outcome.decision == decision
        assert not outcome.created and outcome.refund is None
        assert database.execute("SELECT count(*) FROM run_events").fetchone()[0] == 1
        assert list_refunds(database) == []


@pytest.mark.parametrize(
    ("elapsed_ms", "amount_cents", "code"),
    [
        (30 * DAY_MS, 9_999, DecisionCode.ELIGIBLE),
        (30 * DAY_MS + 1, 9_999, DecisionCode.RETURN_WINDOW_EXPIRED),
        (30 * DAY_MS, 10_000, DecisionCode.APPROVAL_REQUIRED),
        (30 * DAY_MS, 10_001, DecisionCode.APPROVAL_REQUIRED),
        (0, 9_999, DecisionCode.ELIGIBLE),
        (-1, 9_999, DecisionCode.NOT_DELIVERED),
    ],
)
def test_exact_return_window_and_approval_boundaries(db_path, elapsed_ms, amount_cents, code):
    with connect_database(db_path) as database:
        database.execute(
            "UPDATE orders SET delivered_at_ms = ?, total_cents = ? WHERE order_ref = 'order-205'",
            (NOW_MS - elapsed_ms, amount_cents),
        )
        run_id = submit_run(database, "boundary")
        assert check_return_policy(database, run_id, now_ms=NOW_MS).code == code
        result = request_refund(database, run_id, now_ms=NOW_MS)
        assert result.decision.code == code
        assert result.created == (code == DecisionCode.ELIGIBLE)
        assert len(list_refunds(database)) == int(result.created)


def test_order_inquiry_can_check_policy_but_cannot_refund(db_path):
    with connect_database(db_path) as database:
        run_id = submit_run(database, "inquiry", intent="order_inquiry")
        assert check_return_policy(database, run_id, now_ms=NOW_MS).code == DecisionCode.ELIGIBLE
        assert request_refund(database, run_id, now_ms=NOW_MS).decision.code == DecisionCode.REFUND_INTENT_REQUIRED
        assert list_refunds(database) == []


def test_unknown_policy_version_blocks_a_new_refund(db_path):
    with connect_database(db_path) as database:
        run_id = submit_run(database, "unknown-policy", version="returns-unknown")
        decision = check_return_policy(database, run_id, now_ms=NOW_MS)
        assert decision.code == DecisionCode.POLICY_UNAVAILABLE
        assert request_refund(database, run_id, now_ms=NOW_MS).decision == decision
        assert list_refunds(database) == []


def test_retry_returns_original_refund_after_order_changes_and_window_expires(db_path):
    with connect_database(db_path) as database:
        run_id = submit_run(database, "refund")
        assert list_refunds(database) == []
        created = request_refund(database, run_id, now_ms=NOW_MS)
        assert created.created and created.refund.amount_cents == 6_500
        assert created.refund.operation_key == f"refund:{run_id}:order-205"

        database.execute("UPDATE orders SET returnable = 0, total_cents = 15000 WHERE order_ref = 'order-205'")
        replay = request_refund(database, run_id, now_ms=NOW_MS + 40 * DAY_MS)
        assert not replay.created and replay.refund == created.refund
        assert replay.decision.amount_cents == 6_500
        assert check_return_policy(database, run_id, now_ms=NOW_MS).code == DecisionCode.ALREADY_REFUNDED
        assert list_refunds(database) == [created.refund]
        events = database.execute(
            "SELECT sequence, kind, details_json FROM run_events WHERE run_id = ? ORDER BY sequence",
            (run_id,),
        ).fetchall()
        assert [(event["sequence"], event["kind"]) for event in events] == [
            (1, "case.created"), (2, "refund.recorded"),
        ]
        assert json.loads(events[1]["details_json"]) == {
            "refund_id": created.refund.id,
            "order_ref": "order-205",
            "amount_cents": 6_500,
        }


def test_audit_write_failure_rolls_back_refund(db_path):
    with connect_database(db_path) as database:
        run_id = submit_run(database, "audit-failure")
        database.executescript(
            """
            CREATE TRIGGER reject_refund_audit BEFORE INSERT ON run_events
            WHEN NEW.kind = 'refund.recorded'
            BEGIN
                SELECT RAISE(ABORT, 'simulated refund audit failure');
            END;
            """,
        )
        with pytest.raises(sqlite3.IntegrityError, match="simulated refund audit failure"):
            request_refund(database, run_id, now_ms=NOW_MS)

    with connect_database(db_path) as database:
        assert list_refunds(database) == []
        assert database.execute("SELECT count(*) FROM run_events").fetchone()[0] == 1
        database.execute("DROP TRIGGER reject_refund_audit")
        assert request_refund(database, run_id, now_ms=NOW_MS).created


@pytest.mark.parametrize("same_run", [True, False])
def test_simultaneous_attempts_commit_one_refund(db_path, same_run):
    with connect_database(db_path) as database:
        first = submit_run(database, "first")
        second = first if same_run else submit_run(database, "second")

    barrier = Barrier(2)

    def attempt(run_id):
        with connect_database(db_path) as database:
            barrier.wait(timeout=10)
            return request_refund(database, run_id, now_ms=NOW_MS)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, (first, second)))

    winner, = [result for result in results if result.created]
    other, = [result for result in results if not result.created]
    if same_run:
        assert other.refund == winner.refund
    else:
        assert other.decision.code == DecisionCode.ALREADY_REFUNDED
        assert other.refund is None
    with connect_database(db_path) as database:
        assert list_refunds(database) == [winner.refund]
        assert database.execute(
            "SELECT count(*) FROM run_events WHERE kind = 'refund.recorded'",
        ).fetchone()[0] == 1
