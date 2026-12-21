# 2. Errors and exceptions

Juniors and seniors write exceptions very differently. A junior catches
`Exception` and logs it. A senior decides **where** each error becomes
meaningful, translates it at that boundary, and keeps the original attached.

## One hierarchy, with the policy on the class

[errors.py](../../src/todo_app/domain/errors.py):

```python
class DomainError(Exception):
    """Base class for errors the domain raises on purpose.

    ``retryable`` and ``retry_at`` tell a background job what to do when this
    error ends an attempt (``services/jobs.py``, ``classify_failure``): most
    domain errors are deterministic, so the default is not to retry.
    """

    code: ClassVar[str] = "domain_error"
    retryable: ClassVar[bool] = False

    @property
    def retry_at(self) -> datetime | None:
        """The earliest time a retry makes sense; ``None`` means "use backoff"."""
        return None
```

The design choices:

- **One root** (`DomainError`), so `except DomainError` catches "anything the
  domain rejected on purpose" and nothing else. A `KeyError` from a bug
  doesn't match.
- **A stable `code`** per class. The API puts it in the problem `type` URL;
  workers store it in `error_code`. Callers branch on codes, never on message
  text.
- **Retry policy on the class.** `UpstreamError` is retryable;
  `UpstreamRejectedError` (bad token, 403) is not; `RateLimitedError` overrides
  `retry_at` to say *when*:

```python
class RateLimitedError(UpstreamError):
    code: ClassVar[str] = "upstream_rate_limited"

    def __init__(self, message: str, *, reset_at: datetime) -> None:
        super().__init__(message)
        self.reset_at = reset_at

    @property
    def retry_at(self) -> datetime | None:
        return self.reset_at
```

A new error type therefore needs no change to the job runner. It declares its
own behaviour. That is the open/closed principle with plain inheritance.

- **Context as attributes**, not only in the message (`self.resource_id`,
  `self.limit_bytes`). Code can read them, and so can tests.
- **The domain doesn't know about HTTP.** The mapping to status codes is a
  table in the API layer
  ([api/errors.py](../../src/todo_app/entrypoints/api/errors.py)):

```python
# Most specific first: the first matching class wins.
STATUS_BY_ERROR: list[tuple[type[DomainError], HTTPStatus]] = [
    (NotFoundError, HTTPStatus.NOT_FOUND),
    (VersionConflictError, HTTPStatus.PRECONDITION_FAILED),
```

A list of pairs, not a dict, because order matters: `isinstance` matching must
try subclasses before their bases.

## `raise ... from exc`: keep the cause

Translating at a boundary, from
[local.py](../../src/todo_app/adapters/storage/local.py):

```python
    async def read(self, key: str) -> bytes:
        try:
            return await anyio.Path(self._path(key)).read_bytes()
        except FileNotFoundError as exc:
            raise StoredFileMissingError(key) from exc
```

The adapter turns an OS error into a domain error, which is what the port
promises. `from exc` sets `__cause__`, so the traceback shows both, joined by
"The above exception was the direct cause of the following exception".

Three forms to know:

| Form | Sets | Traceback says |
| --- | --- | --- |
| `raise New() from exc` | `__cause__ = exc` | "direct cause" |
| `raise New()` inside `except` | `__context__ = exc` (implicitly) | "During handling of the above exception, another exception occurred" |
| `raise New() from None` | suppresses both | only `New` (use sparingly: it hides the cause) |

Ruff rule `B904` flags a `raise` inside `except` that has no `from`, because
the implicit form reads as "my handler crashed" rather than "I translated
this".

## Walking the exception chain

Libraries wrap exceptions they catch. Docling raises `RuntimeError: Pipeline
... failed` around Celery's `SoftTimeLimitExceeded`. Looking only at the top
exception, the job runner once classified timeouts as "the document is broken"
(see the parse-timeout postmortem). The fix walks the chain
([jobs.py](../../src/todo_app/services/jobs.py)):

```python
def _chain(exc: BaseException) -> Iterator[BaseException]:
    """``exc`` and every exception it wraps.

    ``raise X from e`` sets ``__cause__``; raising inside an ``except`` block
    sets ``__context__``. Follow both, and stop at a cycle.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        yield current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
```

```python
    if any(isinstance(e, timeout_types) for e in _chain(exc)):
```

Details worth noticing:

- `id()`-based cycle detection: chains *can* loop (an exception re-raised
  inside its own handler), and exceptions aren't reliably hashable by value.
- It's a generator, so `any(...)` stops at the first match.
- `timeout_types` is a parameter, so the service never imports Celery.

