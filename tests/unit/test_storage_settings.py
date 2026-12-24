"""Choosing the storage backend, and what a failed upload leaves behind."""

import asyncio
from datetime import timedelta
from pathlib import Path
from typing import Self

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker
from structlog.testing import CapturingLogger

from tests.conftest import chunks_of
from tests.fakes import FakePublisher, MemoryStorage
from todo_app.adapters.db.session import SqlUnitOfWork
from todo_app.adapters.storage.factory import build_storage
from todo_app.adapters.storage.local import LocalFileStorage
from todo_app.adapters.storage.s3 import S3FileStorage
from todo_app.config import Settings
from todo_app.domain.errors import (
    DependencyUnavailableError,
    StoredFileMissingError,
    UnsupportedDocumentError,
    UpstreamRejectedError,
)
from todo_app.entrypoints.api.errors import status_for
from todo_app.services import documents
from todo_app.services.ports import FileStorage, UnitOfWork, UnitOfWorkFactory


def test_local_storage_is_the_default(tmp_path: Path) -> None:
    assert isinstance(build_storage(Settings(storage_dir=tmp_path)), LocalFileStorage)


@pytest.mark.parametrize("bucket", [None, ""])
def test_s3_without_a_bucket_fails_at_startup(bucket: str | None) -> None:
    with pytest.raises(ValidationError, match="needs TODO_S3_BUCKET"):
        Settings(storage_backend="s3", s3_bucket=bucket)


def test_s3_is_chosen_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TODO_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("TODO_S3_BUCKET", "uploads")
    assert isinstance(build_storage(Settings()), S3FileStorage)


def test_storage_errors_are_not_blamed_on_the_client() -> None:
    assert status_for(DependencyUnavailableError("down")) == 503
    assert status_for(UpstreamRejectedError("denied")) == 502
    assert status_for(StoredFileMissingError("tmp/x")) == 500


class NoDatabase:
    def __call__(self) -> UnitOfWork:
        raise AssertionError("unit of work used")


class HalfMovingStorage(MemoryStorage):
    """The copy worked, then the connection was lost."""

    async def move(self, src: str, dst: str) -> None:
        self.files[dst] = self.files[src]
        raise DependencyUnavailableError("lost connection")


class UndeletableStorage(MemoryStorage):
    async def delete(self, key: str) -> None:
        raise DependencyUnavailableError("down")


async def submit(
    storage: FileStorage, data: bytes, uow_factory: UnitOfWorkFactory | None = None
) -> None:
    await documents.submit_document(
        uow_factory or NoDatabase(),
        storage,
        FakePublisher(),
        owner_id="alice",
        filename="notes.md",
        chunks=chunks_of(data),
        limits=documents.UploadLimits(
            max_bytes=100, max_attempts=3, publish_grace=timedelta(0)
        ),
    )


@pytest.mark.anyio
async def test_a_failed_move_leaves_no_files() -> None:
    storage = HalfMovingStorage()
    with pytest.raises(DependencyUnavailableError, match="lost connection"):
        await submit(storage, b"- [ ] x")
    assert storage.files == {}


@pytest.mark.anyio
async def test_a_failed_cleanup_does_not_hide_the_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Not capture_logs(): it misses loggers that an earlier test made structlog
    # cache.
    log = CapturingLogger()
    monkeypatch.setattr(documents, "log", log)
    with pytest.raises(UnsupportedDocumentError):
        await submit(UndeletableStorage(), b"\x00 not markdown")
    assert [call.args for call in log.calls] == [("upload_cleanup_failed",)]


class DownUow(SqlUnitOfWork):
    """Postgres is down: the transaction can't even start."""

    async def __aenter__(self) -> Self:
        raise DependencyUnavailableError("database unavailable")


class HangingUow(SqlUnitOfWork):
    """Waits for a connection until the request is cancelled."""

    def __init__(self, entered: asyncio.Event) -> None:
        super().__init__(async_sessionmaker())
        self.entered = entered

    async def __aenter__(self) -> Self:
        self.entered.set()
        await asyncio.Event().wait()
        raise AssertionError("not cancelled")


def stored_files(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if path.is_file()]


@pytest.mark.anyio
async def test_a_database_outage_leaves_no_files(tmp_path: Path) -> None:
    with pytest.raises(DependencyUnavailableError, match="database unavailable"):
        await submit(
            LocalFileStorage(tmp_path),
            b"- [ ] x",
            lambda: DownUow(async_sessionmaker()),
        )
    assert stored_files(tmp_path) == []


@pytest.mark.anyio
async def test_a_cancelled_transaction_leaves_no_files(tmp_path: Path) -> None:
    entered = asyncio.Event()
    upload = asyncio.create_task(
        submit(LocalFileStorage(tmp_path), b"- [ ] x", lambda: HangingUow(entered))
    )
    await asyncio.wait_for(entered.wait(), 5)
    assert len(stored_files(tmp_path)) == 1  # already moved
    upload.cancel()
    with pytest.raises(asyncio.CancelledError):
        await upload
    assert stored_files(tmp_path) == []
