"""The GitHub client against the fake GitHub, in process (no Docker).

The fake serves the real HTTP API (sorting, ``since``, pages, Link headers),
so these tests exercise pagination the way GitHub behaves.
"""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime

import httpx
import pytest
from tools.fake_github import app as fake

from todo_app.adapters.sources.github import GitHubIssueSource

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def fresh_fake() -> Iterator[None]:
    fake.touched.clear()
    yield
    fake.touched.clear()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fake.app), base_url="http://fake"
    ) as client:
        yield client


def expected_numbers() -> set[int]:
    """Every issue the fake has, without its pull requests (every 10th)."""
    return {n for n in range(1, fake.ISSUES_PER_REPO + 1) if n % 10}


async def test_reads_every_issue_once(client: httpx.AsyncClient) -> None:
    batch = await GitHubIssueSource(client).fetch_issues(
        "acme", "api", since=None, etag=None
    )
    numbers = [i.number for i in batch.issues]
    assert len(numbers) == len(set(numbers))
    assert set(numbers) == expected_numbers()


async def test_an_issue_edited_mid_sync_is_neither_skipped_nor_duplicated(
    client: httpx.AsyncClient,
) -> None:
    """Issue 5 is edited right after the first page is served. Sorted by
    ``updated_at``, it jumps to the end and every later issue shifts back one
    place: reading by page number then skipped the issue at the boundary."""
    assert fake.ISSUES_PER_REPO > 100  # more than one page

    async def edit_after_first_page(response: httpx.Response) -> None:
        if not fake.touched:
            fake.touched["acme", "api", 5] = datetime.now(UTC)

    client.event_hooks["response"] = [edit_after_first_page]
    batch = await GitHubIssueSource(client).fetch_issues(
        "acme", "api", since=None, etag=None
    )

    numbers = [i.number for i in batch.issues]
    assert len(numbers) == len(set(numbers)), "an issue came back twice"
    assert set(numbers) == expected_numbers(), "an issue was skipped"
    edited = next(i for i in batch.issues if i.number == 5)
    assert edited.updated_at == fake.touched["acme", "api", 5]  # the newest copy
