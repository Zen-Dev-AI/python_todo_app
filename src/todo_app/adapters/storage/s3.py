"""File storage in an S3 bucket (AWS, or any S3-compatible server).

Credentials come from the AWS SDK's default chain (environment, profile, the
pod's or instance's IAM role), never from this app's settings.

What S3 does differently from a disk:

- There is no append. A large file is a *multipart upload*: parts are sent one
  by one and become an object only when the upload is completed. Until then
  they are invisible, but stored and billed, so every failure must abort it.
- There is no rename: ``move`` is a server-side copy, then a delete.

A process killed outright can't clean up. The bucket needs lifecycle rules for
that (docs/design.md, section 6).
"""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Coroutine
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any

import aiohttp
import anyio
import structlog
from aiobotocore.session import get_session
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    CredentialRetrievalError,
    HTTPClientError,
)
from botocore.exceptions import ConnectionError as BotoConnectionError

from todo_app.adapters.storage.keys import checked_key
from todo_app.domain.errors import (
    DependencyUnavailableError,
    DomainError,
    StoredFileMissingError,
    UpstreamRejectedError,
)

if TYPE_CHECKING:
    from types_aiobotocore_s3 import S3Client
    from types_aiobotocore_s3.type_defs import CompletedPartTypeDef

log = structlog.stdlib.get_logger(__name__)

# S3's minimum for every part but the last. The most a save holds in memory is
# about two of these: one being sent, one being filled.
PART_SIZE = 5 * 1024 * 1024
MAX_ATTEMPTS = 3
# Cleaning up after a failed save is best effort: in an outage it fails too, and
# the client is waiting for its error.
CLEANUP_DEADLINE_S = 5
# Throttling S3 reports with a 4xx status; its usual 503 SlowDown is a 5xx.
_THROTTLED = {"RequestTimeout", "Throttling", "ThrottlingException", "TooManyRequests"}


