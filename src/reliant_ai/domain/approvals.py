from dataclasses import dataclass
from enum import StrEnum
from hmac import compare_digest


class ReviewDecision(StrEnum):
    APPROVE = "approve"
    DENY = "deny"


class DecisionConflict(ValueError):
    """The approval already has a different decision."""


class ApprovalNotFound(ValueError):
    """The case does not contain the requested approval."""


@dataclass(frozen=True, slots=True)
class Reviewer:
    id: str


@dataclass(frozen=True, slots=True)
class ApprovalProposal:
    id: str
    order_ref: str
    amount_cents: int


@dataclass(frozen=True, slots=True)
class ApprovalReview:
    id: str
    order_ref: str
    amount_cents: int
    status: str
    requested_at_ms: int
    decided_at_ms: int | None
    decided_by: str | None
    decision_note: str | None


def authenticate_reviewer(reviewer_id: str, expected_token: str, supplied_token: str) -> Reviewer:
    if not reviewer_id.strip() or not expected_token.strip():
        raise ValueError("Configure RELIANT_REVIEWER_ID and RELIANT_REVIEWER_TOKEN before recording a decision.")
    if not compare_digest(expected_token.encode("utf-8"), supplied_token.encode("utf-8")):
        raise ValueError("Invalid reviewer token.")
    return Reviewer(reviewer_id.strip())
