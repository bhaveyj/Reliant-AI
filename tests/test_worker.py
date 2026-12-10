from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
from threading import Event

import httpx
import pytest

from reliant_ai.__main__ import main
from reliant_ai.storage import checkpoints
from reliant_ai.storage.database import connect_database, initialize_database
from reliant_ai.storage.demo import seed_demo_orders
from reliant_ai.storage.refunds import list_refunds
from reliant_ai.workflow import worker

from test_agent import case_run, function_call, message, refund_flow, scripted_openai, tool_outputs


@pytest.fixture
def database_path(tmp_path):
    path = tmp_path / "worker.sqlite3"
    initialize_database(path)
    with connect_database(path) as connection:
        seed_demo_orders(connection)
    return path


def assert_checkpoint(progress, sequence, phase):
    checkpoint = progress.checkpoints[-1]
    assert (checkpoint.sequence, checkpoint.phase) == (sequence, phase)


def test_reopened_worker_executes_saved_refund_plan_before_asking_model(database_path):
    with connect_database(database_path) as connection:
        run_id = case_run(connection, "order-205", "refund_request")
        assert_checkpoint(worker.inspect_run(connection, run_id), 1, "need_model")
        with scripted_openai(refund_flow()[:-1]) as (client, requests):
            paused = worker.work_once(connection, run_id=run_id, max_steps=5, client=client)
        assert len(requests) == 3
        assert paused.started_from == 1 and paused.steps == 5
        assert paused.progress.status == "queued"
        assert_checkpoint(paused.progress, 6, "tool_planned")
        assert paused.progress.checkpoints[-1].planned_tool == "request_refund"
        assert list_refunds(connection) == []

    with connect_database(database_path) as connection:
        def check_transaction():
            assert not connection.in_transaction

        with scripted_openai([refund_flow()[-1]], before_request=check_transaction) as (client, requests):
            finished = worker.work_once(connection, run_id=run_id, client=client)
        assert finished.started_from == 6 and finished.steps == 2
        assert finished.progress.status == "completed" and finished.progress.outcome == "refunded"
        assert_checkpoint(finished.progress, 8, "done")
        refund, = list_refunds(connection)
        assert tool_outputs(requests[0])["call_3"]["refund"]["id"] == refund.id
        assert tool_outputs(requests[0])["call_2"]["code"] == "eligible"
        assert finished.progress.served_model == "gpt-6-luna-fixture"
        events = [
            (row["kind"], json.loads(row["details_json"]))
            for row in connection.execute(
                "SELECT kind, details_json FROM run_events WHERE run_id = ? ORDER BY sequence",
                (run_id,),
            )
        ]
        planned = next(i for i, event in enumerate(events) if event[0] == "tool.planned" and event[1]["call_id"] == "call_3")
        resumed = next(i for i, event in enumerate(events) if event[0] == "run.resumed")
        refunded = next(i for i, event in enumerate(events) if event[0] == "refund.recorded")
        assert planned < resumed < refunded
        assert events[resumed][1]["checkpoint"] == 6

    with connect_database(database_path) as connection:
        skipped = worker.work_once(connection, run_id=run_id)
        assert skipped.steps == 0
        assert skipped.progress == finished.progress
        assert list_refunds(connection) == [refund]


def test_worker_resumes_model_with_the_saved_lookup_output(database_path):
    with connect_database(database_path) as connection:
        run_id = case_run(connection, "order-207", "order_inquiry")
        with scripted_openai([[function_call("lookup_order", 1)]]) as (client, _):
            paused = worker.work_once(connection, max_steps=2, client=client)
        assert_checkpoint(paused.progress, 3, "need_model")
        assert paused.progress.checkpoints[-1].completed_tools == 1

    with connect_database(database_path) as connection:
        with scripted_openai([[message("Your order has shipped.")]]) as (client, requests):
            finished = worker.work_once(connection, run_id=run_id, client=client)
        assert tool_outputs(requests[0])["call_1"]["status"] == "shipped"
        assert finished.started_from == 3 and finished.steps == 1
        assert finished.progress.outcome == "order_status"
        assert_checkpoint(finished.progress, 4, "done")
        assert list_refunds(connection) == []


