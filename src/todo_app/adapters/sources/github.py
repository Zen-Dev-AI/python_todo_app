"""GitHub issues client: async httpx, ETags, keyset pagination, retries.

How a fetch works:

1. Request the first page with ``If-None-Match: <etag>``. ``304 Not Modified``
   means nothing changed, and costs nothing against the rate limit.
2. Otherwise keep reading, *one request at a time, by keyset*: each request
   asks for ``since=<updated_at of the last issue read>`` rather than the next
   page number. Issues are sorted by ``updated_at``, so an issue edited during
   the sync moves to the end of the list. With page numbers, everything after
   it shifts back one place and the issue at a page boundary is never read
   (found in review); by keyset, the edited issue just appears again later.
   ``since`` is inclusive, so the overlap is deduplicated by issue ID. Only
   when a whole page shares one timestamp does it fall back to ``page=N+1``.
3. At most ``MAX_REQUESTS`` pages (5,000 issues) per sync. The rest arrive in
   the next sync: the cursor is the ``updated_at`` of the last item read, pull
   requests included, so every sync starts where the last one stopped.
4. Each request retries transient failures (connection errors, 5xx) with
   tenacity; a rate limit becomes ``RateLimitedError`` with the reset time, so
   the job is retried *after* the reset instead of hammering GitHub. The whole
   fetch runs under one ``asyncio.timeout``.

Why sequential: keyset needs the previous page's last timestamp, and GitHub
asks clients not to send concurrent requests (secondary rate limits).
"""

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
import structlog
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from todo_app.domain.errors import (
    RateLimitedError,
    UpstreamError,
    UpstreamNotFoundError,
    UpstreamRejectedError,
)
from todo_app.services.ports import Issue, IssueBatch

log = structlog.stdlib.get_logger(__name__)

PER_PAGE = 100
MAX_REQUESTS = 50  # 5,000 issues per sync; the rest arrive next time via `since`


class _TransientError(Exception):
    """A failure worth retrying within this sync (not a whole new job)."""


def _parse_issue(raw: dict[str, Any]) -> Issue | None:
    if "pull_request" in raw:  # the issues API returns pull requests too
        return None
    return Issue(
        id=raw["id"],
        number=raw["number"],
        title=raw["title"],
        body=raw.get("body"),
        closed=raw["state"] == "closed",
        html_url=raw["html_url"],
        updated_at=datetime.fromisoformat(raw["updated_at"]),
    )


def _page(
    params: dict[str, str | int], since: datetime | None, page: int
) -> dict[str, str | int]:
    query = {**params, "page": page}
    if since is not None:
        query["since"] = since.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return query


def _has_next(response: httpx.Response) -> bool:
    return 'rel="next"' in response.headers.get("link", "")


def _rate_limit_reset(response: httpx.Response) -> datetime | None:
    """When the rate limit resets, if this response says we hit it."""
    if response.status_code not in {403, 429}:
        return None
    if retry_after := response.headers.get("retry-after"):
        if retry_after.isdigit():
            return datetime.now(UTC) + timedelta(seconds=int(retry_after))
        return parsedate_to_datetime(retry_after)
    if response.headers.get("x-ratelimit-remaining") == "0":
        reset = int(response.headers.get("x-ratelimit-reset", "0"))
        return datetime.fromtimestamp(reset, UTC)
    return None


