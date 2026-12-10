from datetime import timedelta, timezone
import json
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
import pytest
import yaml

from reliant_ai.api.app import OperatorSettings, create_app
from reliant_ai.api.views import utc_time
from reliant_ai.storage import checkpoints
from reliant_ai.storage.database import connect_database, initialize_database
from reliant_ai.storage.demo import seed_demo_orders
from reliant_ai.workflow.worker import inspect_run, work_once

from test_agent import function_call, scripted_openai


API = "/v1/cases"
AUTH = {"Authorization": "Bearer operator-test-token"}
SUBMISSION = {
    "customer_ref": "customer-101", "order_ref": "order-204",
    "intent": "refund_request", "message": "Please refund this order.",
}


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "operator.sqlite3"
    initialize_database(path)
    with connect_database(path) as db:
        seed_demo_orders(db)
    return path


@pytest.fixture
def client(database):
    with TestClient(create_app(OperatorSettings(database, "test-operator", "operator-test-token"))) as server:
        yield server


@pytest.fixture(scope="module")
def contract():
    path = Path(__file__).resolve().parents[1] / "docs" / "contracts" / "openapi.yaml"
    return yaml.safe_load(path.read_text(encoding="utf8"))


def validate(contract, response, path, method):
    operation = contract["paths"][path][method]
    schema = operation["responses"].get(str(response.status_code), operation["responses"].get("default"))
    assert schema is not None
    if "$ref" in schema:
        schema = contract["components"]["responses"][schema["$ref"].rsplit("/", 1)[-1]]
    document = {
        "components": contract["components"],
        **schema["content"]["application/json"]["schema"],
    }
    Draft202012Validator(document, format_checker=Draft202012Validator.FORMAT_CHECKER).validate(response.json())


def submit(client, key, **changes):
    return client.post(API, headers={**AUTH, "Idempotency-Key": key}, json={**SUBMISSION, **changes})


def test_swagger_schema_exposes_exact_operations_and_bearer_auth(client, contract):
    assert client.get("/docs").status_code == 200
    spec = client.get("/openapi.json").json()
    actual = {
        (path, method): operation
        for path, methods in spec["paths"].items()
        for method, operation in methods.items()
        if method in ("get", "post")
    }
    expected = {
        (path, method): operation
        for path, methods in contract["paths"].items()
        for method, operation in methods.items()
        if method in ("get", "post")
    }
    assert actual.keys() == expected.keys() and len(actual) == 6
    for key, operation in actual.items():
        assert operation["operationId"] == expected[key]["operationId"]
        assert operation["security"] == [{"OperatorBearer": []}]
    assert spec["components"]["securitySchemes"]["OperatorBearer"]["scheme"] == "bearer"
    assert "operator-test-token" not in json.dumps(spec)


@pytest.mark.parametrize("authorization", [None, "Bearer incorrect", "Basic fixture"])
def test_no_operator_access_without_the_configured_credential(client, contract, authorization):
    headers = {"Authorization": authorization} if authorization else {}
    response = client.get(API, headers=headers)
    assert response.status_code == 401 and response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json()["code"] == "invalid_credentials"
    validate(contract, response, API, "get")


def test_intake_returns_created_updated_replay_and_conflict(client, database, contract):
    created = submit(client, "retry-1", message="   Please refund this order.   ")
    case_id = created.json()["id"]
    assert created.status_code == 201
    assert created.headers["Location"] == f"{API}/{case_id}"
    assert created.json()["message"] == SUBMISSION["message"]
    validate(contract, created, API, "post")
    with connect_database(database) as db:
        assert db.execute("SELECT actor_id FROM support_cases").fetchone()[0] == "test-operator"
        db.execute(
            """
            UPDATE runs SET status = 'escalated', outcome = 'referred', resolution_code = 'needs_review',
                            finished_at_ms = updated_at_ms WHERE case_id = ?
            """,
            (case_id,),
        )

    replayed = submit(client, "retry-1")
    assert replayed.status_code == 200 and replayed.json()["id"] == case_id
    assert replayed.json()["status"] == "escalated"
    assert "Location" not in replayed.headers
    validate(contract, replayed, API, "post")
    conflict = submit(client, "retry-1", message="Another request.")
    assert conflict.status_code == 409 and conflict.json()["code"] == "idempotency_conflict"
    validate(contract, conflict, API, "post")


