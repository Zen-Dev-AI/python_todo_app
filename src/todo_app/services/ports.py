"""Ports: the interfaces the services depend on.

Each port is a ``typing.Protocol``: structural typing, like a TypeScript
interface. An adapter satisfies a port by having the right methods, with no
inheritance. Services import only this module, so they can be tested with
in-memory fakes and never import SQLAlchemy, Celery, Docling or httpx.
"""

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime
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

    async def claim(
        self, job_id: UUID, *, lease_until: datetime, take_over: bool = False
    ) -> ImportJob | None:
        """pending/queued → running, counting an attempt. ``None`` if not claimable.

        ``take_over`` also claims a job that is already running: for a message
        the broker redelivered because the process holding it died.
        """
        ...

    async def succeed(self, job_id: UUID, *, stats: dict[str, int]) -> None: ...

    async def retry_later(
        self,
        job_id: UUID,
        *,
        available_at: datetime,
        error_code: str,
        error_detail: str,
    ) -> None:
        """running → pending, to be re-published by the sweeper at ``available_at``."""
        ...

    async def kill(self, job_id: UUID, *, error_code: str, error_detail: str) -> None:
        """→ dead. Gives up on the job."""
        ...

    async def due_for_publish(
        self, now: datetime, *, limit: int
    ) -> list[ImportJob]: ...

    async def expired_leases(self, now: datetime, *, limit: int) -> list[ImportJob]: ...

    async def stale_queued(
        self, queued_before: datetime, *, limit: int
    ) -> list[ImportJob]:
        """Queued jobs nobody has claimed since ``queued_before`` (locked rows)."""
        ...

    async def touch_queued(self, job_id: UUID) -> None:
        """Restart a queued job's clock after re-publishing it."""
        ...

    async def release_expired(self, job: ImportJob, *, now: datetime) -> None:
        """A running job whose lease expired: back to pending, or dead if out of attempts."""
        ...

    async def count_by_status(self) -> dict[tuple[JobKind, JobStatus], int]: ...


@dataclass(frozen=True, slots=True)
class StoredResponse:
    request_hash: str
    status_code: int
    body: dict[str, object]


class IdempotencyRepository(Protocol):
    async def reserve(
        self, owner_id: str, key: str, request_hash: str
    ) -> StoredResponse | None:
        """Claim ``key``. Returns the stored response if it was already used."""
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

    async def rollback(self) -> None: ...


class UnitOfWorkFactory(Protocol):
    def __call__(self) -> UnitOfWork: ...


# --- Other ports -----------------------------------------------------------------


class JobPublisher(Protocol):
    async def publish(self, job: ImportJob) -> None:
        """Put the job on its queue. Raises ``DependencyUnavailableError``."""
        ...


class FileStorage(Protocol):
    async def save(self, key: str, chunks: AsyncIterator[bytes]) -> None: ...

    async def read(self, key: str) -> bytes: ...

    async def move(self, src: str, dst: str) -> None: ...

    async def delete(self, key: str) -> None: ...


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
