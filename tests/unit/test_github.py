"""The GitHub client against a mocked transport (respx): no network."""

from datetime import UTC, datetime

import httpx
import pytest
import respx

from todo_app.adapters.sources.github import GitHubIssueSource
from todo_app.domain.errors import (
    RateLimitedError,
    UpstreamError,
    UpstreamNotFoundError,
    UpstreamRejectedError,
)

pytestmark = pytest.mark.anyio
BASE = "https://api.github.test"
URL = f"{BASE}/repos/acme/api/issues"


def raw_issue(
    number: int, *, pr: bool = False, updated: str = "2026-12-01T10:00:00Z"
) -> dict[str, object]:
    issue: dict[str, object] = {
        "id": number,
        "number": number,
        "title": f"Bug {number}",
        "body": None,
        "state": "open",
        "html_url": f"https://github.com/acme/api/issues/{number}",
        "updated_at": updated,
    }
    if pr:
        issue["pull_request"] = {}
    return issue


@pytest.fixture
async def source() -> GitHubIssueSource:
    client = GitHubIssueSource.build_client(BASE, "t0ken", timeout_s=2)
    return GitHubIssueSource(client, sync_timeout_s=5)


@respx.mock
async def test_single_page_skips_pull_requests(source: GitHubIssueSource) -> None:
    route = respx.get(URL).respond(
        json=[raw_issue(1), raw_issue(2, pr=True)], headers={"etag": '"abc"'}
    )

    batch = await source.fetch_issues("acme", "api", since=None, etag=None)

    assert [i.number for i in batch.issues] == [1]
    assert batch.etag == '"abc"'
    request = route.calls.last.request
    assert request.headers["authorization"] == "Bearer t0ken"
    assert request.url.params["state"] == "all"


@respx.mock
async def test_since_and_etag_are_sent(source: GitHubIssueSource) -> None:
    route = respx.get(URL).respond(status_code=304)
    since = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)

    batch = await source.fetch_issues("acme", "api", since=since, etag='"abc"')

    assert batch.not_modified
    assert batch.etag == '"abc"'
    assert batch.cursor == since  # nothing read, so it stays
    request = route.calls.last.request
    assert request.headers["if-none-match"] == '"abc"'
    assert request.url.params["since"] == "2026-12-01T09:30:00Z"


NEXT = {"link": f'<{URL}?page=2>; rel="next"'}


@respx.mock
async def test_pages_are_read_by_keyset(source: GitHubIssueSource) -> None:
    """Each request starts at the last ``updated_at`` read, not a page number."""

    def respond(request: httpx.Request) -> httpx.Response:
        since = request.url.params.get("since")
        if since is None:
            page = [raw_issue(1, updated="2026-12-01T10:00:00Z")]
            page.append(raw_issue(2, updated="2026-12-01T10:05:00Z"))
            return httpx.Response(200, json=page, headers=NEXT)
        assert since == "2026-12-01T10:05:00Z"
        # `since` is inclusive: issue 2 comes again, and is kept once.
        page = [raw_issue(2, updated="2026-12-01T10:05:00Z")]
        page.append(raw_issue(3, updated="2026-12-01T10:09:00Z"))
        return httpx.Response(200, json=page)

    route = respx.get(URL).mock(side_effect=respond)

    batch = await source.fetch_issues("acme", "api", since=None, etag=None)

    assert [i.number for i in batch.issues] == [1, 2, 3]
    assert route.call_count == 2
    assert all(c.request.url.params["page"] == "1" for c in route.calls)


@respx.mock
async def test_a_trailing_pull_request_moves_the_cursor(
    source: GitHubIssueSource,
) -> None:
    pull = raw_issue(2, pr=True, updated="2026-12-01T11:00:00Z")
    respx.get(URL).respond(json=[raw_issue(1), pull])
    batch = await source.fetch_issues("acme", "api", since=None, etag=None)
    assert [i.number for i in batch.issues] == [1]
    assert batch.cursor == datetime(2026, 12, 1, 11, tzinfo=UTC)


