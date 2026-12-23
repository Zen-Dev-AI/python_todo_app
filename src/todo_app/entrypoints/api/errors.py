"""Errors as RFC 9457 problem details (``application/problem+json``).

Every error response has the same shape::

    {"type": "https://todo.example/problems/task_not_found",
     "title": "Task not found", "status": 404, "detail": "...", "request_id": "..."}

Domain errors map to statuses here, in one table, so the domain never imports
anything HTTP.
"""

from http import HTTPStatus
from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from todo_app.domain.errors import (
    DependencyUnavailableError,
    DocumentTooLargeError,
    DomainError,
    IdempotencyKeyReusedError,
    InvalidInputError,
    NotFoundError,
    SourceAlreadyExistsError,
    StoredFileMissingError,
    SyncAlreadyActiveError,
    UnsupportedDocumentError,
    UpstreamError,
    VersionConflictError,
)

PROBLEM_BASE = "https://todo.example/problems/"
PROBLEM_JSON = "application/problem+json"

log = structlog.stdlib.get_logger(__name__)

# Most specific first: the first matching class wins.
STATUS_BY_ERROR: list[tuple[type[DomainError], HTTPStatus]] = [
    (NotFoundError, HTTPStatus.NOT_FOUND),
    (VersionConflictError, HTTPStatus.PRECONDITION_FAILED),
    (IdempotencyKeyReusedError, HTTPStatus.UNPROCESSABLE_CONTENT),
    (SourceAlreadyExistsError, HTTPStatus.CONFLICT),
    (SyncAlreadyActiveError, HTTPStatus.CONFLICT),
    (DocumentTooLargeError, HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
    (UnsupportedDocumentError, HTTPStatus.UNSUPPORTED_MEDIA_TYPE),
    (InvalidInputError, HTTPStatus.BAD_REQUEST),
    (DependencyUnavailableError, HTTPStatus.SERVICE_UNAVAILABLE),
    # Our side's fault, not the client's: file storage refused us, or lost a file.
    (UpstreamError, HTTPStatus.BAD_GATEWAY),
    (StoredFileMissingError, HTTPStatus.INTERNAL_SERVER_ERROR),
]


def status_for(error: DomainError) -> HTTPStatus:
    for error_type, status in STATUS_BY_ERROR:
        if isinstance(error, error_type):
            return status
    return HTTPStatus.BAD_REQUEST


def problem(
    request: Request,
    status: HTTPStatus,
    code: str,
    detail: str,
    *,
    headers: dict[str, str] | None = None,
    **extra: Any,
) -> JSONResponse:
    body = {
        "type": PROBLEM_BASE + code,
        "title": status.phrase,
        "status": int(status),
        "detail": detail,
        "instance": request.url.path,
        "request_id": structlog.contextvars.get_contextvars().get("request_id"),
        **extra,
    }
    return JSONResponse(
        body, status_code=status, media_type=PROBLEM_JSON, headers=headers
    )


async def _domain_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, DomainError)
    status = status_for(exc)
    headers = {"Retry-After": "5"} if status == HTTPStatus.SERVICE_UNAVAILABLE else None
    if status >= 500:
        log.warning("dependency_unavailable", error=str(exc), cause=repr(exc.__cause__))
    return problem(request, status, exc.code, str(exc), headers=headers)


async def _validation_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    errors = [
        {"loc": list(err["loc"]), "msg": err["msg"], "type": err["type"]}
        for err in exc.errors()
    ]
    return problem(
        request,
        HTTPStatus.UNPROCESSABLE_CONTENT,
        "validation_error",
        "the request is invalid",
        errors=errors,
    )


async def _http_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    status = HTTPStatus(exc.status_code)
    return problem(
        request,
        status,
        status.phrase.lower().replace(" ", "_"),
        str(exc.detail),
        headers=dict(exc.headers) if exc.headers else None,
    )


async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
    # Log with the traceback; never leak internals to the client.
    log.error("unhandled_error", error_type=type(exc).__name__, exc_info=exc)
    return problem(
        request,
        HTTPStatus.INTERNAL_SERVER_ERROR,
        "internal_error",
        "an unexpected error occurred",
    )


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(DomainError, _domain_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(Exception, _unhandled)
