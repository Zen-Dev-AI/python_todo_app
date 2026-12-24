# `tests/`

Fast tests with fakes, and slower ones against a real Postgres, Redis and S3 server. The rule for choosing: fake what has a port, and use the real thing where the guarantee lives in someone else's software.

## Files

| Path                      | What it holds                                                                     |
| ------------------------- | --------------------------------------------------------------------------------- |
| `fakes.py`                | In-memory versions of the ports: broker, storage, GitHub, parser                  |
| `conftest.py`             | Fixtures for every test; marks the integration tests                              |
| `unit/`                   | No Docker. Finishes in seconds.                                                   |
| `integration/conftest.py` | Containers, migrations, a clean database for each test, the app and a client      |
| `integration/`            | Jobs, sync, storage, the API and the Celery tasks, on real services               |

The tests of the extraction library live with it, in `packages/action_items/tests`.

## Data flow

```text
once per run:   start containers ─► run the real migrations
each test:      truncate the tables ─► app or services, with fakes for the broker ─► assert
```

## Key code

### Strict by default

From `pyproject.toml`:

```toml
addopts = ["-ra", "--strict-markers", "--strict-config"]
# ...
filterwarnings = ["error", "ignore::DeprecationWarning:celery.*", "ignore::DeprecationWarning:kombu.*"]
```

A misspelt marker is an error, not a test that quietly never runs. Every warning fails the test, forgotten `await`s included; libraries we can't fix are listed one by one.

### A fake can fail on request

From `fakes.py`:

```python
    published: list[ImportJob] = field(default_factory=list)
    down: bool = False

    async def publish(self, job: ImportJob) -> None:
        if self.down:
            raise DependencyUnavailableError("broker unavailable: fake outage")
        self.published.append(job)
```

A fake is a small working version of the port, so tests check outcomes ("the job is still pending"), not calls. `down = True` is an outage; clearing `published` loses messages.

### A real database, cleaned for each test

From `integration/conftest.py`:

```python
@pytest.fixture(scope="session")
def migrated(postgres_url: str) -> str:
    command.upgrade(alembic_config(postgres_url), "head")
    return postgres_url
```

The slow part happens once, and tests the migrations too. Tables are truncated between tests. Rolling back a transaction would be faster, but doesn't work for code that commits, as this does.

### A real race

From `integration/test_jobs.py`:

```python
    claims = await asyncio.gather(
        *(jobs.claim(uow_factory, result.job.id, lease=LEASE) for _ in range(8))
    )

    winners = [c for c in claims if c is not None]
    assert len(winners) == 1
```

Each claim has its own connection, so they compete inside Postgres, where the guarantee is.

### A chosen time

From `integration/test_jobs.py`:

```python
    with time_machine.travel(datetime(2026, 12, 14, tzinfo=UTC), tick=False):
```

This changes Python's clock, not the database's. Passing the time in also works, and needs no patching: `sweep(now=...)`.

### A rule instead of examples

From `unit/test_api_pieces.py`:

```python
@given(st.uuids())
def test_cursor_round_trips(value: UUID) -> None:
    cursor = encode_cursor(value)
    assert cursor is not None
    assert "=" not in cursor  # URL-safe, no padding
    assert decode_cursor(cursor) == value
```

Hypothesis invents the inputs and shrinks a failing one to the simplest case.

### The schema can't drift

From `integration/test_migrations.py`:

```python
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert diff == [], (
```

Change a table in `tables.py` without a migration, and this fails.

## Not obvious from the code

- **Integration tests are marked by folder** (`pytest_collection_modifyitems`), so nobody can forget the marker.
- **HTTP is tested without a server.** `ASGITransport` calls the app directly. It skips startup and shutdown, which is why `LifespanManager` is there.
- **GitHub is faked twice.** `respx` answers single requests, to check exactly what was sent. `tools/fake_github` is a small server with real paging.
- **`monkeypatch.setattr(github, "MAX_REQUESTS", 3)`** patches the module that uses the name. A copy imported elsewhere wouldn't change.
- **`(record,) = flat.records`** fails unless there is exactly one.
- **The worker tests aren't async.** The worker runs its own event loop, and can't do that inside another.
- **Both storage backends share one test file,** so they can't slowly start to differ.
- **Request bodies can be generated.** `TaskCreateFactory` (polyfactory) builds valid ones from the Pydantic model.
- **Coverage counts branches,** so an `if` that is never false shows up. The minimum stops it from sliding; it doesn't prove the tests are good.

## Try it

In `fakes.py`, rename `FakePublisher.queue_depth` to `depth`. No test has run yet: who notices?

```sh
uv run ty check
```

The type checker does, everywhere the fake is passed as a `JobPublisher`. A `Mock()` would have accepted anything.

## Related

- [Testing](../concepts/testing.md): the ideas. [`scripts/`](../scripts/README.md): how the checks are run.
