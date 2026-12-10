from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from hashlib import sha256
import json
import re


REFERENCE = re.compile(r"[A-Za-z0-9._-]{1,64}")
INTAKE_KEY = re.compile(r"[A-Za-z0-9._-]{1,128}")


class CaseIntent(StrEnum):
    ORDER_INQUIRY = "order_inquiry"
    REFUND_REQUEST = "refund_request"


class IdempotencyConflict(ValueError):
    """An operator reused an intake key for a different request."""


@dataclass(frozen=True, slots=True)
class CaseInput:
    customer_ref: str
    intent: str
    message: str
    order_ref: str | None = None

    def normalized(self) -> "CaseInput":
        if not REFERENCE.fullmatch(self.customer_ref):
            raise ValueError("customer_ref must contain 1–64 letters, digits, dots, underscores, or hyphens.")
        if self.order_ref is not None and not REFERENCE.fullmatch(self.order_ref):
            raise ValueError("order_ref must contain 1–64 letters, digits, dots, underscores, or hyphens.")
        if self.intent not in CaseIntent:
            raise ValueError("intent must be order_inquiry or refund_request.")

        message = self.message.strip()
        if not message or len(self.message) > 4000:
            raise ValueError("message must contain non-whitespace text and be at most 4000 characters.")
        return replace(self, message=message)

    def fingerprint(self) -> str:
        canonical = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class RunVersions:
    model_id: str
    prompt_version: str
    policy_version: str

    def __post_init__(self) -> None:
        if not all(value.strip() for value in (self.model_id, self.prompt_version, self.policy_version)):
            raise ValueError("The model, prompt, and policy versions must each be specified.")


@dataclass(frozen=True, slots=True)
class IntakeResult:
    case_id: str
    run_id: str
    status: str
    created_at_ms: int
    created: bool
