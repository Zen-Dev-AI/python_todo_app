"""SQLAlchemy implementations of the repository ports.

Writes that must be safe under concurrency (claiming a job, optimistic locking,
upserts) are single conditional SQL statements, not read-then-write in Python:
the database decides atomically, so two workers can't both win.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import (
    CursorResult,
    Result,
    and_,
    delete,
    func,
    insert,
    literal_column,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from todo_app.domain.errors import SourceAlreadyExistsError, SyncAlreadyActiveError
from todo_app.domain.models import (
    Document,
    DocumentType,
    ImportJob,
    JobKind,
    JobStatus,
    Source,
    SourceProvider,
    Task,
    TaskSource,
    TaskStatus,
)
from todo_app.services.ports import StoredResponse, TaskFilter, UpsertStats

from .tables import DocumentRow, IdempotencyKeyRow, ImportJobRow, SourceRow, TaskRow

# --- Conversions ---------------------------------------------------------------


def _task(row: TaskRow) -> Task:
    return Task(
        id=row.id,
        owner_id=row.owner_id,
        title=row.title,
        description=row.description,
        status=TaskStatus(row.status),
        due_at=row.due_at,
        source=TaskSource(row.source),
        external_key=row.external_key,
        import_job_id=row.import_job_id,
        version=row.version,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _task_values(task: Task) -> dict[str, Any]:
    return {
        "id": task.id,
        "owner_id": task.owner_id,
        "title": task.title,
        "description": task.description,
        "status": task.status.value,
        "due_at": task.due_at,
        "source": task.source.value,
        "external_key": task.external_key,
        "import_job_id": task.import_job_id,
        "version": task.version,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
    }


def _document(row: DocumentRow) -> Document:
    return Document(
        id=row.id,
        owner_id=row.owner_id,
        filename=row.filename,
        content_type=DocumentType(row.content_type),
        size_bytes=row.size_bytes,
        sha256=row.sha256,
        storage_key=row.storage_key,
        created_at=row.created_at,
    )


def _source(row: SourceRow) -> Source:
    return Source(
        id=row.id,
        owner_id=row.owner_id,
        provider=SourceProvider(row.provider),
        repo_owner=row.repo_owner,
        repo_name=row.repo_name,
        enabled=row.enabled,
        etag=row.etag,
        sync_cursor=row.sync_cursor,
        last_synced_at=row.last_synced_at,
        last_attempted_at=row.last_attempted_at,
        created_at=row.created_at,
    )


def _job(row: ImportJobRow) -> ImportJob:
    return ImportJob(
        id=row.id,
        owner_id=row.owner_id,
        kind=JobKind(row.kind),
        status=JobStatus(row.status),
        attempts=row.attempts,
        max_attempts=row.max_attempts,
        document_id=row.document_id,
        source_id=row.source_id,
        error_code=row.error_code,
        error_detail=row.error_detail,
        stats=dict(row.stats),
        available_at=row.available_at,
        lease_expires_at=row.lease_expires_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
    )


def _affected(result: Result[Any]) -> int:
    """Rows matched by an UPDATE or DELETE.

    ``execute()`` is typed as returning ``Result``, but for DML it is a
    ``CursorResult``, which carries ``rowcount``.
    """
    return cast(CursorResult[Any], result).rowcount


def _constraint_name(exc: IntegrityError) -> str | None:
    """The name of the violated constraint, from psycopg's error diagnostics."""
    diag = getattr(exc.orig, "diag", None)
    return getattr(diag, "constraint_name", None)


# --- Tasks -----------------------------------------------------------------------


class SqlTaskRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, task: Task) -> None:
        await self._session.execute(insert(TaskRow).values(_task_values(task)))

    async def get(self, owner_id: str, task_id: UUID) -> Task | None:
        row = await self._session.scalar(
            select(TaskRow).where(TaskRow.owner_id == owner_id, TaskRow.id == task_id)
        )
        return _task(row) if row else None

    async def page(
        self, owner_id: str, filters: TaskFilter, *, limit: int, after: UUID | None
    ) -> list[Task]:
        query = select(TaskRow).where(TaskRow.owner_id == owner_id)
        if filters.status is not None:
            query = query.where(TaskRow.status == filters.status.value)
        if filters.source is not None:
            query = query.where(TaskRow.source == filters.source.value)
        if filters.due_before is not None:
            query = query.where(TaskRow.due_at < filters.due_before)
        if after is not None:
            # Keyset ("cursor") pagination: one index seek, whatever the page.
            query = query.where(TaskRow.id < after)
        query = query.order_by(TaskRow.id.desc()).limit(limit)
        rows = await self._session.scalars(query)
        return [_task(row) for row in rows]

    async def update(self, task: Task, *, expected_version: int) -> bool:
        result = await self._session.execute(
            update(TaskRow)
            .where(
                TaskRow.owner_id == task.owner_id,
                TaskRow.id == task.id,
                TaskRow.version == expected_version,
            )
            .values(
                title=task.title,
                description=task.description,
                status=task.status.value,
                due_at=task.due_at,
                version=task.version,
                updated_at=task.updated_at,
            )
        )
        return _affected(result) == 1

    async def delete(self, owner_id: str, task_id: UUID) -> bool:
        result = await self._session.execute(
            delete(TaskRow).where(TaskRow.owner_id == owner_id, TaskRow.id == task_id)
        )
        return _affected(result) == 1

    async def upsert_external(self, tasks: Sequence[Task]) -> UpsertStats:
        if not tasks:
            return UpsertStats()
        stmt = pg_insert(TaskRow).values([_task_values(task) for task in tasks])
        excluded = stmt.excluded
        changed = or_(
            TaskRow.title.is_distinct_from(excluded.title),
            TaskRow.description.is_distinct_from(excluded.description),
            TaskRow.status.is_distinct_from(excluded.status),
            TaskRow.due_at.is_distinct_from(excluded.due_at),
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["owner_id", "source", "external_key"],
            index_where=TaskRow.external_key.is_not(None),
            set_={
                "title": excluded.title,
                "description": excluded.description,
                "status": excluded.status,
                "due_at": excluded.due_at,
                "import_job_id": excluded.import_job_id,
                "version": TaskRow.version + 1,
                "updated_at": func.now(),
            },
            # Only touch rows whose content changed, so a re-sync doesn't bump
            # every version.
            where=changed,
        ).returning(
            # A Postgres trick: xmax is 0 for a freshly inserted row version.
            literal_column("(xmax = 0)").label("inserted")
        )
        result = await self._session.execute(stmt)
        flags = result.scalars().all()
        created = sum(1 for inserted in flags if inserted)
        updated = len(flags) - created
        return UpsertStats(created, updated, len(tasks) - len(flags))


# --- Documents -------------------------------------------------------------------


class SqlDocumentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, document: Document) -> bool:
        inserted = await self._session.scalar(
            pg_insert(DocumentRow)
            .values(
                id=document.id,
                owner_id=document.owner_id,
                filename=document.filename,
                content_type=document.content_type.value,
                size_bytes=document.size_bytes,
                sha256=document.sha256,
                storage_key=document.storage_key,
                created_at=document.created_at,
            )
            .on_conflict_do_nothing(index_elements=["owner_id", "sha256"])
            .returning(DocumentRow.id)
        )
        return inserted is not None

    async def get(self, owner_id: str, document_id: UUID) -> Document | None:
        row = await self._session.scalar(
            select(DocumentRow).where(
                DocumentRow.owner_id == owner_id, DocumentRow.id == document_id
            )
        )
        return _document(row) if row else None

    async def get_by_hash(self, owner_id: str, sha256: str) -> Document | None:
        row = await self._session.scalar(
            select(DocumentRow).where(
                DocumentRow.owner_id == owner_id, DocumentRow.sha256 == sha256
            )
        )
        return _document(row) if row else None


