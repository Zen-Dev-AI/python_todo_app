"""Domain entities.

Plain dataclasses: no SQLAlchemy, Pydantic or FastAPI. ``frozen=True`` makes
them immutable (change one with ``dataclasses.replace``), and ``slots=True``
gives each a fixed set of attributes: less memory and a typo like
``task.titel = ...`` raises instead of silently adding an attribute.

``StrEnum`` members are also ``str``, so they serialise to JSON and compare to
database values without conversion.
"""

import dataclasses
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Self
from uuid import UUID


def new_id() -> UUID:
    """A UUIDv7: random, but ordered by creation time (new in Python 3.14).

    Time ordering keeps B-tree inserts at the end of the index, and lets us
    paginate by ID alone.
    """
    return uuid.uuid7()


def utcnow() -> datetime:
    return datetime.now(UTC)


# --- Tasks ---------------------------------------------------------------------


class TaskStatus(StrEnum):
    TODO = "todo"
    IN_PROGRESS = "in_progress"
    DONE = "done"


class TaskSource(StrEnum):
    API = "api"
    DOCUMENT = "document"
    GITHUB = "github"


@dataclass(frozen=True, slots=True, kw_only=True)
class Task:
    id: UUID = field(default_factory=new_id)
    owner_id: str
    title: str
    description: str | None = None
    status: TaskStatus = TaskStatus.TODO
    due_at: datetime | None = None
    source: TaskSource = TaskSource.API
    # Identifies the task in its source, e.g. "github:<repo id>:<issue id>".
    # Imports upsert on (owner_id, source, external_key), which makes them
    # safe to run twice.
    external_key: str | None = None
    import_job_id: UUID | None = None
    version: int = 1
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)

    def with_changes(self, **changes: Any) -> Self:
        """Return a copy with ``changes`` applied, a bumped version and timestamp."""
        return dataclasses.replace(
            self, **changes, version=self.version + 1, updated_at=utcnow()
        )


# --- Documents -----------------------------------------------------------------


class DocumentType(StrEnum):
    PDF = "application/pdf"
    DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    MARKDOWN = "text/markdown"


@dataclass(frozen=True, slots=True, kw_only=True)
class Document:
    id: UUID = field(default_factory=new_id)
    owner_id: str
    filename: str
    content_type: DocumentType
    size_bytes: int
    sha256: str
    storage_key: str
    created_at: datetime = field(default_factory=utcnow)


# --- Sources -------------------------------------------------------------------


class SourceProvider(StrEnum):
    GITHUB = "github"


@dataclass(frozen=True, slots=True, kw_only=True)
class Source:
    """An external system tasks are synced from: one GitHub repository."""

    id: UUID = field(default_factory=new_id)
    owner_id: str
    provider: SourceProvider = SourceProvider.GITHUB
    repo_owner: str
    repo_name: str
    enabled: bool = True
    etag: str | None = None
    # GitHub's ``since`` parameter for the next sync: the ``updated_at`` of the
    # last item read, pull requests included (GitHub's clock, not ours, so
    # clock skew can't lose updates).
    # It only moves when something changed, so an unchanged repository keeps
    # the same URL and the stored ETag keeps matching (304, free).
    sync_cursor: datetime | None = None
    last_synced_at: datetime | None = None
    # When a sync job was last created for it, whatever its outcome. The
    # schedule follows this, not last_synced_at: a sync that keeps failing
    # waits a full interval before the next try instead of retrying at once.
    last_attempted_at: datetime | None = None
    created_at: datetime = field(default_factory=utcnow)

    @property
    def full_name(self) -> str:
        return f"{self.repo_owner}/{self.repo_name}"


# --- Jobs ----------------------------------------------------------------------


class JobKind(StrEnum):
    DOCUMENT_PARSE = "document_parse"
    GITHUB_SYNC = "github_sync"


class JobStatus(StrEnum):
    PENDING = "pending"  # committed; not (yet) on the queue
    QUEUED = "queued"  # published to the broker
    RUNNING = "running"  # claimed by a worker
    SUCCEEDED = "succeeded"
    DEAD = "dead"  # gave up: non-retryable error or out of attempts

    @property
    def is_active(self) -> bool:
        return self in ACTIVE_JOB_STATUSES


ACTIVE_JOB_STATUSES = frozenset(
    {JobStatus.PENDING, JobStatus.QUEUED, JobStatus.RUNNING}
)


@dataclass(frozen=True, slots=True, kw_only=True)
class ImportJob:
    id: UUID = field(default_factory=new_id)
    owner_id: str
    kind: JobKind
    status: JobStatus = JobStatus.PENDING
    attempts: int = 0
    max_attempts: int = 3
    document_id: UUID | None = None
    source_id: UUID | None = None
    error_code: str | None = None
    error_detail: str | None = None
    stats: dict[str, int] = field(default_factory=dict)
    # The sweeper publishes a pending job once ``available_at`` has passed:
    # either the API's publish failed, or this is a delayed retry.
    available_at: datetime = field(default_factory=utcnow)
    # While running, the worker holds the job until this time. A job still
    # running after it has expired belonged to a worker that died.
    lease_expires_at: datetime | None = None
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)
    started_at: datetime | None = None
    finished_at: datetime | None = None
