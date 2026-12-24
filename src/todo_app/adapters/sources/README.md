# `adapters/sources/`

Reads issues from GitHub. The hard part isn't the request. It's reading a list that changes while you read it, politely, without missing anything.

## Files

| File        | What it holds                                                                        |
| ----------- | ------------------------------------------------------------------------------------ |
| `github.py` | `GitHubIssueSource`: paging, ETags, retries, and GitHub's errors turned into ours    |

## Data flow

```text
fetch_issues(since, etag) ─► page 1, If-None-Match ─► 304: nothing changed, done
                                    │ 200
                                    ▼
           ask again with since = updated_at of the last item ◄─┐
                                    │                          │
                                    └─ more pages? (50 at most) ┘
                                    ▼
                    issues, plus the cursor for the next sync
```

## Key code

### Paging by position, not by number

From `github.py`:

```python
            last = datetime.fromisoformat(raw[-1]["updated_at"])
            if cursor is None or last > cursor:
                cursor, page = last, 1
            else:  # a full page with one timestamp: step through it by number
                page += 1
```

The list is sorted by `updated_at`. An issue edited during the sync jumps to the end, and everything after it moves up one place, so with page numbers the issue on the boundary is never read. Asking for "everything since the last one I saw" can't skip. It can repeat, and repeats are removed by ID.

### Retrying only what can recover

From `github.py`:

```python
        if response.status_code >= 500:
            log.warning("github_server_error", path=path, status=response.status_code)
            raise _TransientError(f"HTTP {response.status_code}")
        # Other 4xx (bad token, forbidden repo): retrying won't help.
        raise UpstreamRejectedError(
```

`_TransientError` is private, and the only thing tenacity retries:

From `github.py`:

```python
        try:
            async for attempt in retrying:
                with attempt:
                    return await self._request_once(path, params, headers)
        except _TransientError as exc:
            raise UpstreamError(
```

These retries take seconds and are meant for a blip. An outage is handled one level up: the job goes back to `pending` for minutes, and the worker does something else.

### When the rate limit resets

From `github.py`:

```python
    if retry_after := response.headers.get("retry-after"):
        if retry_after.isdigit():
            return datetime.now(UTC) + timedelta(seconds=int(retry_after))
        return parsedate_to_datetime(retry_after)
```

`Retry-After` may be a number of seconds or a date. The walrus (`:=`) reads the header and tests it in one step.

### One deadline for the whole sync

From `github.py`:

```python
            async with asyncio.timeout(self._sync_timeout_s):
                return await self._fetch_all(path, params, since=since, etag=etag)
```

Each request has its own timeout, but fifty requests that each just make it would still take minutes.

## Not obvious from the code

- **The ETag is kept only if page 1 was everything.** It covers that page alone. With more pages, page 1 can stay the same while a later one changes, and a 304 would hide it.
- **Pull requests move the cursor.** GitHub lists them as issues. They're dropped from the result, but ignoring them for the cursor would leave it stuck behind a long run of them.
- **The cursor is GitHub's time, not ours,** so a wrong clock here can't lose updates.
- **`since` is inclusive.** The last item always comes back once more.
- **Requests are never concurrent.** Each needs the last timestamp of the one before, and GitHub asks clients not to.
- **The order is deterministic.** Issues are sorted by `(updated_at, id)`; the ID settles equal times.
- **`raise AssertionError("unreachable")`** is for the type checker, which can't see that the loop always returns or raises.

## Try it

In `_fetch_all`, change `cursor, page = last, 1` to `cursor, page = since, page + 1`. That's ordinary paging by number. What goes wrong when someone edits an issue halfway through?

```sh
uv run pytest -q tests/unit/test_github.py tests/unit/test_fake_github_sync.py
```

Four tests fail. `test_an_issue_edited_mid_sync_is_neither_skipped_nor_duplicated` is the one that shows the lost issue.

## Related

- [Reliability](../../../../concepts/reliability.md): retries, backoff and timeouts. [Databases](../../../../concepts/databases.md#keyset-pagination): the same paging idea in SQL.
- [Retry storm postmortem](../../../../docs/postmortems/2026-12-github-outage-retry-storm.md). `tools/fake_github` stands in for GitHub in Compose and in the tests.