class S3FileStorage:
    def __init__(
        self,
        bucket: str,
        *,
        endpoint_url: str | None = None,
        connect_timeout_s: float = 3,
        read_timeout_s: float = 10,
        # For one operation, retries included. It also bounds how long a move
        # can keep a database transaction open (services/documents.py).
        deadline_s: float = 30,
    ) -> None:
        self._bucket = bucket
        self._endpoint_url = endpoint_url
        self._deadline_s = deadline_s
        self._config = Config(
            connect_timeout=connect_timeout_s,
            read_timeout=read_timeout_s,
            # "standard" retries connection errors, 5xx and throttling, with
            # exponential backoff and jitter.
            retries={"mode": "standard", "total_max_attempts": MAX_ATTEMPTS},
            # Local servers have no DNS name per bucket.
            s3={"addressing_style": "path" if endpoint_url else "auto"},
        )
        self._lock = asyncio.Lock()
        self._stack = AsyncExitStack()
        self._opened: S3Client | None = None

    async def _client(self) -> S3Client:
        # Opened on first use: the connection pool belongs to the running event
        # loop, and the worker builds this object before its loop runs.
        async with self._lock:
            if self._opened is not None:
                return self._opened
            client: S3Client = await self._stack.enter_async_context(
                get_session().create_client(
                    "s3", endpoint_url=self._endpoint_url, config=self._config
                )
            )
            self._opened = client
            return client

    async def aclose(self) -> None:
        await self._stack.aclose()
        self._opened = None

    @asynccontextmanager
    async def _request(
        self, key: str, *, deadline_s: float | None = None
    ) -> AsyncGenerator[S3Client]:
        """A client whose calls have a deadline and raise domain errors."""
        try:
            async with asyncio.timeout(deadline_s or self._deadline_s):
                yield await self._client()
        except ClientError as exc:
            raise _translate(exc, key) from exc
        except (
            TimeoutError,
            BotoConnectionError,
            HTTPClientError,
            CredentialRetrievalError,  # the role's endpoint didn't answer
            aiohttp.ClientError,  # the connection broke while reading a body
        ) as exc:
            msg = f"file storage unavailable: {type(exc).__name__}"
            raise DependencyUnavailableError(msg) from exc
        except BotoCoreError as exc:  # no credentials, no region, ...
            msg = f"file storage is misconfigured: {type(exc).__name__}"
            raise UpstreamRejectedError(msg) from exc

    async def save(self, key: str, chunks: AsyncIterator[bytes]) -> None:
        """Stream ``chunks`` to ``key``. On failure or cancellation, nothing stays."""
        checked_key(key)
        upload_id: str | None = None
        committing = False
        parts: list[CompletedPartTypeDef] = []
        buffer = bytearray()

        async def start() -> None:
            nonlocal upload_id
            async with self._request(key) as s3:
                created = await s3.create_multipart_upload(Bucket=self._bucket, Key=key)
                upload_id = created["UploadId"]

        async def send_part() -> None:
            assert upload_id is not None
            body = bytes(buffer[:PART_SIZE])
            del buffer[:PART_SIZE]
            number = len(parts) + 1
            async with self._request(key) as s3:
                sent = await s3.upload_part(
                    Bucket=self._bucket,
                    Key=key,
                    UploadId=upload_id,
                    PartNumber=number,
                    Body=body,
                )
            parts.append({"PartNumber": number, "ETag": sent["ETag"]})

        async def commit() -> None:
            async with self._request(key) as s3:
                if upload_id is None:
                    await s3.put_object(
                        Bucket=self._bucket, Key=key, Body=bytes(buffer)
                    )
                else:
                    await s3.complete_multipart_upload(
                        Bucket=self._bucket,
                        Key=key,
                        UploadId=upload_id,
                        MultipartUpload={"Parts": parts},
                    )

        try:
            async for chunk in chunks:
                buffer.extend(chunk)
                while len(buffer) >= PART_SIZE:
                    if upload_id is None:
                        # Cancelled halfway, this could leave an upload on S3
                        # whose ID we never learn: always wait for the answer.
                        await _uninterrupted(start())
                    await send_part()
            if upload_id is not None and buffer:
                await send_part()
            committing = True
            # Likewise: after a cancelled commit, the object could still appear
            # after the clean-up below.
            await _uninterrupted(commit())
        except BaseException:  # cancellation too
            await _uninterrupted(self._discard(key, upload_id, committing=committing))
            raise

    async def _discard(
        self, key: str, upload_id: str | None, *, committing: bool
    ) -> None:
        """Remove what a failed save left. Never raises: the cause matters more."""
        try:
            if upload_id is not None:
                async with self._request(key, deadline_s=CLEANUP_DEADLINE_S) as s3:
                    await s3.abort_multipart_upload(
                        Bucket=self._bucket, Key=key, UploadId=upload_id
                    )
        except StoredFileMissingError:
            pass  # NoSuchUpload: it was completed
        except DomainError as exc:
            log.warning("s3_abort_failed", key=key, error=str(exc))
        if committing:  # it may have worked although we saw an error
            try:
                async with self._request(key, deadline_s=CLEANUP_DEADLINE_S) as s3:
                    await s3.delete_object(Bucket=self._bucket, Key=key)
            except DomainError as exc:
                log.warning("s3_cleanup_failed", key=key, error=str(exc))

    async def read(self, key: str) -> bytes:
        checked_key(key)
        async with self._request(key) as s3:
            response = await s3.get_object(Bucket=self._bucket, Key=key)
            async with response["Body"] as body:
                return await body.read()

    async def move(self, src: str, dst: str) -> None:
        """Copy, then delete.

        A crash in between leaves both objects, and running it again finishes
        the job. Once it has finished, running it again raises
        ``StoredFileMissingError`` and doesn't touch ``dst``.
        """
        checked_key(src)
        checked_key(dst)
        if src == dst:  # copying onto itself, then deleting, would lose it
            return
        async with self._request(src) as s3:
            await s3.copy_object(
                Bucket=self._bucket,
                Key=dst,
                CopySource={"Bucket": self._bucket, "Key": src},
            )
        try:
            await self.delete(src)
        except DomainError as exc:
            # The file is where it should be; a leftover copy is no reason to
            # fail the caller.
            log.warning("s3_move_left_source", src=src, dst=dst, error=str(exc))

    async def delete(self, key: str) -> None:
        checked_key(key)
        async with self._request(key) as s3:  # S3 answers 204 for a missing key
            await s3.delete_object(Bucket=self._bucket, Key=key)


def _translate(exc: ClientError, key: str) -> DomainError:
    code = exc.response.get("Error", {}).get("Code", "")
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
    if code in {"NoSuchKey", "NoSuchUpload"}:
        return StoredFileMissingError(key)
    if status >= 500 or status == 429 or code in _THROTTLED:
        return DependencyUnavailableError(f"file storage unavailable: {code}")
    # Denied, or no such bucket: someone has to fix the configuration.
    return UpstreamRejectedError(f"file storage refused the request: {code}")


async def _uninterrupted(coro: Coroutine[Any, Any, None]) -> None:
    """Run ``coro`` to its end even if cancelled meanwhile, then raise the cancellation.

    Two kinds of cancellation reach us. anyio's (Starlette) is held off by the
    shielded scope; asyncio's (``task.cancel()``, ``asyncio.timeout``) isn't, so
    the work runs in its own task and the wait for it resumes. The deadline in
    ``_request`` bounds how long that can take.
    """
    task = asyncio.create_task(coro)
    cancelled: asyncio.CancelledError | None = None
    with anyio.CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError as exc:
                cancelled = exc
    if cancelled is not None:
        task.exception()  # mark it as seen; the cancellation wins
        raise cancelled
    task.result()
