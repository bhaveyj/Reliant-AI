from concurrent.futures import ThreadPoolExecutor
import io
import json
import sqlite3
from threading import Barrier

import pytest

from reliant_ai.__main__ import main
from reliant_ai.domain.approvals import DecisionConflict, ReviewDecision, Reviewer
from reliant_ai.domain.returns import DAY_MS, DecisionCode
from reliant_ai.storage.approvals import record_decision
from reliant_ai.storage.database import connect_database, initialize_database
from reliant_ai.storage.demo import seed_demo_orders
from reliant_ai.storage.refunds import list_refunds, request_refund
from reliant_ai.workflow.worker import inspect_run, work_once

from test_agent import case_run, function_call, message, scripted_openai


REVIEWER = Reviewer("demo-reviewer")


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "approval.sqlite3"
    initialize_database(path)
    with connect_database(path) as db:
        seed_demo_orders(db)
    return path


def stage_proposal(db, *, key="review", direct_refund=False):
    run_id = case_run(db, "order-204", "refund_request", key=key)
    flow = [[function_call("lookup_order", 1)], [function_call("check_return_policy", 2)]]
    if direct_refund:
        flow = [[function_call("request_refund", 1)]]
    with scripted_openai(flow) as (client, _):
        progress = work_once(db, run_id=run_id, client=client).progress
    case_id = db.execute("SELECT case_id FROM runs WHERE id = ?", (run_id,)).fetchone()[0]
    assert progress.status == "awaiting_approval"
    assert progress.approval.status == "pending"
    assert progress.checkpoints[-1].phase == "approval_pending"
    return case_id, run_id, progress.approval.id


def decide(db, case_id, approval_id, *, decision=ReviewDecision.APPROVE, reviewer=REVIEWER, note=None):
    return record_decision(
        db, case_id=case_id, approval_id=approval_id, reviewer=reviewer, decision=decision, note=note,
    )


def event_count(db, kind):
    return db.execute("SELECT count(*) FROM run_events WHERE kind = ?", (kind,)).fetchone()[0]


def test_approval_requeues_original_run_and_links_refund_to_fixed_proposal(path):
    with connect_database(path) as db:
        case_id, run_id, approval_id = stage_proposal(db)
        pending = inspect_run(db, run_id)
        assert work_once(db, run_id=run_id).steps == 0
        assert pending.approval.order_ref == "order-204" and pending.approval.amount_cents == 12_000
        assert list_refunds(db) == []
        assert request_refund(db, run_id, approval_id=approval_id).decision.code == DecisionCode.APPROVAL_REQUIRED

        decision = decide(db, case_id, approval_id, note="  Verified order. ")
        assert decision.run_status == "queued" and decision.recorded
        assert decision.approval.decided_by == REVIEWER.id
        assert decision.approval.decision_note == "Verified order."
        queued = inspect_run(db, run_id)
        assert queued.checkpoints[-1].phase == "tool_planned"
        assert list_refunds(db) == []
        assert request_refund(db, run_id).decision.code == DecisionCode.APPROVAL_REQUIRED

    with connect_database(path) as db:
        resumed = work_once(db, run_id=run_id)
        assert resumed.started_from == queued.checkpoints[-1].sequence
        assert resumed.progress.status == "completed" and resumed.progress.outcome == "refunded"
        assert "$120.00" in resumed.progress.reply
        refund, = list_refunds(db)
        assert (refund.run_id, refund.amount_cents, refund.approval_id) == (run_id, 12_000, approval_id)
        assert request_refund(db, run_id, approval_id=approval_id).refund == refund
        original_review = decide(db, case_id, approval_id, note="Verified order.")
        assert not original_review.recorded and original_review.run_status == "completed"
        assert event_count(db, "approval.approved") == event_count(db, "refund.recorded") == 1