@pytest.mark.parametrize(
    ("key", "changes"),
    [
        ("bad key", {}), ("input", {"customer_ref": "invalid reference"}),
        ("input", {"message": "   "}), ("input", {"message": "\x00private"}),
        ("input", {"actor_id": "untrusted"}), ("input", {"note": "unrelated"}),
    ],
)
def test_invalid_intake_has_safe_error_envelope(client, contract, key, changes):
    response = submit(client, key, **changes)
    assert response.status_code == 422 and response.json()["code"] == "invalid_request"
    validate(contract, response, API, "post")
    assert set(response.json()) == {"code", "message", "request_id"}


def test_case_queue_uses_tie_breaker_and_filter_bound_cursor(client, database, contract):
    ids = [submit(client, f"case-{index}").json()["id"] for index in range(4)]
    with connect_database(database) as db:
        db.execute("UPDATE support_cases SET created_at_ms = 1000")
        db.execute(
            """
            UPDATE runs SET status = 'escalated', outcome = 'referred', resolution_code = 'needs_review',
                            finished_at_ms = updated_at_ms WHERE case_id = ?
            """,
            (ids[0],),
        )
    first = client.get(API, headers=AUTH, params={"status": "queued", "limit": 2})
    assert first.status_code == 200
    validate(contract, first, API, "get")
    cursor = first.json()["next_cursor"]
    second = client.get(API, headers=AUTH, params={"status": "queued", "limit": 2, "cursor": cursor})
    assert second.status_code == 200 and second.json()["next_cursor"] is None
    items = [*first.json()["items"], *second.json()["items"]]
    assert [case["id"] for case in items] == sorted(ids[1:], reverse=True)
    mismatch = client.get(API, headers=AUTH, params={"status": "escalated", "cursor": cursor})
    assert mismatch.status_code == 422 and mismatch.json()["code"] == "invalid_cursor"
    malformed = client.get(API, headers=AUTH, params={"cursor": "???!!"})
    assert malformed.status_code == 422


def stage_review(client, database, key):
    case = submit(client, key).json()
    flow = [[function_call("lookup_order", 1)], [function_call("check_return_policy", 2)]]
    with connect_database(database) as db, scripted_openai(flow) as (model, _):
        work_once(db, run_id=case["run_id"], client=model)
    return case


def test_review_case_trace_and_ledger_follow_real_worker(client, database, contract):
    case = stage_review(client, database, "review")
    path = f"{API}/{case['id']}"
    pending = client.get(path, headers=AUTH).json()
    assert pending["status"] == "awaiting_approval" and pending["refund"] is None
    approval_id = pending["approval"]["id"]
    decision_path = f"{path}/approvals/{approval_id}/decision"
    approved = client.post(decision_path, headers=AUTH, json={"decision": "approve", "note": "  Verified. "})
    assert approved.status_code == 200
    assert approved.json()["status"] == "queued" and approved.json()["refund"] is None
    assert approved.json()["approval"]["decided_by"] == "test-operator"
    validate(contract, approved, f"{API}/{{case_id}}/approvals/{{approval_id}}/decision", "post")
    with connect_database(database) as db:
        abandoned, _ = checkpoints.claim_ready_run(db, case["run_id"])
        expiry = inspect_run(db, case["run_id"]).lease_until_ms
        with patch.object(checkpoints, "current_time_ms", return_value=expiry):
            work_once(db, run_id=case["run_id"])
        db.execute(
            """
            INSERT INTO run_events (run_id, sequence, kind, actor_type, details_json, occurred_at_ms)
            SELECT ?, max(sequence) + 1, 'tool.completed', 'system', ?, max(occurred_at_ms)
            FROM run_events WHERE run_id = ?
            """,
            (
                case["run_id"], json.dumps({
                    "provider_payload": "raw transcript", "call_id": "contains private text",
                    "reason": "private note", "checkpoint": 99, "phase": "done",
                }), case["run_id"],
            ),
        )
    replay = client.post(decision_path, headers=AUTH, json={"decision": "approve", "note": "Verified."})
    assert replay.status_code == 200 and replay.json()["status"] == "completed"
    assert replay.json()["refund"]["amount_cents"] == 12_000
    conflict = client.post(decision_path, headers=AUTH, json={"decision": "deny"})
    assert conflict.status_code == 409 and conflict.json()["code"] == "approval_conflict"
    other = submit(client, "other-case").json()
    wrong_case = client.post(f"{API}/{other['id']}/approvals/{approval_id}/decision", headers=AUTH, json={"decision": "approve"})
    assert wrong_case.status_code == 404 and wrong_case.json()["code"] == "approval_not_found"

    detail = client.get(path, headers=AUTH)
    assert detail.json()["outcome"] == "refunded"
    assert detail.json()["recoveries"] == 1
    assert "operation_key" not in detail.json()["refund"]
    validate(contract, detail, f"{API}/{{case_id}}", "get")

    trace_path = f"{path}/trace"
    events, after = [], 0
    while after is not None:
        response = client.get(trace_path, headers=AUTH, params={"after": after, "limit": 3})
        assert response.status_code == 200
        validate(contract, response, f"{API}/{{case_id}}/trace", "get")
        events.extend(response.json()["items"])
        after = response.json()["next_after"]
    assert len(events) > 3 and [event["sequence"] for event in events] == list(range(1, len(events) + 1))
    lookup = next(item for item in events if item["details"].get("order_status"))
    assert lookup["details"]["order_status"] == "delivered"
    policy = next(item for item in events if item["kind"] == "approval.requested")
    assert policy["details"]["decision_code"] == "approval_required"
    recovery = next(item for item in events if item["kind"] == "run.recovered")
    assert recovery["details"]["previous_lease_version"] == abandoned.version
    assert recovery["details"]["lease_version"] == abandoned.version + 1
    assert sum(item["kind"] == "approval.approved" for item in events) == 1
    assert sum(item["kind"] == "refund.recorded" for item in events) == 1
    assert events[-1]["details"] == {"checkpoint": 99, "phase": "done"}


