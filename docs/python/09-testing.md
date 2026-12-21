# 9. Testing

Professional Python test suites are fast where they can be and real where it
matters: fakes for the ports, a real Postgres for SQL, and controlled clocks
and networks. This repo has 176 tests at 95% branch coverage. These are the
techniques it uses.

## pytest configuration that catches mistakes

[pyproject.toml](../../pyproject.toml):

```toml
[tool.pytest]
minversion = "9.0"
testpaths = ["tests", "packages/action_items/tests"]
addopts = ["-ra", "--strict-markers", "--strict-config"]
markers = [
    "integration: needs Docker (Postgres / Redis via testcontainers)",
    "docling: needs the `parsing` extra installed",
]
filterwarnings = ["error", "ignore::DeprecationWarning:celery.*", "ignore::DeprecationWarning:kombu.*"]
```

- `--strict-markers`: a mistyped `@pytest.mark.intergration` is an error, not
  a marker that silently selects nothing.
- `filterwarnings = ["error"]`: every warning fails the test, including
  deprecations in your own code and unawaited coroutines. Exceptions are
  listed one by one, for libraries you can't fix.
- `-ra`: a summary of skipped and failed tests at the end.

Marking tests by directory, so `-m "not integration"` runs only the fast suite
without a decorator on every test ([conftest.py](../../tests/conftest.py)):

```python
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark everything under tests/integration, so `-m "not integration"` skips it."""
    for item in items:
        if "integration" in item.path.parts:
            item.add_marker(pytest.mark.integration)
```

## Fakes over mocks

```python
@dataclass
class FakePublisher:
    """A broker whose queues are ``published``: clear it to "lose" messages."""

    published: list[ImportJob] = field(default_factory=list)
    down: bool = False

    async def publish(self, job: ImportJob) -> None:
        if self.down:
            raise DependencyUnavailableError("broker unavailable: fake outage")
        self.published.append(job)
```

A **fake** is a small, working implementation of a port. A **mock**
(`unittest.mock`) records calls and returns canned values. The difference:

- Tests with fakes assert **outcomes** ("the job ends up pending"). Mock-heavy
  tests assert **interactions** ("`publish` was called once with these
  arguments"), so they break whenever the implementation is refactored.
- Fakes satisfy the `Protocol`, so the type checker keeps them in step with
  the real adapter. A `Mock()` accepts any call at all.
- Fakes can simulate failure modes: `down = True` is an outage, clearing
  `published` loses messages.

Use `unittest.mock` (with `autospec=True`) for things that are hard to fake,
such as checking that a specific call happened. It is a tool, not the default.

## Real infrastructure with testcontainers

Mocking SQL proves nothing about `ON CONFLICT`, `SKIP LOCKED` or a partial
unique index. Integration tests get a real, disposable Postgres
([integration/conftest.py](../../tests/integration/conftest.py)):

```python
@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    with PostgresContainer(
        "postgres:18", username="todo", password="todo", dbname="todo", driver="psycopg"
    ) as pg:
        yield pg.get_connection_url()
```

```python
@pytest.fixture(scope="session")
def migrated(postgres_url: str) -> str:
    command.upgrade(alembic_config(postgres_url), "head")
    return postgres_url
```

- **Session scope** for the expensive part: one container per test run.
- **The real migrations** build the schema, so every run tests them too.
- **Per-test isolation** by truncating tables, which is fast and resets
  everything:

```python
@pytest.fixture
def clean_db(migrated: str) -> None:
    engine = create_engine(migrated)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {TABLES} CASCADE"))
    engine.dispose()
```

The other common strategy wraps each test in a transaction and rolls it back.
That is faster, but it breaks for code that commits itself or opens several
connections, as this code does.

### Fixture composition

Fixtures depend on fixtures, and pytest resolves the graph: `client` needs
`app`, which needs `settings`, `clean_db`, `publisher` and `storage`. A
fixture that `yield`s gets teardown for free:

```python
@pytest.fixture
async def engine(settings: Settings, clean_db: None) -> AsyncIterator[AsyncEngine]:
    engine = create_async(settings)
    yield engine
    await engine.dispose()
```

## Async tests with anyio

```python
@pytest.fixture(scope="session")
def anyio_backend() -> tuple[str, dict[str, object]]:
    options: dict[str, object] = {}
    if sys.platform == "win32":
        options["loop_factory"] = asyncio.SelectorEventLoop
    return "asyncio", options
```

```python
pytestmark = pytest.mark.anyio
```

anyio's pytest plugin ships with anyio, so there is no separate
`pytest-asyncio` to configure. A module-level `pytestmark` marks every test in
the file.

## Testing races for real

The atomic claim and the unique indexes exist to survive concurrency, so the
tests create it:

```python
    results = await asyncio.gather(
        *(submit(uow_factory, storage, publisher) for _ in range(5))
    )
    assert sum(r.created for r in results) == 1
    assert len({r.document.id for r in results}) == 1
```

Five concurrent uploads of the same file must produce exactly one document.
Each coroutine gets its own pooled connection, so the race happens in
Postgres. That is where the guarantee lives.

## Controlling time: `time_machine`

```python
async def test_retry_delay_grows_with_jitter() -> None:
    with time_machine.travel(datetime(2026, 12, 14, tzinfo=UTC), tick=False):
```

`time_machine` patches the clock at the C level: `datetime.now()`,
`time.time()` and friends. It is faster and more thorough than `freezegun`.
`tick=False` freezes time. Without it, time starts at the given moment and
keeps moving. To jump past a schedule:

```python
    with time_machine.travel(datetime.now(UTC) + timedelta(minutes=16)):
```

Another option is to **inject the clock**, which needs no patching at all.
`run_sync` takes `clock: Callable[[], datetime] = utcnow`.

## Controlling the network: `respx`

```python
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
```

respx intercepts httpx at the transport. The real client code runs, headers
and query parameters included, but nothing touches the network. Assert on the
**request** too: that the token was sent, and that the `since` parameter is
right.

For behaviour that a canned response can't show (pagination, `Link` headers,
`since` filtering), there is a whole fake GitHub, written in FastAPI and
mounted in process ([test_fake_github_sync.py](../../tests/unit/test_fake_github_sync.py)):

