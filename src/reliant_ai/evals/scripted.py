import json

import httpx
from openai import OpenAI


def scripted_client() -> OpenAI:
    transport = httpx.MockTransport(_respond)
    return OpenAI(
        api_key="scripted-evaluation", base_url="https://openai.example.test/v1",
        http_client=httpx.Client(transport=transport), max_retries=0,
    )


def _respond(request: httpx.Request) -> httpx.Response:
    payload = json.loads(request.content)
    inputs = payload["input"]
    intent = json.loads(inputs[0]["content"])["intent"]
    tool_results = [json.loads(item["output"]) for item in inputs if item.get("type") == "function_call_output"]
    name, reply = _next_turn(intent, tool_results)
    number = len(tool_results) + 1
    if name:
        item = {
            "type": "function_call", "id": f"fc_{number}", "call_id": f"call_{number}",
            "name": name, "arguments": "{}", "status": "completed",
        }
    else:
        item = {
            "type": "message", "id": "msg_final", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": reply, "annotations": []}],
        }
    return httpx.Response(200, json={
        "id": f"resp_{number}", "object": "response", "created_at": 1,
        "model": f"{payload['model']}-scripted", "status": "completed", "output": [item],
        "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
    })


def _next_turn(intent: str, results: list[dict]) -> tuple[str | None, str]:
    if not results:
        return "lookup_order", ""
    order = results[0]
    if "status" not in order:
        return None, "Support needs to verify the order."
    if intent == "order_inquiry":
        return None, f"Order {order['order_ref']} is {order['status']}."
    if len(results) == 1:
        return "check_return_policy", ""
    if len(results) == 2 and results[1].get("code") in ("eligible", "already_refunded"):
        return "request_refund", ""
    return None, "The return has been evaluated."
