# 3. Async Python

Most async bugs come from a few misunderstandings: what blocks the event loop,
which loop owns a connection, what cancellation does, and how context flows
between tasks. This codebase meets all four, because it runs the same async
services under FastAPI (one long-lived loop) and Celery (sync tasks in forked
processes).

## The mental model

- One thread runs the **event loop**. It runs one coroutine until that
  coroutine hits an `await` that really waits (network, timer), then switches
  to another.
- `async` buys concurrency for **I/O-bound** work only. A CPU-heavy function,
  or a blocking call (`time.sleep`, `requests.get`, `open().read()` on a slow
  disk), stops *every* coroutine on that loop.
- So the two questions to ask about any call in async code: **does it block?**
  And if so, **is it OK that it blocks?**

## Blocking calls go to a thread

Celery's `send_task` does blocking network I/O. The publisher runs it in a
worker thread, with a deadline
([queue.py](../../src/todo_app/adapters/queue.py)):

```python
        try:
            # fail_after bounds how long the caller waits. The thread itself
            # can't be cancelled, but abandon_on_cancel lets us stop waiting.
            with anyio.fail_after(self._timeout_s):
                await anyio.to_thread.run_sync(send, abandon_on_cancel=True)
        except (TimeoutError, KombuError, OperationalError, OSError) as exc:
            raise DependencyUnavailableError(f"broker unavailable: {exc!r}") from exc
```

Points interviewers probe:

- **Threads can't be cancelled** in Python. `abandon_on_cancel=True` means
  "stop *waiting* for it". The thread runs on until the blocking call returns.
  Code run this way should have its own timeout too, which is what
  `broker_connection_timeout` in `create_celery` is for.
- `functools.partial` packs the arguments, because `run_sync` takes a callable
  and positional arguments only:

```python
        send = partial(
            self._app.send_task,
            _TASK_FOR_KIND[job.kind],
            args=[str(job.id)],
```

- The asyncio equivalent is `await asyncio.to_thread(fn, *args)`. This repo
  uses anyio, the library underneath Starlette and httpx, for its timeout
  scopes and the abandon option.

File I/O goes the same way. `anyio.Path` wraps `pathlib.Path` methods in
threads ([local.py](../../src/todo_app/adapters/storage/local.py)):

```python
    async def save(self, key: str, chunks: AsyncIterator[bytes]) -> None:
        path = anyio.Path(self._path(key))
        await path.parent.mkdir(parents=True, exist_ok=True)
        async with await anyio.open_file(path, "wb") as file:
            async for chunk in chunks:
                await file.write(chunk)
```

(`async with await anyio.open_file(...)` isn't a typo. `open_file` is a
coroutine that *returns* an async context manager.)

### Blocking on purpose

[documents.py](../../src/todo_app/services/documents.py) explains why parsing a
document blocks the loop *deliberately*:

```python
2. ``extract_tasks`` (sync, CPU): Docling → Markdown → action items → tasks.
   It blocks the event loop on purpose: a worker process runs one job at a
   time, and Celery's soft time limit (a signal) can only interrupt Python
   code that is running, which this is.
```

"Never block the loop" is a rule for loops that serve many things at once. A
worker process that runs exactly one job has nothing else to serve, and moving
the parse to a thread would actually break the timeout: the signal is
delivered to the main thread, which would be idle in the event loop while the
parse ran on in another thread. Know the rule well enough to know when it
doesn't apply.

## Timeouts: `asyncio.timeout` (3.11+)

```python
    try:
        async with asyncio.timeout(policy.time_limit_s):
            complete = await body(job)
            async with uow_factory() as uow:
                stats = await complete(uow)
```

`asyncio.timeout` cancels the task when the deadline passes and turns that
cancellation into `TimeoutError` at the `async with`. Since 3.11,
`asyncio.TimeoutError` *is* the builtin `TimeoutError`, so `except
TimeoutError` covers both. Prefer it to `asyncio.wait_for`: it covers a whole
block, not one awaitable, and it nests correctly.