class GitHubIssueSource:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        sync_timeout_s: float = 90.0,
        attempts: int = 3,
    ) -> None:
        self._client = client
        self._sync_timeout_s = sync_timeout_s
        self._attempts = attempts

    @staticmethod
    def build_client(
        base_url: str, token: str | None, *, timeout_s: float
    ) -> httpx.AsyncClient:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "todo-app",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return httpx.AsyncClient(
            base_url=base_url,
            headers=headers,
            # Separate connect and read timeouts: a dead host fails fast, a
            # slow page gets a little longer.
            timeout=httpx.Timeout(timeout_s, connect=min(timeout_s, 3.0)),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )

    async def fetch_issues(
        self,
        repo_owner: str,
        repo_name: str,
        *,
        since: datetime | None,
        etag: str | None,
    ) -> IssueBatch:
        path = f"/repos/{repo_owner}/{repo_name}/issues"
        params: dict[str, str | int] = {
            "state": "all",
            "per_page": PER_PAGE,
            "sort": "updated",
            "direction": "asc",
        }

        try:
            async with asyncio.timeout(self._sync_timeout_s):
                return await self._fetch_all(path, params, since=since, etag=etag)
        except TimeoutError as exc:
            raise UpstreamError(
                f"GitHub sync of {repo_owner}/{repo_name} timed out"
            ) from exc

    async def _fetch_all(
        self,
        path: str,
        params: dict[str, str | int],
        *,
        since: datetime | None,
        etag: str | None,
    ) -> IssueBatch:
        first = await self._get(path, _page(params, since, 1), etag=etag)
        if first.status_code == 304:
            return IssueBatch(issues=[], cursor=since, etag=etag, not_modified=True)

        # The ETag covers page 1 only. If there are more pages, page 1 can stay
        # the same while a later one changes, and a 304 would hide it.
        page_one_is_all = not _has_next(first)
        issues: dict[int, Issue] = {}
        response, cursor, page = first, since, 1
        for request in range(1, MAX_REQUESTS + 1):
            raw: list[dict[str, Any]] = response.json()
            for item in raw:
                # Keep the newest copy of an issue seen twice in one run.
                if (issue := _parse_issue(item)) and (
                    issue.id not in issues
                    or issue.updated_at >= issues[issue.id].updated_at
                ):
                    issues[issue.id] = issue
            if not raw:
                break
            # Pull requests count: they're in the same sorted list, and a
            # cursor that ignored them would stay behind a long run of them.
            last = datetime.fromisoformat(raw[-1]["updated_at"])
            if cursor is None or last > cursor:
                cursor, page = last, 1
            else:  # a full page with one timestamp: step through it by number
                page += 1
            if not _has_next(response):
                break
            if request == MAX_REQUESTS:
                log.warning("github_sync_truncated", path=path, issues=len(issues))
                break
            response = await self._get(path, _page(params, cursor, page))

        ordered = sorted(issues.values(), key=lambda i: (i.updated_at, i.id))
        return IssueBatch(
            issues=ordered,
            cursor=cursor,
            etag=first.headers.get("etag") if page_one_is_all else None,
        )

    async def _get(
        self, path: str, params: dict[str, str | int], *, etag: str | None = None
    ) -> httpx.Response:
        headers = {"If-None-Match": etag} if etag else {}
        retrying = AsyncRetrying(
            stop=stop_after_attempt(self._attempts),
            wait=wait_exponential_jitter(multiplier=0.5, max=5),
            retry=retry_if_exception(lambda e: isinstance(e, _TransientError)),
            reraise=True,
        )
        try:
            async for attempt in retrying:
                with attempt:
                    return await self._request_once(path, params, headers)
        except _TransientError as exc:
            raise UpstreamError(
                f"GitHub unavailable after {self._attempts} attempts: {exc}"
            ) from exc
        raise AssertionError("unreachable")  # pragma: no cover

    async def _request_once(
        self, path: str, params: dict[str, str | int], headers: dict[str, str]
    ) -> httpx.Response:
        try:
            response = await self._client.get(path, params=params, headers=headers)
        except httpx.TransportError as exc:  # connect / read timeouts, resets
            log.warning("github_request_failed", path=path, error=repr(exc))
            raise _TransientError(repr(exc)) from exc

        if response.status_code in {200, 304}:
            return response
        if (reset_at := _rate_limit_reset(response)) is not None:
            raise RateLimitedError(
                f"GitHub rate limit; resets at {reset_at.isoformat()}",
                reset_at=reset_at,
            )
        if response.status_code == 404:
            raise UpstreamNotFoundError(f"GitHub: {path} not found")
        if response.status_code >= 500:
            log.warning("github_server_error", path=path, status=response.status_code)
            raise _TransientError(f"HTTP {response.status_code}")
        # Other 4xx (bad token, forbidden repo): retrying won't help.
        raise UpstreamRejectedError(
            f"GitHub returned HTTP {response.status_code} for {path}"
        )
