"""What only S3 can get wrong: multipart leftovers, memory, outages, access."""

import asyncio
import tracemalloc
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field

import pytest
from aiobotocore.session import get_session
from aiohttp import web
from aiohttp.test_utils import TestServer
from structlog.testing import CapturingLogger

from tests.conftest import chunks_of
from tests.integration.conftest import S3_BUCKET
from todo_app.adapters.storage import s3 as s3_module
from todo_app.adapters.storage.s3 import MAX_ATTEMPTS, PART_SIZE, S3FileStorage
from todo_app.domain.errors import (
    DependencyUnavailableError,
    StoredFileMissingError,
    UpstreamRejectedError,
)

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("aws_env")]
MB = 1024 * 1024


# --- Against a real S3-compatible server ------------------------------------------


@pytest.fixture
async def s3(s3_url: str) -> AsyncIterator[S3FileStorage]:
    storage = S3FileStorage(S3_BUCKET, endpoint_url=s3_url)
    yield storage
    await storage.aclose()


async def unfinished_uploads(url: str) -> list[str]:
    async with get_session().create_client("s3", endpoint_url=url) as client:
        listed = await client.list_multipart_uploads(Bucket=S3_BUCKET)
    return [u["Key"] for u in listed.get("Uploads", [])]


@pytest.mark.parametrize("cancel", [False, True], ids=["failed", "cancelled"])
async def test_no_multipart_upload_is_left_unfinished(
    s3: S3FileStorage, s3_url: str, cancel: bool
) -> None:
    during: list[str] = []

    async def chunks() -> AsyncIterator[bytes]:
        yield b"x" * (PART_SIZE + 1)
        during.extend(await unfinished_uploads(s3_url))
        if cancel:
            task = asyncio.current_task()
            assert task is not None
            task.cancel()
            await asyncio.sleep(60)
        raise RuntimeError("the client went away")

    expected = asyncio.CancelledError if cancel else RuntimeError
    with pytest.raises(expected):
        await asyncio.create_task(s3.save("tmp/unfinished", chunks()))
    assert during == ["tmp/unfinished"]  # there was one to clean up
    assert await unfinished_uploads(s3_url) == []


async def test_a_big_save_is_not_held_in_memory(s3: S3FileStorage) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(60):
            yield bytes(MB)

    await s3.save("tmp/warm-up", chunks_of(b"x"))  # load the SDK first
    tracemalloc.start()
    try:
        await s3.save("tmp/big", chunks())
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 20 * MB  # of 60: a few parts, not the file


async def test_wrong_credentials_are_not_retried(
    s3_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "wrong")
    storage = S3FileStorage(S3_BUCKET, endpoint_url=s3_url)
    try:
        with pytest.raises(UpstreamRejectedError, match="SignatureDoesNotMatch") as err:
            await storage.read("tmp/x")
        assert not err.value.retryable
    finally:
        await storage.aclose()


async def test_a_missing_bucket_is_not_a_missing_file(s3_url: str) -> None:
    storage = S3FileStorage("no-such-bucket", endpoint_url=s3_url)
    try:
        with pytest.raises(UpstreamRejectedError, match="NoSuchBucket"):
            await storage.read("tmp/x")
    finally:
        await storage.aclose()


