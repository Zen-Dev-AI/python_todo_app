"""Engine, sessions and the SQLAlchemy Unit of Work."""

from types import TracebackType
from typing import Self

from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from todo_app.config import Settings
from todo_app.domain.errors import DependencyUnavailableError

from .repositories import (
    SqlDocumentRepository,
    SqlIdempotencyRepository,
    SqlJobRepository,
    SqlSourceRepository,
    SqlTaskRepository,
)


def create_engine(settings: Settings, *, pool_size: int | None = None) -> AsyncEngine:
    """An async engine with a bounded pool and a server-side statement timeout.

    The pool bounds how many Postgres connections this process can hold
    (``pool_size + max_overflow``). When all are busy, a request waits up to
    ``pool_timeout`` and then fails fast instead of queueing forever.
    """
    return create_async_engine(
        settings.database_url,
        pool_size=pool_size or settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_s,
        pool_pre_ping=True,  # survive Postgres restarts: test a connection before use
        pool_recycle=1800,
        connect_args={
            "options": f"-c statement_timeout={settings.db_statement_timeout_ms}",
            "connect_timeout": 5,
            "application_name": settings.service_name,
        },
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    # expire_on_commit=False: objects stay readable after commit, without a
    # surprise lazy reload (which can't happen implicitly under asyncio).
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


class SqlUnitOfWork:
    """One database transaction, exposing every repository.

    ``async with uow:`` opens a session; leaving the block without ``commit()``
    rolls back, including when an exception is raised.
    """

    tasks: SqlTaskRepository
    documents: SqlDocumentRepository
    sources: SqlSourceRepository
    jobs: SqlJobRepository
    idempotency: SqlIdempotencyRepository

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._session: AsyncSession | None = None

    async def __aenter__(self) -> Self:
        session = self._session_factory()
        self._session = session
        self.tasks = SqlTaskRepository(session)
        self.documents = SqlDocumentRepository(session)
        self.sources = SqlSourceRepository(session)
        self.jobs = SqlJobRepository(session)
        self.idempotency = SqlIdempotencyRepository(session)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        session, self._session = self._session, None
        if session is None:
            return
        try:
            await session.rollback()  # no-op after a commit
        finally:
            await session.close()
        # Translate "the database is down or saturated" into a domain error the
        # API turns into 503 + Retry-After, instead of a generic 500.
        if isinstance(exc, (PoolTimeoutError, OperationalError)):
            raise DependencyUnavailableError("database unavailable") from exc

    async def commit(self) -> None:
        assert self._session is not None, "use the unit of work inside `async with`"
        await self._session.commit()

    async def rollback(self) -> None:
        assert self._session is not None, "use the unit of work inside `async with`"
        await self._session.rollback()


class SqlUnitOfWorkFactory:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    def __call__(self) -> SqlUnitOfWork:
        return SqlUnitOfWork(self._session_factory)
