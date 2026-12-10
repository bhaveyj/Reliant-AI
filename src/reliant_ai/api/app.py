from dataclasses import dataclass, field
from datetime import UTC, datetime
import os
from pathlib import Path
import sqlite3
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AwareDatetime

from reliant_ai.agent.baseline import DEFAULT_MODEL_ID, DEFAULT_PROMPT_VERSION
from reliant_ai.domain.approvals import ApprovalNotFound, DecisionConflict, Reviewer, authenticate_reviewer
from reliant_ai.domain.cases import INTAKE_KEY, CaseInput, IdempotencyConflict, RunVersions
from reliant_ai.domain.returns import DEFAULT_POLICY_VERSION
from reliant_ai.storage.approvals import record_decision
from reliant_ai.storage.database import connect_database
from reliant_ai.storage.intake import submit_case

from . import views
from .models import ApprovalDecision, Case, CasePage, CaseSubmission, Error, Metrics, RunStatus, TracePage


@dataclass(frozen=True, slots=True)
class OperatorSettings:
    database_path: Path
    operator_id: str
    operator_token: str = field(repr=False)

    def __post_init__(self) -> None:
        if not self.operator_id.strip() or not self.operator_token.strip():
            raise ValueError("Configure RELIANT_OPERATOR_ID and RELIANT_OPERATOR_TOKEN before starting the API.")

    @classmethod
    def from_env(cls) -> "OperatorSettings":
        return cls(
            Path(os.environ.get("RELIANT_DB_PATH", "data/reliant.sqlite3")),
            os.environ.get("RELIANT_OPERATOR_ID", ""),
            os.environ.get("RELIANT_OPERATOR_TOKEN", ""),
        )


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code

    def response(self) -> JSONResponse:
        error = Error(code=self.code, message=str(self), request_id=uuid4())
        headers = {"WWW-Authenticate": "Bearer"} if self.status == 401 else None
        return JSONResponse(error.model_dump(mode="json"), status_code=self.status, headers=headers)


def _settings(request: Request) -> OperatorSettings:
    return request.app.state.operator_settings


Settings = Annotated[OperatorSettings, Depends(_settings)]
operator_bearer = HTTPBearer(
    auto_error=False, scheme_name="OperatorBearer",
    description="Configured demo credential mapped by the server to an operator ID.",
)


def _require_operator(
    settings: Settings,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(operator_bearer)],
) -> Reviewer:
    try:
        return authenticate_reviewer(
            settings.operator_id, settings.operator_token, credentials.credentials if credentials else "",
        )
    except ValueError as error:
        raise ApiError(401, "invalid_credentials", "A valid operator bearer token is required.") from error


Operator = Annotated[Reviewer, Depends(_require_operator)]
Limit = Annotated[int, Query(ge=1, le=100, description="Maximum items per page.")]
VALIDATION_ERROR = {422: {"model": Error, "description": "Invalid request."}}
NOT_FOUND_ERROR = {404: {"model": Error, "description": "Case or related resource missing."}}
CONFLICT_ERROR = {409: {"model": Error, "description": "Request conflicts with stored state."}}
router = APIRouter(
    prefix="/v1", dependencies=[Depends(_require_operator)],
    responses={
        **VALIDATION_ERROR,
        401: {"model": Error, "description": "Invalid operator credentials."},
        503: {"model": Error, "description": "Temporary storage unavailability."},
        "default": {"model": Error, "description": "Unexpected error."},
    },
)


def _case_or_404(db: sqlite3.Connection, case_id: UUID) -> Case:
    case = views.read_case(db, case_id)
    if case is None:
        raise ApiError(404, "case_not_found", "The case was not found.")
    return case


@router.post(
    "/cases", operation_id="createCase", status_code=201,
    summary="Submit a support ticket and queue its run",
    responses={
        **CONFLICT_ERROR,
        200: {"model": Case, "description": "Matching submission replayed."},
        201: {
            "description": "Case and run created.",
            "headers": {"Location": {"schema": {"type": "string", "format": "uri-reference"}}},
        },
    },
)
def create_case(
    submission: CaseSubmission,
    response: Response,
    settings: Settings,
    operator: Operator,
    key: Annotated[str, Header(alias="Idempotency-Key", pattern=f"^{INTAKE_KEY.pattern}$")],
) -> Case:
    with connect_database(settings.database_path) as db:
        try:
            result = submit_case(
                db, actor_id=operator.id, idempotency_key=key,
                payload=CaseInput(**submission.model_dump()),
                versions=RunVersions(DEFAULT_MODEL_ID, DEFAULT_PROMPT_VERSION, DEFAULT_POLICY_VERSION),
            )
        except IdempotencyConflict as error:
            raise ApiError(409, "idempotency_conflict", str(error)) from error
        except ValueError as error:
            raise ApiError(422, "invalid_request", "The case submission is invalid.") from error
        case = _case_or_404(db, UUID(result.case_id))
    if result.created:
        response.headers["Location"] = f"/v1/cases/{result.case_id}"
    else:
        response.status_code = 200
    return case


