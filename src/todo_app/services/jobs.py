"""The job lifecycle shared by every job kind: publish, fail, retry, sweep.

States (see docs/design.md, section 6)::

    pending ──publish──▶ queued ──claim──▶ running ──▶ succeeded
       ▲                                     │
       └──── fail_attempt (failure, lease ───┘──▶ dead
             expired, redelivery)

Postgres is the source of truth. Redis only carries "job X is ready" messages,
which may be lost or duplicated: the sweeper re-publishes lost ones and the
conditional claim makes duplicates harmless.
"""

import asyncio
import random
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

import structlog

from todo_app.domain.errors import (
    DependencyUnavailableError,
    DomainError,
    JobNotFoundError,
)
from todo_app.domain.models import ImportJob, JobKind, JobStatus, utcnow
from todo_app.services.ports import JobPublisher, UnitOfWork, UnitOfWorkFactory

log = structlog.stdlib.get_logger(__name__)

RETRY_BASE_S = 30
RETRY_MAX_S = 15 * 60


def retry_delay(attempt: int) -> timedelta:
    """Exponential backoff with "equal jitter": 15-30 s, 30-60 s, 60-120 s, ...

    Half the ceiling is fixed and half random. (Full jitter, 0 to the
    ceiling, spreads retries wider but can retry almost at once.) Jitter
    spreads retries out, so jobs that failed together (say, during an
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
    timeout is longer than any task's hard time limit (``Settings`` checks
    it), so the job's "running" status is stale. The dead attempt is ended as
    ``worker_lost`` (retry or dead, decided in SQL) and the job claimed again,
    in one transaction. Attempts still count, so a document that kills the
    worker every time ends ``dead`` after ``max_attempts``.
    """
    async with uow_factory() as uow:
        lost: JobStatus | None = None
        if redelivered:
            lost = await uow.jobs.fail_attempt(
                job_id,
                attempt=None,  # whichever attempt is running: its process is gone
                error_code="worker_lost",
                error_detail="the worker died mid-attempt (message redelivered)",
                retryable=True,
                available_at=None,  # retry now: this delivery is the retry
            )
        job = await uow.jobs.claim(job_id, lease_until=utcnow() + lease)
        await uow.commit()
    if lost is JobStatus.DEAD:
        log.warning("job_killed_worker_lost", job_id=str(job_id))
    if job is None:
        log.info("job_not_claimable", job_id=str(job_id), redelivered=redelivered)
    elif lost is not None:
        log.warning("job_taken_over", job_id=str(job_id), attempt=job.attempts)
    return job


# --- Failures ------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class Failure:
    """How an attempt ended badly, and what to do about it."""

    code: str
    detail: str
    retryable: bool
    retry_at: datetime | None = None
    timed_out: bool = False
    unexpected: bool = False  # not a DomainError: a bug or an outage worth a traceback

    @property
    def outcome(self) -> str:
        """The metric label: ``timeout``, ``rate_limited`` or ``failed``."""
        if self.timed_out:
            return "timeout"
        if self.retry_at is not None:
            return "rate_limited"
        return "failed"


def _chain(exc: BaseException) -> Iterator[BaseException]:
    """``exc`` and every exception it wraps.

    ``raise X from e`` sets ``__cause__``; raising inside an ``except`` block
    sets ``__context__``. Follow both, and stop at a cycle.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        yield current
        seen.add(id(current))
        current = current.__cause__ or current.__context__


def classify_failure(
    exc: BaseException,
    *,
    prefix: str,
    time_limit_s: float,
    timeout_types: tuple[type[BaseException], ...] = (TimeoutError,),
) -> Failure:
    """Turn the exception that ended an attempt into a ``Failure``.

    1. A timeout anywhere in the chain wins. Libraries wrap what they catch
       (Docling raises ``RuntimeError: Pipeline ... failed`` around Celery's
       ``SoftTimeLimitExceeded``), and a wrapped timeout must not read as "the
       document is broken" (docs/postmortems/2026-12-parse-timeout-misclassified.md).
    2. A ``DomainError`` carries its own policy: ``code``, ``retryable`` and
       ``retry_at``.
    3. Anything else is unexpected (a bug, or a dependency outage such as a
       database error): retryable, logged with a traceback.

    ``timeout_types`` is a parameter so this module needn't import Celery.
    """
    if any(isinstance(e, timeout_types) for e in _chain(exc)):
        return Failure(
            code=f"{prefix}_timeout",
            detail=f"the attempt took longer than its {time_limit_s:g}s limit",
            retryable=True,
            timed_out=True,
        )
    if isinstance(exc, DomainError):
        return Failure(
            code=exc.code,
            detail=str(exc),
            retryable=exc.retryable,
            retry_at=exc.retry_at,
        )
    return Failure(
        code=f"{prefix}_error",
        detail=f"{type(exc).__name__}: {exc}",
        retryable=True,
        unexpected=True,
    )


async def fail(
    uow_factory: UnitOfWorkFactory, job: ImportJob, failure: Failure
) -> JobStatus | None:
    """End the claimed attempt as failed: back to pending, or dead.

    The database decides (``fail_attempt``): retry while attempts remain and
    the failure is retryable. Returns the new status, or ``None`` if this
    attempt no longer owns the job (its lease expired and it was retried).
    """
    available_at = failure.retry_at or utcnow() + retry_delay(job.attempts)
    async with uow_factory() as uow:
        status = await uow.jobs.fail_attempt(
            job.id,
            attempt=job.attempts,
            error_code=failure.code,
            error_detail=failure.detail,
            retryable=failure.retryable,
            available_at=available_at,
        )
        await uow.commit()
    log.warning(
        "job_failed",
        job_id=str(job.id),
        kind=job.kind,
        attempt=job.attempts,
        max_attempts=job.max_attempts,
        error_code=failure.code,
        error=failure.detail[:500],
        outcome=status,
    )
    return status


# --- One attempt -----------------------------------------------------------------

type Completion = Callable[[UnitOfWork], Awaitable[dict[str, int]]]
"""Writes an attempt's results inside the transaction that marks it succeeded."""

