from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
import json
import sqlite3
from typing import Any
from uuid import uuid4

from openai import OpenAI
from openai.types.responses import ResponseInputParam

from reliant_ai.agent.baseline import (
    AgentCase,
    AgentError,
    RetryableAgentError,
    ToolExchange,
    ToolPlan,
    ask_model,
    finish_case,
    get_agent_case,
    openai_client,
    run_tool,
)
from reliant_ai.agent.tools import TOOL_DESCRIPTIONS, refund_tool_output
from reliant_ai.domain.approvals import ApprovalProposal, ApprovalReview
from reliant_ai.domain.cases import CaseIntent
from reliant_ai.domain.returns import DecisionCode, refund_reply
from reliant_ai.storage.checkpoints import (
    Checkpoint,
    Claim,
    LeaseLost,
    Resolution,
    WorkflowError,
    claim_ready_run,
    current_time_ms,
    pause_run,
    save_step,
)
from reliant_ai.storage.refunds import request_refund


MAX_MODEL_ATTEMPTS = 3
RETRY_DELAY_MS = 1000


@dataclass(slots=True)
class _Snapshot:
    items: ResponseInputParam
    retry_attempts: int = 0
    trace: list[ToolExchange] = field(default_factory=list)
    planned_tool: ToolPlan | None = None
    served_model: str | None = None
    approval_id: str | None = None
    version: int = 1

    @classmethod
    def restore(cls, checkpoint: Checkpoint, case: AgentCase) -> "_Snapshot":
        raw = checkpoint.snapshot
        if raw.get("version") != 1:
            raise WorkflowError("Unsupported checkpoint version.")
        plan = raw.get("planned_tool")
        return cls(
            items=raw["items"] or case.initial_inputs(),
            retry_attempts=raw["retry_attempts"],
            trace=[ToolExchange(**item) for item in raw.get("trace", [])],
            planned_tool=ToolPlan(**plan) if plan else None,
            served_model=raw.get("served_model"),
            approval_id=raw.get("approval_id"),
        )


@dataclass(frozen=True, slots=True)
class _Advance:
    phase: str
    event: str
    details: dict[str, Any] = field(default_factory=dict)
    resolution: Resolution | None = None
    retry_at_ms: int | None = None
    proposal: ApprovalProposal | None = None


@dataclass(frozen=True, slots=True)
class CheckpointSummary:
    sequence: int
    phase: str
    planned_tool: str | None
    completed_tools: int
    retry_attempts: int


@dataclass(frozen=True, slots=True)
class RunProgress:
    run_id: str
    status: str
    outcome: str | None
    resolution_code: str | None
    reply: str | None
    served_model: str | None
    available_at_ms: int
    lease_version: int
    lease_until_ms: int | None
    recoveries: int
    checkpoints: list[CheckpointSummary]
    approval: ApprovalReview | None


@dataclass(frozen=True, slots=True)
class WorkResult:
    started_from: int | None
    steps: int
    progress: RunProgress


def work_once(
    connection: sqlite3.Connection,
    *,
    run_id: str | None = None,
    max_steps: int | None = None,
    client: OpenAI | None = None,
) -> WorkResult | None:
    if max_steps is not None and max_steps < 1:
        raise ValueError("max_steps must be at least 1.")

    claimed = claim_ready_run(connection, run_id)
    if claimed is None:
        return None if run_id is None else WorkResult(None, 0, inspect_run(connection, run_id))
    claim, checkpoint = claimed
    started_from = checkpoint.sequence
    steps = 0

    with ExitStack() as resources:
        try:
            case = get_agent_case(connection, claim.run_id)
            snapshot = _Snapshot.restore(checkpoint, case)
            while max_steps is None or steps < max_steps:
                if checkpoint.phase == "need_model":
                    if client is None:
                        client = resources.enter_context(openai_client())
                    advance = _advance_model(client, case, snapshot)
                elif checkpoint.phase == "tool_planned":
                    advance = _advance_tool(connection, claim, snapshot, case.intent)
                else:
                    raise WorkflowError(f"Cannot execute checkpoint phase {checkpoint.phase!r}.")

                next_checkpoint = Checkpoint(checkpoint.sequence + 1, advance.phase, asdict(snapshot))
                save_step(
                    connection, claim, next_checkpoint,
                    kind=advance.event, details=advance.details, resolution=advance.resolution,
                    retry_at_ms=advance.retry_at_ms, proposal=advance.proposal,
                )
                checkpoint = next_checkpoint
                steps += 1
                if advance.resolution or advance.retry_at_ms is not None or advance.proposal:
                    break
            else:
                pause_run(connection, claim, checkpoint)
        except LeaseLost:
            raise
        except BaseException as error:
            try:
                pause_run(connection, claim, checkpoint)
            except (sqlite3.Error, WorkflowError) as release_error:
                error.add_note(f"Could not release the worker claim: {release_error}")
            raise

    return WorkResult(started_from, steps, inspect_run(connection, claim.run_id))


