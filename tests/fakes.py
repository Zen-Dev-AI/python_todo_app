"""In-memory fakes for the ports that aren't the database.

Each one satisfies a ``Protocol`` from ``services/ports.py`` structurally: no
inheritance, just the right methods. ty checks that when a fake is passed
where a port is expected.
"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime

from todo_app.domain.errors import (
    DependencyUnavailableError,
    StoredFileMissingError,
    UpstreamError,
)
from todo_app.domain.models import ImportJob, JobKind
from todo_app.services.ports import Issue, IssueBatch


@dataclass
class FakePublisher:
    """A broker whose queues are ``published``: clear it to "lose" messages."""

    published: list[ImportJob] = field(default_factory=list)
    down: bool = False

    async def publish(self, job: ImportJob) -> None:
        if self.down:
            raise DependencyUnavailableError("broker unavailable: fake outage")
        self.published.append(job)

    async def queue_depth(self, kind: JobKind) -> int:
        if self.down:
            raise DependencyUnavailableError("broker unavailable: fake outage")
        return sum(job.kind is kind for job in self.published)


@dataclass
class MemoryStorage:
    files: dict[str, bytes] = field(default_factory=dict)

    async def save(self, key: str, chunks: AsyncIterator[bytes]) -> None:
        buffer = bytearray()
        async for chunk in chunks:
            buffer.extend(chunk)
        self.files[key] = bytes(buffer)

    async def read(self, key: str) -> bytes:
        if key not in self.files:
            raise StoredFileMissingError(key)
        return self.files[key]

    async def move(self, src: str, dst: str) -> None:
        if src not in self.files:
            raise StoredFileMissingError(src)
        self.files[dst] = self.files.pop(src)

    async def delete(self, key: str) -> None:
        self.files.pop(key, None)


@dataclass
class FakeIssueSource:
    issues: list[Issue] = field(default_factory=list)
    etag: str | None = '"v1"'
    error: UpstreamError | None = None
    delay_s: float = 0
    calls: list[tuple[str, datetime | None, str | None]] = field(default_factory=list)

    async def fetch_issues(
        self,
        repo_owner: str,
        repo_name: str,
        *,
        since: datetime | None,
        etag: str | None,
    ) -> IssueBatch:
        self.calls.append((f"{repo_owner}/{repo_name}", since, etag))
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if self.error is not None:
            raise self.error
        if etag is not None and etag == self.etag:
            return IssueBatch(issues=[], cursor=since, etag=etag, not_modified=True)
        visible = [i for i in self.issues if since is None or i.updated_at >= since]
        cursor = max((i.updated_at for i in visible), default=since)
        return IssueBatch(issues=visible, cursor=cursor, etag=self.etag)


@dataclass
class TextParser:
    """A DocumentParser stand-in that returns the bytes as text."""

    fail_with: Exception | None = None

    def to_markdown(self, filename: str, data: bytes) -> str:
        if self.fail_with is not None:
            raise self.fail_with
        return data.decode()