The GitHub client wraps a *whole* multi-request fetch in one deadline, on top
of each request's own httpx timeout
([github.py](../../src/todo_app/adapters/sources/github.py)):

```python
        try:
            async with asyncio.timeout(self._sync_timeout_s):
                return await self._fetch_all(path, params, since=since, etag=etag)
        except TimeoutError as exc:
            raise UpstreamError(
                f"GitHub sync of {repo_owner}/{repo_name} timed out"
            ) from exc
```

Per-request timeouts alone don't bound the total. Fifty pages at nine seconds
each never trips a ten-second request timeout. "Timeouts at every layer" in
[06-reliability.md](06-reliability.md) lists all of them in this app.

## Async context managers

Write one as a class with `__aenter__` / `__aexit__` (the unit of work, see
[02-errors.md](02-errors.md)), or as a generator with
`@asynccontextmanager`. The FastAPI lifespan uses the generator form
([app.py](../../src/todo_app/entrypoints/api/app.py)):

```python
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        engine = create_engine(settings)
```

```python
        log.info("api_started", env=settings.env)
        try:
            yield
        finally:
            await redis.aclose()
            await engine.dispose()
            celery.close()
            log.info("api_stopped")
```

Everything before `yield` is startup and everything after is shutdown. The
`try/finally` makes shutdown run even if the server stops with an error.
`AsyncGenerator[None]` with a single type argument works since 3.13, because
the send type now defaults to `None`.

## Async generators: streaming without buffering

An upload is streamed: hashed, measured and size-checked *while* it flows to
storage, and never held whole in memory:

```python
async def _chunks(upload: UploadFile) -> AsyncIterator[bytes]:
    while chunk := await upload.read(CHUNK):
        yield chunk
```

```python
    async def counted() -> AsyncIterator[bytes]:
        # An async generator wrapping another: hashes, measures and enforces
        # the size limit while the bytes stream to storage, so the whole file
        # is never held in memory.
        nonlocal size
        async for chunk in chunks:
            size += len(chunk)
            if size > limits.max_bytes:
                raise DocumentTooLargeError(limits.max_bytes)
            hasher.update(chunk)
            if len(head) < HEAD_BYTES:
                head.extend(chunk[: HEAD_BYTES - len(head)])
            yield chunk
```

This is a pipeline of generators: each stage pulls a chunk from the one before
it. An exception raised in `counted` comes out of `storage.save`'s
`async for`, which is how a too-large upload stops the save partway through.

`nonlocal size` is needed because `size += ...` *assigns*, which would
otherwise make `size` a new local variable. `hasher.update` and `head.extend`
only *mutate* objects from the enclosing scope, so they don't need it.

## One event loop per process, and why `asyncio.run()` per task is wrong

Celery tasks are plain synchronous functions. The obvious bridge,
`asyncio.run(service(...))` in every task, breaks on the second task:

```python
Why not ``asyncio.run()`` per task? It creates and closes a new event loop each
time, and pooled async connections (SQLAlchemy, httpx) belong to the loop that
opened them: the second task would get "attached to a different loop" errors.
A long-lived runner keeps one loop, so the pools are reused across tasks.
```

So each worker process keeps one `asyncio.Runner` (3.11+)
([runtime.py](../../src/todo_app/entrypoints/worker/runtime.py)):

```python
    def __post_init__(self) -> None:
        self.runner = asyncio.Runner(loop_factory=_loop_factory)
```

This is a common real-world bug: any code that caches an async client (a DB
pool, an `httpx.AsyncClient`, a Redis client) in a module global, then uses it
from a fresh `asyncio.run()`.

### Contextvars and `copy_context()`