def test_denial_escalates_and_prevents_refund_after_order_total_drops(path):
    with connect_database(path) as db:
        case_id, run_id, approval_id = stage_proposal(db)
        denied = decide(db, case_id, approval_id, decision=ReviewDecision.DENY, note="Needs investigation.")
        assert denied.run_status == "escalated" and denied.approval.status == "denied"
        progress = inspect_run(db, run_id)
        assert (progress.outcome, progress.resolution_code) == ("referred", "approval_denied")
        assert progress.checkpoints[-1].phase == "done"
        assert work_once(db, run_id=run_id).steps == 0
        db.execute("UPDATE orders SET total_cents = 6500 WHERE order_ref = 'order-204'")
        assert request_refund(db, run_id).decision.code == DecisionCode.APPROVAL_DENIED
        assert request_refund(db, run_id, approval_id=approval_id).refund is None
        assert list_refunds(db) == []
        replay = decide(db, case_id, approval_id, decision=ReviewDecision.DENY, note=" Needs investigation. ")
        assert not replay.recorded and replay.run_status == "escalated"
        assert event_count(db, "approval.denied") == event_count(db, "case.escalated") == 1


def test_authentication_and_case_scope_before_recording_cli_decision(path, monkeypatch, capsys):
    with connect_database(path) as db:
        case_id, run_id, approval_id = stage_proposal(db)
        other_case, _, _ = stage_proposal(db, key="another")
    monkeypatch.setenv("RELIANT_REVIEWER_ID", REVIEWER.id)
    monkeypatch.setenv("RELIANT_REVIEWER_TOKEN", "local-test-token")
    flags = ["--db", str(path), "--approval-id", approval_id, "--decision", "approve", "--token-stdin"]
    monkeypatch.setattr("sys.stdin", io.StringIO("incorrect\n"))
    assert main(["decide-approval", *flags, "--case-id", case_id]) == 2
    assert "Invalid reviewer token" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO("local-test-token\n"))
    assert main(["decide-approval", *flags, "--case-id", other_case]) == 2
    assert "not found for this case" in capsys.readouterr().err

    with connect_database(path) as db:
        assert inspect_run(db, run_id).approval.status == "pending"
        assert event_count(db, "approval.approved") == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("local-test-token\n"))
    assert main(["decide-approval", *flags, "--case-id", case_id]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["approval"]["decided_by"] == REVIEWER.id
    assert output["approval"]["id"] == approval_id


def test_concurrent_conflicting_decisions_record_at_most_one(path):
    with connect_database(path) as db:
        case_id, run_id, approval_id = stage_proposal(db)
    start = Barrier(2)

    def vote(decision):
        with connect_database(path) as db:
            start.wait(timeout=10)
            try:
                return decide(db, case_id, approval_id, decision=decision)
            except DecisionConflict as conflict:
                return conflict

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(vote, (ReviewDecision.APPROVE, ReviewDecision.DENY)))
    winner, = [value for value in outcomes if not isinstance(value, DecisionConflict)]
    assert winner.recorded
    with connect_database(path) as db:
        assert inspect_run(db, run_id).approval == winner.approval
        assert event_count(db, "approval.approved") + event_count(db, "approval.denied") == 1
        choice = ReviewDecision.APPROVE if winner.approval.status == "approved" else ReviewDecision.DENY
        with pytest.raises(DecisionConflict):
            decide(db, case_id, approval_id, decision=choice, reviewer=Reviewer("another-reviewer"))
        with pytest.raises(DecisionConflict):
            decide(db, case_id, approval_id, decision=choice, note="Different note.")


@pytest.mark.parametrize(
    ("sql", "params", "reason"),
    [
        ("UPDATE orders SET total_cents = 6500 WHERE order_ref = 'order-204'", (), "approval_mismatch"),
        (
            "UPDATE orders SET delivered_at_ms = delivered_at_ms - ? WHERE order_ref = 'order-204'",
            (40 * DAY_MS,),
            "return_window_expired",
        ),
    ],
)
def test_policy_and_proposal_are_rechecked_before_refunding(path, sql, params, reason):
    with connect_database(path) as db:
        case_id, run_id, approval_id = stage_proposal(db)
        decide(db, case_id, approval_id)
        db.execute(sql, params)
        assert request_refund(db, run_id).refund is None
        progress = work_once(db, run_id=run_id).progress
        assert (progress.status, progress.resolution_code) == ("escalated", reason)
        assert progress.approval.status == "approved"
        assert list_refunds(db) == []
        assert event_count(db, "case.escalated") == 1


