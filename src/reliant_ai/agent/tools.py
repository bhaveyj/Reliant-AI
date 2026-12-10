from dataclasses import asdict
import json
import sqlite3
from typing import Any

from openai.types.responses import FunctionToolParam

from reliant_ai.domain.returns import RefundResult
from reliant_ai.storage.checkpoints import Claim
from reliant_ai.storage.refunds import check_return_policy, lookup_order, request_refund


TOOL_DESCRIPTIONS = {
    "lookup_order": "Read the current order status for the case's verified customer and order.",
    "check_return_policy": "Evaluate return eligibility for the order attached to this case.",
    "request_refund": (
        "Record a simulated refund for this case if policy allows it, or retrieve the result "
        "of the same run's previous successful refund request."
    ),
}

TOOLS: list[FunctionToolParam] = [
    {
        "type": "function",
        "name": name,
        "description": description,
        "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        "strict": True,
    }
    for name, description in TOOL_DESCRIPTIONS.items()
]


def execute_tool(
    connection: sqlite3.Connection, run_id: str, name: str, arguments: str, *, claim: Claim | None = None
) -> dict[str, Any]:
    if name not in TOOL_DESCRIPTIONS:
        return {"error": "unknown_tool"}
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError:
        return {"error": "invalid_arguments"}
    if parsed != {}:
        return {"error": "invalid_arguments"}

    if name == "lookup_order":
        order = lookup_order(connection, run_id)
        return asdict(order) if order else {"code": "order_unavailable"}
    if name == "check_return_policy":
        return asdict(check_return_policy(connection, run_id))

    return refund_tool_output(request_refund(connection, run_id, claim=claim))


def refund_tool_output(result: RefundResult) -> dict[str, Any]:
    return {
        "decision": asdict(result.decision),
        "refund": (
            {"id": result.refund.id, "order_ref": result.refund.order_ref, "amount_cents": result.refund.amount_cents}
            if result.refund
            else None
        ),
        "created": result.created,
    }