type AttemptBody = Callable[[ImportJob], Awaitable[Completion]]
"""Loads what the job needs and does the work; returns how to save the result."""

type RecordAttempt = Callable[[JobKind, str, float], None]
"""Records an attempt's kind, outcome and duration (the worker's metrics)."""


@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptPolicy:
    lease: timedelta
    # The body runs under this deadline (asyncio.timeout). Set it below the
    # task's soft time limit, so the soft limit is only a backstop: a signal
    # that lands while the event loop waits on I/O can't be caught in here.
    time_limit_s: float
    prefix: str  # error codes: "<prefix>_timeout", "<prefix>_error"
    timeout_types: tuple[type[BaseException], ...] = (TimeoutError,)
    record: RecordAttempt | None = None


@dataclass(frozen=True, slots=True)
class AttemptResult:
    job: ImportJob
    outcome: str  # succeeded, superseded, failed, timeout, rate_limited


async def run_attempt(
    uow_factory: UnitOfWorkFactory,
    job_id: UUID,
    body: AttemptBody,
    *,
    policy: AttemptPolicy,
    redelivered: bool = False,
) -> AttemptResult | None:
    """Run one attempt of any job kind. ``None`` if the job wasn't ours to run.

    claim → ``body`` (load, work) → save results and succeed in one
    transaction; or classify the exception and ``fail``. Both endings are
    fenced by the attempt number, so an attempt whose lease ran out (and was
    retried by someone else) can't overwrite the newer attempt's outcome.
    """
    job = await claim(uow_factory, job_id, lease=policy.lease, redelivered=redelivered)
    if job is None:
        return None
    bound = log.bind(job_id=str(job.id), kind=job.kind, attempt=job.attempts)
    started = time.perf_counter()
    try:
        async with asyncio.timeout(policy.time_limit_s):
            complete = await body(job)
            async with uow_factory() as uow:
                stats = await complete(uow)
                finished = await uow.jobs.succeed(
                    job.id, attempt=job.attempts, stats=stats
                )
                if finished:
                    await uow.commit()
    # SoftTimeLimitExceeded is an Exception; CancelledError and
    # KeyboardInterrupt are not, and pass through to the lease.
    except Exception as exc:
        failure = classify_failure(
            exc,
            prefix=policy.prefix,
            time_limit_s=policy.time_limit_s,
            timeout_types=policy.timeout_types,
        )
        if failure.unexpected:
            bound.exception("job_attempt_crashed")
        status = await fail(uow_factory, job, failure)
        outcome = failure.outcome if status is not None else "superseded"
    else:
        outcome = "succeeded" if finished else "superseded"
        if finished:
            bound.info("job_succeeded", **stats)
    if outcome == "superseded":
        bound.warning("job_attempt_superseded")
    if policy.record is not None:
        policy.record(job.kind, outcome, time.perf_counter() - started)
    return AttemptResult(job, outcome)


# How long a job may sit in "queued" before the sweeper suspects its message
# was lost (Redis restarted without persistence, a queue was purged).
# Configurable as TODO_JOB_REQUEUE_AFTER_S.
REQUEUE_AFTER = timedelta(minutes=10)


@dataclass(frozen=True, slots=True)
class SweepResult:
    released: int
    published: int
    requeued: int = 0
    keys_purged: int = 0


