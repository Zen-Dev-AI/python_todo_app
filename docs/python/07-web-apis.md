# 7. Web APIs: FastAPI, Pydantic v2, ASGI

FastAPI is easy to start with, and easy to get subtly wrong at the edges:
partial updates, error shapes, uploads, middleware. This chapter covers the
edges.

## Pydantic v2: validate at the boundary, strictly

[schemas.py](../../src/todo_app/entrypoints/api/schemas.py):

```python
class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- Tasks -------------------------------------------------------------------------


class TaskCreate(Strict):
    title: Title
    description: Description = None
    status: TaskStatus = TaskStatus.TODO
    due_at: AwareDatetime = None
```

- `extra="forbid"` rejects unknown fields. By default Pydantic *ignores* them,
  so a typo like `{"titel": ...}` silently does nothing.
- Reusable constrained types (`Title`, `AwareDatetime`) come from `Annotated`
  (see [01-types-and-data-modeling.md](01-types-and-data-modeling.md)).
- `AfterValidator` runs after type coercion. `BeforeValidator` runs on the raw
  input.

### PATCH: telling "not sent" from "sent as null"

```python
class TaskUpdate(Strict):
    """A partial update: only the fields present in the body change."""

    title: Title | None = None
    description: Description = None
    status: TaskStatus | None = None
    due_at: AwareDatetime = None

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("send at least one field to update")
        if "title" in self.model_fields_set and self.title is None:
            raise ValueError("title can't be null")
```

```python
        body.model_dump(exclude_unset=True),
```

`{"description": null}` means "clear the description", while `{}` means
"leave it alone". Both leave the attribute `None`. `model_fields_set` records
which fields the client actually sent, and `model_dump(exclude_unset=True)`
returns only those. Getting this wrong is the most common PATCH bug.

### Serialising for JSON: `mode="json"`

```python
        render=lambda task: TaskOut.of(task).model_dump(mode="json"),
```

`model_dump()` returns Python objects (`UUID`, `datetime`). `mode="json"`
returns JSON-safe types (`str`), which is what you want before storing the
body in a JSONB column or passing it to `JSONResponse`.

### Explicit mapping instead of `from_attributes`

```python
    @classmethod
    def of(cls, task: Task) -> Self:
        return cls(
            id=task.id,
            title=task.title,
```