async def test_no_credentials_at_all(
    s3_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AWS_ACCESS_KEY_ID")
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
    storage = S3FileStorage(S3_BUCKET, endpoint_url=s3_url)
    try:
        with pytest.raises(UpstreamRejectedError, match="NoCredentialsError"):
            await storage.read("tmp/x")
    finally:
        await storage.aclose()


# --- Against a server that misbehaves on cue --------------------------------------

type Reply = Callable[[web.Request], Awaitable[web.StreamResponse]]


def error(status: int, code: str) -> Reply:
    async def reply(_: web.Request) -> web.StreamResponse:
        body = f"<Error><Code>{code}</Code><Message>no</Message></Error>"
        return web.Response(status=status, text=body, content_type="application/xml")

    return reply


async def hang(_: web.Request) -> web.StreamResponse:
    await asyncio.sleep(60)
    raise AssertionError


async def cut_off(request: web.Request) -> web.StreamResponse:
    """Promise 100 bytes, send 7, drop the connection."""
    response = web.StreamResponse(headers={"Content-Length": "100"})
    await response.prepare(request)
    await response.write(b"partial")
    assert request.transport is not None
    request.transport.close()
    return response


def operation(request: web.Request) -> str:
    query = request.query
    if request.method == "POST":
        return "complete" if "uploadId" in query else "create"
    if request.method == "PUT":
        if "partNumber" in query:
            return "part"
        return "copy" if "x-amz-copy-source" in request.headers else "put"
    if request.method == "DELETE":
        return "abort" if "uploadId" in query else "delete"
    return "get"


@dataclass
class FaultyS3:
    """Answers every operation with success, except those in ``faults``."""

    faults: dict[str, Reply] = field(default_factory=dict)
    calls: Counter[str] = field(default_factory=Counter)

    async def handle(self, request: web.Request) -> web.StreamResponse:
        await request.read()
        name = operation(request)
        self.calls[name] += 1
        if name in self.faults:
            return await self.faults[name](request)
        body = {
            "create": "<InitiateMultipartUploadResult><UploadId>u1</UploadId>"
            "</InitiateMultipartUploadResult>",
            "complete": "<CompleteMultipartUploadResult><ETag>e</ETag>"
            "</CompleteMultipartUploadResult>",
            "copy": "<CopyObjectResult><ETag>e</ETag></CopyObjectResult>",
        }.get(name, "")
        return web.Response(
            text=body, headers={"ETag": '"e"'}, content_type="application/xml"
        )


@pytest.fixture
async def faulty() -> AsyncIterator[tuple[FaultyS3, S3FileStorage]]:
    fake = FaultyS3()
    app = web.Application(client_max_size=50 * MB)
    app.router.add_route("*", "/{path:.*}", fake.handle)
    async with TestServer(app) as server:
        storage = S3FileStorage(
            S3_BUCKET,
            endpoint_url=str(server.make_url("")).rstrip("/"),
            connect_timeout_s=1,
            read_timeout_s=0.3,
            deadline_s=8,
        )
        yield fake, storage
        await storage.aclose()


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> CapturingLogger:
    """What the adapter logs. Not capture_logs(): it misses loggers that an
    earlier test made structlog cache."""
    log = CapturingLogger()
    monkeypatch.setattr(s3_module, "log", log)
    return log


type Faulty = tuple[FaultyS3, S3FileStorage]
BIG = b"x" * (PART_SIZE + 1)


@pytest.mark.parametrize(
    "fault",
    [error(503, "SlowDown"), error(500, "InternalError"), hang, cut_off],
    ids=["throttled", "server-error", "timeout", "cut-off"],
)
async def test_an_outage_is_retryable(faulty: Faulty, fault: Reply) -> None:
    fake, storage = faulty
    fake.faults["get"] = fault
    with pytest.raises(DependencyUnavailableError) as err:
        await storage.read("documents/x")
    assert err.value.retryable
    # The SDK's own retries are bounded. (It doesn't retry a broken body; the
    # job's retry covers that.)
    assert fake.calls["get"] == (1 if fault is cut_off else MAX_ATTEMPTS)


async def test_an_unreachable_server_is_retryable() -> None:
    storage = S3FileStorage(
        S3_BUCKET, endpoint_url="http://127.0.0.1:1", connect_timeout_s=0.2
    )
    try:
        with pytest.raises(DependencyUnavailableError):
            await storage.save("tmp/x", chunks_of(b"x"))
    finally:
        await storage.aclose()


async def test_the_deadline_bounds_all_retries_together(faulty: Faulty) -> None:
    fake, storage = faulty
    await storage.read("documents/x")  # opens the client
    fake.calls.clear()
    fake.faults["get"] = hang
    storage._deadline_s = 0.1
    with pytest.raises(DependencyUnavailableError, match="TimeoutError"):
        await storage.read("documents/x")
    assert fake.calls["get"] == 1


async def test_denied_access_is_not_retried(faulty: Faulty) -> None:
    fake, storage = faulty
    fake.faults["get"] = error(403, "AccessDenied")
    with pytest.raises(UpstreamRejectedError, match="AccessDenied") as err:
        await storage.read("documents/x")
    assert not err.value.retryable
    assert fake.calls["get"] == 1


@pytest.mark.parametrize("step", ["part", "complete"])
async def test_a_failed_multipart_step_aborts_the_upload(
    faulty: Faulty, step: str
) -> None:
    fake, storage = faulty
    fake.faults[step] = error(403, "AccessDenied")
    with pytest.raises(UpstreamRejectedError):
        await storage.save("tmp/x", chunks_of(BIG, MB))
    assert fake.calls["abort"] == 1
    # A failed "complete" may still have made the object.
    assert fake.calls["delete"] == (1 if step == "complete" else 0)


async def test_a_failed_abort_does_not_hide_the_cause(
    faulty: Faulty, log: CapturingLogger
) -> None:
    fake, storage = faulty
    fake.faults["part"] = error(403, "AccessDenied")
    fake.faults["abort"] = error(400, "Nope")
    with pytest.raises(UpstreamRejectedError, match="AccessDenied"):
        await storage.save("tmp/x", chunks_of(BIG, MB))
    assert [call.args for call in log.calls] == [("s3_abort_failed",)]


@pytest.mark.parametrize(
    ("step", "data", "cleanup"),
    [("create", BIG, "abort"), ("complete", BIG, "delete"), ("put", b"x", "delete")],
)
async def test_cancelled_while_s3_is_answering(
    faulty: Faulty, step: str, data: bytes, cleanup: str
) -> None:
    """S3 does the work, but we're cancelled before its answer: without waiting
    for it, the upload's ID would be lost, or the object appear later."""
    fake, storage = faulty
    reached = asyncio.Event()

    async def slow(_: web.Request) -> web.StreamResponse:
        reached.set()
        await asyncio.sleep(0.15)
        body = "<R><UploadId>u1</UploadId></R>"
        return web.Response(text=body, content_type="application/xml")

    fake.faults[step] = slow
    task = asyncio.create_task(storage.save("tmp/x", chunks_of(data, MB)))
    await reached.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake.calls[step] == 1
    assert fake.calls[cleanup] == 1


async def test_move_crashes_between_copy_and_delete(
    s3: S3FileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both files are left. Running the move again finishes it."""

    async def crash(_: str) -> None:
        raise SystemExit

    await s3.save("tmp/a", chunks_of(b"x"))
    with monkeypatch.context() as patch:
        patch.setattr(s3, "delete", crash)
        with pytest.raises(SystemExit):
            await s3.move("tmp/a", "documents/a")
    assert await s3.read("tmp/a") == b"x"
    assert await s3.read("documents/a") == b"x"

    await s3.move("tmp/a", "documents/a")
    assert await s3.read("documents/a") == b"x"
    with pytest.raises(StoredFileMissingError):
        await s3.read("tmp/a")


async def test_move_succeeds_if_only_the_delete_fails(
    faulty: Faulty, log: CapturingLogger
) -> None:
    fake, storage = faulty
    fake.faults["delete"] = error(403, "AccessDenied")
    await storage.move("tmp/a", "documents/a")
    assert [call.args for call in log.calls] == [("s3_move_left_source",)]


async def test_a_failed_copy_never_deletes_the_source(faulty: Faulty) -> None:
    fake, storage = faulty
    fake.faults["copy"] = error(503, "SlowDown")
    with pytest.raises(DependencyUnavailableError):
        await storage.move("tmp/a", "documents/a")
    assert fake.calls["delete"] == 0