@respx.mock
async def test_a_page_of_one_timestamp_steps_by_page_number(
    source: GitHubIssueSource,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        return httpx.Response(
            200, json=[raw_issue(page)], headers=NEXT if page < 3 else {}
        )

    route = respx.get(URL).mock(side_effect=respond)
    # Every issue has this timestamp, so `since` can't move forward.
    since = datetime(2026, 12, 1, 10, tzinfo=UTC)
    batch = await source.fetch_issues("acme", "api", since=since, etag=None)

    assert [i.number for i in batch.issues] == [1, 2, 3]
    assert [c.request.url.params["page"] for c in route.calls] == ["1", "2", "3"]


@respx.mock
async def test_stops_at_the_request_cap(
    source: GitHubIssueSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    from todo_app.adapters.sources import github

    monkeypatch.setattr(github, "MAX_REQUESTS", 3)

    def respond(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        return httpx.Response(200, json=[raw_issue(page)], headers=NEXT)

    route = respx.get(URL).mock(side_effect=respond)
    since = datetime(2026, 12, 1, 10, tzinfo=UTC)
    batch = await source.fetch_issues("acme", "api", since=since, etag=None)
    assert len(batch.issues) == 3
    assert route.call_count == 3


@respx.mock
async def test_retries_transient_errors(source: GitHubIssueSource) -> None:
    route = respx.get(URL).mock(
        side_effect=[
            httpx.ConnectError("refused"),
            httpx.Response(502),
            httpx.Response(200, json=[raw_issue(1)]),
        ]
    )
    batch = await source.fetch_issues("acme", "api", since=None, etag=None)
    assert len(batch.issues) == 1
    assert route.call_count == 3


@respx.mock
async def test_gives_up_after_attempts(source: GitHubIssueSource) -> None:
    respx.get(URL).respond(status_code=503)
    with pytest.raises(UpstreamError, match="after 3 attempts") as caught:
        await source.fetch_issues("acme", "api", since=None, etag=None)
    assert caught.value.retryable


@respx.mock
async def test_rate_limit_reports_reset_time(source: GitHubIssueSource) -> None:
    respx.get(URL).respond(
        status_code=403,
        headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1765000000"},
    )
    with pytest.raises(RateLimitedError) as caught:
        await source.fetch_issues("acme", "api", since=None, etag=None)
    assert caught.value.reset_at == datetime.fromtimestamp(1765000000, UTC)


@respx.mock
async def test_rate_limit_on_a_later_page(source: GitHubIssueSource) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if "since" not in request.url.params:
            return httpx.Response(200, json=[raw_issue(1)], headers=NEXT)
        return httpx.Response(429, headers={"retry-after": "30"})

    respx.get(URL).mock(side_effect=respond)
    with pytest.raises(RateLimitedError):
        await source.fetch_issues("acme", "api", since=None, etag=None)


@pytest.mark.parametrize(
    ("status", "error"), [(404, UpstreamNotFoundError), (401, UpstreamRejectedError)]
)
@respx.mock
async def test_client_errors_are_not_retryable(
    source: GitHubIssueSource, status: int, error: type[UpstreamError]
) -> None:
    route = respx.get(URL).respond(status_code=status)
    with pytest.raises(error) as caught:
        await source.fetch_issues("acme", "api", since=None, etag=None)
    assert not caught.value.retryable
    assert route.call_count == 1


@respx.mock
async def test_whole_sync_timeout() -> None:
    async def slow(_: httpx.Request) -> httpx.Response:
        import asyncio

        await asyncio.sleep(1)
        return httpx.Response(200, json=[])

    respx.get(URL).mock(side_effect=slow)
    client = GitHubIssueSource.build_client(BASE, None, timeout_s=5)
    source = GitHubIssueSource(client, sync_timeout_s=0.1)
    with pytest.raises(UpstreamError, match="timed out"):
        await source.fetch_issues("acme", "api", since=None, etag=None)
