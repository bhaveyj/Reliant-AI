from contextlib import contextmanager
import json

import httpx
from openai import OpenAI
import pytest

from reliant_ai.__main__ import main
from reliant_ai.agent.baseline import AgentError, DEFAULT_MODEL_ID, MAX_TOOL_CALLS, run_case
from reliant_ai.domain.cases import CaseInput, RunVersions
from reliant_ai.domain.returns import DAY_MS, DEFAULT_POLICY_VERSION
from reliant_ai.storage.database import connect_database, initialize_database
from reliant_ai.storage.demo import seed_demo_orders
from reliant_ai.storage.intake import submit_case
from reliant_ai.storage.refunds import list_refunds


def function_call(name, number, arguments="{}"):
    return {
        "type": "function_call",
        "id": f"fc_{number}",
        "call_id": f"call_{number}",
        "name": name,
        "arguments": arguments,
        "status": "completed",
    }


def message(text):
    return {
        "type": "message", "id": "msg_final", "role": "assistant", "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


@contextmanager
def scripted_openai(turns, before_request=None):
    requests = []

    def respond(request):
        assert request.method == "POST" and request.url.path == "/v1/responses"
        if before_request:
            before_request()
        payload = json.loads(request.content)
        requests.append(payload)
        turn = turns[len(requests) - 1]
        if isinstance(turn, httpx.Response):
            return turn
        return httpx.Response(200, json={
            "id": f"resp_{len(requests)}", "object": "response", "created_at": 1,
            "model": f"{payload['model']}-fixture", "status": "completed",
            "output": turn, "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
        })

    mock_http = httpx.Client(transport=httpx.MockTransport(respond))
    with OpenAI(
        api_key="fixture-token", base_url="https://openai.example.test/v1",
        http_client=mock_http, max_retries=0,
    ) as client:
        yield client, requests


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "agent.sqlite3"
    initialize_database(path)
    with connect_database(path) as database:
        seed_demo_orders(database)
        yield database


def case_run(database, order_ref, intent, key="agent", model=DEFAULT_MODEL_ID):
    return submit_case(
        database,
        actor_id="demo-operator",
        idempotency_key=key,
        payload=CaseInput("customer-101", intent, "Please help with this order.", order_ref),
        versions=RunVersions(model, "support-v1", DEFAULT_POLICY_VERSION),
    ).run_id


def tool_outputs(request):
    return {
        item["call_id"]: json.loads(item["output"])
        for item in request["input"]
        if item.get("type") == "function_call_output"
    }


def test_order_inquiry_uses_sdk_and_sends_matching_tool_output(db):
    run_id = case_run(db, "order-207", "order_inquiry", model="fixture-v1")
    reasoning_item = {
        "type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "fixture-opaque-item",
    }
    flow = [[reasoning_item, function_call("lookup_order", 1)], [message("Your order has shipped.")]]
    with scripted_openai(flow) as (client, requests):
        result = run_case(db, run_id, client)

    assert result.outcome == "order_status" and result.reply == "Your order has shipped."
    assert result.prompt_version == "support-v1" and result.model_id == f"{DEFAULT_MODEL_ID}-fixture"
    assert result.requested_model_id == DEFAULT_MODEL_ID
    assert len(requests) == 2
    first = requests[0]
    assert not first["store"] and not first["parallel_tool_calls"]
    assert json.loads(first["input"][0]["content"]) == {
        "intent": "order_inquiry", "message": "Please help with this order.",
    }
    assert {tool["name"] for tool in first["tools"]} == {"lookup_order", "check_return_policy", "request_refund"}
    assert all(tool["strict"] and not tool["parameters"]["additionalProperties"] for tool in first["tools"])
    assert requests[1]["input"][1:3] == flow[0]
    assert tool_outputs(requests[1]) == {"call_1": result.tool_calls[0].output}
    assert result.tool_calls[0].output["status"] == "shipped"
    assert list_refunds(db) == []


def refund_flow():
    return [
        [function_call("lookup_order", 1)],
        [function_call("check_return_policy", 2)],
        [function_call("request_refund", 3)],
        [message("A refund of $999.99 was issued.")],
    ]


def test_refund_runs_three_tools_and_confirms_the_actual_ledger_amount(db):
    run_id = case_run(db, "order-205", "refund_request")
    with scripted_openai(refund_flow()) as (client, requests):
        result = run_case(db, run_id, client)

    assert result.outcome == "refunded"
    assert "$65.00" in result.reply and "$999.99" not in result.reply
    assert [step.name for step in result.tool_calls] == ["lookup_order", "check_return_policy", "request_refund"]
    assert result.tool_calls[1].output["code"] == "eligible"
    assert tool_outputs(requests[-1]) == {step.call_id: step.output for step in result.tool_calls}
    refund, = list_refunds(db)
    assert result.tool_calls[-1].output["refund"]["id"] == refund.id
    assert result.tool_calls[-1].output["refund"]["amount_cents"] == refund.amount_cents == 6500


@pytest.mark.parametrize(
    ("name", "arguments", "error"),
    [
        ("request_refund", '{"order_ref":"another-customer"}', "invalid_arguments"),
        ("request_refund", "{", "invalid_arguments"),
        ("request_refund", "[]", "invalid_arguments"),
        ("unknown_action", "{}", "unknown_tool"),
    ],
)
def test_invalid_tool_calls_are_returned_to_model_without_execution(db, name, arguments, error):
    run_id = case_run(db, "order-205", "refund_request")
    with scripted_openai([[function_call(name, 1, arguments)], [message("Refund sent.")]]) as (client, requests):
        result = run_case(db, run_id, client)
    assert result.outcome == "needs_review"
    assert tool_outputs(requests[-1]) == {"call_1": {"error": error}}
    assert list_refunds(db) == []


@pytest.mark.parametrize(
    ("order_ref", "intent", "outcome"),
    [
        ("order-204", "refund_request", "approval_required"),
        ("order-205", "order_inquiry", "order_status"),
    ],
)
def test_approval_and_intent_checks_still_apply_to_model_tool_calls(db, order_ref, intent, outcome):
    run_id = case_run(db, order_ref, intent)
    flow = refund_flow()
    if intent == "order_inquiry":
        flow[-1] = [message("The order was delivered.")]
    with scripted_openai(flow) as (client, _):
        result = run_case(db, run_id, client)
    assert result.outcome == outcome
    assert result.tool_calls[-1].output["refund"] is None
    assert list_refunds(db) == []


def test_model_claim_without_a_refund_tool_returns_manual_review(db):
    run_id = case_run(db, "order-205", "refund_request")
    with scripted_openai([[message("Refund sent.")]]) as (client, _):
        result = run_case(db, run_id, client)
    assert result.outcome == "needs_review"
    assert list_refunds(db) == []


def test_tool_limit_blocks_an_additional_refund_call(db):
    run_id = case_run(db, "order-205", "refund_request")
    flow = [[function_call("lookup_order", i)] for i in range(MAX_TOOL_CALLS)]
    flow.append([function_call("request_refund", MAX_TOOL_CALLS)])
    with scripted_openai(flow) as (client, requests):
        with pytest.raises(AgentError, match="tool limit"):
            run_case(db, run_id, client)
    assert len(tool_outputs(requests[-1])) == MAX_TOOL_CALLS
    assert list_refunds(db) == []


@pytest.mark.parametrize(
    ("flow", "error"),
    [
        ([[function_call("lookup_order", 1), function_call("request_refund", 2)]], "multiple calls"),
        ([[function_call("lookup_order", 1)], [function_call("request_refund", 1)]], "duplicate function call"),
    ],
)
def test_invalid_provider_call_sequence_never_dispatches_refund(db, flow, error):
    run_id = case_run(db, "order-205", "refund_request")
    with scripted_openai(flow) as (client, _):
        with pytest.raises(AgentError, match=error):
            run_case(db, run_id, client)
    assert list_refunds(db) == []


def test_restart_after_provider_failure_reuses_committed_refund(db):
    run_id = case_run(db, "order-205", "refund_request")
    failing_flow = refund_flow()[:-1]
    failing_flow.append(httpx.Response(500, json={"error": {"message": "provider debug fixture"}}))
    with scripted_openai(failing_flow) as (client, _):
        with pytest.raises(AgentError, match="InternalServerError") as failure:
            run_case(db, run_id, client)
    assert "provider debug fixture" not in str(failure.value)
    original, = list_refunds(db)

    db.execute("UPDATE orders SET delivered_at_ms = delivered_at_ms - ? WHERE order_ref = 'order-205'", (40 * DAY_MS,))
    with scripted_openai(refund_flow()) as (client, _):
        result = run_case(db, run_id, client)
    assert result.outcome == "refunded" and list_refunds(db) == [original]
    assert result.tool_calls[1].output["code"] == "already_refunded"
    assert not result.tool_calls[2].output["created"]


def test_cli_explains_missing_key(monkeypatch, capsys):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert main(["run-case", "--run-id", "fixture-run"]) == 1
    assert "Set OPENAI_API_KEY" in capsys.readouterr().err