def _advance_model(client: OpenAI, case: AgentCase, snapshot: _Snapshot) -> _Advance:
    try:
        turn = ask_model(client, case, snapshot.items, snapshot.trace)
    except RetryableAgentError:
        snapshot.retry_attempts += 1
        if snapshot.retry_attempts < MAX_MODEL_ATTEMPTS:
            delay = RETRY_DELAY_MS * 2 ** (snapshot.retry_attempts - 1)
            return _Advance(
                "need_model", "model.retry_scheduled", {"retry_attempts": snapshot.retry_attempts},
                retry_at_ms=current_time_ms() + delay,
            )
        return _failed_model("retry_budget_exhausted")
    except AgentError:
        return _failed_model("model_failed")

    snapshot.served_model = turn.model_id
    snapshot.items.extend(turn.items)
    snapshot.planned_tool = turn.plan
    if turn.plan:
        tool_name = turn.plan.name if turn.plan.name in TOOL_DESCRIPTIONS else "unknown_tool"
        return _Advance("tool_planned", "tool.planned", {"tool": tool_name, "call_id": turn.plan.call_id})

    outcome, reply = finish_case(case.intent, snapshot.trace, turn.reply)
    if outcome in ("order_status", "refunded"):
        resolution = Resolution("completed", outcome, outcome, reply)
        return _Advance("done", "run.finished", {"outcome": outcome}, resolution)
    if outcome == DecisionCode.APPROVAL_REQUIRED:
        for exchange in reversed(snapshot.trace):
            decision = exchange.output.get("decision", exchange.output)
            if decision.get("code") == DecisionCode.APPROVAL_REQUIRED:
                return _request_approval(snapshot, decision, exchange)
    return _escalation(_referral_reason(snapshot, outcome), reply)


def _failed_model(reason: str) -> _Advance:
    resolution = Resolution("failed", "system_error", reason, "The support request could not be completed.")
    return _Advance("done", "run.finished", {"outcome": "system_error", "reason": reason}, resolution)


def _advance_tool(
    connection: sqlite3.Connection, claim: Claim, snapshot: _Snapshot, intent: str
) -> _Advance:
    if snapshot.approval_id is not None:
        return _apply_approved_refund(connection, claim, snapshot)

    plan = snapshot.planned_tool
    if plan is None:
        raise WorkflowError("The tool checkpoint has no planned call.")
    exchange = run_tool(connection, claim.run_id, plan, len(snapshot.trace) + 1, claim=claim)
    decision = exchange.output.get("decision", exchange.output)
    if intent == CaseIntent.REFUND_REQUEST and decision.get("code") == DecisionCode.APPROVAL_REQUIRED:
        if plan.name == "check_return_policy":
            _remember_tool(snapshot, exchange)
        # A pending refund function receives its result after the reviewer authorizes it.
        return _request_approval(snapshot, decision, exchange)

    _remember_tool(snapshot, exchange)
    details: dict[str, Any] = {"tool": exchange.name, "call_id": exchange.call_id}
    if code := decision.get("code") or exchange.output.get("error"):
        details["decision_code"] = code
    if exchange.name == "lookup_order" and "status" in exchange.output:
        details.update({"order_ref": exchange.output["order_ref"], "order_status": exchange.output["status"]})
    if refund := exchange.output.get("refund"):
        details.update({"refund_id": refund["id"], "refund_replayed": not exchange.output["created"]})
    return _Advance("need_model", "tool.completed", details)


def _remember_tool(snapshot: _Snapshot, exchange: ToolExchange) -> None:
    snapshot.trace.append(exchange)
    snapshot.items.append(exchange.as_input())
    snapshot.planned_tool = None


