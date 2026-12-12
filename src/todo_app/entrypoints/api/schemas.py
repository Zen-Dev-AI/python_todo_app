"""Request and response bodies (Pydantic v2 models).

These are the API's public contract, kept apart from the domain dataclasses so
the wire format can change (or stay stable) independently of the domain.
"""

import base64
import binascii
from datetime import datetime
from typing import Annotated, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from todo_app.domain.errors import InvalidCursorError
from todo_app.domain.models import (
    Document,
    DocumentType,
    ImportJob,
    JobKind,
    JobStatus,
    Source,
    Task,
    TaskSource,
    TaskStatus,
)


def _strip(value: str) -> str:
    return value.strip()


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        raise ValueError(
            "datetimes must include a time zone, e.g. 2026-12-20T17:00:00Z"
        )
    return value


# ``Annotated`` attaches validation to a type, so it can be reused across models.
Title = Annotated[str, AfterValidator(_strip), Field(min_length=1, max_length=500)]
Description = Annotated[str | None, Field(max_length=10_000)]
AwareDatetime = Annotated[datetime | None, AfterValidator(_aware)]


def encode_cursor(after: UUID | None) -> str | None:
    if after is None:
        return None
    return base64.urlsafe_b64encode(after.bytes).decode().rstrip("=")


def decode_cursor(cursor: str | None) -> UUID | None:
    if not cursor:
        return None
    try:
        return UUID(bytes=base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (binascii.Error, ValueError) as exc:
        raise InvalidCursorError("invalid cursor") from exc


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- Tasks -------------------------------------------------------------------------


class TaskCreate(Strict):
    title: Title
    description: Description = None
    status: TaskStatus = TaskStatus.TODO
    due_at: AwareDatetime = None


class TaskUpdate(Strict):
    """A partial update: only the fields present in the body change."""

    title: Title | None = None
    description: Description = None
    status: TaskStatus | None = None
    due_at: AwareDatetime = None

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("send at least one field to update")
        if "title" in self.model_fields_set and self.title is None:
            raise ValueError("title can't be null")
        if "status" in self.model_fields_set and self.status is None:
            raise ValueError("status can't be null")
        return self


class TaskOut(BaseModel):
    id: UUID
    title: str
    description: str | None
    status: TaskStatus
    due_at: datetime | None
    source: TaskSource
    external_key: str | None
    import_job_id: UUID | None
    version: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, task: Task) -> Self:
        return cls(
            id=task.id,
            title=task.title,
            description=task.description,
            status=task.status,
            due_at=task.due_at,
            source=task.source,
            external_key=task.external_key,
            import_job_id=task.import_job_id,
            version=task.version,
            created_at=task.created_at,
            updated_at=task.updated_at,
        )


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None


# --- Jobs --------------------------------------------------------------------------


class JobOut(BaseModel):
    id: UUID
    kind: JobKind
    status: JobStatus
    attempts: int
    max_attempts: int
    document_id: UUID | None
    source_id: UUID | None
    error_code: str | None
    error_detail: str | None
    stats: dict[str, int]
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    @classmethod
    def of(cls, job: ImportJob) -> Self:
        return cls(
            id=job.id,
            kind=job.kind,
            status=job.status,
            attempts=job.attempts,
            max_attempts=job.max_attempts,
            document_id=job.document_id,
            source_id=job.source_id,
            error_code=job.error_code,
            error_detail=job.error_detail,
            stats=job.stats,
            created_at=job.created_at,
            started_at=job.started_at,
            finished_at=job.finished_at,
        )


# --- Documents ---------------------------------------------------------------------


class DocumentOut(BaseModel):
    id: UUID
    filename: str
    content_type: DocumentType
    size_bytes: int
    sha256: str
    created_at: datetime
    latest_job: JobOut | None

    @classmethod
    def of(cls, document: Document, job: ImportJob | None) -> Self:
        return cls(
            id=document.id,
            filename=document.filename,
            content_type=document.content_type,
            size_bytes=document.size_bytes,
            sha256=document.sha256,
            created_at=document.created_at,
            latest_job=JobOut.of(job) if job else None,
        )


# --- Sources -----------------------------------------------------------------------

_GITHUB_NAME = r"^[A-Za-z0-9_.-]{1,100}$"


class SourceCreate(Strict):
    repo_owner: Annotated[str, Field(pattern=_GITHUB_NAME)]
    repo_name: Annotated[str, Field(pattern=_GITHUB_NAME)]


class SourceOut(BaseModel):
    id: UUID
    provider: str
    repo_owner: str
    repo_name: str
    enabled: bool
    last_synced_at: datetime | None
    created_at: datetime

    @classmethod
    def of(cls, source: Source) -> Self:
        return cls(
            id=source.id,
            provider=source.provider,
            repo_owner=source.repo_owner,
            repo_name=source.repo_name,
            enabled=source.enabled,
            last_synced_at=source.last_synced_at,
            created_at=source.created_at,
        )
