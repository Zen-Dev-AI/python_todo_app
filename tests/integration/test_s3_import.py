"""An import end to end on S3: the API and the worker share only the bucket."""

from collections.abc import AsyncIterator
from http import HTTPStatus
from pathlib import Path

import anyio
import pytest
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from tests.fakes import FakePublisher, MemoryStorage, TextParser
from tests.integration.conftest import S3_BUCKET
from tests.integration.test_jobs import LEASE, job, parse, submit
from todo_app.adapters.db.session import SqlUnitOfWorkFactory
from todo_app.adapters.storage.s3 import S3FileStorage
from todo_app.config import Settings
from todo_app.domain.errors import DependencyUnavailableError
from todo_app.domain.models import JobStatus
from todo_app.entrypoints.api.app import create_app
from todo_app.entrypoints.worker import runtime as runtime_module
from todo_app.entrypoints.worker import tasks
from todo_app.entrypoints.worker.runtime import WorkerRuntime
from todo_app.services import jobs

pytestmark = pytest.mark.anyio
NOTES = b"# Notes\n\n- [ ] Send the deck\nTODO: book a room\n"


@pytest.fixture
def s3_settings(settings: Settings, s3_url: str, aws_env: None) -> Settings:
    return settings.model_copy(
        update={
            "storage_backend": "s3",
            "s3_bucket": S3_BUCKET,
            "s3_endpoint_url": s3_url,
        }
    )


@pytest.fixture
async def api(s3_settings: Settings, clean_db: None) -> AsyncIterator[FastAPI]:
    app = create_app(s3_settings)
    async with LifespanManager(app):
        yield app


async def test_upload_parse_tasks_on_s3(
    api: FastAPI, s3_settings: Settings, tmp_path: Path
) -> None:
    # The worker's own directory, never the API's: only S3 can connect them.
    worker_dir = tmp_path / "worker"
    worker_settings = s3_settings.model_copy(update={"storage_dir": worker_dir})

    def work(job_id: str) -> None:  # a worker process: its own thread and loop
        runtime = WorkerRuntime(worker_settings)
        runtime._parser = TextParser()  # no Docling locally
        runtime_module._runtime = runtime
        try:
            tasks.parse_document.run(job_id)
        finally:
            runtime_module.shutdown()

    async with AsyncClient(
        transport=ASGITransport(app=api),
        base_url="http://test",
        headers={"X-User-Id": "alice"},
    ) as client:
        response = await client.post("/v1/documents", files={"file": ("n.md", NOTES)})
        assert response.status_code == HTTPStatus.ACCEPTED, response.text
        job_id = response.json()["latest_job"]["id"]

        await anyio.to_thread.run_sync(work, job_id)

        assert (await client.get(f"/v1/jobs/{job_id}")).json()["status"] == "succeeded"
        listed = (await client.get("/v1/tasks")).json()["items"]
    assert {t["title"] for t in listed} == {"Send the deck", "Book a room"}
    assert not s3_settings.storage_dir.exists()
    assert not worker_dir.exists()


async def test_uploads_answer_503_when_s3_is_down_but_tasks_work(
    api: FastAPI,
) -> None:
    api.state.container.storage = S3FileStorage(
        S3_BUCKET, endpoint_url="http://127.0.0.1:1", connect_timeout_s=0.2
    )
    async with AsyncClient(
        transport=ASGITransport(app=api),
        base_url="http://test",
        headers={"X-User-Id": "alice"},
    ) as client:
        upload = await client.post("/v1/documents", files={"file": ("n.md", NOTES)})
        assert upload.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert upload.headers["Retry-After"] == "5"
        created = await client.post("/v1/tasks", json={"title": "still works"})
        assert created.status_code == HTTPStatus.CREATED
        assert (await client.get("/readyz")).status_code == HTTPStatus.OK
    await api.state.container.storage.aclose()


class DownStorage(MemoryStorage):
    async def read(self, key: str) -> bytes:
        raise DependencyUnavailableError("file storage unavailable: SlowDown")


async def test_a_parse_job_retries_after_a_storage_outage(
    uow_factory: SqlUnitOfWorkFactory,
) -> None:
    storage = MemoryStorage()
    result = await submit(uow_factory, storage, FakePublisher())
    assert result.job is not None
    await parse(uow_factory, DownStorage(files=storage.files), result.job.id)
    state = await job(uow_factory, result.job.id)
    assert (state.status, state.error_code) == (
        JobStatus.PENDING,
        "dependency_unavailable",
    )


async def test_a_failed_move_while_reparsing_keeps_the_stored_file(
    uow_factory: SqlUnitOfWorkFactory,
) -> None:
    """The new upload is dropped; the existing document's file is not."""

    class FailsSecondMove(MemoryStorage):
        moves = 0

        async def move(self, src: str, dst: str) -> None:
            self.moves += 1
            if self.moves == 2:
                raise DependencyUnavailableError("down")
            await super().move(src, dst)

    first_storage = MemoryStorage()
    first = await submit(uow_factory, first_storage, FakePublisher())
    assert first.job is not None
    claimed = await jobs.claim(uow_factory, first.job.id, lease=LEASE)
    assert claimed is not None
    dead = jobs.Failure(code="boom", detail="boom", retryable=False)
    assert await jobs.fail(uow_factory, claimed, dead) == JobStatus.DEAD

    storage = FailsSecondMove(files=dict(first_storage.files))
    with pytest.raises(DependencyUnavailableError):
        await submit(uow_factory, storage, FakePublisher())
    assert list(storage.files) == [first.document.storage_key]
