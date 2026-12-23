"""File storage on a local directory (a Docker volume in Compose).

File I/O is blocking; ``anyio`` runs it in a worker thread so the event loop
keeps serving other requests. Every process must see the same directory, so
this works on one machine only; ``s3.py`` implements the same port without that.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import anyio

from todo_app.adapters.storage.keys import checked_key
from todo_app.domain.errors import StoredFileMissingError


class LocalFileStorage:
    def __init__(self, root: Path) -> None:
        self._root = root.resolve()

    def _path(self, key: str) -> Path:
        return self._root / checked_key(key)

    async def aclose(self) -> None:
        """Nothing to close; the S3 backend has connections."""

    async def save(self, key: str, chunks: AsyncIterator[bytes]) -> None:
        path = anyio.Path(self._path(key))
        await path.parent.mkdir(parents=True, exist_ok=True)
        try:
            async with await anyio.open_file(path, "wb") as file:
                async for chunk in chunks:
                    await file.write(chunk)
        except BaseException:  # cancellation too: leave no partial file
            with anyio.CancelScope(shield=True):
                await path.unlink(missing_ok=True)
            raise

    async def read(self, key: str) -> bytes:
        try:
            return await anyio.Path(self._path(key)).read_bytes()
        except FileNotFoundError as exc:
            raise StoredFileMissingError(key) from exc

    async def move(self, src: str, dst: str) -> None:
        target = anyio.Path(self._path(dst))
        await target.parent.mkdir(parents=True, exist_ok=True)
        # replace, not rename: on Windows, rename fails if the target exists.
        try:
            await anyio.Path(self._path(src)).replace(target)
        except FileNotFoundError as exc:
            raise StoredFileMissingError(src) from exc

    async def delete(self, key: str) -> None:
        await anyio.Path(self._path(key)).unlink(missing_ok=True)
