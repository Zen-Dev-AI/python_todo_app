"""The FileStorage contract: the same tests for every backend."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import anyio
import pytest

from tests.conftest import chunks_of
from tests.integration.conftest import S3_BUCKET
from todo_app.adapters.storage.local import LocalFileStorage
from todo_app.adapters.storage.s3 import PART_SIZE, S3FileStorage
from todo_app.domain.errors import StoredFileMissingError
from todo_app.domain.models import new_id

pytestmark = pytest.mark.anyio
type Storage = LocalFileStorage | S3FileStorage


@pytest.fixture(params=["local", "s3"])
async def files(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[Storage]:
    storage: Storage
    if request.param == "local":
        storage = LocalFileStorage(tmp_path)
    else:
        request.getfixturevalue("aws_env")
        url = request.getfixturevalue("s3_url")
        storage = S3FileStorage(S3_BUCKET, endpoint_url=url)
    yield storage
    await storage.aclose()


@pytest.fixture
def key() -> str:
    return f"tmp/{new_id()}"


async def missing(storage: Storage, key: str) -> bool:
    try:
        await storage.read(key)
    except StoredFileMissingError:
        return True
    return False


@pytest.mark.parametrize(
    "size", [0, 5, PART_SIZE, PART_SIZE + 1, 2 * PART_SIZE + 3], ids=str
)
async def test_what_is_saved_is_read(files: Storage, key: str, size: int) -> None:
    data = bytes(range(251)) * (size // 251 + 1)
    await files.save(key, chunks_of(data[:size], 64 * 1024))
    assert await files.read(key) == data[:size]


async def test_save_replaces(files: Storage, key: str) -> None:
    await files.save(key, chunks_of(b"a longer first version"))
    await files.save(key, chunks_of(b"second"))
    assert await files.read(key) == b"second"


async def test_reading_a_missing_file(files: Storage, key: str) -> None:
    assert await missing(files, key)


async def test_delete_twice(files: Storage, key: str) -> None:
    await files.save(key, chunks_of(b"x"))
    await files.delete(key)
    assert await missing(files, key)
    await files.delete(key)


async def test_move_replaces_the_target(files: Storage, key: str) -> None:
    target = f"documents/{new_id()}"
    await files.save(target, chunks_of(b"the old, longer content"))
    await files.save(key, chunks_of(b"new"))
    await files.move(key, target)
    assert await files.read(target) == b"new"
    assert await missing(files, key)


async def test_a_second_move_leaves_the_target_alone(files: Storage, key: str) -> None:
    target = f"documents/{new_id()}"
    await files.save(key, chunks_of(b"new"))
    await files.move(key, target)
    with pytest.raises(StoredFileMissingError):
        await files.move(key, target)
    assert await files.read(target) == b"new"


async def test_moving_a_file_onto_itself_keeps_it(files: Storage, key: str) -> None:
    await files.save(key, chunks_of(b"x"))
    await files.move(key, key)
    assert await files.read(key) == b"x"


@pytest.mark.parametrize("bad", ["../escape", "/etc/passwd", "a/../../b"])
async def test_keys_cannot_escape(files: Storage, bad: str) -> None:
    with pytest.raises(ValueError, match="invalid storage key"):
        await files.save(bad, chunks_of(b"x"))
    with pytest.raises(ValueError, match="invalid storage key"):
        await files.read(bad)
    with pytest.raises(ValueError, match="invalid storage key"):
        await files.move("tmp/a", bad)
    with pytest.raises(ValueError, match="invalid storage key"):
        await files.delete(bad)


@pytest.mark.parametrize("size", [10, PART_SIZE + 10], ids=["small", "multipart"])
async def test_a_failed_save_leaves_nothing(
    files: Storage, key: str, size: int
) -> None:
    async def broken() -> AsyncIterator[bytes]:
        yield b"x" * size
        raise RuntimeError("the client went away")

    with pytest.raises(RuntimeError, match="went away"):
        await files.save(key, broken())
    assert await missing(files, key)


@pytest.mark.parametrize("how", ["asyncio", "anyio"])
async def test_a_cancelled_save_leaves_nothing(
    files: Storage, key: str, how: str
) -> None:
    waiting = asyncio.Event()

    async def stalled() -> AsyncIterator[bytes]:
        yield b"x" * (PART_SIZE + 10)
        waiting.set()
        await asyncio.sleep(60)

    if how == "asyncio":
        task = asyncio.create_task(files.save(key, stalled()))
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        async with anyio.create_task_group() as group:
            group.start_soon(files.save, key, stalled())
            await waiting.wait()
            group.cancel_scope.cancel()
    assert await missing(files, key)
