"""GitHub sync against real Postgres, with a fake issue source."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TypedDict
from uuid import UUID

import pytest
import time_machine
from celery.exceptions import SoftTimeLimitExceeded

from tests.fakes import FakeIssueSource, FakePublisher
from todo_app.adapters.db.session import SqlUnitOfWorkFactory
from todo_app.domain.errors import (
    RateLimitedError,
    SyncAlreadyActiveError,
    UpstreamError,
    UpstreamNotFoundError,
)
from todo_app.domain.models import ImportJob, JobStatus, Source, TaskSource, TaskStatus
from todo_app.services import jobs, sources
from todo_app.services.ports import Issue, TaskFilter

pytestmark = pytest.mark.anyio
POLICY = jobs.AttemptPolicy(
    lease=timedelta(minutes=5),
    time_limit_s=30,
    prefix="sync",
    timeout_types=(SoftTimeLimitExceeded, TimeoutError),
)
GRACE = timedelta(seconds=30)
T0 = datetime(2026, 12, 1, tzinfo=UTC)


class SyncOptions(TypedDict):
    """A TypedDict types each key of a dict, so ``**options`` type-checks."""

    interval: timedelta
    max_attempts: int
    grace: timedelta


def issue(number: int, *, minutes: int = 0, closed: bool = False) -> Issue:
    return Issue(
        id=1000 + number,
        number=number,
        title=f"Bug {number}",
        body="details",
        closed=closed,
        html_url=f"https://github.com/acme/api/issues/{number}",
        updated_at=T0 + timedelta(minutes=minutes),
    )


async def add_source(uow_factory: SqlUnitOfWorkFactory) -> Source:
    return await sources.add_source(uow_factory(), "alice", "acme", "api")


async def request(
    uow_factory: SqlUnitOfWorkFactory, publisher: FakePublisher, source: Source
) -> ImportJob:
    return await sources.request_sync(
        uow_factory, publisher, "alice", source.id, max_attempts=3, grace=GRACE
    )


async def get_job(uow_factory: SqlUnitOfWorkFactory, job_id: UUID) -> ImportJob:
    async with uow_factory() as uow:
        job = await uow.jobs.get_any(job_id)
    assert job is not None
    return job


async def test_sync_creates_then_updates_tasks(
    uow_factory: SqlUnitOfWorkFactory, publisher: FakePublisher, issues: FakeIssueSource
) -> None:
    source = await add_source(uow_factory)
    issues.issues = [issue(1), issue(2, minutes=5, closed=True)]

    job = await request(uow_factory, publisher, source)
    attempt = await sources.run_sync(uow_factory, issues, job.id, policy=POLICY)

    assert attempt is not None
    assert attempt.outcome == "succeeded"
    assert (await get_job(uow_factory, job.id)).stats == {
        "issues": 2,
        "created": 2,
        "updated": 0,
        "not_modified": 0,
    }
    async with uow_factory() as uow:
        tasks = await uow.tasks.page(
            "alice", TaskFilter(source=TaskSource.GITHUB), limit=10, after=None
        )
        stored = await uow.sources.get_any(source.id)
    assert {t.title: t.status for t in tasks} == {
        "api#1: Bug 1": TaskStatus.TODO,
        "api#2: Bug 2": TaskStatus.DONE,
    }
    assert stored is not None
    assert stored.etag == '"v1"'
    assert stored.sync_cursor == T0 + timedelta(minutes=5)

    # Second sync: same ETag → 304, nothing to do, cursor unchanged.
    job2 = await request(uow_factory, publisher, source)
    await sources.run_sync(uow_factory, issues, job2.id, policy=POLICY)
    assert (await get_job(uow_factory, job2.id)).stats["not_modified"] == 1
    assert issues.calls[-1] == ("acme/api", T0 + timedelta(minutes=5), '"v1"')

    # Third: an issue closed upstream; new ETag. Only the change is applied.
    issues.issues = [issue(1, minutes=9, closed=True), issue(2, minutes=5, closed=True)]
    issues.etag = '"v2"'
    job3 = await request(uow_factory, publisher, source)
    await sources.run_sync(uow_factory, issues, job3.id, policy=POLICY)
    stats = (await get_job(uow_factory, job3.id)).stats
    assert (stats["created"], stats["updated"]) == (0, 1)


async def test_one_active_sync_per_source(
    uow_factory: SqlUnitOfWorkFactory, publisher: FakePublisher
) -> None:
    source = await add_source(uow_factory)
    await request(uow_factory, publisher, source)
    with pytest.raises(SyncAlreadyActiveError):
        await request(uow_factory, publisher, source)


async def test_enqueue_due_syncs(
    uow_factory: SqlUnitOfWorkFactory, publisher: FakePublisher, issues: FakeIssueSource
) -> None:
    source = await add_source(uow_factory)
    kwargs: SyncOptions = {
        "interval": timedelta(minutes=15),
        "max_attempts": 3,
        "grace": GRACE,
    }

    assert await sources.enqueue_due_syncs(uow_factory, publisher, **kwargs) == 1
    # Already has an active job: not enqueued again.
    assert await sources.enqueue_due_syncs(uow_factory, publisher, **kwargs) == 0

    await sources.run_sync(
        uow_factory, issues, publisher.published[0].id, policy=POLICY
    )
    # Just synced: not due.
    assert await sources.enqueue_due_syncs(uow_factory, publisher, **kwargs) == 0
    del source


async def test_a_failing_source_waits_a_full_interval(
    uow_factory: SqlUnitOfWorkFactory, publisher: FakePublisher, issues: FakeIssueSource
) -> None:
    """GitHub is down: the sync job dies. The next minute's scheduler run must
    not start another one at once (a retry storm for the whole outage)."""
    await add_source(uow_factory)
    kwargs: SyncOptions = {
        "interval": timedelta(minutes=15),
        "max_attempts": 1,
        "grace": GRACE,
    }
    assert await sources.enqueue_due_syncs(uow_factory, publisher, **kwargs) == 1
    issues.error = UpstreamError("502")
    await sources.run_sync(
        uow_factory, issues, publisher.published[0].id, policy=POLICY
    )
    assert (await get_job(uow_factory, publisher.published[0].id)).status == (
        JobStatus.DEAD
    )

    assert await sources.enqueue_due_syncs(uow_factory, publisher, **kwargs) == 0
    with time_machine.travel(datetime.now(UTC) + timedelta(minutes=16)):
        assert await sources.enqueue_due_syncs(uow_factory, publisher, **kwargs) == 1


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (UpstreamError("502"), JobStatus.PENDING),
        (UpstreamNotFoundError("gone"), JobStatus.DEAD),
        (
            RateLimitedError("slow down", reset_at=T0 + timedelta(days=400)),
            JobStatus.PENDING,
        ),
    ],
)
async def test_upstream_errors(
    uow_factory: SqlUnitOfWorkFactory,
    publisher: FakePublisher,
    issues: FakeIssueSource,
    error: UpstreamError,
    expected: JobStatus,
) -> None:
    source = await add_source(uow_factory)
    issues.error = error
    job = await request(uow_factory, publisher, source)

    attempt = await sources.run_sync(uow_factory, issues, job.id, policy=POLICY)

    assert attempt is not None
    assert attempt.outcome == (
        "rate_limited" if isinstance(error, RateLimitedError) else "failed"
    )
    after = await get_job(uow_factory, job.id)
    assert after.status == expected
    assert after.error_code == error.code
    if isinstance(error, RateLimitedError):
        assert after.available_at == error.reset_at


async def test_deleted_source_kills_job(
    uow_factory: SqlUnitOfWorkFactory, publisher: FakePublisher, issues: FakeIssueSource
) -> None:
    source = await add_source(uow_factory)
    job = await request(uow_factory, publisher, source)
    await sources.delete_source(uow_factory(), "alice", source.id)
    # Deleting the source cascades to its jobs, so there's nothing to claim.
    assert await sources.run_sync(uow_factory, issues, job.id, policy=POLICY) is None
    assert issues.calls == []


async def test_a_database_error_is_recorded_as_a_failure(
    uow_factory: SqlUnitOfWorkFactory, publisher: FakePublisher, issues: FakeIssueSource
) -> None:
    """Postgres rejects the upsert (text can't hold NUL bytes). The attempt is
    recorded as failed and retried, not left "running" until its lease ends."""
    source = await add_source(uow_factory)
    issues.issues = [replace(issue(1), title="bad\x00title")]
    job = await request(uow_factory, publisher, source)

    attempt = await sources.run_sync(uow_factory, issues, job.id, policy=POLICY)

    assert attempt is not None
    assert attempt.outcome == "failed"
    after = await get_job(uow_factory, job.id)
    assert (after.status, after.error_code) == (JobStatus.PENDING, "sync_error")
    assert after.lease_expires_at is None


@pytest.mark.parametrize("how", ["soft_time_limit", "deadline"])
async def test_a_sync_timeout_is_recorded_as_timeout(
    uow_factory: SqlUnitOfWorkFactory,
    publisher: FakePublisher,
    issues: FakeIssueSource,
    how: str,
) -> None:
    source = await add_source(uow_factory)
    policy = POLICY
    if how == "soft_time_limit":
        # Celery's signal, raised inside the fetch (and wrapped, as httpx would).
        issues.error = UpstreamError("GitHub sync failed")
        issues.error.__context__ = SoftTimeLimitExceeded()
    else:
        issues.delay_s = 5  # the body's own asyncio deadline fires first
        policy = replace(POLICY, time_limit_s=0.2)
    job = await request(uow_factory, publisher, source)

    attempt = await sources.run_sync(uow_factory, issues, job.id, policy=policy)

    assert attempt is not None
    assert attempt.outcome == "timeout"
    after = await get_job(uow_factory, job.id)
    assert (after.status, after.error_code) == (JobStatus.PENDING, "sync_timeout")


async def test_a_batch_with_a_duplicate_issue_upserts_cleanly(
    uow_factory: SqlUnitOfWorkFactory, publisher: FakePublisher, issues: FakeIssueSource
) -> None:
    """The same issue twice in one batch (edited mid-sync): one task, the newest."""
    source = await add_source(uow_factory)
    issues.issues = [issue(1), issue(2), replace(issue(1, minutes=9), title="Renamed")]
    job = await request(uow_factory, publisher, source)

    attempt = await sources.run_sync(uow_factory, issues, job.id, policy=POLICY)

    assert attempt is not None
    assert attempt.outcome == "succeeded"
    assert (await get_job(uow_factory, job.id)).stats["created"] == 2
    async with uow_factory() as uow:
        tasks = await uow.tasks.page(
            "alice", TaskFilter(source=TaskSource.GITHUB), limit=10, after=None
        )
        stored = await uow.sources.get_any(source.id)
    assert sorted(t.title for t in tasks) == ["api#1: Renamed", "api#2: Bug 2"]
    assert stored is not None
    assert stored.sync_cursor == T0 + timedelta(minutes=9)
