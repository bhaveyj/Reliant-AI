from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
from pathlib import Path
import subprocess
import sys
from threading import Barrier
from time import monotonic, sleep
from unittest.mock import patch

import httpx
import pytest

from reliant_ai.storage import checkpoints
from reliant_ai.storage.database import connect_database, initialize_database
from reliant_ai.storage.demo import seed_demo_orders
from reliant_ai.storage.refunds import list_refunds, request_refund
from reliant_ai.workflow.worker import inspect_run, work_once

from test_agent import case_run, refund_flow, scripted_openai, tool_outputs
from test_approvals import decide, stage_proposal


CRASH_WORKER = """
from contextlib import contextmanager
from pathlib import Path
import sys

from reliant_ai.storage import refunds
from reliant_ai.storage.database import connect_database
from reliant_ai.workflow.worker import work_once

path, run_id, point, marker = sys.argv[1:]
write_transaction = refunds.write_transaction

def stop_for_parent():
    Path(marker).write_text(point, encoding="utf-8")
    sys.stdin.read(1)
    raise AssertionError("Expected the parent to terminate this worker.")

@contextmanager
def refund_transaction_with_pause(connection):
    with write_transaction(connection):
        yield
        assert connection.execute("SELECT id FROM refunds WHERE run_id = ?", (run_id,)).fetchone()
        if point == "before_commit":
            stop_for_parent()
    if point == "after_commit":
        stop_for_parent()

refunds.write_transaction = refund_transaction_with_pause
with connect_database(path) as database:
    work_once(database, run_id=run_id, max_steps=1)
"""


def initialize(path):
    initialize_database(path)
    with connect_database(path) as db:
        seed_demo_orders(db)


def terminate_refund_worker(path, run_id, point):
    marker = path.with_suffix(f".{point}.ready")
    command = [sys.executable, "-c", CRASH_WORKER, str(path), run_id, point, str(marker)]
    with subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as process:
        deadline = monotonic() + 20
        try:
            while not marker.is_file() and process.poll() is None and monotonic() < deadline:
                sleep(0.025)
            reached_boundary = marker.is_file() and process.poll() is None
        finally:
            if process.poll() is None:
                process.kill()
            _, errors = process.communicate(timeout=10)
        assert reached_boundary, f"Worker did not reach {point}: {errors}"
        assert process.returncode != 0


def events_for(db, run_id):
    return [
        {"kind": row["kind"], "actor_id": row["actor_id"], **json.loads(row["details_json"])}
        for row in db.execute(
            "SELECT kind, actor_id, details_json FROM run_events WHERE run_id = ? ORDER BY sequence",
            (run_id,),
        )
    ]


def run_crash_trial(path: Path, point: str):
    initialize(path)
    with connect_database(path) as db:
        run_id = case_run(db, "order-205", "refund_request")
        with scripted_openai(refund_flow()[:-1]) as (client, _):
            prepared = work_once(db, run_id=run_id, max_steps=5, client=client).progress
        assert prepared.checkpoints[-1].planned_tool == "request_refund"

    terminate_refund_worker(path, run_id, point)

    with connect_database(path) as db:
        crashed = inspect_run(db, run_id)
        before = list_refunds(db)
        assert crashed.status == "running" and crashed.recoveries == 0
        assert crashed.checkpoints[-1] == prepared.checkpoints[-1]
        assert len(before) == int(point == "after_commit")
        assert sum(event["kind"] == "refund.recorded" for event in events_for(db, run_id)) == len(before)

        with patch.object(checkpoints, "current_time_ms", return_value=crashed.lease_until_ms - 1):
            assert work_once(db, run_id=run_id).steps == 0

    with connect_database(path) as db:
        with patch.object(checkpoints, "current_time_ms", return_value=crashed.lease_until_ms):
            with scripted_openai([refund_flow()[-1]]) as (client, requests):
                resumed = work_once(db, client=client)
        assert resumed.started_from == crashed.checkpoints[-1].sequence
        assert resumed.progress.status == "completed" and resumed.progress.outcome == "refunded"
        assert resumed.progress.lease_version == crashed.lease_version + 1
        assert resumed.progress.recoveries == 1
        refund, = list_refunds(db)
        tool_result = tool_outputs(requests[0])["call_3"]
        assert tool_result["refund"]["id"] == refund.id
        if before:
            assert before == [refund]
        events = events_for(db, run_id)
        assert sum(event["kind"] == "refund.recorded" for event in events) == 1
        recovered, = [event for event in events if event["kind"] == "run.recovered"]
        assert recovered["checkpoint"] == resumed.started_from
        assert recovered["previous_lease_version"] == crashed.lease_version
        saved_result, = [
            event for event in events
            if event["kind"] == "tool.completed" and event["tool"] == "request_refund"
        ]
        assert saved_result["refund_replayed"] == bool(before)
        assert tool_result["created"] != saved_result["refund_replayed"]

    return {
        "crashed": asdict(crashed),
        "ledger_after_crash": [asdict(record) for record in before],
        "resumed": asdict(resumed),
        "ledger_final": [asdict(refund)],
        "takeover": recovered,
        "saved_result": saved_result,
    }


