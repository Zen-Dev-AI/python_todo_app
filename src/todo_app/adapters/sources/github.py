"""GitHub issues client: async httpx, ETags, concurrent pagination, retries.

How a fetch works:

1. Request page 1 with ``If-None-Match: <etag>``. ``304 Not Modified`` means
   nothing changed, and costs nothing against the rate limit.
2. Otherwise read the ``Link`` header for the last page number, then fetch
   pages 2..N *concurrently*: an ``asyncio.TaskGroup`` bounded by a
   ``Semaphore``, all under one ``asyncio.timeout``.
3. Each request retries transient failures (connection errors, 5xx) with
   tenacity; a rate limit becomes ``RateLimitedError`` with the reset time, so
   the job is retried *after* the reset instead of hammering GitHub.
"""

import asyncio
import re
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
MAX_PAGES = 50  # 5,000 issues per sync; the rest arrive next time via `since`
_LAST_PAGE = re.compile(r'<[^>]*[?&]page=(\d+)[^>]*>;\s*rel="last"')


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
        page_concurrency: int = 4,
        sync_timeout_s: float = 90.0,
        attempts: int = 3,
    ) -> None:
        self._client = client
        self._semaphore = asyncio.Semaphore(page_concurrency)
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
        if since is not None:
            params["since"] = since.astimezone(UTC).isoformat().replace("+00:00", "Z")

        try:
            async with asyncio.timeout(self._sync_timeout_s):
                first = await self._get(path, {**params, "page": 1}, etag=etag)
                if first.status_code == 304:
                    return IssueBatch(issues=[], etag=etag, not_modified=True)
                pages = [first.json()]
                last = self._last_page(first)
                if last > 1:
                    pages.extend(
                        await self._fetch_pages(path, params, range(2, last + 1))
                    )
        except TimeoutError as exc:
            raise UpstreamError(
                f"GitHub sync of {repo_owner}/{repo_name} timed out"
            ) from exc

        issues = [
            issue for page in pages for raw in page if (issue := _parse_issue(raw))
        ]
        return IssueBatch(issues=issues, etag=first.headers.get("etag"))

    @staticmethod
    def _last_page(response: httpx.Response) -> int:
        match = _LAST_PAGE.search(response.headers.get("link", ""))
        return min(int(match.group(1)), MAX_PAGES) if match else 1

    async def _fetch_pages(
        self, path: str, params: dict[str, str | int], pages: range
    ) -> list[list[dict[str, Any]]]:
        results: dict[int, list[dict[str, Any]]] = {}

        async def fetch(page: int) -> None:
            async with self._semaphore:  # at most N requests in flight
                response = await self._get(path, {**params, "page": page})
                results[page] = response.json()

        try:
            # If any page fails, TaskGroup cancels the others and raises an
            # ExceptionGroup with every failure.
            async with asyncio.TaskGroup() as tg:
                for page in pages:
                    tg.create_task(fetch(page))
        except* RateLimitedError as group:
            # `except*` handles the matching part of an ExceptionGroup. One
            # rate-limit error is enough to report; re-raise it unwrapped.
            raise group.exceptions[0] from None
        except* UpstreamError as group:
            raise group.exceptions[0] from None
        return [results[page] for page in sorted(results)]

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