@router.get("/cases", operation_id="listCases", summary="List the operator queue newest first")
def list_cases(
    settings: Settings,
    status: RunStatus | None = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=512, description="Cursor for the active status filter.")] = None,
    limit: Limit = 25,
) -> CasePage:
    with connect_database(settings.database_path) as db:
        try:
            return views.list_cases(db, status=status, cursor=cursor, limit=limit)
        except views.InvalidCursor as error:
            raise ApiError(422, "invalid_cursor", "The cursor is invalid for this status filter.") from error


@router.get(
    "/cases/{case_id}", operation_id="getCase", summary="Read the case and its run, approval, and refund",
    responses=NOT_FOUND_ERROR,
)
def get_case(case_id: UUID, settings: Settings) -> Case:
    with connect_database(settings.database_path) as db:
        return _case_or_404(db, case_id)


@router.post(
    "/cases/{case_id}/approvals/{approval_id}/decision", operation_id="decideApproval",
    summary="Approve or deny the stored refund proposal", responses={**NOT_FOUND_ERROR, **CONFLICT_ERROR},
)
def decide_approval(
    case_id: UUID, approval_id: UUID, decision: ApprovalDecision, settings: Settings, operator: Operator
) -> Case:
    with connect_database(settings.database_path) as db:
        try:
            record_decision(
                db, case_id=str(case_id), approval_id=str(approval_id), reviewer=operator,
                decision=decision.decision, note=decision.note,
            )
        except ApprovalNotFound as error:
            raise ApiError(404, "approval_not_found", str(error)) from error
        except DecisionConflict as error:
            raise ApiError(409, "approval_conflict", str(error)) from error
        return _case_or_404(db, case_id)


@router.get(
    "/cases/{case_id}/trace", operation_id="getCaseTrace", summary="Read redacted execution and audit events",
    responses=NOT_FOUND_ERROR,
)
def get_trace(
    case_id: UUID, settings: Settings,
    after: Annotated[int, Query(ge=0, description="Return events after this sequence.")] = 0,
    limit: Limit = 25,
) -> TracePage:
    with connect_database(settings.database_path) as db:
        trace = views.read_trace(db, case_id, after=after, limit=limit)
    if trace is None:
        raise ApiError(404, "case_not_found", "The case was not found.")
    return trace


@router.get("/metrics", operation_id="getMetrics", summary="Summarize workflow outcomes and end-to-end duration")
def get_metrics(
    settings: Settings,
    since: Annotated[
        AwareDatetime | None,
        Query(description="Inclusive case creation time. Defaults to seven days ago. Duration includes approval wait."),
    ] = None,
) -> Metrics:
    with connect_database(settings.database_path) as db:
        return views.read_metrics(db, since, now=datetime.now(UTC))


def create_app(settings: OperatorSettings | None = None) -> FastAPI:
    app = FastAPI(
        title="Reliant AI Operator API", version="0.1.0",
        description="Inspect support cases, review refund proposals, and monitor the simulated storefront.",
    )
    app.state.operator_settings = settings if settings is not None else OperatorSettings.from_env()
    app.include_router(router)

    @app.exception_handler(ApiError)
    async def api_error(_: Request, error: ApiError) -> JSONResponse:
        return error.response()

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, error: RequestValidationError) -> JSONResponse:
        return ApiError(422, "invalid_request", "Check the request parameters and body.").response()

    @app.exception_handler(sqlite3.Error)
    async def database_error(_: Request, error: sqlite3.Error) -> JSONResponse:
        primary_code = getattr(error, "sqlite_errorcode", 0) & 0xFF
        if primary_code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_CANTOPEN):
            return ApiError(503, "storage_unavailable", "The case database is temporarily unavailable.").response()
        return ApiError(500, "internal_error", "The request could not be completed.").response()

    @app.exception_handler(Exception)
    async def unexpected_error(_: Request, error: Exception) -> JSONResponse:
        return ApiError(500, "internal_error", "The request could not be completed.").response()

    return app
