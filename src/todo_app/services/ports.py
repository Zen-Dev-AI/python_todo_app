"""Ports: the interfaces the services depend on.

Each port is a ``typing.Protocol``: structural typing, like a TypeScript
interface. An adapter satisfies a port by having the right methods, with no
inheritance. Services import only this module, so they can be tested with
in-memory fakes and never import SQLAlchemy, Celery, Docling or httpx.
"""

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

from todo_app.domain.models import (
    Document,
    ImportJob,
    JobKind,
    JobStatus,
    Source,
    Task,
    TaskSource,
    TaskStatus,
)

# --- Repositories ------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskFilter:
    status: TaskStatus | None = None
    source: TaskSource | None = None
    due_before: datetime | None = None


@dataclass(frozen=True, slots=True)
class UpsertStats:
    created: int = 0
    updated: int = 0
    unchanged: int = 0


class TaskRepository(Protocol):
    async def add(self, task: Task) -> None: ...

    async def get(self, owner_id: str, task_id: UUID) -> Task | None: ...

    async def page(
        self, owner_id: str, filters: TaskFilter, *, limit: int, after: UUID | None
    ) -> list[Task]:
        """Tasks newest first; ``after`` is the last ID of the previous page."""
        ...

    async def update(self, task: Task, *, expected_version: int) -> bool:
        """Save ``task`` if the stored version is still ``expected_version``."""
        ...

    async def delete(self, owner_id: str, task_id: UUID) -> bool: ...

    async def upsert_external(self, tasks: Sequence[Task]) -> UpsertStats:
        """Insert or update tasks by (owner_id, source, external_key)."""
        ...


class DocumentRepository(Protocol):
    async def add(self, document: Document) -> bool:
        """Insert; ``False`` if the owner already has a document with this hash."""
        ...

    async def get(self, owner_id: str, document_id: UUID) -> Document | None: ...

    async def get_by_hash(self, owner_id: str, sha256: str) -> Document | None: ...


class SourceRepository(Protocol):
    async def add(self, source: Source) -> None: ...

    async def get(self, owner_id: str, source_id: UUID) -> Source | None: ...

    async def get_any(self, source_id: UUID) -> Source | None:
        """Look up by ID across owners: for workers, which act for every owner."""
        ...

    async def for_owner(self, owner_id: str) -> list[Source]: ...

    async def delete(self, owner_id: str, source_id: UUID) -> bool: ...

    async def list_due(self, attempted_before: datetime, *, limit: int) -> list[Source]:
        """Enabled sources with no sync attempt since ``attempted_before``."""
        ...

    async def mark_attempted(self, source_id: UUID, *, at: datetime) -> None: ...

    async def record_sync(
        self,
        source_id: UUID,
        *,
        etag: str | None,
        cursor: datetime | None,
        synced_at: datetime,
    ) -> None: ...


class JobRepository(Protocol):
    async def add(self, job: ImportJob) -> None:
        """Raises ``SyncAlreadyActiveError`` if the source already has an active job."""
        ...

    async def get(self, owner_id: str, job_id: UUID) -> ImportJob | None: ...

    async def get_any(self, job_id: UUID) -> ImportJob | None: ...

    async def latest_for_document(self, document_id: UUID) -> ImportJob | None: ...

    async def page(
        self,
        owner_id: str,
        *,
        status: JobStatus | None,
        kind: JobKind | None,
        limit: int,
        after: UUID | None,
    ) -> list[ImportJob]: ...

    async def mark_queued(self, job_id: UUID) -> None:
        """pending → queued, after a successful publish."""
        ...

    async def claim(self, job_id: UUID, *, lease_until: datetime) -> ImportJob | None:
        """pending/queued → running, counting an attempt. ``None`` if not claimable.

        A pending job that has run before is claimable only once its
        ``available_at`` (the retry backoff) has passed.
        """
        ...

    async def succeed(
        self, job_id: UUID, *, attempt: int, stats: dict[str, int]
    ) -> bool:
        """running → succeeded, if ``attempt`` still owns the job."""
        ...

    async def fail_attempt(
        self,
        job_id: UUID,
        *,
        attempt: int | None,
        error_code: str,
        error_detail: str,
        retryable: bool,
        available_at: datetime | None,
    ) -> JobStatus | None:
        """End a running attempt: → pending at ``available_at`` (``None``: now)
        if ``retryable`` and attempts remain, else → dead.

        ``attempt`` fences the update to that attempt (``None``: any). Returns
        the new status, or ``None`` if no running attempt matched.
        """
        ...

    async def lock_due_for_publish(self, now: datetime) -> ImportJob | None:
        """Lock the pending job that has been due longest, skipping locked ones."""
        ...

    async def expired_leases(self, now: datetime, *, limit: int) -> list[ImportJob]: ...

    async def stale_queued(
        self, queued_before: datetime, *, limit: int
    ) -> list[ImportJob]:
        """Queued jobs nobody has claimed since ``queued_before``, oldest first."""
        ...

    async def lock_stale_queued(self, job_id: UUID, queued_before: datetime) -> bool:
        """Lock the job if it is still stale and nobody else has it locked."""
        ...

    async def touch_queued(self, job_id: UUID) -> None:
        """Restart a queued job's clock after re-publishing it."""
        ...

    async def count_by_status(self) -> dict[tuple[JobKind, JobStatus], int]:
        """Every kind and status pair (active or dead), 0 where there are no rows."""
        ...

    async def count_queued(self) -> dict[JobKind, int]: ...


