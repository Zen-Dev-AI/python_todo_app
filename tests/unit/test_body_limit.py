"""BodySizeLimitMiddleware on a small app with a real UploadFile route."""

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, UploadFile

from todo_app.entrypoints.api.errors import install_error_handlers
from todo_app.entrypoints.api.middleware import (
    BodySizeLimitMiddleware,
    RequestContextMiddleware,
)

pytestmark = pytest.mark.anyio
LIMIT = 100_000
CHUNK = 16 * 1024
BOUNDARY = "testboundary"


def build_app(handled: list[int]) -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)

    @app.post("/v1/documents")
    async def upload(file: UploadFile) -> dict[str, int]:
        size = len(await file.read())
        handled.append(size)
        return {"size": size}

    app.add_middleware(
        BodySizeLimitMiddleware, limits={("POST", "/v1/documents"): LIMIT}
    )
    app.add_middleware(RequestContextMiddleware)
    return app


class ChunkedUpload:
    """A multipart body sent with no Content-Length (Transfer-Encoding: chunked)."""

    def __init__(self, file_bytes: int) -> None:
        self.file_bytes = file_bytes
        self.sent = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        head = (
            f"--{BOUNDARY}\r\n"
            'Content-Disposition: form-data; name="file"; filename="big.md"\r\n'
            "Content-Type: text/markdown\r\n\r\n"
        ).encode()
        yield head
        remaining = self.file_bytes
        while remaining > 0:
            piece = b"x" * min(CHUNK, remaining)
            remaining -= len(piece)
            self.sent += len(piece)
            yield piece
        yield f"\r\n--{BOUNDARY}--\r\n".encode()


async def post(app: FastAPI, **kwargs: Any) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post("/v1/documents", **kwargs)


async def test_an_oversized_chunked_upload_is_cut_off_while_received() -> None:
    handled: list[int] = []
    body = ChunkedUpload(file_bytes=50 * LIMIT)  # 5 MB, no Content-Length

    response = await post(
        build_app(handled),
        content=body,
        headers={"content-type": f"multipart/form-data; boundary={BOUNDARY}"},
    )

    assert response.status_code == 413
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["type"].endswith("/document_too_large")
    assert response.headers["x-request-id"]
    assert handled == []  # the route never ran
    assert body.sent <= LIMIT + CHUNK  # reading stopped at the limit


async def test_a_declared_oversized_body_is_rejected_unread() -> None:
    handled: list[int] = []
    response = await post(
        build_app(handled), files={"file": ("big.md", b"x" * (LIMIT + 1))}
    )
    assert response.status_code == 413
    assert handled == []


async def test_bodies_under_the_limit_pass() -> None:
    handled: list[int] = []
    body = ChunkedUpload(file_bytes=LIMIT // 2)
    response = await post(
        build_app(handled),
        content=body,
        headers={"content-type": f"multipart/form-data; boundary={BOUNDARY}"},
    )
    assert response.status_code == 200, response.text
    assert handled == [LIMIT // 2]
