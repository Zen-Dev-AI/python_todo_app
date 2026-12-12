"""The job lifecycle shared by every job kind: publish, fail, retry, sweep.

States (see docs/design.md, section 6)::

    pending ──publish──▶ queued ──claim──▶ running ──▶ succeeded
       ▲                                     │
       └────── retry_later / lease expired ──┘──▶ dead

Postgres is the source of truth. Redis only carries "job X is ready" messages,
which may be lost or duplicated: the sweeper re-publishes lost ones and the
conditional claim makes duplicates harmless.
"""

import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

import structlog

from todo_app.domain.errors import DependencyUnavailableError, JobNotFoundError
from todo_app.domain.models import ImportJob, JobKind, JobStatus, utcnow
from todo_app.services.ports import JobPublisher, UnitOfWork, UnitOfWorkFactory

log = structlog.stdlib.get_logger(__name__)

RETRY_BASE_S = 30
RETRY_MAX_S = 15 * 60


def retry_delay(attempt: int) -> timedelta:
    """Exponential backoff with "full jitter": up to 30 s, 60 s, 120 s, ...

    Jitter spreads retries out, so jobs that failed together (say, during an
    outage) don't all retry at the same instant and cause a second outage.
    """
    ceiling = min(RETRY_MAX_S, RETRY_BASE_S * 2 ** max(attempt - 1, 0))
    return timedelta(seconds=random.uniform(ceiling / 2, ceiling))  # noqa: S311 (not crypto)


async def publish(
    uow_factory: UnitOfWorkFactory, publisher: JobPublisher, job: ImportJob
) -> bool:
    """Publish a committed job, then mark it queued. ``False`` if the broker is down.

    A failed publish isn't an error for the caller: the job stays pending and
    the sweeper publishes it once ``available_at`` has passed.
    """
    try:
        await publisher.publish(job)
    except DependencyUnavailableError as exc:
        log.warning(
            "job_publish_failed", job_id=str(job.id), kind=job.kind, error=str(exc)
        )
        return False
    async with uow_factory() as uow:
        await uow.jobs.mark_queued(job.id)
        await uow.commit()
    return True


async def get_job(uow: UnitOfWork, owner_id: str, job_id: UUID) -> ImportJob:
    async with uow:
        job = await uow.jobs.get(owner_id, job_id)
    if job is None:
        raise JobNotFoundError(job_id)
    return job


async def list_jobs(
    uow: UnitOfWork,
    owner_id: str,
    *,
    status: JobStatus | None,
    kind: JobKind | None,
    limit: int,
    after: UUID | None,
) -> tuple[list[ImportJob], UUID | None]:
    async with uow:
        rows = await uow.jobs.page(
            owner_id, status=status, kind=kind, limit=limit + 1, after=after
        )
    items = rows[:limit]
    return items, (items[-1].id if len(rows) > limit else None)


async def claim(
    uow_factory: UnitOfWorkFactory,
    job_id: UUID,
    *,
    lease: timedelta,
    redelivered: bool = False,
) -> ImportJob | None:
    """Start an attempt at the job, or return ``None`` if it isn't ours to run.

    ``redelivered``: the broker gave this message back because the process
    that held it died (OOM-killed, hard time limit). Celery only does that for
    a lost worker (``task_reject_on_worker_lost``), and Redis's visibility
    timeout is longer than any task's hard time limit, so the job's "running"
    status is stale: take it over now instead of waiting for the lease to run
    out. Attempts still count, so a document that kills the worker every time
    ends ``dead`` after ``max_attempts``.
    """
    async with uow_factory() as uow:
        job = await uow.jobs.claim(
            job_id, lease_until=utcnow() + lease, take_over=redelivered
        )
        if job is None and redelivered:
            current = await uow.jobs.get_any(job_id)
            if (
                current is not None
                and current.status is JobStatus.RUNNING
                and current.attempts >= current.max_attempts
            ):
                await uow.jobs.kill(
                    job_id,
                    error_code="worker_lost",
                    error_detail=(
                        f"the worker died on all {current.attempts} attempts"
                    ),
                )
                log.warning("job_killed_worker_lost", job_id=str(job_id))
        await uow.commit()
    if job is None:
        log.info("job_not_claimable", job_id=str(job_id), redelivered=redelivered)
    elif redelivered:
        log.warning("job_taken_over", job_id=str(job_id), attempt=job.attempts)
    return job


