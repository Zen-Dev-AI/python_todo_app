"""Repeated syncs always make progress, however many pull requests there are.

The real GitHub client, the fake GitHub (in process) and real Postgres: the
cursor and ETag saved by one sync are what the next one sends.
"""

from collections.abc import AsyncIterator
from datetime import timedelta

import httpx
import pytest
from tools.fake_github import app as fake

from tests.fakes import FakePublisher
from todo_app.adapters.db.session import SqlUnitOfWorkFactory
from todo_app.adapters.sources import github
from todo_app.adapters.sources.github import GitHubIssueSource
from todo_app.domain.models import Source
from todo_app.services import jobs, sources
from todo_app.services.ports import TaskFilter

pytestmark = pytest.mark.anyio
POLICY = jobs.AttemptPolicy(lease=timedelta(minutes=5), time_limit_s=30, prefix="sync")


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GitHubIssueSource]:
    monkeypatch.setattr(fake, "touched", {})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fake.app), base_url="http://fake"
    ) as http:
        yield GitHubIssueSource(http)


@pytest.fixture
async def source(uow_factory: SqlUnitOfWorkFactory) -> Source:
    return await sources.add_source(uow_factory(), "alice", "acme", "api")


async def sync(
    uow_factory: SqlUnitOfWorkFactory, client: GitHubIssueSource, source: Source
) -> dict[str, int]:
    job = await sources.request_sync(
        uow_factory,
        FakePublisher(),
        source.owner_id,
        source.id,
        max_attempts=3,
        grace=timedelta(seconds=30),
    )
    attempt = await sources.run_sync(uow_factory, client, job.id, policy=POLICY)
    assert attempt is not None
    assert attempt.outcome == "succeeded"
    async with uow_factory() as uow:
        finished = await uow.jobs.get_any(job.id)
    assert finished is not None
    return finished.stats


async def synced_titles(uow_factory: SqlUnitOfWorkFactory) -> set[str]:
    async with uow_factory() as uow:
        tasks = await uow.tasks.page("alice", TaskFilter(), limit=1000, after=None)
    return {t.title for t in tasks}


async def test_a_new_issue_behind_a_full_page_of_pull_requests_is_read(
    uow_factory: SqlUnitOfWorkFactory,
    client: GitHubIssueSource,
    source: Source,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Case A: 140 pull requests were updated after the last issue. With the
    cursor on that issue, page 1 never changes: 304, forever."""
    monkeypatch.setattr(fake, "is_pull_request", lambda n: 10 < n <= 150)
    monkeypatch.setattr(fake, "ISSUES_PER_REPO", 150)
    await sync(uow_factory, client, source)
    await sync(uow_factory, client, source)
    # Quiet repository: the ETag matches, so a steady state is still free.
    assert (await sync(uow_factory, client, source))["not_modified"] == 1

    monkeypatch.setattr(fake, "ISSUES_PER_REPO", 151)  # someone opens issue 151
    await sync(uow_factory, client, source)

    assert "api#151: Issue 151 in api" in await synced_titles(uow_factory)


async def test_a_run_of_only_pull_requests_moves_the_cursor(
    uow_factory: SqlUnitOfWorkFactory,
    client: GitHubIssueSource,
    source: Source,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Case B: every item up to the request cap is a pull request."""
    monkeypatch.setattr(github, "MAX_REQUESTS", 2)
    monkeypatch.setattr(fake, "is_pull_request", lambda n: n <= 250)
    monkeypatch.setattr(fake, "ISSUES_PER_REPO", 260)

    assert (await sync(uow_factory, client, source))["issues"] == 0
    await sync(uow_factory, client, source)

    assert len(await synced_titles(uow_factory)) == 10


async def test_a_new_issue_behind_a_full_page_of_one_timestamp_is_read(
    uow_factory: SqlUnitOfWorkFactory,
    client: GitHubIssueSource,
    source: Source,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bulk edit gives 121 issues one timestamp. The cursor can't pass it, so
    page 1 stays full and unchanged while the last issue lands on page 2."""
    monkeypatch.setattr(fake, "is_pull_request", lambda _: False)
    for number in range(1, 122):
        fake.touched["acme", "api", number] = fake.BASE_TIME
    monkeypatch.setattr(fake, "ISSUES_PER_REPO", 120)
    await sync(uow_factory, client, source)
    await sync(uow_factory, client, source)

    monkeypatch.setattr(fake, "ISSUES_PER_REPO", 121)
    await sync(uow_factory, client, source)

    assert len(await synced_titles(uow_factory)) == 121
