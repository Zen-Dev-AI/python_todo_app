"""Database tables, as SQLAlchemy 2 declarative models.

These are persistence models, separate from the domain dataclasses in
``domain/models.py``; the repositories convert between them. The duplication is
deliberate: the domain stays free of SQLAlchemy, and the schema can evolve
(indexes, constraints, column types) without touching domain code.

Enums are stored as ``text`` with a CHECK constraint rather than native Postgres
enums: adding a value is then a constraint change, not an ``ALTER TYPE``
(which can't run inside a transaction on older Postgres versions).
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from todo_app.domain.models import (
    DocumentType,
    JobKind,
    JobStatus,
    SourceProvider,
    TaskSource,
    TaskStatus,
)

# Predictable constraint names, so Alembic migrations can refer to them.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def _in(column: str, values: type[Any]) -> str:
    """SQL for ``column IN (...)`` over an enum's values, for CHECK constraints."""
    quoted = ", ".join(f"'{member.value}'" for member in values)
    return f"{column} IN ({quoted})"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {  # noqa: RUF012 (SQLAlchemy reads this class attribute)
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
    }


class TaskRow(Base):
    __tablename__ = "tasks"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(500))
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20))
    due_at: Mapped[datetime | None]
    source: Mapped[str] = mapped_column(String(20))
    external_key: Mapped[str | None] = mapped_column(String(200))
    import_job_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("import_jobs.id", ondelete="SET NULL")
    )
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        CheckConstraint(_in("status", TaskStatus), name="status"),
        CheckConstraint(_in("source", TaskSource), name="source"),
        CheckConstraint("version >= 1", name="version_positive"),
        # The list query: one owner's tasks, newest first (UUIDv7 IDs are
        # time-ordered, so ordering by id is ordering by creation).
        Index("ix_tasks_owner_id_id", "owner_id", text("id DESC")),
        Index("ix_tasks_owner_id_status_id", "owner_id", "status", text("id DESC")),
        # What makes imports idempotent: one task per item in its source.
        Index(
            "uq_tasks_owner_id_source_external_key",
            "owner_id",
            "source",
            "external_key",
            unique=True,
            postgresql_where=text("external_key IS NOT NULL"),
        ),
    )


class DocumentRow(Base):
    __tablename__ = "documents"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64))
    filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        CheckConstraint(_in("content_type", DocumentType), name="content_type"),
        # The same file uploaded twice by one owner is parsed once.
        UniqueConstraint("owner_id", "sha256"),
    )


class SourceRow(Base):
    __tablename__ = "sources"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(20))
    repo_owner: Mapped[str] = mapped_column(String(100))
    repo_name: Mapped[str] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    etag: Mapped[str | None] = mapped_column(String(200))
    sync_cursor: Mapped[datetime | None]
    last_synced_at: Mapped[datetime | None]
    last_attempted_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        CheckConstraint(_in("provider", SourceProvider), name="provider"),
        UniqueConstraint("owner_id", "provider", "repo_owner", "repo_name"),
        Index(
            "ix_sources_last_attempted_at",
            "last_attempted_at",
            postgresql_where=text("enabled"),
        ),
    )


ACTIVE = "status IN ('pending', 'queued', 'running')"


class ImportJobRow(Base):
    __tablename__ = "import_jobs"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(20))
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(Integer)
    document_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE")
    )
    source_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("sources.id", ondelete="CASCADE")
    )
    error_code: Mapped[str | None] = mapped_column(String(100))
    error_detail: Mapped[str | None] = mapped_column(Text)
    stats: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    available_at: Mapped[datetime] = mapped_column(server_default=func.now())
    lease_expires_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now())
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]

    __table_args__ = (
        CheckConstraint(_in("kind", JobKind), name="kind"),
        CheckConstraint(_in("status", JobStatus), name="status"),
        CheckConstraint(
            "(kind = 'document_parse') = (document_id IS NOT NULL)",
            name="document_parse_has_document",
        ),
        CheckConstraint(
            "(kind = 'github_sync') = (source_id IS NOT NULL)",
            name="github_sync_has_source",
        ),
        Index("ix_import_jobs_owner_id_id", "owner_id", text("id DESC")),
        Index("ix_import_jobs_document_id", "document_id"),
        # The sweeper's two queries; partial indexes stay tiny because only a
        # few jobs are ever pending or running.
        Index(
            "ix_import_jobs_pending_available_at",
            "available_at",
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "ix_import_jobs_running_lease_expires_at",
            "lease_expires_at",
            postgresql_where=text("status = 'running'"),
        ),
        # The sweeper's third pass: queued jobs whose message may be lost.
        Index(
            "ix_import_jobs_queued_updated_at",
            "updated_at",
            postgresql_where=text("status = 'queued'"),
        ),
        # At most one active sync per source: the database enforces it, so two
        # schedulers (or a double click) can't start two.
        # At most one active parse per document: two re-uploads of a dead
        # document can't both start a parse.
        Index(
            "uq_import_jobs_active_document_id",
            "document_id",
            unique=True,
            postgresql_where=text(f"document_id IS NOT NULL AND {ACTIVE}"),
        ),
        Index(
            "uq_import_jobs_active_source_id",
            "source_id",
            unique=True,
            postgresql_where=text(f"source_id IS NOT NULL AND {ACTIVE}"),
        ),
    )


class IdempotencyKeyRow(Base):
    __tablename__ = "idempotency_keys"

    owner_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    status_code: Mapped[int | None]
    response_body: Mapped[dict[str, Any] | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # After this, the key is free again and the sweeper deletes the row.
    expires_at: Mapped[datetime]

    __table_args__ = (Index("ix_idempotency_keys_expires_at", "expires_at"),)
