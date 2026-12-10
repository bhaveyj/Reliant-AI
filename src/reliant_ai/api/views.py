from base64 import b64decode, urlsafe_b64encode
from datetime import UTC, datetime, timedelta
import json
import re
import sqlite3
from uuid import UUID

from reliant_ai.agent.tools import TOOL_DESCRIPTIONS
from reliant_ai.domain.cases import REFERENCE, CaseIntent
from reliant_ai.domain.returns import DecisionCode

from .models import Approval, Case, CasePage, Metrics, Refund, RunStatus, StatusCounts, TraceEvent, TracePage


EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MILLISECOND = timedelta(milliseconds=1)
SQLITE_MAX_INTEGER = 2**63 - 1

CASE_SELECT = """
SELECT c.id, c.customer_ref, c.order_ref, c.intent, c.message, c.created_at_ms,
       r.id AS run_id, r.status, r.outcome, r.resolution_code, r.reply, r.recoveries,
       r.updated_at_ms, r.finished_at_ms,
       a.id AS approval_id, a.order_ref AS approval_order_ref, a.amount_cents AS approval_amount,
       a.status AS approval_status, a.decided_at_ms, a.decided_by, a.decision_note,
       f.id AS refund_id, f.order_ref AS refund_order_ref, f.amount_cents AS refund_amount,
       f.created_at_ms AS refund_created_at_ms
FROM support_cases AS c
JOIN runs AS r ON r.case_id = c.id
LEFT JOIN approvals AS a ON a.run_id = r.id
LEFT JOIN refunds AS f ON f.run_id = r.id
"""

DECISION_CODES = {code.value for code in DecisionCode}
TRACE_ENUMS = {
    "phase": {"need_model", "tool_planned", "approval_pending", "done"},
    "tool": {*TOOL_DESCRIPTIONS, "unknown_tool"},
    "intent": {intent.value for intent in CaseIntent},
    "order_status": {"placed", "shipped", "delivered", "cancelled"},
    "outcome": {"order_status", "refunded", "referred", "system_error"},
    "reason": DECISION_CODES | {"needs_review", "model_failed", "retry_budget_exhausted"},
    "decision_code": DECISION_CODES | {"invalid_arguments", "unknown_tool"},
}
TRACE_NUMBERS = {"checkpoint", "lease_version", "previous_lease_version", "retry_attempts", "amount_cents"}
TRACE_UUIDS = {"approval_id", "refund_id", "reconciled_refund_id"}
CALL_ID = re.compile(r"call_[A-Za-z0-9_-]{1,123}")


class InvalidCursor(ValueError):
    """The cursor cannot be used with this queue filter."""


def utc_time(milliseconds: int) -> datetime:
    return EPOCH + milliseconds * MILLISECOND


def _optional_time(milliseconds: int | None) -> datetime | None:
    return None if milliseconds is None else utc_time(milliseconds)


def _case(row: sqlite3.Row) -> Case:
    approval = None
    if row["approval_id"] is not None:
        approval = Approval(
            id=row["approval_id"], order_ref=row["approval_order_ref"], amount_cents=row["approval_amount"],
            status=row["approval_status"], decided_at=_optional_time(row["decided_at_ms"]),
            decided_by=row["decided_by"], decision_note=row["decision_note"],
        )
    refund = None
    if row["refund_id"] is not None:
        refund = Refund(
            id=row["refund_id"], order_ref=row["refund_order_ref"], amount_cents=row["refund_amount"],
            created_at=utc_time(row["refund_created_at_ms"]),
        )
    return Case(
        id=row["id"], run_id=row["run_id"], customer_ref=row["customer_ref"], order_ref=row["order_ref"],
        intent=row["intent"], message=row["message"], status=row["status"], outcome=row["outcome"],
        resolution_code=row["resolution_code"], reply=row["reply"], approval=approval, refund=refund,
        recoveries=row["recoveries"], created_at=utc_time(row["created_at_ms"]),
        updated_at=utc_time(row["updated_at_ms"]), finished_at=_optional_time(row["finished_at_ms"]),
    )


def read_case(db: sqlite3.Connection, case_id: UUID) -> Case | None:
    row = db.execute(CASE_SELECT + " WHERE c.id = ?", (str(case_id),)).fetchone()
    return _case(row) if row is not None else None


