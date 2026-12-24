# `domain/`

The business data and the ways it can go wrong. Plain Python: nothing here imports FastAPI, SQLAlchemy, Pydantic or Celery, so the rules can be read and tested on their own.

## Files

| File        | What it holds                                                                       |
| ----------- | ----------------------------------------------------------------------------------- |
| `models.py` | `Task`, `Document`, `Source`, `ImportJob` and their enums                           |
| `errors.py` | `DomainError` and its subclasses: a stable `code` and a retry policy for each       |

## Data flow

```text
JSON ─► schemas.py ─► Task (here) ─► repositories.py ─► tables.py ─► Postgres

DomainError ─► api/errors.py: an HTTP status        (code ─► problem "type")
            └► services/jobs.py: retry, or give up  (code ─► job.error_code)
```

## Key code

### Entities that can't change under you

From `models.py`:

```python
@dataclass(frozen=True, slots=True, kw_only=True)
class Task:
    id: UUID = field(default_factory=new_id)
    owner_id: str
```

| Flag           | What it does                                                                                               |
| -------------- | ---------------------------------------------------------------------------------------------------------- |
| `frozen=True`  | Assigning to a field raises. A task passed to a function can't be changed behind your back.                |
| `slots=True`   | No `__dict__`: less memory, and a typo like `task.titel = "x"` raises instead of adding an attribute.      |
| `kw_only=True` | Fields are passed by name. It also allows `id`, which has a default, to come before `owner_id`.            |

`default_factory` matters: a plain `= new_id()` would run once, when the class is defined, and give every task the same ID.

From `models.py`:

```python
    def with_changes(self, **changes: Any) -> Self:
        """Return a copy with ``changes`` applied, a bumped version and timestamp."""
        return dataclasses.replace(
            self, **changes, version=self.version + 1, updated_at=utcnow()
        )
```

To change a frozen object, build a new one. Because every change goes through here, none can forget to raise the version, which [optimistic locking](../../../concepts/databases.md#optimistic-locking) depends on.

### IDs that sort by time

From `models.py`:

```python
    Time ordering keeps B-tree inserts at the end of the index, and lets us
    paginate by ID alone.
    """
    return uuid.uuid7()
```

A UUIDv7 starts with a timestamp, so `ORDER BY id DESC` means "newest first". It still can't be guessed, and any process can make one without asking the database.

### Errors that carry their own policy

From `errors.py`:

```python
    code: ClassVar[str] = "domain_error"
    retryable: ClassVar[bool] = False

    @property
    def retry_at(self) -> datetime | None:
        """The earliest time a retry makes sense; ``None`` means "use backoff"."""
        return None
```

The job runner asks the error whether to retry; it has no list of error types. A new error only sets its own values. `ClassVar` says these belong to the class, not to each instance.

From `errors.py`:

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

This one knows exactly when a retry makes sense, so it overrides `retry_at`, and the job waits for GitHub's reset time instead of guessing.

## Not obvious from the code

- **Enum members are strings.** `JobStatus.DEAD == "dead"` is true, so a `StrEnum` goes into JSON and SQL as it is. Between members, compare with `is`: each exists only once.
- **Enums drive other code.** Loops, dictionaries and the database's CHECK constraints are built from them, so a new member reaches all of those (the constraint still needs a migration).
- **`frozen` isn't deep.** `ImportJob.stats` is a dict and can still be changed. That also makes an `ImportJob` unhashable, while a `Task` can go in a set.
- **Context is stored on the error, not only in its text.** `error.limit_bytes` can be used by code and tests; a number inside a message can't.
- **`!r` in messages is on purpose.** `f"{key!r}"` puts quotes around user input and shows hidden characters.
- **Not found and not yours are the same error.** Telling them apart would reveal that someone else's ID exists.
- **Times always have a zone.** `datetime.utcnow()` returns one without, and comparing the two kinds raises. Ruff's `DTZ` rules catch it.

## Try it

In `errors.py`, set `retryable` to `True` on `UpstreamRejectedError`. Which responses from GitHub does that affect, and is there a second error class you didn't touch that changes too?

```sh
uv run pytest -q tests/unit/test_github.py
```

Two cases of `test_client_errors_are_not_retryable` fail: 401, and also 404, because `UpstreamNotFoundError` inherits the policy.

## Related

- [Types and data](../../../concepts/types-and-data.md) and [errors](../../../concepts/errors.md): the ideas.
- [`services/`](../services/README.md#deciding-what-a-failure-means) uses the retry policy; [`entrypoints/api/`](../entrypoints/api/README.md#one-shape-for-every-error) maps errors to statuses.
