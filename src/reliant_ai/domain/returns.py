from dataclasses import dataclass
from enum import StrEnum


DAY_MS = 86_400_000
RETURN_WINDOW_MS = 30 * DAY_MS
APPROVAL_THRESHOLD_CENTS = 10_000
DEFAULT_POLICY_VERSION = "returns-v1"


class DecisionCode(StrEnum):
    ELIGIBLE = "eligible"
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_DENIED = "approval_denied"
    APPROVAL_MISMATCH = "approval_mismatch"
    ORDER_UNAVAILABLE = "order_unavailable"
    NOT_DELIVERED = "not_delivered"
    NOT_RETURNABLE = "not_returnable"
    RETURN_WINDOW_EXPIRED = "return_window_expired"
    REFUND_INTENT_REQUIRED = "refund_intent_required"
    ALREADY_REFUNDED = "already_refunded"
    POLICY_UNAVAILABLE = "policy_unavailable"


@dataclass(frozen=True, slots=True)
class Order:
    order_ref: str
    status: str
    delivered_at_ms: int | None
    returnable: bool
    total_cents: int


@dataclass(frozen=True, slots=True)
class ReturnDecision:
    code: DecisionCode
    policy_version: str
    order_ref: str | None
    amount_cents: int | None


@dataclass(frozen=True, slots=True)
class RefundRecord:
    id: str
    operation_key: str
    order_ref: str
    run_id: str
    amount_cents: int
    created_at_ms: int
    approval_id: str | None = None


@dataclass(frozen=True, slots=True)
class RefundResult:
    decision: ReturnDecision
    refund: RefundRecord | None = None
    created: bool = False


def evaluate_return(order: Order | None, *, policy_version: str, now_ms: int) -> DecisionCode:
    if order is None:
        return DecisionCode.ORDER_UNAVAILABLE
    if policy_version != DEFAULT_POLICY_VERSION:
        return DecisionCode.POLICY_UNAVAILABLE
    if order.delivered_at_ms is None or order.status != "delivered" or order.delivered_at_ms > now_ms:
        return DecisionCode.NOT_DELIVERED
    if not order.returnable:
        return DecisionCode.NOT_RETURNABLE
    if now_ms - order.delivered_at_ms > RETURN_WINDOW_MS:
        return DecisionCode.RETURN_WINDOW_EXPIRED
    if order.total_cents >= APPROVAL_THRESHOLD_CENTS:
        return DecisionCode.APPROVAL_REQUIRED
    return DecisionCode.ELIGIBLE


def refund_reply(order_ref: str, cents: int) -> str:
    return f"Simulated refund recorded for {order_ref} for ${cents // 100}.{cents % 100:02d}."