def _decode_cursor(cursor: str, status: RunStatus | None) -> tuple[int, str]:
    try:
        raw = b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        position, case_id, cursor_status = json.loads(raw)
        if type(position) is int and 0 <= position <= SQLITE_MAX_INTEGER and cursor_status == status:
            return position, str(UUID(case_id))
    except (ValueError, TypeError, AttributeError):
        pass
    raise InvalidCursor("Invalid cursor for this status filter.")


def list_cases(db: sqlite3.Connection, *, status: RunStatus | None, cursor: str | None, limit: int) -> CasePage:
    timestamp, case_id = _decode_cursor(cursor, status) if cursor else (None, None)
    rows = db.execute(
        CASE_SELECT + """
        WHERE (? IS NULL OR r.status = ?) AND (? IS NULL OR (c.created_at_ms, c.id) < (?, ?))
        ORDER BY c.created_at_ms DESC, c.id DESC LIMIT ?
        """,
        (status, status, timestamp, timestamp, case_id, limit + 1),
    ).fetchall()
    next_cursor = None
    if len(rows) > limit:
        last = rows[limit - 1]
        position = json.dumps([last["created_at_ms"], last["id"], status], separators=(",", ":"))
        next_cursor = urlsafe_b64encode(position.encode("utf-8")).decode("ascii").rstrip("=")
    return CasePage(items=[_case(row) for row in rows[:limit]], next_cursor=next_cursor)


def read_trace(db: sqlite3.Connection, case_id: UUID, *, after: int, limit: int) -> TracePage | None:
    run = db.execute("SELECT id FROM runs WHERE case_id = ?", (str(case_id),)).fetchone()
    if run is None:
        return None
    rows = db.execute(
        """
        SELECT sequence, kind, actor_type, actor_id, occurred_at_ms, details_json
        FROM run_events WHERE run_id = ? AND sequence > ? ORDER BY sequence LIMIT ?
        """,
        (run["id"], min(after, SQLITE_MAX_INTEGER), limit + 1),
    ).fetchall()
    return TracePage(
        items=[
            TraceEvent(
                sequence=row["sequence"], kind=row["kind"], actor_type=row["actor_type"],
                actor_id=row["actor_id"], occurred_at=utc_time(row["occurred_at_ms"]),
                details=_trace_details(row["details_json"]),
            )
            for row in rows[:limit]
        ],
        next_after=rows[limit - 1]["sequence"] if len(rows) > limit else None,
    )


def _trace_details(encoded: str) -> dict[str, str | int | bool]:
    raw = json.loads(encoded)
    if not isinstance(raw, dict):
        return {}

    details = {}
    for key, value in raw.items():
        if key in TRACE_NUMBERS and type(value) is int and value >= 0:
            details[key] = value
        elif key == "refund_replayed" and type(value) is bool:
            details[key] = value
        elif isinstance(value, str):
            if key in TRACE_ENUMS and value in TRACE_ENUMS[key]:
                details[key] = value
            elif key == "order_ref" and REFERENCE.fullmatch(value):
                details[key] = value
            elif key == "call_id" and CALL_ID.fullmatch(value):
                details[key] = value
            elif key in TRACE_UUIDS:
                try:
                    details[key] = str(UUID(value))
                except ValueError:
                    pass
    return details


def read_metrics(db: sqlite3.Connection, since: datetime | None, *, now: datetime) -> Metrics:
    since = since if since is not None else now - timedelta(days=7)
    # A fractional millisecond belongs after the preceding whole-millisecond row.
    lower_bound, remainder = divmod(since - EPOCH, MILLISECOND)
    counts = {status.value: 0 for status in RunStatus}
    recovered = 0
    durations = []
    for row in db.execute(
        """
        SELECT r.status, r.recoveries, r.finished_at_ms, c.created_at_ms
        FROM support_cases AS c JOIN runs AS r ON r.case_id = c.id
        WHERE c.created_at_ms >= ?
        """,
        (lower_bound + bool(remainder),),
    ):
        counts[row["status"]] += 1
        recovered += row["recoveries"] > 0
        if row["finished_at_ms"] is not None:
            durations.append(max(0, row["finished_at_ms"] - row["created_at_ms"]))

    durations.sort()
    p95 = durations[(95 * len(durations) + 99) // 100 - 1] if durations else None
    return Metrics(
        since=since, generated_at=now, case_count=sum(counts.values()), status_counts=StatusCounts(**counts),
        recovered_runs=recovered, p95_elapsed_ms=p95,
    )