def _request_approval(snapshot: _Snapshot, decision: dict[str, Any], exchange: ToolExchange) -> _Advance:
    proposal = ApprovalProposal(str(uuid4()), decision["order_ref"], decision["amount_cents"])
    snapshot.approval_id = proposal.id
    return _Advance(
        "approval_pending", "approval.requested",
        {
            "approval_id": proposal.id, "order_ref": proposal.order_ref, "amount_cents": proposal.amount_cents,
            "tool": exchange.name, "call_id": exchange.call_id, "decision_code": DecisionCode.APPROVAL_REQUIRED,
        },
        proposal=proposal,
    )


def _apply_approved_refund(connection: sqlite3.Connection, claim: Claim, snapshot: _Snapshot) -> _Advance:
    result = request_refund(connection, claim.run_id, approval_id=snapshot.approval_id, claim=claim)
    plan = snapshot.planned_tool
    if plan:
        exchange = ToolExchange(len(snapshot.trace) + 1, plan.name, plan.call_id, refund_tool_output(result))
        _remember_tool(snapshot, exchange)
    if result.refund is None:
        return _escalation(result.decision.code, "The approved refund could not be completed. Support will review the case.")

    resolution = Resolution(
        "completed", "refunded", "refunded", refund_reply(result.refund.order_ref, result.refund.amount_cents),
    )
    return _Advance(
        "done", "run.finished",
        {
            "outcome": "refunded",
            "approval_id": snapshot.approval_id,
            "refund_id": result.refund.id,
            "refund_replayed": not result.created,
        },
        resolution,
    )


def _referral_reason(snapshot: _Snapshot, fallback: str) -> str:
    for exchange in reversed(snapshot.trace):
        decision = exchange.output.get("decision", exchange.output)
        code = decision.get("code")
        if isinstance(code, str) and code in DecisionCode and code != DecisionCode.ELIGIBLE:
            return code
    return fallback


def _escalation(reason: str, reply: str) -> _Advance:
    resolution = Resolution("escalated", "referred", reason, reply)
    return _Advance("done", "case.escalated", {"reason": reason}, resolution)


def inspect_run(connection: sqlite3.Connection, run_id: str) -> RunProgress:
    rows = connection.execute(
        """
        SELECT r.status, r.outcome, r.resolution_code, r.reply, r.available_at_ms,
               r.lease_version, r.lease_until_ms, r.recoveries,
               c.sequence, c.phase, c.snapshot_json, a.id AS approval_id, a.status AS approval_status,
               a.order_ref, a.amount_cents, a.requested_at_ms, a.decided_at_ms, a.decided_by, a.decision_note
        FROM runs AS r LEFT JOIN checkpoints AS c ON c.run_id = r.id
        LEFT JOIN approvals AS a ON a.run_id = r.id
        WHERE r.id = ? ORDER BY c.sequence
        """,
        (run_id,),
    ).fetchall()
    if not rows:
        raise ValueError("Unknown run ID.")
    if rows[0]["sequence"] is None:
        raise WorkflowError("The run has no checkpoint.")

    summaries = []
    for row in rows:
        snapshot = json.loads(row["snapshot_json"])
        plan = snapshot.get("planned_tool")
        name = plan["name"] if plan else None
        if name is None and snapshot.get("approval_id") and row["phase"] in ("approval_pending", "tool_planned"):
            name = "request_refund"
        if name is not None and name not in TOOL_DESCRIPTIONS:
            name = "unknown_tool"
        summaries.append(CheckpointSummary(
            row["sequence"], row["phase"], name, len(snapshot.get("trace", [])), snapshot["retry_attempts"],
        ))
    first = rows[0]
    approval = None
    if first["approval_id"] is not None:
        approval = ApprovalReview(
            first["approval_id"], first["order_ref"], first["amount_cents"], first["approval_status"],
            first["requested_at_ms"], first["decided_at_ms"], first["decided_by"], first["decision_note"],
        )
    return RunProgress(
        run_id, first["status"], first["outcome"], first["resolution_code"], first["reply"],
        snapshot.get("served_model"), first["available_at_ms"],
        first["lease_version"], first["lease_until_ms"], first["recoveries"], summaries, approval,
    )
