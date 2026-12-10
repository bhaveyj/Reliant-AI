from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

from reliant_ai.domain.approvals import ReviewDecision
from reliant_ai.domain.cases import REFERENCE, CaseIntent


Reference = Annotated[str, StringConstraints(pattern=f"^{REFERENCE.pattern}$")]
CaseMessage = Annotated[str, StringConstraints(min_length=1, max_length=4000, pattern=r"\S")]
DecisionNote = Annotated[str, StringConstraints(max_length=1000)]


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    ESCALATED = "escalated"
    FAILED = "failed"


class CaseSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_ref: Reference
    order_ref: Reference | None = None
    intent: CaseIntent
    message: CaseMessage

    @field_validator("message")
    @classmethod
    def no_null_character(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("A case message cannot contain a null character.")
        return value


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: ReviewDecision
    note: DecisionNote | None = None


class Approval(BaseModel):
    id: UUID
    order_ref: str
    amount_cents: int
    status: Literal["pending", "approved", "denied"]
    decided_at: datetime | None
    decided_by: str | None
    decision_note: str | None


class Refund(BaseModel):
    id: UUID
    order_ref: str
    amount_cents: int
    created_at: datetime


class Case(BaseModel):
    id: UUID
    run_id: UUID
    customer_ref: str
    order_ref: str | None
    intent: CaseIntent
    message: str
    status: RunStatus
    outcome: Literal["order_status", "refunded", "referred", "system_error"] | None
    resolution_code: str | None
    reply: str | None
    approval: Approval | None
    refund: Refund | None
    recoveries: int
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None


class CasePage(BaseModel):
    items: list[Case]
    next_cursor: str | None


class TraceEvent(BaseModel):
    sequence: int
    kind: str
    actor_type: Literal["operator", "worker", "system"]
    actor_id: str | None
    occurred_at: datetime
    details: dict[str, str | int | bool]


class TracePage(BaseModel):
    items: list[TraceEvent]
    next_after: int | None


class StatusCounts(BaseModel):
    queued: int
    running: int
    awaiting_approval: int
    completed: int
    escalated: int
    failed: int


class Metrics(BaseModel):
    since: datetime
    generated_at: datetime
    case_count: int
    status_counts: StatusCounts
    recovered_runs: int
    p95_elapsed_ms: int | None


class Error(BaseModel):
    code: str
    message: str
    request_id: UUID
