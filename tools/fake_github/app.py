"""A fake GitHub issues API for local runs, load tests and fault injection.

Serves ``GET /repos/{owner}/{repo}/issues`` like GitHub does: ``state``,
``since``, ``per_page`` and ``page`` parameters, ``Link`` pagination headers,
ETags with ``304 Not Modified``, rate-limit headers, and pull requests mixed in
with issues. Every repository has ``FAKE_GITHUB_ISSUES`` issues (default 250);
a repository named ``missing`` returns 404.

Knobs, changeable at runtime with ``POST /_admin/config``::

    {"latency_ms": 2000, "error_rate": 0.5, "rate_limited": true}

``POST /_admin/touch/{owner}/{repo}/{number}`` changes an issue, to test
incremental syncs.
"""

import asyncio
import hashlib
import json
import os
import random
import time
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import FastAPI, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

app = FastAPI(title="fake-github")
BASE_TIME = datetime(2026, 11, 1, tzinfo=UTC)
ISSUES_PER_REPO = int(os.environ.get("FAKE_GITHUB_ISSUES", "250"))


class Config(BaseModel):
    latency_ms: int = 0
    error_rate: float = 0.0
    rate_limited: bool = False


config = Config()
touched: dict[tuple[str, str, int], datetime] = {}
stats = {"requests": 0, "not_modified": 0, "errors": 0}


def is_pull_request(number: int) -> bool:
    return number % 10 == 0


def _issue(owner: str, repo: str, number: int) -> dict[str, Any]:
    seed = int(hashlib.sha256(f"{owner}/{repo}".encode()).hexdigest()[:8], 16)
    updated = touched.get((owner, repo, number), BASE_TIME + timedelta(minutes=number))
    issue: dict[str, Any] = {
        "id": seed * 100_000 + number,
        "number": number,
        "title": f"Issue {number} in {repo}",
        "body": f"Something to do, number {number}.",
        "state": "closed" if number % 7 == 0 else "open",
        "html_url": f"https://github.com/{owner}/{repo}/issues/{number}",
        "updated_at": updated.isoformat().replace("+00:00", "Z"),
    }
    if is_pull_request(number):
        issue["pull_request"] = {"url": "..."}
    return issue


@app.get("/repos/{owner}/{repo}/issues")
async def list_issues(
    owner: str,
    repo: str,
    request: Request,
    since: datetime | None = None,
    per_page: Annotated[int, Query(le=100)] = 30,
    page: int = 1,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    stats["requests"] += 1
    if config.latency_ms:
        await asyncio.sleep(config.latency_ms / 1000)
    if config.rate_limited:
        reset = int(time.time()) + 60
        return JSONResponse(
            {"message": "API rate limit exceeded"},
            status_code=403,
            headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)},
        )
    if random.random() < config.error_rate:
        stats["errors"] += 1
        return JSONResponse({"message": "Server Error"}, status_code=502)
    if repo == "missing":
        return JSONResponse({"message": "Not Found"}, status_code=404)

    issues = [_issue(owner, repo, n) for n in range(1, ISSUES_PER_REPO + 1)]
    if since is not None:
        issues = [i for i in issues if datetime.fromisoformat(i["updated_at"]) >= since]
    issues.sort(key=lambda i: i["updated_at"])
    last_page = max(1, -(-len(issues) // per_page))
    body = issues[(page - 1) * per_page : page * per_page]

    etag = '"' + hashlib.sha256(json.dumps(body).encode()).hexdigest()[:32] + '"'
    headers = {"etag": etag, "x-ratelimit-remaining": "4999"}
    if if_none_match == etag:
        stats["not_modified"] += 1
        return Response(status_code=304, headers=headers)
    if last_page > 1:
        url = str(request.url.remove_query_params("page"))
        links = [f'<{url}&page={page + 1}>; rel="next"'] if page < last_page else []
        links.append(f'<{url}&page={last_page}>; rel="last"')
        headers["link"] = ", ".join(links)
    return JSONResponse(body, headers=headers)


@app.post("/_admin/config")
async def set_config(new: Config) -> Config:
    global config  # noqa: PLW0603
    config = new
    return config


@app.post("/_admin/touch/{owner}/{repo}/{number}")
async def touch(owner: str, repo: str, number: int) -> dict[str, str]:
    touched[(owner, repo, number)] = datetime.now(UTC)
    return {"updated_at": touched[(owner, repo, number)].isoformat()}


@app.get("/_admin/stats")
async def get_stats() -> dict[str, int]:
    return stats