async def succeed(
    uow_factory: UnitOfWorkFactory, job: ImportJob, stats: dict[str, int]
) -> None:
    async with uow_factory() as uow:
        await uow.jobs.succeed(job.id, stats=stats)
        await uow.commit()


async def fail(
    uow_factory: UnitOfWorkFactory,
    job: ImportJob,
    *,
    error_code: str,
    detail: str,
    retryable: bool,
    retry_at: datetime | None = None,
) -> JobStatus:
    """Record a failure. Retries later if allowed and attempts remain; else dead."""
    async with uow_factory() as uow:
        if retryable and job.attempts < job.max_attempts:
            when = retry_at or utcnow() + retry_delay(job.attempts)
            await uow.jobs.retry_later(
                job.id, available_at=when, error_code=error_code, error_detail=detail
            )
            outcome = JobStatus.PENDING
        else:
            await uow.jobs.kill(job.id, error_code=error_code, error_detail=detail)
            outcome = JobStatus.DEAD
        await uow.commit()
    log.warning(
        "job_failed",
        job_id=str(job.id),
        kind=job.kind,
        attempt=job.attempts,
        max_attempts=job.max_attempts,
        error_code=error_code,
        error=detail[:500],
        outcome=outcome,
    )
    return outcome


# How long a job may sit in "queued" before the sweeper assumes its message
# was lost (Redis restarted without persistence, a queue was purged) and
# publishes it again. Longer than any honest wait in the queue, so a duplicate
# is rare; a duplicate is harmless anyway (the claim is conditional).
# Configurable as TODO_JOB_REQUEUE_AFTER_S.
REQUEUE_AFTER = timedelta(minutes=10)


@dataclass(frozen=True, slots=True)
class SweepResult:
    released: int
    published: int
    requeued: int = 0


async def sweep(
    uow_factory: UnitOfWorkFactory,
    publisher: JobPublisher,
    *,
    now: datetime | None = None,
    batch: int = 100,
    requeue_after: timedelta = REQUEUE_AFTER,
) -> SweepResult:
    """Repair what the happy path can't: dead workers and lost messages.

    1. Running jobs whose lease expired (the worker died or hung) go back to
       pending, or to dead when out of attempts: that's how a document that
       crashes the worker every time ends up dead instead of looping forever.
    2. Pending jobs whose ``available_at`` has passed get published.
    3. Queued jobs nobody claimed for ``requeue_after`` get published again:
       their message was probably lost with Redis (docs/postmortems).
    """
    now = now or utcnow()
    async with uow_factory() as uow:
        expired = await uow.jobs.expired_leases(now, limit=batch)
        for job in expired:
            await uow.jobs.release_expired(job, now=now)
        await uow.commit()
    if expired:
        log.warning(
            "job_leases_expired",
            count=len(expired),
            job_ids=[str(j.id) for j in expired],
        )

    published = 0
    async with uow_factory() as uow:
        # The rows stay locked (FOR UPDATE SKIP LOCKED) until commit, so a
        # second sweeper running at the same time skips them.
        for job in await uow.jobs.due_for_publish(now, limit=batch):
            try:
                await publisher.publish(job)
            except DependencyUnavailableError as exc:
                log.warning("sweep_publish_failed", error=str(exc))
                break
            await uow.jobs.mark_queued(job.id)
            published += 1
        await uow.commit()
    if published:
        log.info("jobs_republished", count=published)

    requeued = 0
    async with uow_factory() as uow:
        stale = await uow.jobs.stale_queued(now - requeue_after, limit=batch)
        for job in stale:
            try:
                await publisher.publish(job)
            except DependencyUnavailableError as exc:
                log.warning("sweep_publish_failed", error=str(exc))
                break
            await uow.jobs.touch_queued(job.id)
            requeued += 1
        await uow.commit()
    if requeued:
        log.warning(
            "stale_jobs_requeued",
            count=requeued,
            job_ids=[str(j.id) for j in stale[:requeued]],
        )
    return SweepResult(released=len(expired), published=published, requeued=requeued)