```python
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fake.app), base_url="http://fake"
    ) as client:
```

The same fake serves the Compose stack, the load tests and the chaos tests.

## Property-based testing with Hypothesis

```python
@given(st.uuids())
def test_cursor_round_trips(value: UUID) -> None:
    cursor = encode_cursor(value)
    assert cursor is not None
    assert "=" not in cursor  # URL-safe, no padding
    assert decode_cursor(cursor) == value
```

Instead of picking examples, state a **property**, here "decode inverts
encode", and let Hypothesis generate hundreds of inputs and shrink any failure
to a minimal one. Round-trips (serialise/parse, encode/decode) are the
easiest properties to start with.

## Generated valid input: polyfactory

```python
class TaskCreateFactory(ModelFactory[TaskCreate]):
    """polyfactory builds valid TaskCreate bodies from the model's own types."""

    due_at = None
```

polyfactory reads a Pydantic model's types and constraints and builds valid
instances, so a test states only the fields it cares about.

## Parametrize for tables of cases

```python
@pytest.mark.parametrize(("header", "version"), [('"3"', 3), ('W/"12"', 12), ("7", 7)])
def test_if_match(header: str, version: int) -> None:
    assert parse_if_match(header) == version
```

Each case is reported as its own test, with an ID built from its parameters.
Parametrize can also choose *how* a failure is triggered:

```python
@pytest.mark.parametrize("how", ["soft_time_limit", "deadline"])
async def test_a_sync_timeout_is_recorded_as_timeout(
```

## `monkeypatch` for environment and module constants

```python
def test_settings_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TODO_DB_POOL_SIZE", "9")
    monkeypatch.setenv("TODO_GITHUB_TOKEN", "secret")
```

```python
    monkeypatch.setattr(github, "MAX_REQUESTS", 3)
```

`monkeypatch` undoes every change when the test ends. Patch the attribute on
the module that **uses** it (`github.MAX_REQUESTS`). That works here because
the code reads the module global when it runs; a value imported with `from
github import MAX_REQUESTS` would have been copied at import time.

## Testing logs

```python
class Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
```

```python
    (record,) = flat.records
```

`(record,) = ...` unpacks *exactly one* item and fails if there are zero or
two. It is a precise assertion and a handy idiom. pytest's built-in `caplog`
fixture works for plain stdlib logging; structlog also ships
`structlog.testing.capture_logs()`.

## Testing that the schema matches the models

`test_models_match_migrations` (see [05-database.md](05-database.md)) applies
every migration and diffs the result against the SQLAlchemy models. A related
test runs upgrade, downgrade, then upgrade again, which proves the downgrades
work.

## Proving a test can fail

A test that passes whatever the code does is worse than no test, because it
gives false confidence. When this repo fixed review findings, every fix was
*broken on purpose* to watch its test fail, then restored. The cheap version
to do every time: write the test, see it fail against the old code, then make
it pass. Mutation testing tools (mutmut, cosmic-ray) automate the same idea.

## Doctests for library examples

```python
"""Extract action items from meeting notes and other plain text or Markdown.

>>> from datetime import date
>>> [item.title for item in extract("- [ ] Send the deck to Dana", reference=date(2026, 12, 14))]
['Send the deck to Dana']
"""
```

An example in a docstring can be run as a test (`pytest --doctest-modules`,
or `python -m doctest`), so it can't go out of date without someone noticing.
`check.py` doesn't pass that flag yet, so today this example is run only by
hand.

## Coverage, with branches

```toml
[tool.coverage.run]
branch = true
source = ["todo_app", "action_items"]
```

`branch = true` counts both sides of every `if`. Line coverage marks
`if x: y` as covered even when `x` is never false. The floor (`fail_under =
85`) stops coverage sliding; it doesn't prove the tests are good.

## Interview checklist

- Fakes versus mocks versus stubs. When does mocking hurt?
- How do you test code that uses the database? Containers, with isolation by
  truncation or by rolled-back transactions.
- How do you test time-dependent code? Inject a clock, or patch it.
- What is property-based testing, and what is a good first property?
- How do you test a race condition?
- What does branch coverage catch that line coverage misses?