def test_local_tool_step_can_resume_without_openai_credentials(database_path, monkeypatch, capsys):
    with connect_database(database_path) as connection:
        run_id = case_run(connection, "order-207", "order_inquiry")
        with scripted_openai([[function_call("lookup_order", 1)]]) as (client, _):
            worker.work_once(connection, run_id=run_id, max_steps=1, client=client)

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    flags = ["--db", str(database_path), "--run-id", run_id]
    assert main(["work-case", *flags, "--max-steps", "1"]) == 0
    progressed = json.loads(capsys.readouterr().out)
    assert progressed["started_from"] == 2
    assert progressed["progress"]["checkpoints"][-1]["phase"] == "need_model"
    assert main(["inspect-case", *flags]) == 0
    assert json.loads(capsys.readouterr().out)["checkpoints"][-1]["completed_tools"] == 1

    assert main(["work-case", *flags]) == 1
    assert "OPENAI_API_KEY" in capsys.readouterr().err
    with connect_database(database_path) as connection:
        progress = worker.inspect_run(connection, run_id)
        assert progress.status == "queued"
        assert_checkpoint(progress, 3, "need_model")


def test_model_retry_count_and_due_time_persist_across_reopen(database_path, monkeypatch):
    with connect_database(database_path) as connection:
        run_id = case_run(connection, "order-207", "order_inquiry")
    clock = [checkpoints.current_time_ms() + 1000]
    monkeypatch.setattr(checkpoints, "current_time_ms", lambda: clock[0])
    monkeypatch.setattr(worker, "current_time_ms", lambda: clock[0])
    failure = httpx.Response(500, json={"error": {"message": "temporarily busy"}})

    for attempt in (1, 2):
        with connect_database(database_path) as connection:
            with scripted_openai([failure]) as (client, _):
                retry = worker.work_once(connection, run_id=run_id, client=client)
            assert retry.progress.status == "queued"
            assert retry.progress.checkpoints[-1].retry_attempts == attempt
            assert retry.progress.available_at_ms > clock[0]
            assert worker.work_once(connection, run_id=run_id).steps == 0
        clock[0] = retry.progress.available_at_ms

    with connect_database(database_path) as connection:
        with scripted_openai([failure]) as (client, _):
            failed = worker.work_once(connection, run_id=run_id, client=client)
        assert failed.progress.status == "failed"
        assert failed.progress.outcome == "system_error"
        assert failed.progress.resolution_code == "retry_budget_exhausted"
        assert failed.progress.checkpoints[-1].retry_attempts == 3
        assert_checkpoint(failed.progress, 4, "done")
        assert worker.work_once(connection, run_id=run_id).steps == 0


def test_checkpoint_insert_failure_preserves_last_good_step(database_path):
    with connect_database(database_path) as connection:
        run_id = case_run(connection, "order-207", "order_inquiry")
        connection.executescript(
            """
            CREATE TRIGGER fail_checkpoint BEFORE INSERT ON checkpoints
            WHEN NEW.phase = 'tool_planned'
            BEGIN
                SELECT RAISE(ABORT, 'simulated checkpoint write failure');
            END;
            """,
        )
        with scripted_openai([[function_call("lookup_order", 1)]]) as (client, _):
            with pytest.raises(sqlite3.IntegrityError, match="simulated checkpoint write failure"):
                worker.work_once(connection, run_id=run_id, client=client)

    with connect_database(database_path) as connection:
        progress = worker.inspect_run(connection, run_id)
        assert progress.status == "queued"
        assert_checkpoint(progress, 1, "need_model")
        assert connection.execute("SELECT count(*) FROM run_events WHERE kind = 'tool.planned'").fetchone()[0] == 0


def test_approval_required_refund_waits_for_a_reviewer(database_path):
    with connect_database(database_path) as connection:
        run_id = case_run(connection, "order-204", "refund_request")
        with scripted_openai(refund_flow()) as (client, _):
            result = worker.work_once(connection, run_id=run_id, client=client)
        assert result.progress.status == "awaiting_approval"
        assert result.progress.outcome is None
        assert result.progress.approval.status == "pending"
        assert_checkpoint(result.progress, 5, "approval_pending")
        assert list_refunds(connection) == []


def test_second_worker_cannot_claim_run_while_model_is_active(database_path):
    model_started = Event()
    proceed = Event()
    with connect_database(database_path) as connection:
        run_id = case_run(connection, "order-207", "order_inquiry")

    def first_worker():
        with connect_database(database_path) as connection:
            def wait_for_second():
                assert not connection.in_transaction
                model_started.set()
                assert proceed.wait(timeout=10)

            with scripted_openai(
                [[function_call("lookup_order", 1)]], before_request=wait_for_second,
            ) as (client, _):
                return worker.work_once(connection, run_id=run_id, max_steps=1, client=client)

    with ThreadPoolExecutor() as pool:
        first = pool.submit(first_worker)
        try:
            assert model_started.wait(timeout=10)
            with connect_database(database_path) as connection:
                second = worker.work_once(connection, run_id=run_id)
                assert second.steps == 0 and second.progress.status == "running"
        finally:
            proceed.set()
        assert first.result(timeout=10).progress.status == "queued"
