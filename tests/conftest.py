"""Shared fixtures.

Async tests use the anyio pytest plugin (``@pytest.mark.anyio``). The
``anyio_backend`` fixture picks asyncio; on Windows, with a selector loop,
because psycopg's async mode doesn't support the default Proactor loop.
"""

import asyncio
import sys
from collections.abc import AsyncIterator

import pytest

from tests.fakes import FakeIssueSource, FakePublisher, MemoryStorage


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark everything under tests/integration, so `-m "not integration"` skips it."""
    for item in items:
        if "integration" in item.path.parts:
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def anyio_backend() -> tuple[str, dict[str, object]]:
    options: dict[str, object] = {}
    if sys.platform == "win32":
        options["loop_factory"] = asyncio.SelectorEventLoop
    return "asyncio", options


@pytest.fixture
def publisher() -> FakePublisher:
    return FakePublisher()


@pytest.fixture
def storage() -> MemoryStorage:
    return MemoryStorage()


@pytest.fixture
def issues() -> FakeIssueSource:
    return FakeIssueSource()


async def chunks_of(data: bytes, size: int = 7) -> AsyncIterator[bytes]:
    """Yield ``data`` in small pieces, like a streamed upload."""
    for start in range(0, len(data), size):
        yield data[start : start + size]