# --- Sources ---------------------------------------------------------------------


class SqlSourceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, source: Source) -> None:
        try:
            # A savepoint, so a duplicate doesn't abort the whole transaction.
            async with self._session.begin_nested():
                await self._session.execute(
                    insert(SourceRow).values(
                        id=source.id,
                        owner_id=source.owner_id,
                        provider=source.provider.value,
                        repo_owner=source.repo_owner,
                        repo_name=source.repo_name,
                        enabled=source.enabled,
                        created_at=source.created_at,
                    )
                )
        except IntegrityError as exc:
            raise SourceAlreadyExistsError(source.full_name) from exc

    async def get(self, owner_id: str, source_id: UUID) -> Source | None:
        row = await self._session.scalar(
            select(SourceRow).where(
                SourceRow.owner_id == owner_id, SourceRow.id == source_id
            )
        )
        return _source(row) if row else None

    async def get_any(self, source_id: UUID) -> Source | None:
        row = await self._session.get(SourceRow, source_id)
        return _source(row) if row else None

    async def for_owner(self, owner_id: str) -> list[Source]:
        rows = await self._session.scalars(
            select(SourceRow)
            .where(SourceRow.owner_id == owner_id)
            .order_by(SourceRow.id)
        )
        return [_source(row) for row in rows]

    async def delete(self, owner_id: str, source_id: UUID) -> bool:
        result = await self._session.execute(
            delete(SourceRow).where(
                SourceRow.owner_id == owner_id, SourceRow.id == source_id
            )
        )
        return _affected(result) == 1

    async def list_due(self, attempted_before: datetime, *, limit: int) -> list[Source]:
        rows = await self._session.scalars(
            select(SourceRow)
            .where(
                SourceRow.enabled,
                or_(
                    SourceRow.last_attempted_at.is_(None),
                    SourceRow.last_attempted_at < attempted_before,
                ),
            )
            .order_by(SourceRow.last_attempted_at.asc().nulls_first())
            .limit(limit)
        )
        return [_source(row) for row in rows]

    async def mark_attempted(self, source_id: UUID, *, at: datetime) -> None:
        await self._session.execute(
            update(SourceRow)
            .where(SourceRow.id == source_id)
            .values(last_attempted_at=at)
        )

    async def record_sync(
        self,
        source_id: UUID,
        *,
        etag: str | None,
        cursor: datetime | None,
        synced_at: datetime,
    ) -> None:
        await self._session.execute(
            update(SourceRow)
            .where(SourceRow.id == source_id)
            .values(etag=etag, sync_cursor=cursor, last_synced_at=synced_at)
        )


# --- Jobs --------------------------------------------------------------------------


class SqlJobRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, job: ImportJob) -> None:
        try:
            async with self._session.begin_nested():
                await self._session.execute(
                    insert(ImportJobRow).values(
                        id=job.id,
                        owner_id=job.owner_id,
                        kind=job.kind.value,
                        status=job.status.value,
                        attempts=job.attempts,
                        max_attempts=job.max_attempts,
                        document_id=job.document_id,
                        source_id=job.source_id,
                        stats=job.stats,
                        available_at=job.available_at,
                        created_at=job.created_at,
                        updated_at=job.updated_at,
                    )
                )
        except IntegrityError as exc:
            if (
                job.source_id
                and _constraint_name(exc) == "uq_import_jobs_active_source_id"
            ):
                raise SyncAlreadyActiveError(job.source_id) from exc
            raise

    async def get(self, owner_id: str, job_id: UUID) -> ImportJob | None:
        row = await self._session.scalar(
            select(ImportJobRow).where(
                ImportJobRow.owner_id == owner_id, ImportJobRow.id == job_id
            )
        )
        return _job(row) if row else None

    async def get_any(self, job_id: UUID) -> ImportJob | None:
        row = await self._session.get(ImportJobRow, job_id)
        return _job(row) if row else None

    async def latest_for_document(self, document_id: UUID) -> ImportJob | None:
        row = await self._session.scalar(
            select(ImportJobRow)
            .where(ImportJobRow.document_id == document_id)
            .order_by(ImportJobRow.id.desc())
            .limit(1)
        )
        return _job(row) if row else None

    async def page(
        self,
        owner_id: str,
        *,
        status: JobStatus | None,
        kind: JobKind | None,
        limit: int,
        after: UUID | None,
    ) -> list[ImportJob]:
        query = select(ImportJobRow).where(ImportJobRow.owner_id == owner_id)
        if status is not None:
            query = query.where(ImportJobRow.status == status.value)
        if kind is not None:
            query = query.where(ImportJobRow.kind == kind.value)
        if after is not None:
            query = query.where(ImportJobRow.id < after)
        rows = await self._session.scalars(
            query.order_by(ImportJobRow.id.desc()).limit(limit)
        )
        return [_job(row) for row in rows]

    async def _transition(
        self, job_id: UUID, *, from_: JobStatus, **values: Any
    ) -> bool:
        result = await self._session.execute(
            update(ImportJobRow)
            .where(ImportJobRow.id == job_id, ImportJobRow.status == from_.value)
            .values(**values, updated_at=func.now())
        )
        return _affected(result) == 1

    async def mark_queued(self, job_id: UUID) -> None:
        await self._transition(
            job_id, from_=JobStatus.PENDING, status=JobStatus.QUEUED.value
        )

    async def claim(
        self, job_id: UUID, *, lease_until: datetime, take_over: bool = False
    ) -> ImportJob | None:
        # The WHERE on status is the lock: if two workers receive the same
        # message, exactly one UPDATE matches. "pending" is claimable too: a
        # worker can receive the message before the publisher has marked the
        # job queued. "running" only with take_over (see JobRepository.claim).
        claimable = [JobStatus.PENDING.value, JobStatus.QUEUED.value]
        if take_over:
            claimable.append(JobStatus.RUNNING.value)
        row = await self._session.scalar(
            update(ImportJobRow)
            .where(
                ImportJobRow.id == job_id,
                ImportJobRow.status.in_(claimable),
                ImportJobRow.attempts < ImportJobRow.max_attempts,
            )
            .values(
                status=JobStatus.RUNNING.value,
                attempts=ImportJobRow.attempts + 1,
                lease_expires_at=lease_until,
                started_at=func.now(),
                updated_at=func.now(),
            )
            .returning(ImportJobRow)
        )
        return _job(row) if row else None

    async def succeed(self, job_id: UUID, *, stats: dict[str, int]) -> None:
        await self._transition(
            job_id,
            from_=JobStatus.RUNNING,
            status=JobStatus.SUCCEEDED.value,
            stats=stats,
            error_code=None,
            error_detail=None,
            lease_expires_at=None,
            finished_at=func.now(),
        )

    async def retry_later(
        self,
        job_id: UUID,
        *,
        available_at: datetime,
        error_code: str,
        error_detail: str,
    ) -> None:
        await self._transition(
            job_id,
            from_=JobStatus.RUNNING,
            status=JobStatus.PENDING.value,
            available_at=available_at,
            error_code=error_code,
            error_detail=error_detail[:2000],
            lease_expires_at=None,
        )

    async def kill(self, job_id: UUID, *, error_code: str, error_detail: str) -> None:
        await self._session.execute(
            update(ImportJobRow)
            .where(
                ImportJobRow.id == job_id,
                ImportJobRow.status.in_(
                    [
                        s.value
                        for s in (
                            JobStatus.PENDING,
                            JobStatus.QUEUED,
                            JobStatus.RUNNING,
                        )
                    ]
                ),
            )
            .values(
                status=JobStatus.DEAD.value,
                error_code=error_code,
                error_detail=error_detail[:2000],
                lease_expires_at=None,
                finished_at=func.now(),
                updated_at=func.now(),
            )
        )

    async def due_for_publish(self, now: datetime, *, limit: int) -> list[ImportJob]:
        rows = await self._session.scalars(
            select(ImportJobRow)
            .where(
                ImportJobRow.status == JobStatus.PENDING.value,
                ImportJobRow.available_at <= now,
            )
            .order_by(ImportJobRow.available_at)
            .limit(limit)
            # Several sweepers can run without publishing the same job twice:
            # each locks its own rows and skips rows another has locked.
            .with_for_update(skip_locked=True)
        )
        return [_job(row) for row in rows]

    async def expired_leases(self, now: datetime, *, limit: int) -> list[ImportJob]:
        rows = await self._session.scalars(
            select(ImportJobRow)
            .where(
                ImportJobRow.status == JobStatus.RUNNING.value,
                ImportJobRow.lease_expires_at < now,
            )
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return [_job(row) for row in rows]

    async def stale_queued(
        self, queued_before: datetime, *, limit: int
    ) -> list[ImportJob]:
        rows = await self._session.scalars(
            select(ImportJobRow)
            .where(
                ImportJobRow.status == JobStatus.QUEUED.value,
                ImportJobRow.updated_at < queued_before,
            )
            .order_by(ImportJobRow.updated_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return [_job(row) for row in rows]

    async def touch_queued(self, job_id: UUID) -> None:
        await self._transition(job_id, from_=JobStatus.QUEUED)

    async def release_expired(self, job: ImportJob, *, now: datetime) -> None:
        """A running job whose worker died: back to pending, or dead if out of attempts."""
        if job.attempts >= job.max_attempts:
            await self.kill(
                job.id,
                error_code="worker_lost",
                error_detail=f"the worker died or hung on all {job.attempts} attempts",
            )
            return
        await self._session.execute(
            update(ImportJobRow)
            .where(
                and_(
                    ImportJobRow.id == job.id,
                    ImportJobRow.status == JobStatus.RUNNING.value,
                )
            )
            .values(
                status=JobStatus.PENDING.value,
                available_at=now + timedelta(seconds=5),
                error_code="worker_lost",
                error_detail="the worker died or hung; retrying",
                lease_expires_at=None,
                updated_at=func.now(),
            )
        )

    async def count_by_status(self) -> dict[tuple[JobKind, JobStatus], int]:
        rows = await self._session.execute(
            select(ImportJobRow.kind, ImportJobRow.status, func.count()).group_by(
                ImportJobRow.kind, ImportJobRow.status
            )
        )
        return {
            (JobKind(kind), JobStatus(status)): count for kind, status, count in rows
        }


# --- Idempotency keys --------------------------------------------------------------


class SqlIdempotencyRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def reserve(
        self, owner_id: str, key: str, request_hash: str
    ) -> StoredResponse | None:
        inserted = await self._session.scalar(
            pg_insert(IdempotencyKeyRow)
            .values(owner_id=owner_id, key=key, request_hash=request_hash)
            .on_conflict_do_nothing()
            .returning(IdempotencyKeyRow.key)
        )
        if inserted is not None:
            return None
        row = await self._session.get(IdempotencyKeyRow, (owner_id, key))
        assert row is not None
        return StoredResponse(
            request_hash=row.request_hash,
            status_code=row.status_code or 201,
            body=dict(row.response_body or {}),
        )

    async def save_response(
        self, owner_id: str, key: str, *, status_code: int, body: dict[str, object]
    ) -> None:
        await self._session.execute(
            update(IdempotencyKeyRow)
            .where(IdempotencyKeyRow.owner_id == owner_id, IdempotencyKeyRow.key == key)
            .values(status_code=status_code, response_body=body)
        )