A field-by-field constructor is verbose, but adding a field to the domain
model never leaks it into the API by accident (`owner_id` isn't in `TaskOut`).
`model_validate(obj, from_attributes=True)` is the shorter alternative; it
copies whatever matches.

## Concurrency control over HTTP: ETag and If-Match

```python
def _etag(version: int) -> dict[str, str]:
    return {"ETag": f'"{version}"'}
```

```python
def parse_if_match(if_match: str | None) -> int:
    """Read a version from ``If-Match: "3"`` (or ``W/"3"``)."""
    if if_match is None:
        raise InvalidInputError("If-Match header with the task's version is required")
    value = if_match.strip().removeprefix("W/").strip('"')
```

`GET` returns `ETag: "3"`. `PATCH` must send `If-Match: "3"`, and a stale
version gets `412 Precondition Failed`. This is optimistic locking carried
over HTTP, using standard headers that caches and clients already understand.
`removeprefix` (3.9+) beats `lstrip("W/")`, which strips *characters*, not a
prefix.

## Errors as RFC 9457 problem details

Every error has one shape and one media type
([api/errors.py](../../src/todo_app/entrypoints/api/errors.py)):

```python
    body = {
        "type": PROBLEM_BASE + code,
        "title": status.phrase,
        "status": int(status),
        "detail": detail,
        "instance": request.url.path,
        "request_id": structlog.contextvars.get_contextvars().get("request_id"),
        **extra,
    }
    return JSONResponse(
        body, status_code=status, media_type=PROBLEM_JSON, headers=headers
    )
```

Handlers are registered for each kind of error, so FastAPI's own validation
errors and 404s share the shape:

```python
def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(DomainError, _domain_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(Exception, _unhandled)
```

`request_id` in every error body lets support match a user's report to the
logs in seconds.

## Pure ASGI middleware

ASGI is the interface under FastAPI and Starlette: an app is an async callable
`(scope, receive, send)`. A middleware is an app that wraps another
([middleware.py](../../src/todo_app/entrypoints/api/middleware.py)):

```python
class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
```

To see the response status, wrap `send`:

```python
        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                message.setdefault("headers", [])
                message["headers"].append((b"x-request-id", request_id.encode()))
            await send(message)
```

Why not Starlette's `BaseHTTPMiddleware` (`@app.middleware("http")`)? It runs
the downstream app in a separate task and buffers responses through streams,
which has broken streaming responses and `contextvars` propagation. Pure ASGI
has neither problem and costs less. Knowing that ASGI is just three callables
lets you write middleware for any ASGI framework.

**Ordering:** `add_middleware` *wraps* the existing stack, so the last one
added runs first (it is the outermost):

```python
    # Added last so it runs first (outermost): every log line, including the
    # error handlers', has the request ID.
    app.add_middleware(RequestContextMiddleware)
```

### Don't trust incoming IDs blindly

```python
# Accept a caller's request ID only if it looks sane (no log injection).
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
```

A header value ends up in every log line. Without validation, a client can
send newlines or fake JSON, which is **log injection**, or megabytes of text.

## Upload limits: enforce while receiving

The size check inside the route came too late. With `UploadFile`, FastAPI has
already read and spooled the whole multipart body before the route runs, and a
chunked upload has no `Content-Length` to check first. So the limit sits in
middleware that counts bytes as `receive()` delivers them:

```python
        async def counting_receive() -> Message:
            nonlocal received, tripped
            if tripped:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    tripped = True
                    raise _BodyTooLarge
            return message
```

Then it answers `413` with `Connection: close`, because the rest of the body
is never read, so the connection can't be reused. The general lessons:

- Find out **when** your framework reads the body. Validation that runs after
  buffering doesn't protect memory or disk.
- Defence in depth: a reverse proxy limit (nginx `client_max_body_size`), the
  middleware, then an exact check in the service.

## Streaming uploads to storage

```python
async def _chunks(upload: UploadFile) -> AsyncIterator[bytes]:
    while chunk := await upload.read(CHUNK):
        yield chunk
```

The service hashes and stores the file chunk by chunk (see
[03-async.md](03-async.md)), and checks its type from its **content**, not the
client's claims:

```python
    match expected:
        case DocumentType.PDF if head.startswith(b"%PDF-"):
            return expected
        case DocumentType.DOCX if head.startswith(b"PK\x03\x04"):  # a ZIP archive
            return expected
        case DocumentType.MARKDOWN if head and b"\x00" not in head:
            return expected
        case _:
            raise UnsupportedDocumentError(
                f"{filename!r} doesn't look like {expected.name}"
            )
```

`Content-Type` and the file extension are both chosen by the client. Magic
bytes are cheap to check, and they keep `evil.exe` renamed to `notes.pdf` away
from the parser.

## Status codes that say something

| Code | Used for |
| --- | --- |
| `201 Created` | `POST /v1/tasks`, with an `ETag` header. |
| `202 Accepted` | Upload or sync started: work continues in the background, and the body includes the job. |
| `200 OK` on POST | The same document uploaded again: nothing new started. |
| `204 No Content` | `DELETE`. |
| `412 Precondition Failed` | Stale `If-Match`. |
| `413 Content Too Large` | Upload over the limit. |
| `415 Unsupported Media Type` | Not a PDF, DOCX or Markdown file. |
| `422 Unprocessable Content` | Validation errors; an idempotency key reused with a different body. |
| `503` + `Retry-After` | Database or broker unavailable. |

`http.HTTPStatus` gives names and phrases (`HTTPStatus.CONFLICT.phrase`), so
no magic numbers are needed.

## Opaque cursors

```python
def encode_cursor(after: UUID | None) -> str | None:
    if after is None:
        return None
    return base64.urlsafe_b64encode(after.bytes).decode().rstrip("=")
```

```python
        return UUID(bytes=base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
```

URL-safe base64, without padding, so the cursor fits in a query string.
`-len(cursor) % 4` is the padding that was stripped: Python's `%` always
returns a non-negative result for a positive divisor. Clients treat the cursor
as opaque, so the encoding can change later.

## Testing an ASGI app without a server

```python
async def post(app: FastAPI, **kwargs: Any) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post("/v1/documents", **kwargs)
```

`ASGITransport` calls the app in process: no sockets, no ports, real ASGI
semantics. `asgi_lifespan.LifespanManager` runs startup and shutdown, which
`ASGITransport` alone doesn't do. There is more in
[09-testing.md](09-testing.md).

## Interview checklist

- How do you implement PATCH correctly, telling "not sent" from "null"?
- How would you stop lost updates over HTTP? ETag and If-Match, with 412.
- Middleware ordering, and what pure ASGI middleware can do that
  `BaseHTTPMiddleware` can't.
- Where should a request size limit be enforced, and why does a check in the
  route come too late?
- When is 202 the right answer? Long-running work, with a resource the client
  can poll.
- What should an error response contain? A stable code, a human-readable
  detail, a request ID, and never internal details.
