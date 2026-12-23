"""Job lifecycle against real Postgres: claims, retries, the sweeper."""

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
import time_machine
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.conftest import chunks_of
from tests.fakes import FakePublisher, MemoryStorage, TextParser
from todo_app.adapters.db.session import SqlUnitOfWorkFactory
from todo_app.adapters.parsing.extractor import RuleBasedExtractor
from todo_app.domain.errors import DocumentParseError
from todo_app.domain.models import ImportJob, JobKind, JobStatus, TaskSource
from todo_app.services import documents, jobs
from todo_app.services.ports import TaskFilter, UnitOfWork

pytestmark = pytest.mark.anyio

NOTES = b"""# Weekly sync

Attendees: Dana, Sam

## Action items
- Dana to send the deck by Friday
- [ ] Book the venue (owner: Sam)
- [x] Already done
TODO: renew the TLS certificate by 2026-12-20
"""

LIMITS = documents.UploadLimits(
    max_bytes=1_000_000, max_attempts=3, publish_grace=timedelta(seconds=30)
)
LEASE = timedelta(minutes=5)
POLICY = jobs.AttemptPolicy(lease=LEASE, time_limit_s=30, prefix="parse")
BOOM = jobs.Failure(code="boom", detail="boom", retryable=True)


async def parse(
    uow_factory: SqlUnitOfWorkFactory,
    storage: MemoryStorage,
    job_id: UUID,
    parser: TextParser | None = None,
) -> jobs.AttemptResult | None:
    return await documents.parse_document(
        uow_factory,
        storage,
        parser or TextParser(),
        RuleBasedExtractor(),
        job_id,
        policy=POLICY,
    )


async def submit(
    uow_factory: SqlUnitOfWorkFactory,
    storage: MemoryStorage,
    publisher: FakePublisher,
    data: bytes = NOTES,
    owner: str = "alice",
) -> documents.Submission:
    return await documents.submit_document(
        uow_factory,
        storage,
        publisher,
        owner_id=owner,
        filename="notes.md",
        chunks=chunks_of(data),
        limits=LIMITS,
    )


async def job(uow_factory: SqlUnitOfWorkFactory, job_id: UUID) -> ImportJob:
    async with uow_factory() as uow:
        found = await uow.jobs.get_any(job_id)
    assert found is not None
    return found


