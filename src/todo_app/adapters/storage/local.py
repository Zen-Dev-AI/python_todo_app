"""File storage on a local directory (a Docker volume in Compose).

File I/O is blocking; ``anyio`` runs it in a worker thread so the event loop
keeps serving other requests. An S3 adapter would implement the same port.
"""

from collections.abc import AsyncIterator
from pathlib import Path, PurePosixPath

import anyio

from todo_app.domain.errors import StoredFileMissingError


class LocalFileStorage:
    def __init__(self, root: Path) -> None:
        self._root = root.resolve()

    def _path(self, key: str) -> Path:
        # Keys come from our own code, but refuse anything that could escape
        # the root ("../../etc/passwd") anyway.
        relative = PurePosixPath(key)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"invalid storage key {key!r}")
        return self._root / relative

    async def save(self, key: str, chunks: AsyncIterator[bytes]) -> None:
        path = anyio.Path(self._path(key))
        await path.parent.mkdir(parents=True, exist_ok=True)
        async with await anyio.open_file(path, "wb") as file:
            async for chunk in chunks:
                await file.write(chunk)

    async def read(self, key: str) -> bytes:
        try:
            return await anyio.Path(self._path(key)).read_bytes()
        except FileNotFoundError as exc:
            raise StoredFileMissingError(key) from exc

    async def move(self, src: str, dst: str) -> None:
        target = anyio.Path(self._path(dst))
        await target.parent.mkdir(parents=True, exist_ok=True)
        # replace, not rename: on Windows, rename fails if the target exists.
        await anyio.Path(self._path(src)).replace(target)

    async def delete(self, key: str) -> None:
        await anyio.Path(self._path(key)).unlink(missing_ok=True)
