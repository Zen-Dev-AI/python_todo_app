"""Per-process worker state: one event loop, one DB pool, one HTTP client.

Celery tasks are synchronous functions, but our services are async. Each
worker *process* (Celery's prefork pool forks several) creates one
``asyncio.Runner`` and runs every task's coroutines on it.

Why not ``asyncio.run()`` per task? It creates and closes a new event loop each
time, and pooled async connections (SQLAlchemy, httpx) belong to the loop that
opened them: the second task would get "attached to a different loop" errors.
A long-lived runner keeps one loop, so the pools are reused across tasks.
"""

import asyncio
import contextlib
import contextvars
import sys
import time
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog

from todo_app import telemetry
from todo_app.adapters.db.session import (
    SqlUnitOfWorkFactory,
    create_engine,
    create_session_factory,
)
from todo_app.adapters.parsing.extractor import RoutingParser, RuleBasedExtractor
from todo_app.adapters.queue import CeleryJobPublisher, create_celery
from todo_app.adapters.sources.github import GitHubIssueSource
from todo_app.adapters.storage.factory import build_storage
from todo_app.adapters.storage.local import LocalFileStorage
from todo_app.adapters.storage.s3 import S3FileStorage
from todo_app.config import Settings, get_settings
from todo_app.services.ports import DocumentParser

log = structlog.stdlib.get_logger(__name__)


def _loop_factory() -> asyncio.AbstractEventLoop:
    # psycopg's async mode doesn't support Windows' default Proactor loop.
    if sys.platform == "win32":
        return asyncio.SelectorEventLoop()
    return asyncio.new_event_loop()


def _build_docling() -> DocumentParser:
    # Imported here: only the parse worker has Docling installed.
    from todo_app.adapters.parsing.docling_parser import DoclingParser  # noqa: PLC0415

    started = time.perf_counter()
    parser = DoclingParser()
    parser.warm_up()
    log.info("docling_loaded", seconds=round(time.perf_counter() - started, 1))
    return parser


@dataclass(slots=True)
class WorkerRuntime:
    settings: Settings
    runner: asyncio.Runner = field(init=False)
    _resources: Resources | None = field(default=None, init=False)
    _parser: DocumentParser | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.runner = asyncio.Runner(loop_factory=_loop_factory)

    def run[T](self, coro: Coroutine[Any, Any, T]) -> T:
        """Run a coroutine to completion on this process's event loop.

        ``context=copy_context()`` matters: without it, ``Runner.run`` uses a
        context it copied *once*, on its first run. Every later task would then
        see the first task's contextvars: its job ID in the logs and its trace
        as the parent span. (We create the task ourselves, with a fresh copy.)
        """
        loop = self.runner.get_loop()
        task = loop.create_task(coro, context=contextvars.copy_context())
        try:
            return loop.run_until_complete(task)
        except BaseException:
            # Something raised *out of the loop* while the task waited on I/O:
            # Celery's soft time limit is a signal, and its exception surfaces
            # wherever the main thread is. The task is still pending, and would
            # resume during the next task's run. Cancel it and let it unwind.
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    loop.run_until_complete(task)
            raise

    @property
    def resources(self) -> Resources:
        if self._resources is None:
            self._resources = Resources.build(self.settings)
        return self._resources

    def _routing_parser(self) -> RoutingParser:
        return RoutingParser(_build_docling, max_pages=self.settings.max_document_pages)

    @property
    def parser(self) -> DocumentParser:
        if self._parser is None:
            self._parser = self._routing_parser()
        return self._parser

    def preload_parser(self) -> None:
        """Build the document parser and load its models (parse workers only)."""
        routing = self._routing_parser()
        routing.load()
        self._parser = routing

    def close(self) -> None:
        if self._resources is not None:
            self.run(self._resources.aclose())
        self.runner.close()


@dataclass(slots=True, kw_only=True)
class Resources:
    uow_factory: SqlUnitOfWorkFactory
    storage: LocalFileStorage | S3FileStorage
    publisher: CeleryJobPublisher
    issues: GitHubIssueSource
    extractor: RuleBasedExtractor
    _http: httpx.AsyncClient
    _dispose: Any

    @classmethod
    def build(cls, settings: Settings) -> Resources:
        # Sized by TODO_DB_POOL_SIZE / TODO_DB_MAX_OVERFLOW like every process;
        # compose.yaml gives workers 2 + 0 (one task at a time per process).
        # See the connection budget in docs/design.md, section 3.
        engine = create_engine(settings)
        telemetry.instrument_engine(engine)
        token = (
            settings.github_token.get_secret_value() if settings.github_token else None
        )
        http = GitHubIssueSource.build_client(
            settings.github_api_url, token, timeout_s=settings.github_timeout_s
        )
        return cls(
            uow_factory=SqlUnitOfWorkFactory(create_session_factory(engine)),
            storage=build_storage(settings),
            publisher=CeleryJobPublisher(
                create_celery(settings), timeout_s=settings.broker_publish_timeout_s
            ),
            issues=GitHubIssueSource(
                http,
                sync_timeout_s=settings.github_sync_timeout_s,
            ),
            extractor=RuleBasedExtractor(),
            _http=http,
            _dispose=engine.dispose,
        )

    async def aclose(self) -> None:
        await self.storage.aclose()
        await self._http.aclose()
        await self._dispose()


_runtime: WorkerRuntime | None = None


def runtime() -> WorkerRuntime:
    """This process's runtime, created on first use (after the fork)."""
    global _runtime  # noqa: PLW0603 (one per process, by design)
    if _runtime is None:
        _runtime = WorkerRuntime(get_settings())
    return _runtime


def shutdown() -> None:
    global _runtime  # noqa: PLW0603
    if _runtime is not None:
        _runtime.close()
        _runtime = None
