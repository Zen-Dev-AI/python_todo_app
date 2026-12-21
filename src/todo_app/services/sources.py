"""GitHub sources: register repositories, schedule syncs, run a sync."""

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from uuid import UUID

import structlog

from todo_app.domain.errors import SourceNotFoundError, SyncAlreadyActiveError
from todo_app.domain.models import (
    ImportJob,
    JobKind,
    Source,
    Task,
    TaskSource,
    TaskStatus,
    utcnow,
)
from todo_app.services import jobs
from todo_app.services.ports import (
    Issue,
    IssueSource,
    JobPublisher,
    UnitOfWork,
    UnitOfWorkFactory,
)

log = structlog.stdlib.get_logger(__name__)


async def add_source(
    uow: UnitOfWork, owner_id: str, repo_owner: str, repo_name: str
) -> Source:
    source = Source(owner_id=owner_id, repo_owner=repo_owner, repo_name=repo_name)
    async with uow:
        await uow.sources.add(source)
        await uow.commit()
    return source


async def list_sources(uow: UnitOfWork, owner_id: str) -> list[Source]:
    async with uow:
        return await uow.sources.for_owner(owner_id)


async def get_source(uow: UnitOfWork, owner_id: str, source_id: UUID) -> Source:
    async with uow:
        source = await uow.sources.get(owner_id, source_id)
    if source is None:
        raise SourceNotFoundError(source_id)
    return source


async def delete_source(uow: UnitOfWork, owner_id: str, source_id: UUID) -> None:
    async with uow:
        if not await uow.sources.delete(owner_id, source_id):
            raise SourceNotFoundError(source_id)
        await uow.commit()


def _sync_job(source: Source, *, max_attempts: int, grace: timedelta) -> ImportJob:
    return ImportJob(
        owner_id=source.owner_id,
        kind=JobKind.GITHUB_SYNC,
        source_id=source.id,
        max_attempts=max_attempts,
        available_at=utcnow() + grace,
    )


async def request_sync(
    uow_factory: UnitOfWorkFactory,
    publisher: JobPublisher,
    owner_id: str,
    source_id: UUID,
    *,
    max_attempts: int,
    grace: timedelta,
) -> ImportJob:
    """Start a sync now. Raises ``SyncAlreadyActiveError`` if one is already active."""
    async with uow_factory() as uow:
        source = await uow.sources.get(owner_id, source_id)
        if source is None:
            raise SourceNotFoundError(source_id)
        job = _sync_job(source, max_attempts=max_attempts, grace=grace)
        await uow.jobs.add(job)
        await uow.sources.mark_attempted(source.id, at=job.created_at)
        await uow.commit()
    await jobs.publish(uow_factory, publisher, job)
    return job


async def enqueue_due_syncs(
    uow_factory: UnitOfWorkFactory,
    publisher: JobPublisher,
    *,
    interval: timedelta,
    max_attempts: int,
    grace: timedelta,
    batch: int = 200,
) -> int:
    """Create a sync job for every source with no attempt within ``interval``.

    Runs every minute (Celery beat, or a Kubernetes CronJob calling the CLI).
    Safe to run concurrently: the unique index on active jobs per source
    rejects a second job, and we skip that source.

    Due-ness counts attempts, not successes: a source whose last sync died
    (GitHub down) waits a full interval like any other, instead of getting a
    new job every minute for as long as the outage lasts (found in chaos
    testing: docs/postmortems).
    """
    async with uow_factory() as uow:
        due = await uow.sources.list_due(utcnow() - interval, limit=batch)

    created: list[ImportJob] = []
    for source in due:
        job = _sync_job(source, max_attempts=max_attempts, grace=grace)
        try:
            async with uow_factory() as uow:
                await uow.jobs.add(job)
                await uow.sources.mark_attempted(source.id, at=job.created_at)
                await uow.commit()
        except SyncAlreadyActiveError:
            continue
        created.append(job)

    for job in created:
        await jobs.publish(uow_factory, publisher, job)
    if created:
        log.info("syncs_enqueued", count=len(created))
    return len(created)


def latest_by_id(issues: Iterable[Issue]) -> list[Issue]:
    """One issue per ID, the most recently updated.

    A source may return an issue twice in one batch (it was edited during the
    sync). Postgres refuses an upsert that touches the same row twice
    ("ON CONFLICT DO UPDATE command cannot affect row a second time").
    """
    newest: dict[int, Issue] = {}
    for issue in issues:
        if issue.id not in newest or issue.updated_at >= newest[issue.id].updated_at:
            newest[issue.id] = issue
    return list(newest.values())


def issue_to_task(source: Source, issue: Issue, job_id: UUID) -> Task:
    return Task(
        owner_id=source.owner_id,
        title=f"{source.repo_name}#{issue.number}: {issue.title}"[:500],
        description=(f"{issue.html_url}\n\n{issue.body or ''}").strip()[:10_000],
        status=TaskStatus.DONE if issue.closed else TaskStatus.TODO,
        source=TaskSource.GITHUB,
        external_key=f"github:{source.full_name}:{issue.id}",
        import_job_id=job_id,
    )


async def run_sync(
    uow_factory: UnitOfWorkFactory,
    issues: IssueSource,
    job_id: UUID,
    *,
    policy: jobs.AttemptPolicy,
    redelivered: bool = False,
    clock: Callable[[], datetime] = utcnow,
) -> jobs.AttemptResult | None:
    """Pull a repository's issues and upsert them as tasks.

    Failures are ``jobs.run_attempt``'s to classify: a deleted source is not
    retryable, a rate limit retries after its reset, other upstream errors
    retry with backoff.
    """

    async def body(job: ImportJob) -> jobs.Completion:
        assert job.source_id is not None
        async with uow_factory() as uow:
            source = await uow.sources.get_any(job.source_id)
        if source is None:
            raise SourceNotFoundError(job.source_id)
        started = clock()
        batch = await issues.fetch_issues(
            source.repo_owner,
            source.repo_name,
            since=source.sync_cursor,
            etag=source.etag,
        )
        latest = latest_by_id(batch.issues)
        tasks = [issue_to_task(source, issue, job.id) for issue in latest]
        cursor = max((i.updated_at for i in latest), default=None)
        if source.sync_cursor is not None and (
            cursor is None or cursor < source.sync_cursor
        ):
            cursor = source.sync_cursor  # never moves backwards

        async def complete(uow: UnitOfWork) -> dict[str, int]:
            stats = await uow.tasks.upsert_external(tasks)
            await uow.sources.record_sync(
                source.id, etag=batch.etag, cursor=cursor, synced_at=started
            )
            return {
                "issues": len(latest),
                "created": stats.created,
                "updated": stats.updated,
                "not_modified": int(batch.not_modified),
            }

        return complete

    return await jobs.run_attempt(
        uow_factory, job_id, body, policy=policy, redelivered=redelivered
    )
