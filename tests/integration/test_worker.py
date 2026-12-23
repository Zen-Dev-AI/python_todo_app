"""Celery tasks, called directly (``task.run``), on a real worker runtime.

These tests are synchronous on purpose: a worker runs its own event loop
(``asyncio.Runner``), exactly as it does in production, so the test must not
already be inside one.
"""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest
import redis
import respx
from celery.exceptions import SoftTimeLimitExceeded
from httpx import Response

from tests.conftest import chunks_of
from tests.fakes import TextParser
from todo_app.adapters.parsing.extractor import RoutingParser
from todo_app.adapters.queue import CeleryJobPublisher, create_celery
from todo_app.adapters.storage.local import LocalFileStorage
from todo_app.config import Settings
from todo_app.domain.errors import DependencyUnavailableError, DocumentParseError
from todo_app.domain.models import ImportJob, JobKind, JobStatus
from todo_app.entrypoints.worker import runtime as runtime_module
from todo_app.entrypoints.worker import tasks
from todo_app.entrypoints.worker.runtime import WorkerRuntime
from todo_app.services import documents, sources

NOTES = b"# Notes\n- [ ] Send the deck\n"


@pytest.fixture
def rt(settings: Settings, clean_db: None) -> Iterator[WorkerRuntime]:
    runtime = WorkerRuntime(
        settings.model_copy(update={"github_api_url": "https://gh.test"})
    )
    runtime._parser = TextParser()  # no Docling locally
    runtime_module._runtime = runtime
    yield runtime
    runtime_module.shutdown()


def submit(
    rt: WorkerRuntime, data: bytes = NOTES, filename: str = "notes.md"
) -> ImportJob:
    res = rt.resources
    limits = documents.UploadLimits(
        max_bytes=10_000, max_attempts=2, publish_grace=timedelta(0)
    )
    result = rt.run(
        documents.submit_document(
            res.uow_factory,
            res.storage,
            res.publisher,
            owner_id="alice",
            filename=filename,
            chunks=chunks_of(data),
            limits=limits,
        )
    )
    assert result.job is not None
    return result.job


def job(rt: WorkerRuntime, job_id: UUID) -> ImportJob:
    async def get() -> ImportJob:
        async with rt.resources.uow_factory() as uow:
            found = await uow.jobs.get_any(job_id)
        assert found is not None
        return found

    return rt.run(get())


def test_publish_puts_message_on_the_queue(
    rt: WorkerRuntime, settings: Settings
) -> None:
    client = redis.Redis.from_url(settings.redis_url)
    client.delete("parse")
    submitted = submit(rt)
    assert client.llen("parse") == 1
    assert job(rt, submitted.id).status == JobStatus.QUEUED
    depth = rt.run(rt.resources.publisher.queue_depth(JobKind.DOCUMENT_PARSE))
    assert depth == 1
    client.close()


def test_parse_task_succeeds(rt: WorkerRuntime) -> None:
    submitted = submit(rt)
    tasks.parse_document.run(str(submitted.id))
    done = job(rt, submitted.id)
    assert done.status == JobStatus.SUCCEEDED
    assert done.stats == {"items": 1, "created": 1, "updated": 0}
    # A redelivered message for a finished job does nothing.
    tasks.parse_document.run(str(submitted.id))
    assert job(rt, submitted.id).attempts == 1


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (DocumentParseError("corrupt"), JobStatus.DEAD, "document_parse_failed"),
        (SoftTimeLimitExceeded(), JobStatus.PENDING, "parse_timeout"),
        (RuntimeError("model crashed"), JobStatus.PENDING, "parse_error"),
    ],
)
def test_parse_task_failures(
    rt: WorkerRuntime, error: Exception, status: JobStatus, code: str
) -> None:
    submitted = submit(rt)
    rt._parser = TextParser(fail_with=error)
    tasks.parse_document.run(str(submitted.id))
    failed = job(rt, submitted.id)
    assert (failed.status, failed.error_code) == (status, code)


