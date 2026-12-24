"""Which files are left when an upload fails around its database transaction.

Real Postgres, so "the row is there" and "it was rolled back" are facts.
"""

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from tests.fakes import FakePublisher, MemoryStorage
from tests.integration.test_jobs import NOTES, kill, submit
from todo_app.adapters.db.repositories import SqlJobRepository
from todo_app.adapters.db.session import (
    SqlUnitOfWork,
    SqlUnitOfWorkFactory,
    create_session_factory,
)
from todo_app.domain.errors import DependencyUnavailableError
from todo_app.domain.models import ImportJob

pytestmark = pytest.mark.anyio


def connection_lost() -> OperationalError:
    return OperationalError("COMMIT", {}, Exception("server closed the connection"))


class BrokenCommitUow(SqlUnitOfWork):
    """``commit()`` raises ``error``, before or after Postgres committed."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        error: BaseException,
        *,
        committed: bool,
    ) -> None:
        super().__init__(session_factory)
        self.error = error
        self.committed = committed

    async def commit(self) -> None:
        if self.committed:
            await super().commit()
        raise self.error


class BrokenCommitFactory(SqlUnitOfWorkFactory):
    def __init__(
        self, engine: AsyncEngine, error: BaseException, *, committed: bool
    ) -> None:
        self._sessions = create_session_factory(engine)
        super().__init__(self._sessions)
        self._error = error
        self._committed = committed

    def __call__(self) -> BrokenCommitUow:
        return BrokenCommitUow(self._sessions, self._error, committed=self._committed)


async def document_keys(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as conn:
        return list(await conn.scalars(text("SELECT storage_key FROM documents")))


def break_job_inserts(monkeypatch: pytest.MonkeyPatch) -> None:
    async def add(self: SqlJobRepository, job: ImportJob) -> None:
        raise connection_lost()

    monkeypatch.setattr(SqlJobRepository, "add", add)


async def test_an_outage_before_the_commit_leaves_no_file(
    uow_factory: SqlUnitOfWorkFactory,
    engine: AsyncEngine,
    storage: MemoryStorage,
    publisher: FakePublisher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The document was inserted, then the connection dropped: rolled back."""
    break_job_inserts(monkeypatch)
    with pytest.raises(DependencyUnavailableError):
        await submit(uow_factory, storage, publisher)
    assert await document_keys(engine) == []
    assert storage.files == {}


@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_commit_that_succeeded_without_a_reply_keeps_the_file(
    uow_factory: SqlUnitOfWorkFactory,
    engine: AsyncEngine,
    storage: MemoryStorage,
    publisher: FakePublisher,
    cancelled: bool,
) -> None:
    error = asyncio.CancelledError() if cancelled else connection_lost()
    expected = asyncio.CancelledError if cancelled else DependencyUnavailableError
    with pytest.raises(expected):
        await submit(
            BrokenCommitFactory(engine, error, committed=True), storage, publisher
        )
    (key,) = await document_keys(engine)
    assert storage.files == {key: NOTES}

    # The client's retry finds the document, and its file is still there.
    retry = await submit(uow_factory, storage, publisher)
    assert (retry.created, retry.document.storage_key) == (False, key)
    assert storage.files == {key: NOTES}


async def test_a_commit_that_failed_keeps_the_file_too(
    engine: AsyncEngine, storage: MemoryStorage, publisher: FakePublisher
) -> None:
    """The app can't tell this from the case above, so it accepts a stray file."""
    broken = BrokenCommitFactory(engine, connection_lost(), committed=False)
    with pytest.raises(DependencyUnavailableError):
        await submit(broken, storage, publisher)
    assert await document_keys(engine) == []
    assert list(storage.files.values()) == [NOTES]


async def test_a_failure_while_publishing_keeps_the_file(
    uow_factory: SqlUnitOfWorkFactory, engine: AsyncEngine, storage: MemoryStorage
) -> None:
    class CrashingPublisher(FakePublisher):
        async def publish(self, job: ImportJob) -> None:
            raise RuntimeError("bug")

    with pytest.raises(RuntimeError, match="bug"):
        await submit(uow_factory, storage, CrashingPublisher())
    (key,) = await document_keys(engine)
    assert storage.files == {key: NOTES}


@pytest.mark.parametrize("failing", ["insert", "commit"])
async def test_a_failed_reparse_keeps_the_existing_file(
    uow_factory: SqlUnitOfWorkFactory,
    engine: AsyncEngine,
    storage: MemoryStorage,
    publisher: FakePublisher,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
) -> None:
    """The upload was already moved onto the existing document's key."""
    first = await submit(uow_factory, storage, publisher)
    assert first.job is not None
    await kill(uow_factory, first.job.id)
    storage.files.clear()  # lost: only the re-upload's move can restore it

    if failing == "insert":
        break_job_inserts(monkeypatch)
    else:
        uow_factory = BrokenCommitFactory(engine, connection_lost(), committed=False)
    with pytest.raises(DependencyUnavailableError):
        await submit(uow_factory, storage, publisher)
    assert storage.files == {first.document.storage_key: NOTES}


async def test_a_failed_duplicate_upload_leaves_only_the_existing_file(
    uow_factory: SqlUnitOfWorkFactory,
    storage: MemoryStorage,
    publisher: FakePublisher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails before ``_reparse``, while both files exist."""
    first = await submit(uow_factory, storage, publisher)

    async def latest(self: SqlJobRepository, document_id: object) -> None:
        raise connection_lost()

    monkeypatch.setattr(SqlJobRepository, "latest_for_document", latest)
    with pytest.raises(DependencyUnavailableError):
        await submit(uow_factory, storage, publisher)
    assert storage.files == {first.document.storage_key: NOTES}
