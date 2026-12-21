# 4. Architecture patterns in Python

The patterns here (ports and adapters, unit of work, dependency injection, a
composition root) are language-neutral. This chapter is about how they look in
idiomatic Python: lighter than in Java, with protocols and closures doing much
of the work that interfaces and classes do elsewhere.

## Ports and adapters (hexagonal architecture)

```text
entrypoints/ (FastAPI, Celery, Typer)   build adapters, call services
      │
services/      use cases ──depend on──▶ services/ports.py (Protocols)
      │                                        ▲
domain/        dataclasses, errors              │ satisfy structurally
                                                │
adapters/      SQLAlchemy, Celery, httpx, files, Docling
```

The rule from `AGENTS.md`: *services take a `UnitOfWork` and ports, never a
session or a client.* What that buys:

- **Tests without infrastructure.** `FakePublisher`, `MemoryStorage` and
  `FakeIssueSource` in [fakes.py](../../tests/fakes.py) are about forty lines
  in all.
- **Swappable adapters.** "An S3 adapter would implement the same port"
  (from `local.py`) is a real option, not a slogan.
- **Import hygiene.** The API never imports Docling or torch. Services never
  import SQLAlchemy.

The cost: conversion functions, and a little indirection. For a CRUD app with
no background work, it is often too much. Know when to say that in an
interview.

## Unit of Work: one transaction, all the repositories

```python
class UnitOfWork(Protocol):
    """One transaction. Nothing is saved unless ``commit()`` is called.

    Use it as an async context manager::

        async with uow:
            await uow.tasks.add(task)
            await uow.commit()
    """
```

The implementation opens a session on `__aenter__` and builds every
repository on that one session, so writes through `uow.tasks` and `uow.jobs`
share a transaction ([session.py](../../src/todo_app/adapters/db/session.py)):

```python
    async def __aenter__(self) -> Self:
        session = self._session_factory()
        self._session = session
        self.tasks = SqlTaskRepository(session)
        self.documents = SqlDocumentRepository(session)
        self.sources = SqlSourceRepository(session)
        self.jobs = SqlJobRepository(session)
        self.idempotency = SqlIdempotencyRepository(session)
        return self
```

Leaving the block without `commit()` rolls back. **Explicit commit, implicit
rollback** is the safe default: an early `return` or an exception can never
half-save. Look at how `run_attempt` uses it. The results are written, but
committed only if the fenced `succeed` matched:

```python
            async with uow_factory() as uow:
                stats = await complete(uow)
                finished = await uow.jobs.succeed(
                    job.id, attempt=job.attempts, stats=stats
                )
                if finished:
                    await uow.commit()
```

### Factory, not instance, when work spans transactions

Some services take a `UnitOfWork` (one transaction per call: the CRUD
services). Others take a `UnitOfWorkFactory` and open several in turn:
`run_attempt` claims in one transaction, does slow work holding none, then
saves in another. **Never hold a transaction open across slow I/O.** It pins a
pooled connection and holds row locks the whole time.

## Higher-order functions instead of class hierarchies

Two job kinds (parse a document, sync GitHub) share one lifecycle: claim, do
the work under a deadline, save and succeed, or classify the failure and fail.
A Java-style answer is an abstract `JobRunner` base class with hook methods.
Here it is one function that takes the varying part as a callback
([jobs.py](../../src/todo_app/services/jobs.py)):

```python
type Completion = Callable[[UnitOfWork], Awaitable[dict[str, int]]]
"""Writes an attempt's results inside the transaction that marks it succeeded."""

type AttemptBody = Callable[[ImportJob], Awaitable[Completion]]
"""Loads what the job needs and does the work; returns how to save the result."""
```

Each job kind supplies a closure that returns another closure
([sources.py](../../src/todo_app/services/sources.py)):

```python
    async def body(job: ImportJob) -> jobs.Completion:
        assert job.source_id is not None
        async with uow_factory() as uow:
            source = await uow.sources.get_any(job.source_id)
        if source is None:
            raise SourceNotFoundError(job.source_id)
```

```python
        async def complete(uow: UnitOfWork) -> dict[str, int]:
            stats = await uow.tasks.upsert_external(tasks)
            await uow.sources.record_sync(
                source.id, etag=batch.etag, cursor=cursor, synced_at=started
            )
```

```python
    return await jobs.run_attempt(
        uow_factory, job_id, body, policy=policy, redelivered=redelivered
    )
```

Why two levels? `body` does the slow work **outside** any transaction.
`complete` captures its results (`tasks`, `batch`, `cursor`) in the closure,
and the runner calls it **inside** the transaction that marks the job
succeeded. The type aliases document the protocol, and the runner keeps the
lifecycle in one place: claim, fencing, metrics, classification.

Policy, the part that changes per job kind but isn't code, is a frozen
dataclass:

```python
@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptPolicy:
    lease: timedelta
    # The body runs under this deadline (asyncio.timeout). Set it below the
    # task's soft time limit, so the soft limit is only a backstop: a signal
    # that lands while the event loop waits on I/O can't be caught in here.
    time_limit_s: float
    prefix: str  # error codes: "<prefix>_timeout", "<prefix>_error"
    timeout_types: tuple[type[BaseException], ...] = (TimeoutError,)
    record: RecordAttempt | None = None
```

`timeout_types` and `record` are how the Celery-specific pieces
(`SoftTimeLimitExceeded`, the metrics) get in without the service importing
Celery. That is dependency injection with plain arguments.

## Dependency injection in FastAPI

FastAPI's `Depends` builds a provider tree per request. Wrapping it in
`Annotated` aliases keeps route signatures short
([deps.py](../../src/todo_app/entrypoints/api/deps.py)):