def test_a_pdf_with_too_many_pages_is_dead_at_once(rt: WorkerRuntime) -> None:
    limit = rt.settings.max_document_pages
    rt._parser = RoutingParser(
        TextParser, max_pages=limit, count_pages=lambda _: limit + 1
    )
    submitted = submit(rt, b"%PDF-1.7 ...", "long.pdf")
    tasks.parse_document.run(str(submitted.id))
    failed = job(rt, submitted.id)
    assert (failed.status, failed.attempts, failed.error_code) == (
        JobStatus.DEAD,
        1,
        "document_too_many_pages",
    )
    assert failed.error_detail == "the document has 51 pages; the limit is 50"


def test_parse_task_with_a_missing_file_fails_at_once(rt: WorkerRuntime) -> None:
    """Regression: the load step ran outside the failure handling, so a lost
    file crashed the task and the job sat "running" until its lease expired."""
    submitted = submit(rt)
    for path in Path(rt.settings.storage_dir).rglob("*"):
        if path.is_file():
            path.unlink()
    tasks.parse_document.run(str(submitted.id))
    failed = job(rt, submitted.id)
    assert (failed.status, failed.attempts, failed.error_code) == (
        JobStatus.DEAD,
        1,
        "document_file_missing",
    )


@respx.mock
def test_sync_task(rt: WorkerRuntime) -> None:
    respx.get("https://gh.test/repos/acme/api/issues").mock(
        return_value=Response(
            200,
            json=[
                {
                    "id": 1,
                    "number": 1,
                    "title": "Bug",
                    "body": None,
                    "state": "open",
                    "html_url": "https://github.com/acme/api/issues/1",
                    "updated_at": "2026-12-01T00:00:00Z",
                }
            ],
        )
    )
    res = rt.resources
    source = rt.run(sources.add_source(res.uow_factory(), "alice", "acme", "api"))
    sync_job = rt.run(
        sources.request_sync(
            res.uow_factory,
            res.publisher,
            "alice",
            source.id,
            max_attempts=3,
            grace=timedelta(0),
        )
    )
    tasks.sync_source.run(str(sync_job.id))
    assert job(rt, sync_job.id).status == JobStatus.SUCCEEDED


def test_beat_tasks(rt: WorkerRuntime) -> None:
    res = rt.resources
    rt.run(sources.add_source(res.uow_factory(), "alice", "acme", "api"))
    tasks.enqueue_due_syncs.run()
    tasks.sweep_jobs.run()

    async def count() -> int:
        async with res.uow_factory() as uow:
            return sum((await uow.jobs.count_by_status()).values())

    assert rt.run(count()) == 1


def test_local_storage(tmp_path: Path) -> None:
    storage = LocalFileStorage(tmp_path)
    runtime = WorkerRuntime(Settings())
    try:
        runtime.run(storage.save("a/b.txt", chunks_of(b"hello")))
        runtime.run(storage.move("a/b.txt", "c/d.txt"))
        assert runtime.run(storage.read("c/d.txt")) == b"hello"
        runtime.run(storage.delete("c/d.txt"))
        runtime.run(storage.delete("c/d.txt"))  # missing is fine
        with pytest.raises(ValueError, match="invalid storage key"):
            runtime.run(storage.read("../escape"))
    finally:
        runtime.runner.close()


def test_publisher_reports_broker_down() -> None:
    settings = Settings(redis_url="redis://127.0.0.1:1/0", broker_publish_timeout_s=1)
    publisher = CeleryJobPublisher(create_celery(settings), timeout_s=1)
    runtime = WorkerRuntime(settings)
    try:
        with pytest.raises(DependencyUnavailableError):
            runtime.run(
                publisher.publish(ImportJob(owner_id="a", kind=JobKind.GITHUB_SYNC))
            )
    finally:
        runtime.runner.close()


def test_each_run_sees_the_callers_contextvars(settings: Settings) -> None:
    """Regression: Runner.run() without a context reuses the first run's copy."""
    import contextvars

    current: contextvars.ContextVar[str] = contextvars.ContextVar("current", default="")

    async def read() -> str:
        return current.get()

    runtime = WorkerRuntime(settings)
    try:
        seen = []
        for job in ("job-1", "job-2"):
            current.set(job)
            seen.append(runtime.run(read()))
        assert seen == ["job-1", "job-2"]
    finally:
        runtime.runner.close()