@pytest.mark.parametrize("point", ("before_commit", "after_commit"))
def test_process_termination_recovers_with_one_refund(tmp_path, point):
    run_crash_trial(tmp_path / "crash.sqlite3", point)


def test_approved_refund_keeps_review_link_after_commit_crash(tmp_path):
    path = tmp_path / "approved.sqlite3"
    initialize(path)
    with connect_database(path) as db:
        case_id, run_id, approval_id = stage_proposal(db)
        decide(db, case_id, approval_id)
    terminate_refund_worker(path, run_id, "after_commit")
    with connect_database(path) as db:
        crashed = inspect_run(db, run_id)
        receipt, = list_refunds(db)
        assert receipt.approval_id == approval_id
        with patch.object(checkpoints, "current_time_ms", return_value=crashed.lease_until_ms):
            recovered = work_once(db, run_id=run_id)
        assert recovered.progress.outcome == "refunded" and recovered.progress.recoveries == 1
        assert list_refunds(db) == [receipt]
        finished, = [event for event in events_for(db, run_id) if event["kind"] == "run.finished"]
        assert finished["refund_replayed"] is True
        assert finished["refund_id"] == receipt.id


def test_expired_worker_is_fenced_and_only_one_replacement_can_claim(tmp_path):
    path = tmp_path / "lease.sqlite3"
    initialize(path)
    with connect_database(path) as db:
        run_id = case_run(db, "order-205", "refund_request")
        another_run = case_run(db, "order-209", "refund_request", key="other")
        old, checkpoint = checkpoints.claim_ready_run(db, run_id)
        lease_until = inspect_run(db, run_id).lease_until_ms
        with pytest.raises(checkpoints.LeaseLost):
            request_refund(db, another_run, claim=old)

    start = Barrier(2)

    def compete(_):
        with connect_database(path) as db:
            start.wait(timeout=10)
            return checkpoints.claim_ready_run(db, run_id)

    with patch.object(checkpoints, "current_time_ms", return_value=lease_until):
        with connect_database(path) as db:
            with pytest.raises(checkpoints.LeaseLost):
                request_refund(db, run_id, claim=old)
        with ThreadPoolExecutor(max_workers=2) as pool:
            claimed, = [value for value in pool.map(compete, range(2)) if value is not None]
        replacement, restored = claimed
        assert restored == checkpoint and replacement.version == old.version + 1
        with connect_database(path) as db:
            with pytest.raises(checkpoints.LeaseLost):
                checkpoints.save_step(db, old, checkpoint, kind="stale", details={})
            with pytest.raises(checkpoints.LeaseLost):
                checkpoints.pause_run(db, old, checkpoint)
            with pytest.raises(checkpoints.LeaseLost):
                request_refund(db, run_id, claim=old)
            assert list_refunds(db) == []
            assert request_refund(db, run_id, claim=replacement).created
            assert inspect_run(db, run_id).recoveries == 1


def test_takeover_keeps_the_saved_retry_count(tmp_path):
    path = tmp_path / "retry.sqlite3"
    initialize(path)
    with connect_database(path) as db:
        run_id = case_run(db, "order-207", "order_inquiry")
        failure = httpx.Response(500, json={"error": {"message": "temporary model error"}})
        with scripted_openai([failure]) as (client, _):
            retried = work_once(db, run_id=run_id, client=client)
        assert retried.progress.checkpoints[-1].retry_attempts == 1
        with patch.object(checkpoints, "current_time_ms", return_value=retried.progress.available_at_ms):
            assert checkpoints.claim_ready_run(db, run_id) is not None
        abandoned = inspect_run(db, run_id)

    with connect_database(path) as db:
        with patch.object(checkpoints, "current_time_ms", return_value=abandoned.lease_until_ms):
            with scripted_openai([failure]) as (client, _):
                recovered = work_once(db, run_id=run_id, client=client)
        assert recovered.progress.recoveries == 1
        assert recovered.progress.checkpoints[-1].retry_attempts == 2


def test_terminal_model_error_reconciles_ledger_even_without_a_saved_result(tmp_path):
    path = tmp_path / "receipt.sqlite3"
    initialize(path)
    with connect_database(path) as db:
        run_id = case_run(db, "order-205", "refund_request")
        original = request_refund(db, run_id).refund
        assert inspect_run(db, run_id).checkpoints[-1].completed_tools == 0
        error = httpx.Response(401, json={"error": {"message": "invalid configuration"}})
        with scripted_openai([error]) as (client, _):
            finished = work_once(db, run_id=run_id, client=client)
        assert finished.progress.status == "completed" and finished.progress.outcome == "refunded"
        assert list_refunds(db) == [original]
        assert events_for(db, run_id)[-1]["reconciled_refund_id"] == original.id