def test_review_resumes_an_original_pending_refund_call(path):
    with connect_database(path) as db:
        case_id, run_id, approval_id = stage_proposal(db, direct_refund=True)
        decide(db, case_id, approval_id)
        assert work_once(db, run_id=run_id).progress.status == "completed"
        snapshot = json.loads(db.execute(
            "SELECT snapshot_json FROM checkpoints WHERE run_id = ? ORDER BY sequence DESC LIMIT 1", (run_id,),
        ).fetchone()[0])
        output, = [item for item in snapshot["items"] if item.get("type") == "function_call_output"]
        refund, = list_refunds(db)
        assert output["call_id"] == "call_1"
        assert json.loads(output["output"])["refund"]["id"] == refund.id


def test_two_approved_cases_for_the_same_order_record_one_refund(path):
    with connect_database(path) as db:
        first_case, first_run, first_approval = stage_proposal(db, key="first")
        second_case, second_run, second_approval = stage_proposal(db, key="second")
        decide(db, first_case, first_approval)
        decide(db, second_case, second_approval)
        assert work_once(db, run_id=first_run).progress.status == "completed"
        loser = work_once(db, run_id=second_run).progress
        assert (loser.status, loser.resolution_code) == ("escalated", "already_refunded")
        refund, = list_refunds(db)
        assert refund.approval_id == first_approval


def test_pre_review_checkpoint_can_open_a_proposal_after_upgrade(path):
    with connect_database(path) as db:
        run_id = case_run(db, "order-204", "refund_request")
        # F04 could pause after a policy result and before the model's final reply.
        decision = {
            "code": "approval_required", "policy_version": "returns-v1",
            "order_ref": "order-204", "amount_cents": 12_000,
        }
        snapshot = {
            "version": 1,
            "items": [
                {"role": "user", "content": "Please refund my order."},
                function_call("check_return_policy", 1),
                {"type": "function_call_output", "call_id": "call_1", "output": json.dumps(decision)},
            ],
            "retry_attempts": 0,
            "trace": [{"turn": 1, "name": "check_return_policy", "call_id": "call_1", "output": decision}],
        }
        db.execute("UPDATE checkpoints SET snapshot_json = ? WHERE run_id = ?", (json.dumps(snapshot), run_id))
        with scripted_openai([[message("An operator must review this refund.")]]) as (client, _):
            progress = work_once(db, run_id=run_id, client=client).progress
        assert progress.status == "awaiting_approval" and progress.approval.amount_cents == 12_000
        assert list_refunds(db) == []


def test_checkpoint_failure_rolls_back_the_reviewer_decision(path):
    with connect_database(path) as db:
        case_id, run_id, approval_id = stage_proposal(db)
        db.executescript(
            """
            CREATE TRIGGER reject_approval_continuation BEFORE INSERT ON checkpoints
            WHEN NEW.phase = 'tool_planned'
            BEGIN
                SELECT RAISE(ABORT, 'simulated approval checkpoint failure');
            END;
            """,
        )
        with pytest.raises(sqlite3.IntegrityError, match="simulated approval checkpoint failure"):
            decide(db, case_id, approval_id)
        progress = inspect_run(db, run_id)
        assert progress.status == "awaiting_approval" and progress.approval.status == "pending"
        assert event_count(db, "approval.approved") == 0
        assert list_refunds(db) == []


@pytest.mark.parametrize(
    ("order_ref", "calls", "reason"),
    [
        ("order-missing", ["lookup_order"], "order_unavailable"),
        ("order-206", ["lookup_order", "check_return_policy"], "return_window_expired"),
        ("order-205", [], "needs_review"),
    ],
)
def test_missing_information_or_policy_exception_routes_to_escalation(path, order_ref, calls, reason):
    with connect_database(path) as db:
        run_id = case_run(db, order_ref, "refund_request")
        flow = [[function_call(name, i)] for i, name in enumerate(calls, 1)] + [[message("I need help reviewing this.")]]
        with scripted_openai(flow) as (client, _):
            progress = work_once(db, run_id=run_id, client=client).progress
        assert (progress.status, progress.resolution_code) == ("escalated", reason)
        assert progress.approval is None
        assert event_count(db, "case.escalated") == 1
        assert list_refunds(db) == []
