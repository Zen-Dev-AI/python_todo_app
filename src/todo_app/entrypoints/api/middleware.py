"""ASGI middleware: request context, access logs, and request body limits.

Request context: a request ID on every log line, and one access log per request.

Written as a pure ASGI middleware rather than with Starlette's
``BaseHTTPMiddleware``: the latter wraps the response body in an extra task
and is known to break streaming and ``contextvars`` propagation. A pure ASGI
middleware is just an async callable that wraps the next app.
"""

import re
import time
import uuid
from collections.abc import Mapping
from http import HTTPStatus

import structlog
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from todo_app.entrypoints.api.errors import problem

log = structlog.stdlib.get_logger("todo_app.access")

# Accept a caller's request ID only if it looks sane (no log injection).
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope["headers"])
        incoming = headers.get(b"x-request-id", b"").decode("latin-1")
        request_id = incoming if _REQUEST_ID.match(incoming) else uuid.uuid4().hex
        owner = headers.get(b"x-user-id", b"").decode("latin-1")[:64] or None

        # contextvars are per-task, so concurrent requests never see each
        # other's values; clear first in case this task handled one before.
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id, owner_id=owner)

        status_code = 500
        start = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                message.setdefault("headers", [])
                message["headers"].append((b"x-request-id", request_id.encode()))
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            if scope["path"] not in {"/healthz", "/readyz"}:
                log.info(
                    "request",
                    method=scope["method"],
                    path=scope["path"],
                    status=status_code,
                    duration_ms=round((time.perf_counter() - start) * 1000, 2),
                )
            structlog.contextvars.clear_contextvars()


class _BodyTooLarge(Exception):  # noqa: N818 (a signal, not an error to report)
    """Raised from ``receive`` to stop the app reading an oversized body."""


class BodySizeLimitMiddleware:
    """Reject a request body over its route's limit *while it is received*.

    ``UploadFile`` makes FastAPI read and spool the whole multipart body before
    the route runs, so a check inside the route comes too late, and a chunked
    upload has no ``Content-Length`` to check up front. This wraps ``receive``
    and counts bytes as they arrive: at the limit it stops reading and answers
    413, so at most ``limit`` bytes (plus one chunk) are ever buffered.

    FastAPI turns an exception raised while parsing a body into its own 400
    response, so once the limit trips, this middleware drops whatever the app
    sends and sends the 413 itself. ``limits`` maps (method, path) to bytes.
    """

    def __init__(self, app: ASGIApp, *, limits: Mapping[tuple[str, str], int]) -> None:
        self.app = app
        self.limits = dict(limits)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limit = (
            self.limits.get((scope["method"], scope["path"]))
            if scope["type"] == "http"
            else None
        )
        if limit is None:
            await self.app(scope, receive, send)
            return

        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            await self._reject(scope, receive, send, limit)  # don't read any of it
            return

        received = 0
        tripped = False

        async def counting_receive() -> Message:
            nonlocal received, tripped
            if tripped:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    tripped = True
                    raise _BodyTooLarge
            return message

        async def guarded_send(message: Message) -> None:
            if not tripped:  # after the trip, the app's own answer is dropped
                await send(message)

        try:
            await self.app(scope, counting_receive, guarded_send)
        except Exception:
            # Ours, or whatever the app turned it into (Starlette's error
            # middleware re-raises after sending its 500, which we dropped).
            if not tripped:
                raise
        if tripped:
            log.warning("request_body_too_large", path=scope["path"], limit=limit)
            await self._reject(scope, receive, send, limit)

    @staticmethod
    async def _reject(scope: Scope, receive: Receive, send: Send, limit: int) -> None:
        response = problem(
            Request(scope),
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            "document_too_large",
            f"the request body is over the {limit}-byte limit",
            # Tell HTTP/1.1 clients we stop reading: the connection can't be reused.
            headers={"connection": "close"},
        )
        await response(scope, receive, send)