def test_denial_is_visible_as_escalation_and_absent_refund(client, database, contract):
    case = stage_review(client, database, "deny")
    path = f"{API}/{case['id']}"
    approval_id = client.get(path, headers=AUTH).json()["approval"]["id"]
    denied = client.post(f"{path}/approvals/{approval_id}/decision", headers=AUTH, json={"decision": "deny"})
    assert denied.status_code == 200 and denied.json()["status"] == "escalated"
    assert denied.json()["refund"] is None and denied.json()["resolution_code"] == "approval_denied"
    trace = client.get(f"{path}/trace", headers=AUTH)
    validate(contract, trace, f"{API}/{{case_id}}/trace", "get")
    assert trace.json()["items"][-1]["kind"] == "case.escalated"


@pytest.mark.parametrize("tail", ("", "/trace"))
def test_missing_case_has_contract_error(client, contract, tail):
    response = client.get(f"{API}/{uuid4()}{tail}", headers=AUTH)
    assert response.status_code == 404
    validate(contract, response, f"{API}/{{case_id}}{tail}", "get")


def test_metrics_count_inclusive_cohort_and_nearest_rank_p95(client, database, contract):
    cutoff = 1_700_000_000_000
    cases = [submit(client, f"metric-{i}").json()["id"] for i in range(22)]
    with connect_database(database) as db:
        db.execute("UPDATE support_cases SET created_at_ms = ?", (cutoff,))
        for index, case_id in enumerate(cases[:20], 1):
            db.execute(
                """
                UPDATE runs SET status = 'completed', outcome = 'order_status', resolution_code = 'order_status',
                                finished_at_ms = ?, recoveries = ? WHERE case_id = ?
                """,
                (cutoff + index * 100, 2 if index == 1 else 0, case_id),
            )
        db.execute("UPDATE support_cases SET created_at_ms = ? WHERE id = ?", (cutoff - 1, cases[-1]))

    since = utc_time(cutoff).astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat()
    response = client.get("/v1/metrics", headers=AUTH, params={"since": since})
    assert response.status_code == 200
    validate(contract, response, "/v1/metrics", "get")
    metric = response.json()
    assert metric["case_count"] == 21 and metric["recovered_runs"] == 1
    assert metric["status_counts"] == {
        "queued": 1, "running": 0, "awaiting_approval": 0, "completed": 20, "escalated": 0, "failed": 0,
    }
    assert metric["p95_elapsed_ms"] == 1900
    since_after = (utc_time(cutoff) + timedelta(microseconds=1)).isoformat()
    empty = client.get("/v1/metrics", headers=AUTH, params={"since": since_after}).json()
    assert empty["case_count"] == 0 and empty["p95_elapsed_ms"] is None
    default = client.get("/v1/metrics", headers=AUTH).json()
    assert default["case_count"] == 0 and default["p95_elapsed_ms"] is None


def test_missing_database_returns_temporary_error(tmp_path, contract):
    settings = OperatorSettings(tmp_path / "missing.sqlite3", "test-operator", "operator-test-token")
    with TestClient(create_app(settings)) as client:
        response = client.get("/v1/metrics", headers=AUTH)
    assert response.status_code == 503 and response.json()["code"] == "storage_unavailable"
    validate(contract, response, "/v1/metrics", "get")