async def test_submit_stores_and_publishes(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    result = await submit(uow_factory, storage, publisher)

    assert result.created
    assert result.job is not None
    assert [j.id for j in publisher.published] == [result.job.id]
    assert storage.files == {result.document.storage_key: NOTES}
    assert (await job(uow_factory, result.job.id)).status == JobStatus.QUEUED


async def test_same_file_twice_is_parsed_once(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    first = await submit(uow_factory, storage, publisher)
    second = await submit(uow_factory, storage, publisher)
    other_owner = await submit(uow_factory, storage, publisher, owner="bob")

    assert not second.created
    assert second.document.id == first.document.id
    assert other_owner.created
    assert len(publisher.published) == 2
    assert len(storage.files) == 2  # no leftover temp files


async def test_concurrent_identical_uploads_create_one_document(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    results = await asyncio.gather(
        *(submit(uow_factory, storage, publisher) for _ in range(5))
    )
    assert sum(r.created for r in results) == 1
    assert len({r.document.id for r in results}) == 1


async def test_broker_down_leaves_job_pending_until_the_sweeper(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    publisher.down = True
    result = await submit(uow_factory, storage, publisher)
    assert result.job is not None
    assert (await job(uow_factory, result.job.id)).status == JobStatus.PENDING

    # Before the grace period: the sweeper leaves it alone (the API's own
    # publish may still be in flight).
    publisher.down = False
    assert (await jobs.sweep(uow_factory, publisher)).published == 0

    later = datetime.now(UTC) + timedelta(seconds=31)
    assert (await jobs.sweep(uow_factory, publisher, now=later)).published == 1
    assert (await job(uow_factory, result.job.id)).status == JobStatus.QUEUED


async def test_sweeper_requeues_jobs_whose_message_was_lost(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    """Redis restarted without persistence: the job is "queued" in Postgres
    but its message is gone. Found in chaos testing (docs/postmortems)."""
    result = await submit(uow_factory, storage, publisher)
    assert result.job is not None
    assert (await job(uow_factory, result.job.id)).status == JobStatus.QUEUED
    publisher.published.clear()  # the message is lost

    soon = datetime.now(UTC) + timedelta(minutes=5)
    assert (await jobs.sweep(uow_factory, publisher, now=soon)).requeued == 0

    later = datetime.now(UTC) + timedelta(minutes=11)
    assert (await jobs.sweep(uow_factory, publisher, now=later)).requeued == 1
    assert [j.id for j in publisher.published] == [result.job.id]
    # Its clock restarted (updated_at is the database's now()): a sweep in
    # five minutes leaves it alone.
    soon = datetime.now(UTC) + timedelta(minutes=5)
    assert (await jobs.sweep(uow_factory, publisher, now=soon)).requeued == 0
    assert (await job(uow_factory, result.job.id)).status == JobStatus.QUEUED


async def test_parse_creates_tasks_and_is_idempotent(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    result = await submit(uow_factory, storage, publisher)
    assert result.job is not None

    attempt = await parse(uow_factory, storage, result.job.id)

    assert attempt is not None
    assert attempt.outcome == "succeeded"
    stats = (await job(uow_factory, result.job.id)).stats
    assert stats == {"items": 3, "created": 3, "updated": 0}
    async with uow_factory() as uow:
        saved = await uow.tasks.page(
            "alice", TaskFilter(source=TaskSource.DOCUMENT), limit=10, after=None
        )
    by_title = {t.title: t for t in saved}
    assert set(by_title) == {
        "Send the deck",
        "Book the venue",
        "Renew the TLS certificate",
    }
    assert by_title["Send the deck"].description is not None
    assert "Assignee: Dana" in by_title["Send the deck"].description
    assert by_title["Renew the TLS certificate"].due_at == datetime(
        2026, 12, 20, 17, tzinfo=UTC
    )

    # Running the same job's work again (a duplicate delivery that got past
    # the claim) upserts: nothing new.
    tasks = documents.extract_tasks(
        result.document, result.job.id, NOTES, TextParser(), RuleBasedExtractor()
    )
    async with uow_factory() as uow:
        stats_again = await uow.tasks.upsert_external(tasks)
        await uow.commit()
    assert (stats_again.created, stats_again.updated, stats_again.unchanged) == (
        0,
        0,
        3,
    )
    assert (await job(uow_factory, result.job.id)).status == JobStatus.SUCCEEDED


async def test_only_one_worker_claims_a_job(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    result = await submit(uow_factory, storage, publisher)
    assert result.job is not None

    claims = await asyncio.gather(
        *(jobs.claim(uow_factory, result.job.id, lease=LEASE) for _ in range(8))
    )

    winners = [c for c in claims if c is not None]
    assert len(winners) == 1
    assert winners[0].attempts == 1
    assert winners[0].status == JobStatus.RUNNING


async def test_retryable_failure_then_dead(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    result = await submit(uow_factory, storage, publisher)
    assert result.job is not None
    job_id = result.job.id

    outcomes = []
    for attempt in range(1, 4):
        claimed = await jobs.claim(uow_factory, job_id, lease=LEASE)
        assert claimed is not None, f"attempt {attempt} not claimable"
        outcomes.append(await jobs.fail(uow_factory, claimed, BOOM))
        current = await job(uow_factory, job_id)
        if current.status == JobStatus.PENDING:
            assert current.available_at > datetime.now(UTC)
            # Make it due, as the sweeper would after the backoff.
            async with uow_factory() as uow:
                await uow.jobs.mark_queued(job_id)
                await uow.commit()

    assert outcomes == [JobStatus.PENDING, JobStatus.PENDING, JobStatus.DEAD]
    final = await job(uow_factory, job_id)
    assert (final.status, final.attempts, final.error_code) == (
        JobStatus.DEAD,
        3,
        "boom",
    )


async def test_non_retryable_failure_is_dead_at_once(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    result = await submit(uow_factory, storage, publisher)
    assert result.job is not None
    attempt = await parse(
        uow_factory,
        storage,
        result.job.id,
        TextParser(fail_with=DocumentParseError("bad")),
    )
    assert attempt is not None
    assert attempt.outcome == "failed"
    assert (await job(uow_factory, result.job.id)).error_code == "document_parse_failed"
    assert (await job(uow_factory, result.job.id)).status == JobStatus.DEAD


async def test_sweeper_releases_expired_leases_then_kills(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    """A worker that dies mid-job (OOM, crash) never reports back. Its lease
    expires; the sweeper retries the job, and after max attempts gives up."""
    result = await submit(uow_factory, storage, publisher)
    assert result.job is not None
    job_id = result.job.id

    now = datetime.now(UTC)
    for attempt in range(1, 4):
        claimed = await jobs.claim(uow_factory, job_id, lease=LEASE)
        assert claimed is not None
        now += LEASE + timedelta(seconds=1)  # the worker "died"; time passes
        swept = await jobs.sweep(uow_factory, publisher, now=now)
        assert swept.released == 1
        state = await job(uow_factory, job_id)
        if attempt < 3:
            assert state.status == JobStatus.PENDING
            # The same backoff as any failed attempt, not a fixed delay.
            assert state.available_at > now + timedelta(seconds=10)
            now += jobs.retry_delay(attempt) * 2
            assert (await jobs.sweep(uow_factory, publisher, now=now)).published == 1
        else:
            assert state.status == JobStatus.DEAD
            assert state.error_code == "worker_lost"


async def test_redelivered_message_takes_over_until_attempts_run_out(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    """The worker was OOM-killed: Celery redelivers the message at once. The job
    still says "running", but the redelivery proves its holder is gone, so the
    new delivery takes over instead of waiting for the lease (found in chaos
    testing: docs/postmortems)."""
    result = await submit(uow_factory, storage, publisher)
    assert result.job is not None
    job_id = result.job.id

    first = await jobs.claim(uow_factory, job_id, lease=LEASE)
    assert first is not None
    assert first.attempts == 1
    # A plain duplicate of the message must not take the job.
    assert await jobs.claim(uow_factory, job_id, lease=LEASE) is None

    for attempt in (2, 3):
        taken = await jobs.claim(uow_factory, job_id, lease=LEASE, redelivered=True)
        assert taken is not None
        assert taken.attempts == attempt

    # The third attempt died too: no fourth, the job is dead.
    assert await jobs.claim(uow_factory, job_id, lease=LEASE, redelivered=True) is None
    state = await job(uow_factory, job_id)
    assert state.status == JobStatus.DEAD
    assert state.error_code == "worker_lost"


async def test_redelivery_of_a_finished_job_is_ignored(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    result = await submit(uow_factory, storage, publisher)
    assert result.job is not None
    claimed = await jobs.claim(uow_factory, result.job.id, lease=LEASE)
    assert claimed is not None
    async with uow_factory() as uow:
        assert await uow.jobs.succeed(claimed.id, attempt=1, stats={"items": 0})
        await uow.commit()

    assert (
        await jobs.claim(uow_factory, result.job.id, lease=LEASE, redelivered=True)
        is None
    )
    assert (await job(uow_factory, result.job.id)).status == JobStatus.SUCCEEDED


async def test_retry_delay_grows_with_jitter() -> None:
    with time_machine.travel(datetime(2026, 12, 14, tzinfo=UTC), tick=False):
        delays = [
            jobs.retry_delay(attempt).total_seconds() for attempt in (1, 2, 3, 10)
        ]
    assert 15 <= delays[0] <= 30
    assert 30 <= delays[1] <= 60
    assert 60 <= delays[2] <= 120
    assert delays[3] <= 15 * 60


async def test_job_kind_counts(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    await submit(uow_factory, storage, publisher)
    async with uow_factory() as uow:
        counts = await uow.jobs.count_by_status()
    # Every kind and status pair, zeros included, so a gauge set from this
    # drops to 0 when the last job leaves a status. Succeeded isn't counted.
    expected = {
        (kind, status): 0
        for kind in JobKind
        for status in (
            JobStatus.PENDING,
            JobStatus.QUEUED,
            JobStatus.RUNNING,
            JobStatus.DEAD,
        )
    }
    expected[JobKind.DOCUMENT_PARSE, JobStatus.QUEUED] = 1
    assert counts == expected


# --- One attempt runner (review findings 2 and 4) --------------------------------


async def test_missing_document_fails_once_with_its_error_code(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    """The stored file is gone: a permanent failure, recorded at once (not a
    crash left to the lease, then three retries ending "worker_lost")."""
    result = await submit(uow_factory, storage, publisher)
    assert result.job is not None
    storage.files.clear()

    attempt = await parse(uow_factory, storage, result.job.id)

    assert attempt is not None
    assert attempt.outcome == "failed"
    final = await job(uow_factory, result.job.id)
    assert (final.status, final.attempts, final.error_code) == (
        JobStatus.DEAD,
        1,
        "document_file_missing",
    )


async def test_a_message_during_backoff_does_nothing(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    result = await submit(uow_factory, storage, publisher)
    assert result.job is not None
    claimed = await jobs.claim(uow_factory, result.job.id, lease=LEASE)
    assert claimed is not None
    assert await jobs.fail(uow_factory, claimed, BOOM) == JobStatus.PENDING

    # A duplicate of the old message arrives while the retry waits.
    assert await jobs.claim(uow_factory, result.job.id, lease=LEASE) is None
    state = await job(uow_factory, result.job.id)
    assert (state.status, state.attempts) == (JobStatus.PENDING, 1)


async def test_a_stale_attempt_cannot_finish_the_job(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    """Attempt 1 is slow; a redelivery takes the job over as attempt 2. When
    attempt 1 finally finishes, it must not mark the job done or write tasks."""
    result = await submit(uow_factory, storage, publisher)
    assert result.job is not None
    job_id = result.job.id

    async def slow_body(claimed: ImportJob) -> jobs.Completion:
        taken = await jobs.claim(uow_factory, job_id, lease=LEASE, redelivered=True)
        assert taken is not None
        assert taken.attempts == 2

        async def complete(uow: UnitOfWork) -> dict[str, int]:
            await uow.tasks.upsert_external(
                documents.extract_tasks(
                    result.document,
                    claimed.id,
                    NOTES,
                    TextParser(),
                    RuleBasedExtractor(),
                )
            )
            return {"items": 3}

        return complete

    attempt = await jobs.run_attempt(uow_factory, job_id, slow_body, policy=POLICY)

    assert attempt is not None
    assert attempt.outcome == "superseded"
    state = await job(uow_factory, job_id)
    assert (state.status, state.attempts) == (JobStatus.RUNNING, 2)
    async with uow_factory() as uow:
        assert await uow.tasks.page("alice", TaskFilter(), limit=10, after=None) == []
    # Its failure can't land either.
    assert await jobs.fail(uow_factory, attempt.job, BOOM) is None
    assert (await job(uow_factory, job_id)).status == JobStatus.RUNNING


# --- Smaller fixes (review findings 5, 6 and 8) ----------------------------------


async def kill(uow_factory: SqlUnitOfWorkFactory, job_id: UUID) -> None:
    claimed = await jobs.claim(uow_factory, job_id, lease=LEASE)
    assert claimed is not None
    dead = jobs.Failure(code="document_parse_failed", detail="bad", retryable=False)
    assert await jobs.fail(uow_factory, claimed, dead) == JobStatus.DEAD


async def test_reuploading_a_dead_document_parses_it_again(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    first = await submit(uow_factory, storage, publisher)
    assert first.job is not None
    await kill(uow_factory, first.job.id)
    storage.files.clear()  # say the stored file was lost too

    again = await submit(uow_factory, storage, publisher)

    assert (again.created, again.reparsed) == (False, True)
    assert again.document.id == first.document.id
    assert again.job is not None
    assert again.job.id != first.job.id
    assert publisher.published[-1].id == again.job.id
    assert (await job(uow_factory, again.job.id)).status == JobStatus.QUEUED
    # The upload restored the file under the document's own key.
    assert storage.files == {first.document.storage_key: NOTES}

    # While that parse is active, another upload returns it: no new job.
    third = await submit(uow_factory, storage, publisher)
    assert third.job is not None
    assert (third.reparsed, third.job.id) == (False, again.job.id)
    assert len(publisher.published) == 2


async def test_concurrent_reuploads_of_a_dead_document_start_one_parse(
    uow_factory: SqlUnitOfWorkFactory, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    first = await submit(uow_factory, storage, publisher)
    assert first.job is not None
    await kill(uow_factory, first.job.id)

    results = await asyncio.gather(
        *(submit(uow_factory, storage, publisher) for _ in range(5))
    )

    assert sum(r.reparsed for r in results) == 1
    assert len({r.job.id for r in results if r.job is not None}) == 1


async def test_long_queue_is_not_flooded_with_duplicates(
    uow_factory: SqlUnitOfWorkFactory,
    engine: AsyncEngine,
    storage: MemoryStorage,
    publisher: FakePublisher,
) -> None:
    """An honest backlog: five jobs queued for 11 to 15 minutes, every message
    still in the broker. Nothing is lost, so nothing is re-published."""
    for n in range(5):
        await submit(uow_factory, storage, publisher, data=NOTES + str(n).encode())
    assert len(publisher.published) == 5
    # Set the ages here, a minute apart. Postgres's now() is a wall clock: in a
    # Docker VM it can step back between two submits, and the sweeper, which
    # takes the oldest first, would then see the jobs in another order.
    async with engine.begin() as conn:
        for age, queued in zip(range(15, 10, -1), publisher.published, strict=True):
            await conn.execute(
                text(
                    "UPDATE import_jobs SET updated_at ="
                    " now() - make_interval(mins => :age) WHERE id = :id"
                ),
                {"age": age, "id": queued.id},
            )

    assert (await jobs.sweep(uow_factory, publisher)).requeued == 0
    assert len(publisher.published) == 5  # no duplicates

    # Redis loses the two oldest messages: exactly those jobs are re-published.
    lost = [j.id for j in publisher.published[:2]]
    del publisher.published[:2]
    assert (await jobs.sweep(uow_factory, publisher)).requeued == 2
    assert [j.id for j in publisher.published[-2:]] == lost
    assert len(publisher.published) == 5
    assert len({j.id for j in publisher.published}) == 5


async def expire_all_keys(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE idempotency_keys SET expires_at = now() - interval '1 second'")
        )


async def test_expired_idempotency_keys_are_free_and_purged(
    uow_factory: SqlUnitOfWorkFactory, publisher: FakePublisher, engine: AsyncEngine
) -> None:
    async with uow_factory() as uow:
        assert await uow.idempotency.reserve("alice", "k1", "hash-a", ttl=LEASE) is None
        await uow.idempotency.save_response(
            "alice", "k1", status_code=201, body={"a": 1}
        )
        await uow.commit()
    async with uow_factory() as uow:
        stored = await uow.idempotency.reserve("alice", "k1", "hash-b", ttl=LEASE)
    assert stored is not None
    assert stored.request_hash == "hash-a"  # in use: replayed

    await expire_all_keys(engine)  # 24 hours pass
    async with uow_factory() as uow:
        assert await uow.idempotency.reserve("alice", "k1", "hash-b", ttl=LEASE) is None
        await uow.commit()

    await expire_all_keys(engine)
    assert (await jobs.sweep(uow_factory, publisher)).keys_purged == 1


# --- The sweeper holds one job's lock at a time ----------------------------------


@dataclass
class ClaimingPublisher(FakePublisher):
    """Workers are fast: each job is claimed while the next is being published."""

    uow_factory: SqlUnitOfWorkFactory | None = None
    claimed: list[UUID] = field(default_factory=list)

    async def publish(self, job: ImportJob) -> None:
        if self.uow_factory is not None and self.published:
            previous = self.published[-1].id
            async with asyncio.timeout(3):  # blocked while the sweeper has its lock
                if await jobs.claim(self.uow_factory, previous, lease=LEASE):
                    self.claimed.append(previous)
        await super().publish(job)


async def make_jobs(
    uow_factory: SqlUnitOfWorkFactory,
    engine: AsyncEngine,
    count: int,
    status: JobStatus,
) -> list[UUID]:
    """``count`` parse jobs, long due for the sweeper, with no message."""
    offline = FakePublisher(down=True)
    ids = []
    for n in range(count):
        data = NOTES + str(n).encode()
        result = await submit(uow_factory, MemoryStorage(), offline, data=data)
        assert result.job is not None
        ids.append(result.job.id)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE import_jobs SET status = :status,"
                " available_at = now() - interval '1 hour',"
                " updated_at = now() - interval '1 hour'"
            ),
            {"status": status.value},
        )
    return ids


@pytest.mark.parametrize("status", [JobStatus.PENDING, JobStatus.QUEUED])
async def test_a_swept_job_can_be_claimed_before_the_batch_ends(
    uow_factory: SqlUnitOfWorkFactory, engine: AsyncEngine, status: JobStatus
) -> None:
    ids = await make_jobs(uow_factory, engine, 4, status)
    publisher = ClaimingPublisher(uow_factory=uow_factory)

    swept = await jobs.sweep(uow_factory, publisher)

    assert swept.published + swept.requeued == 4
    assert len(publisher.claimed) == 3  # all but the last, during the sweep
    assert {j.id for j in publisher.published} == set(ids)


@pytest.mark.parametrize("status", [JobStatus.PENDING, JobStatus.QUEUED])
async def test_two_sweepers_publish_each_job_once(
    uow_factory: SqlUnitOfWorkFactory, engine: AsyncEngine, status: JobStatus
) -> None:
    class SlowPublisher(FakePublisher):
        async def publish(self, job: ImportJob) -> None:
            await asyncio.sleep(0.02)  # let the other sweeper in
            await super().publish(job)

    ids = await make_jobs(uow_factory, engine, 6, status)
    publisher = SlowPublisher()

    await asyncio.gather(*(jobs.sweep(uow_factory, publisher) for _ in range(2)))

    assert sorted(j.id for j in publisher.published) == sorted(ids)


@pytest.mark.parametrize("status", [JobStatus.PENDING, JobStatus.QUEUED])
async def test_a_sweeper_crash_after_a_publish_loses_no_job(
    uow_factory: SqlUnitOfWorkFactory, engine: AsyncEngine, status: JobStatus
) -> None:
    class CrashingPublisher(FakePublisher):
        async def publish(self, job: ImportJob) -> None:
            await super().publish(job)
            if len(self.published) == 2:
                raise RuntimeError("the sweeper died")

    ids = await make_jobs(uow_factory, engine, 3, status)
    crashing = CrashingPublisher()
    with pytest.raises(RuntimeError, match="sweeper died"):
        await jobs.sweep(uow_factory, crashing)

    # The first job is done. The second was sent but not marked, so it goes
    # again (a harmless duplicate) with the third.
    after = FakePublisher(published=crashing.published[:1])
    await jobs.sweep(uow_factory, after)
    assert sorted(j.id for j in after.published) == sorted(ids)
