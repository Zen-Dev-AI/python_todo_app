# `adapters/db/`

Postgres, through SQLAlchemy 2. The theme of this folder: when two processes touch the same row, **the database decides**, in one statement. Nothing is read, checked in Python and then written.

## Files

| File              | What it holds                                                                 |
| ----------------- | ----------------------------------------------------------------------------- |
| `tables.py`       | Tables, constraints and indexes                                               |
| `repositories.py` | One repository per kind of entity: the SQL, and rows turned into dataclasses  |
| `session.py`      | The connection pool, and `SqlUnitOfWork`: one transaction                     |
| [`migrations/`](../../../../migrations) | Alembic migrations, at the root of the repo             |

## Data flow

```text
async with uow_factory() as uow:   open a session, build every repository on it
    uow.jobs.claim(...)            UPDATE ... RETURNING ─► row ─► ImportJob
    await uow.commit()             the only way anything is saved
                                   leaving without it rolls back
```

## Key code

### The WHERE clause is the lock

From `repositories.py`:

```python
                ImportJobRow.id == job_id,
                ImportJobRow.attempts < ImportJobRow.max_attempts,
                or_(
                    ImportJobRow.status == JobStatus.QUEUED.value,
# ...
            .values(
                status=JobStatus.RUNNING.value,
                attempts=ImportJobRow.attempts + 1,
                lease_expires_at=lease_until,
```

Two workers get the same message, and both run this UPDATE. The second waits for the first, checks the WHERE again on the changed row, and matches nothing. There's no moment between checking and writing for anyone to slip into.

### Fencing off a slow attempt

From `repositories.py`:

```python
        where = [
            ImportJobRow.id == job_id,
            ImportJobRow.status == JobStatus.RUNNING.value,
        ]
        if attempt is not None:
            where.append(ImportJobRow.attempts == attempt)
```

A worker can freeze, lose its lease and wake up believing the job is still its own. Its attempt number no longer matches the row, so its result is dropped.

### Upserts that skip unchanged rows

From `repositories.py`:

```python
            where=changed,
        ).returning(
            # A Postgres trick: xmax is 0 for a freshly inserted row version.
            literal_column("(xmax = 0)").label("inserted")
        )
```

Importing the same thing twice updates instead of duplicating. `changed` compares columns with `IS DISTINCT FROM`, because `NULL != 'x'` is `NULL`, not true. Rows it filters out aren't returned, which is how "unchanged" is counted.

### One sweeper per row

From `repositories.py`:

```python
            .limit(1)
            # Several sweepers can run without publishing the same job twice:
            # each locks its own row and skips rows another has locked.
            .with_for_update(skip_locked=True)
```

One row per transaction, because the lock is held while the message is sent. With a hundred, a worker would wait for all of them before it could claim the first.

### Rules that live in the schema

From `tables.py`:

```python
        Index(
            "uq_import_jobs_active_source_id",
            "source_id",
            unique=True,
            postgresql_where=text(f"source_id IS NOT NULL AND {ACTIVE}"),
        ),
```

"At most one active sync per source" can't be a plain unique constraint, since finished jobs pile up. A partial index covers only the active ones.

### An expected error inside a transaction

From `repositories.py`:

```python
            # A savepoint, so a duplicate doesn't abort the whole transaction.
            async with self._session.begin_nested():
```

After any error, Postgres refuses every later statement in the transaction. A savepoint limits the damage to the one insert.

### A database that's down

From `session.py`:

```python
        if isinstance(exc, (PoolTimeoutError, OperationalError)):
            raise DependencyUnavailableError("database unavailable") from exc
```

`__aexit__` sees whatever is leaving the block. Translating here covers every use case at once, and the API answers 503 instead of 500.

### Indexes without blocking writes

From `migrations/versions/20261221_3f9c2a1d7b4e_one_active_parse_per_document.py`:

```python
    with op.get_context().autocommit_block():
        op.create_index(
# ...
            postgresql_concurrently=True,
            if_not_exists=True,
```

A plain `CREATE INDEX` blocks writes until it's done. `CONCURRENTLY` doesn't, but can't run in a transaction. `if_not_exists` lets a failed run be repeated, but look first: a build that failed can leave an invalid index with that name.

## Not obvious from the code

- **Retry or dead is decided in SQL.** `fail_attempt` uses `CASE` on the row's own attempt count, so a worker and the sweeper can't disagree.
- **The type hint is the schema.** `Mapped[str | None]` makes a nullable column, `Mapped[str]` a `NOT NULL` one.
- **Constraints have predictable names** (`NAMING_CONVENTION`). Migrations need them, and `SqlJobRepository.add` reads the name to tell which rule was broken. Unknown violations are raised again as they are.
- **Every pool counts.** Pool size times processes must stay under Postgres's `max_connections`; see [the postmortem](../../../../docs/postmortems/2026-12-db-connection-budget.md).
- **`expire_on_commit=False`** because reloading an attribute lazily fails under asyncio. Rows become dataclasses straight away.
- **`count_by_status` returns zeros.** A gauge that isn't set keeps its last value, so an empty status would look full forever.
- **Migrators take turns** through an advisory lock in `migrations/env.py`, held by the session because concurrent index builds commit early.

## Try it

In `_running`, delete the `if attempt is not None:` line and the one under it. Which guarantee is gone, and do the other job tests notice? (Needs Docker.)

```sh
uv run pytest -q tests/integration/test_jobs.py
```

Only `test_a_stale_attempt_cannot_finish_the_job` fails. Everything else works without fencing, which is why it's so easy to leave out.

## Related

- [Databases](../../../../concepts/databases.md): the ideas. [Design, section 4](../../../../docs/design.md#4-data-model): the data model.