## `Exception` versus `BaseException`

```python
    # SoftTimeLimitExceeded is an Exception; CancelledError and
    # KeyboardInterrupt are not, and pass through to the lease.
    except Exception as exc:
```

The hierarchy:

```text
BaseException
├── KeyboardInterrupt
├── SystemExit
├── asyncio.CancelledError      (BaseException since 3.8)
└── Exception
    └── everything else
```

`asyncio.CancelledError` stopped being an `Exception` in 3.8 precisely so that
`except Exception` would stop swallowing cancellation. If you catch it, you
must re-raise it, or the task can't be cancelled.

When would you catch `BaseException`? To **clean up and re-raise**, never to
handle. From
[documents.py](../../src/todo_app/services/documents.py):

```python
    try:
        await storage.save(tmp_key, counted())
        content_type = sniff(filename, bytes(head))
    except BaseException:
        # BaseException, not Exception: also clean up on cancellation.
        await storage.delete(tmp_key)
        raise
```

If the client disconnects mid-upload, the request task is *cancelled*. With
`except Exception` the temp file would leak. A `finally` would also run on
cancellation, but it can't tell success from failure, and here cleanup happens
only on failure.

## Translating exceptions in `__aexit__`

The unit of work turns "the database is down" into a domain error, for every
caller at once ([session.py](../../src/todo_app/adapters/db/session.py)):

```python
        try:
            await session.rollback()  # no-op after a commit
        finally:
            await session.close()
        # Translate "the database is down or saturated" into a domain error the
        # API turns into 503 + Retry-After, instead of a generic 500.
        if isinstance(exc, (PoolTimeoutError, OperationalError)):
            raise DependencyUnavailableError("database unavailable") from exc
```

`__aexit__` receives the exception that is leaving the `async with` block.
Returning a truthy value would *swallow* it, which is almost never what you
want. Raising a new exception replaces it. Note the `try/finally`: the session
is closed even if the rollback itself fails.

## Exceptions as control-flow signals

Sometimes an exception is just the cleanest way to unwind a call stack you
don't own. The body-size middleware raises from inside `receive()`, deep in
FastAPI's multipart parser, to stop it reading
([middleware.py](../../src/todo_app/entrypoints/api/middleware.py)):

```python
class _BodyTooLarge(Exception):  # noqa: N818 (a signal, not an error to report)
    """Raised from ``receive`` to stop the app reading an oversized body."""
```

The name breaks the `...Error` naming convention (ruff `N818`) on purpose, and
the `noqa` says why. A suppression should always carry its reason.

## Domain errors stay deterministic; unexpected ones get a traceback

`classify_failure` has three outcomes, and the third is the important one:

```python
    return Failure(
        code=f"{prefix}_error",
        detail=f"{type(exc).__name__}: {exc}",
        retryable=True,
        unexpected=True,
    )
```

An exception that isn't a `DomainError` is a bug or an outage. It is retried,
since an outage may pass, and logged with `log.exception(...)`, which records
the traceback. Domain errors aren't logged with a traceback: they are expected
outcomes, and a stack trace for "document not found" is just noise.

## The catch-all handler at the edge

```python
async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
    # Log with the traceback; never leak internals to the client.
    log.error("unhandled_error", error_type=type(exc).__name__, exc_info=exc)
    return problem(
        request,
        HTTPStatus.INTERNAL_SERVER_ERROR,
        "internal_error",
        "an unexpected error occurred",
    )
```

A catch-all belongs in exactly one place: the outermost boundary (the HTTP
handler, the job runner). It logs everything and tells the client nothing
internal. Catching broadly anywhere else hides bugs.

## `assert` is for invariants, not validation

```python
    async def commit(self) -> None:
        assert self._session is not None, "use the unit of work inside `async with`"
```

`python -O` strips `assert` statements, so never use one to check user input
or anything security-related. Use it for "this can't happen unless the code
calling me is wrong", like committing outside `async with`. Input is validated
with real exceptions (`InvalidInputError`, Pydantic).

## Interview checklist

- Why define your own exception hierarchy? Callers can catch at the right
  level, and errors carry codes and context.
- `raise from` versus implicit chaining versus `from None`.
- Why `CancelledError` is a `BaseException`, and what goes wrong when you
  swallow it.
- Where should exceptions be translated? At layer boundaries: adapter to
  domain, domain to HTTP.
- What does returning `True` from `__exit__` do? It suppresses the exception.
  `contextlib.suppress` is built on exactly that.