async def sweep(
    uow_factory: UnitOfWorkFactory,
    publisher: JobPublisher,
    *,
    now: datetime | None = None,
    batch: int = 100,
    requeue_after: timedelta = REQUEUE_AFTER,
) -> SweepResult:
    """Repair what the happy path can't: dead workers and lost messages.

    1. Running jobs whose lease expired (the worker died or hung) end their
       attempt as ``worker_lost``: back to pending with the usual backoff, or
       dead when out of attempts. That's how a document that crashes the
       worker every time ends up dead instead of looping forever.
    2. Pending jobs whose ``available_at`` has passed get published.
    3. Queued jobs nobody claimed for ``requeue_after`` are published again,
       but only as many as the broker is missing (see ``_requeue_lost``).
    4. Expired idempotency keys are deleted.
    """
    now = now or utcnow()
    async with uow_factory() as uow:
        expired = await uow.jobs.expired_leases(now, limit=batch)
        for job in expired:
            # The same transition as a failed attempt, with the same backoff.
            await uow.jobs.fail_attempt(
                job.id,
                attempt=job.attempts,
                error_code="worker_lost",
                error_detail="the lease expired: the worker died or hung",
                retryable=True,
                available_at=now + retry_delay(job.attempts),
            )
        await uow.commit()
    if expired:
        log.warning(
            "job_leases_expired",
            count=len(expired),
            job_ids=[str(j.id) for j in expired],
        )

    published = 0
    for _ in range(batch):
        # One transaction per job, so a worker that receives the message waits
        # for this job's commit only, not for the whole batch.
        async with uow_factory() as uow:
            job = await uow.jobs.lock_due_for_publish(now)
            if job is None or not await _publish_locked(publisher, job):
                break
            await uow.jobs.mark_queued(job.id)
            await uow.commit()
        published += 1
    if published:
        log.info("jobs_republished", count=published)

    requeued = await _requeue_lost(
        uow_factory, publisher, now=now, batch=batch, requeue_after=requeue_after
    )

    async with uow_factory() as uow:
        purged = await uow.idempotency.purge_expired(limit=batch * 10)
        await uow.commit()
    return SweepResult(
        released=len(expired),
        published=published,
        requeued=requeued,
        keys_purged=purged,
    )


async def _publish_locked(publisher: JobPublisher, job: ImportJob) -> bool:
    """Publish a job whose row the caller has locked. ``False``: broker down.

    Publish first, mark second: a crash in between leaves the row as it was, so
    the next sweep sends it again (a harmless duplicate). The other order would
    lose the job. The lock is held across the publish so that a fast worker
    can't claim the job, fail and return it to pending before the caller's
    update, which would then mark it queued with no message behind it.
    """
    try:
        await publisher.publish(job)
    except DependencyUnavailableError as exc:
        log.warning("sweep_publish_failed", error=str(exc))
        return False
    return True


async def _requeue_lost(
    uow_factory: UnitOfWorkFactory,
    publisher: JobPublisher,
    *,
    now: datetime,
    batch: int,
    requeue_after: timedelta,
) -> int:
    """Re-publish queued jobs whose message is gone, and only those.

    A job queued for a long time is usually just waiting its turn: during a
    backlog (a thousand documents uploaded at once), every queued job is
    "stale", and re-publishing them all would double the backlog with
    duplicates, every sweep. So compare, per queue, the jobs Postgres says are
    queued with the messages the broker holds. Each queued job should have
    one; if the broker holds fewer, the difference was lost, and the oldest
    stale jobs are re-published to make it up. (Which job's message is missing
    can't be known; re-publishing an old one is the best guess, and a wrong
    guess only means a harmless duplicate.)
    """
    cutoff = now - requeue_after
    async with uow_factory() as uow:  # a snapshot: nothing locked
        queued = await uow.jobs.count_queued()
        stale = await uow.jobs.stale_queued(cutoff, limit=batch)

    republish: list[ImportJob] = []
    for kind in JobKind:
        candidates = [j for j in stale if j.kind is kind]
        if not candidates:
            continue
        try:
            depth = await publisher.queue_depth(kind)
        except DependencyUnavailableError as exc:
            log.warning("sweep_queue_depth_failed", kind=kind, error=str(exc))
            continue
        missing = queued[kind] - depth
        if missing <= 0:
            log.info("queued_jobs_waiting", kind=kind, queued=queued[kind], depth=depth)
            continue
        republish.extend(candidates[:missing])  # oldest first

    requeued: list[str] = []
    for job in republish:
        async with uow_factory() as uow:
            # Check again under the lock: since the snapshot, a worker may have
            # claimed the job or another sweeper re-published it.
            if not await uow.jobs.lock_stale_queued(job.id, cutoff):
                continue
            if not await _publish_locked(publisher, job):
                break
            await uow.jobs.touch_queued(job.id)
            await uow.commit()
        requeued.append(str(job.id))
    if requeued:
        log.warning(
            "stale_jobs_requeued",
            count=len(requeued),
            job_ids=requeued,
        )
    return len(requeued)
