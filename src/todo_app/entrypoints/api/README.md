# `entrypoints/api/`

The HTTP side: FastAPI and Pydantic. It turns a request into a call to a service, and the result (or error) into a response. No business rules live here.

## Files

| File            | What it holds                                                                    |
| --------------- | -------------------------------------------------------------------------------- |
| `app.py`        | `create_app`: startup, shutdown, routers and middleware                          |
| `deps.py`       | What routes can ask for: the user, a unit of work, headers                       |
| `middleware.py` | Request ID and access log; the upload size limit                                 |
| `schemas.py`    | Request and response bodies, and the page cursor                                 |
| `errors.py`     | Domain errors turned into problem responses                                      |
| `routes/`       | `tasks.py`, `imports.py` (documents, jobs, sources), `health.py`                 |

## Data flow

```text
request ─► RequestContextMiddleware ─► BodySizeLimitMiddleware ─► route
             request ID on every log      413 while receiving      │ Depends: user, uow
                                                                   ▼
response ◄── schemas.py ◄──────────────────────────────────────  service
         ◄── errors.py  ◄────────────── any exception ────────────┘
```

## Key code

### Everything long-lived is built once

From `app.py`:

```python
        log.info("api_started", env=settings.env)
        try:
            yield
        finally:
            await storage.aclose()
```

`lifespan` is a context manager: before `yield` is startup, after it is shutdown. It fills a `Container` whose fields are ports, so tests swap in fakes. `create_app` is a factory, so importing the module does nothing.

### Routes ask, FastAPI provides

From `deps.py`:

```python
ContainerDep = Annotated[Container, Depends(get_container)]
Uow = Annotated[UnitOfWork, Depends(get_uow)]
OwnerId = Annotated[str, Depends(get_owner_id)]
```

From `routes/imports.py`:

```python
@router.get("/jobs/{job_id}", tags=["jobs"])
async def get_job(job_id: UUID, owner_id: OwnerId, uow: Uow) -> JobOut:
    return JobOut.of(await jobs.get_job(uow, owner_id, job_id))
```

Real authentication would replace `get_owner_id`, and no route would change.

### "Not sent" isn't "null"

From `schemas.py`:

```python
        if not self.model_fields_set:
            raise ValueError("send at least one field to update")
        if "title" in self.model_fields_set and self.title is None:
            raise ValueError("title can't be null")
```

In a PATCH, `{"description": null}` clears the field and `{}` leaves it alone, yet both leave the attribute `None`. `model_fields_set` knows what was sent, and the route passes on only that, with `model_dump(exclude_unset=True)`.

### One shape for every error

From `errors.py`:

```python
# Most specific first: the first matching class wins.
STATUS_BY_ERROR: list[tuple[type[DomainError], HTTPStatus]] = [
    (NotFoundError, HTTPStatus.NOT_FOUND),
    (VersionConflictError, HTTPStatus.PRECONDITION_FAILED),
```

A list, not a dict, because a subclass must be tried before its base. FastAPI's own errors go through the same `problem` function.

### Stopping an upload while it arrives

From `middleware.py`:

```python
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    tripped = True
                    raise _BodyTooLarge
            return message
```

FastAPI stores the whole upload before the route runs, so a check in the route is too late, and a chunked upload doesn't say its size. This wraps `receive`, the function the app reads the body with. The exception is a signal, not an error, so its name breaks the `...Error` rule on purpose.

From `middleware.py`:

```python
        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
```

The access log wraps `send` the same way, to see the status.

## Not obvious from the code

- **The last middleware added runs first.** The request ID is added last, so every other log line has it.
- **It isn't `BaseHTTPMiddleware`.** Starlette's helper runs the app in another task, which has broken streaming and context variables.
- **A caller's request ID is checked** before it reaches the logs, or a client could write fake log lines.
- **Unknown fields are refused** (`extra="forbid"`). Pydantic ignores them by default, so `{"titel": ...}` would do nothing, quietly.
- **`TaskOut.of` lists every field.** `owner_id` can't leak into a response just because the entity has it.
- **`If-Match` is required on PATCH** and carries the task's version. A stale one gets 412, a missing one 400.
- **The cursor is opaque.** It's a base64 ID, but clients shouldn't know, so it can change.
- **Only 503 sends `Retry-After`.** It says "come back"; a 500 says "bug".
- **`/healthz` checks nothing.** Restarting the API doesn't fix a dead database, so only `/readyz` looks.

## Try it

In `counting_receive`, delete only the line `raise _BodyTooLarge`. Is the upload still cut off? Then put it back and change `received > limit` to `received < 0`.

```sh
uv run pytest -q tests/unit/test_body_limit.py
```

The first change passes every test: `tripped` is set, so the next read reports a disconnect anyway. The second fails `test_an_oversized_chunked_upload_is_cut_off_while_received`.

## Related

- [Web APIs](../../../../concepts/web-apis.md): the ideas. [Design, section 5](../../../../docs/design.md#5-api): the endpoints.
- [One upload, step by step](../../../../concepts/one-upload.md).