```python
ContainerDep = Annotated[Container, Depends(get_container)]
Uow = Annotated[UnitOfWork, Depends(get_uow)]
OwnerId = Annotated[str, Depends(get_owner_id)]
IdempotencyKey = Annotated[str | None, Depends(get_idempotency_key)]
```

```python
@router.get("/jobs/{job_id}", tags=["jobs"])
async def get_job(job_id: UUID, owner_id: OwnerId, uow: Uow) -> JobOut:
    return JobOut.of(await jobs.get_job(uow, owner_id, job_id))
```

The route is three lines: parse, call a service, shape the output. Routes that
grow business logic are the most common FastAPI code smell.

Dependencies can declare their own inputs. `get_owner_id` validates a header
with a regex, and the problem it raises is then a proper 422:

```python
def get_owner_id(
    x_user_id: Annotated[
        str,
        Header(
            min_length=1,
            max_length=64,
            pattern=r"^[A-Za-z0-9._@-]+$",
            description="Stand-in for authentication: the caller's user ID.",
        ),
    ],
) -> str:
    return x_user_id
```

Replace that function with real authentication (verify a JWT, look up the
user), and every route that says `owner_id: OwnerId` is authenticated without
changing a single one.

## The composition root

Somewhere, concrete classes must be built and wired together. Keep that in
**one place per process**, at startup:

- API: `lifespan` in [app.py](../../src/todo_app/entrypoints/api/app.py) builds
  a `Container` and stores it on `app.state`.
- Worker: `Resources.build` in
  [runtime.py](../../src/todo_app/entrypoints/worker/runtime.py).

```python
@dataclass(slots=True, kw_only=True)
class Container:
    """Long-lived objects built once at startup (see ``app.lifespan``)."""

    settings: Settings
    engine: AsyncEngine
    uow_factory: UnitOfWorkFactory
    publisher: JobPublisher
    storage: FileStorage
    redis: Redis
```

The container's fields are typed as **ports**, so tests can swap in fakes
after startup ([integration conftest](../../tests/integration/conftest.py)):

```python
    async with LifespanManager(app):
        app.state.container.publisher = publisher
        app.state.container.storage = storage
        yield app
```

No DI framework is needed. (FastAPI's `app.dependency_overrides` is the other
common way to swap dependencies in tests.)

## The application factory

```python
def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
```

A module-level `app = FastAPI()` means that importing the module builds the
app, reads settings and configures logging. A factory (`uvicorn --factory
...:create_app`) makes importing free of side effects, and lets each test
build an app with its own settings. Flask popularised the pattern; it applies
everywhere.

## Settings: validated once, cached, immutable

```python
@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings, read from the environment on first use."""
    return Settings()
```

- `pydantic-settings` reads `TODO_*` variables, converts and validates them
  (`Field(ge=1)`, `Literal[...]`, `SecretStr`), and fails at startup, not on
  the first request that needs the value.
- `frozen=True` in `model_config` makes the settings immutable.
- `lru_cache` makes the function a lazy singleton. Tests skip it and build
  `Settings(...)` directly.
- `SecretStr` keeps tokens out of reprs and logs. You have to call
  `.get_secret_value()` on purpose.
- Cross-field rules go in a `model_validator` (see
  [06-reliability.md](06-reliability.md)).

## Process-global state, done carefully

Sometimes one-per-process is the right design: a pool, an event loop, a loaded
ML model. Make it explicit and lazy:

```python
_runtime: WorkerRuntime | None = None


def runtime() -> WorkerRuntime:
    """This process's runtime, created on first use (after the fork)."""
    global _runtime  # noqa: PLW0603 (one per process, by design)
    if _runtime is None:
        _runtime = WorkerRuntime(get_settings())
    return _runtime
```

"After the fork" is the important part. Celery's prefork pool forks child
processes from a parent. Sockets, threads and event loops created *before*
`fork()` are copied into the child in a broken state: background threads
don't survive a fork at all. So anything with a socket or a thread is created
lazily, inside the child. That is why OpenTelemetry is set up in the
`worker_process_init` signal. Gunicorn's `--preload` and multiprocessing's
`fork` start method raise the same issue.

## Lazy and optional heavy dependencies

```python
def _build_docling() -> DocumentParser:
    # Imported here: only the parse worker has Docling installed.
    from todo_app.adapters.parsing.docling_parser import DoclingParser  # noqa: PLC0415
```

A function-level import defers the cost, and the dependency: Docling is an
optional extra that only the parse worker image installs. `RoutingParser`
takes the builder as a callable, so Markdown never loads Docling at all:

```python
    def __init__(self, build_default: Callable[[], DocumentParser]) -> None:
        self._build_default = build_default
        self._default: DocumentParser | None = None
        self._plain = PlainTextParser()
```

## Thin entrypoints

Every Celery task has the same shape: get the runtime, call one service, pass
the policy. No logic of its own
([worker/tasks.py](../../src/todo_app/entrypoints/worker/tasks.py)):

```python
def parse_document(self: Task, job_id: str) -> None:
    rt = runtime()
    res = rt.resources
    rt.run(
        documents.parse_document(
```

Messages carry **only the job ID**. All state is read from Postgres, so a
duplicated or stale message can't carry stale data. Interviewers like asking
"what goes in a queue message?", and "an ID and nothing else" is a strong
answer.

## Takeaways

- Protocols for ports, and plain classes that happen to fit them for adapters.
- One transaction per unit of work, committed explicitly, never held across
  slow I/O.
- Callbacks and closures in place of template-method class hierarchies.
- Wire everything in one composition root per process, typed as ports.
- Create sockets, threads and loops lazily, after any fork.