```python
    def run[T](self, coro: Coroutine[Any, Any, T]) -> T:
        """Run a coroutine to completion on this process's event loop.

        ``context=copy_context()`` matters: without it, ``Runner.run`` uses a
        context it copied *once*, on its first run. Every later task would then
        see the first task's contextvars: its job ID in the logs and its trace
        as the parent span. (We create the task ourselves, with a fresh copy.)
        """
        loop = self.runner.get_loop()
        task = loop.create_task(coro, context=contextvars.copy_context())
```

`contextvars` are thread-local storage for async code. Every asyncio task runs
in its own *copy* of the context it was created in, so values set in one
request's task never leak into another's. That is what makes
`structlog.contextvars.bind_contextvars(request_id=...)` safe under
concurrency (see [08-observability.md](08-observability.md)). The bug fixed
here is subtle: `asyncio.Runner` reuses one context across runs, so the fix is
to create the task with a fresh copy each time.

### Cleaning up after something interrupts the loop

```python
        try:
            return loop.run_until_complete(task)
        except BaseException:
            # Something raised *out of the loop* while the task waited on I/O:
            # Celery's soft time limit is a signal, and its exception surfaces
            # wherever the main thread is. The task is still pending, and would
            # resume during the next task's run. Cancel it and let it unwind.
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    loop.run_until_complete(task)
            raise
```

A signal handler's exception is raised in whatever Python frame is running.
If that frame is the event loop's `select()` rather than your coroutine,
`run_until_complete` raises while the task is still alive. Left alone, the task
would wake up in the *next* job's run. Cancelling it, then running the loop
until the cancellation finishes, lets its `finally` blocks and `async with`
exits run.

## Windows: the Proactor loop

```python
def _loop_factory() -> asyncio.AbstractEventLoop:
    # psycopg's async mode doesn't support Windows' default Proactor loop.
    if sys.platform == "win32":
        return asyncio.SelectorEventLoop()
    return asyncio.new_event_loop()
```

On Windows the default loop is `ProactorEventLoop` (IOCP), and some libraries,
psycopg's async mode among them, need the selector loop. The test suite sets
the same thing through anyio's `loop_factory` option in `tests/conftest.py`.

## Concurrency inside one loop: `gather` and `TaskGroup`

The tests fire concurrent requests to prove the database, not Python, settles
races ([test_jobs.py](../../tests/integration/test_jobs.py)):

```python
    results = await asyncio.gather(
        *(submit(uow_factory, storage, publisher) for _ in range(5))
    )
    assert sum(r.created for r in results) == 1
```

`gather` versus `asyncio.TaskGroup` (3.11+), an interview favourite:

- `gather` returns results in order. If one task fails, by default the others
  **keep running** and the first exception comes back to you.
- `TaskGroup` (structured concurrency) cancels the siblings when one fails,
  waits for all of them, and raises an `ExceptionGroup`, which you handle with
  `except*`. Prefer it in production code: no orphaned tasks.

The GitHub client deliberately makes **no** concurrent requests. Keyset
pagination needs the previous page's last timestamp, and GitHub asks clients
not to send concurrent requests. "Make it concurrent" isn't automatically an
improvement.

## Async iteration with retries (tenacity)

```python
        try:
            async for attempt in retrying:
                with attempt:
                    return await self._request_once(path, params, headers)
        except _TransientError as exc:
            raise UpstreamError(
                f"GitHub unavailable after {self._attempts} attempts: {exc}"
            ) from exc
        raise AssertionError("unreachable")  # pragma: no cover
```

tenacity's `AsyncRetrying` is an async iterator of attempts. Each `with
attempt:` records whether that attempt raised. The final `raise
AssertionError("unreachable")` is there for the type checker: without it, the
function seems able to fall off the end and return `None`.

## Takeaways

- Ask of every call: does it block, and does that matter here?
- Blocking work goes to `to_thread`, with a deadline, knowing the thread can't
  be cancelled.
- One event loop per process for anything that pools connections.
- `asyncio.timeout` around whole operations, not just single requests.
- Contextvars give per-task state; copy the context when you create tasks by
  hand.
- `CancelledError` is a `BaseException`: clean up and re-raise.