@dataclass(frozen=True, slots=True)
class StoredResponse:
    request_hash: str
    status_code: int
    body: dict[str, object]


class IdempotencyRepository(Protocol):
    async def reserve(
        self, owner_id: str, key: str, request_hash: str, *, ttl: timedelta
    ) -> StoredResponse | None:
        """Claim ``key`` for ``ttl``. Returns the stored response if it is in use.

        An expired key is free: reserving it starts over.
        """
        ...

    async def purge_expired(self, *, limit: int) -> int:
        """Delete up to ``limit`` expired keys; returns how many."""
        ...

    async def save_response(
        self, owner_id: str, key: str, *, status_code: int, body: dict[str, object]
    ) -> None: ...


class UnitOfWork(Protocol):
    """One transaction. Nothing is saved unless ``commit()`` is called.

    Use it as an async context manager::

        async with uow:
            await uow.tasks.add(task)
            await uow.commit()
    """

    # Read-only properties, not plain attributes: a plain ``tasks:
    # TaskRepository`` would also promise that *any* TaskRepository can be
    # assigned to it, which an implementation holding a SqlTaskRepository can't
    # honour. Read-only members are covariant, so a narrower type is fine.
    @property
    def tasks(self) -> TaskRepository: ...
    @property
    def documents(self) -> DocumentRepository: ...
    @property
    def sources(self) -> SourceRepository: ...
    @property
    def jobs(self) -> JobRepository: ...
    @property
    def idempotency(self) -> IdempotencyRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...


class UnitOfWorkFactory(Protocol):
    def __call__(self) -> UnitOfWork: ...


# --- Other ports -----------------------------------------------------------------


class JobPublisher(Protocol):
    async def publish(self, job: ImportJob) -> None:
        """Put the job on its queue. Raises ``DependencyUnavailableError``."""
        ...

    async def queue_depth(self, kind: JobKind) -> int:
        """Messages waiting in ``kind``'s queue. Raises ``DependencyUnavailableError``."""
        ...


class FileStorage(Protocol):
    """Where uploads live. Unless a method says otherwise, it raises
    ``DependencyUnavailableError`` if the storage is down (retryable) and
    ``UpstreamRejectedError`` if it refuses access (not retryable)."""

    async def save(self, key: str, chunks: AsyncIterator[bytes]) -> None:
        """Stream ``chunks`` to ``key``. If that fails, nothing is left there."""
        ...

    async def read(self, key: str) -> bytes:
        """The stored bytes. Raises ``StoredFileMissingError`` if there are none."""
        ...

    async def move(self, src: str, dst: str) -> None:
        """Move ``src`` to ``dst``, replacing ``dst`` if it exists.

        Raises ``StoredFileMissingError``, leaving ``dst`` alone, if there is no
        ``src``. Not always atomic: a crash can leave both.
        """
        ...

    async def delete(self, key: str) -> None:
        """Delete ``key``. Fine if it doesn't exist."""
        ...


class DocumentParser(Protocol):
    def to_markdown(self, filename: str, data: bytes) -> str:
        """Convert a document to Markdown. Synchronous and CPU-bound."""
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class ExtractedItem:
    title: str
    assignee: str | None = None
    due: date | None = None
    line: int


class ActionItemExtractor(Protocol):
    def extract(self, text: str, *, reference: datetime) -> list[ExtractedItem]: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class Issue:
    id: int
    number: int
    title: str
    body: str | None
    closed: bool
    html_url: str
    updated_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class IssueBatch:
    issues: list[Issue]
    # Where the next fetch starts (its ``since``): the ``updated_at`` of the
    # last item read, including items the source leaves out of ``issues``
    # (pull requests). ``since`` itself if nothing newer was read.
    cursor: datetime | None
    # For the next fetch, or ``None`` if a match wouldn't prove that nothing
    # changed.
    etag: str | None
    not_modified: bool = False


class IssueSource(Protocol):
    async def fetch_issues(
        self,
        repo_owner: str,
        repo_name: str,
        *,
        since: datetime | None,
        etag: str | None,
    ) -> IssueBatch: ...
