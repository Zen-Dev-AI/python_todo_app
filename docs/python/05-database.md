# 5. Databases from Python: SQLAlchemy 2, Postgres, Alembic

The ORM is the easy part. The hard part is concurrency: two requests, two
workers or two sweepers touching the same row. The theme of this chapter is
**let the database decide**: single conditional statements and constraints,
not read-then-write in Python.

## SQLAlchemy 2 typed models

[tables.py](../../src/todo_app/adapters/db/tables.py):

```python
class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {  # noqa: RUF012 (SQLAlchemy reads this class attribute)
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
    }
```

```python
class TaskRow(Base):
    __tablename__ = "tasks"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(500))
    description: Mapped[str | None] = mapped_column(Text)
```

- `Mapped[str | None]` makes the column nullable, and `Mapped[str]` makes it
  `NOT NULL`. The type hint is the schema, and the type checker sees it too.
- `type_annotation_map` sets defaults once: every `datetime` is
  `timestamptz`, every `dict[str, Any]` is `JSONB`.
- `naming_convention` gives every constraint a predictable name. Alembic needs
  names to drop or change constraints, and the repository matches on one
  (below).

### Enums as text plus a CHECK constraint

```python
def _in(column: str, values: type[Any]) -> str:
    """SQL for ``column IN (...)`` over an enum's values, for CHECK constraints."""
    quoted = ", ".join(f"'{member.value}'" for member in values)
    return f"{column} IN ({quoted})"
```

Native Postgres `ENUM` types are awkward to change: adding a value needs
`ALTER TYPE`, and removing one is worse. A `CHECK (status IN (...))` is a
constraint swap. Building SQL text with an f-string is safe here only because
the values come from our own enum, never from input.

### Invariants as constraints

```python
        CheckConstraint(
            "(kind = 'document_parse') = (document_id IS NOT NULL)",
            name="document_parse_has_document",
        ),
```

"A parse job has a document, and a sync job doesn't" is enforced by the
database, whatever code path writes the row.

## Conditional UPDATE: the atomic claim

Two workers get the same message. Only one may run the job
([repositories.py](../../src/todo_app/adapters/db/repositories.py)):

```python
        row = await self._session.scalar(
            update(ImportJobRow)
            .where(
                ImportJobRow.id == job_id,
                ImportJobRow.attempts < ImportJobRow.max_attempts,
                or_(
                    ImportJobRow.status == JobStatus.QUEUED.value,
```

```python
            .values(
                status=JobStatus.RUNNING.value,
                attempts=ImportJobRow.attempts + 1,
                lease_expires_at=lease_until,
                started_at=func.now(),
                updated_at=func.now(),
            )
            .returning(ImportJobRow)
        )
        return _job(row) if row else None
```

**The WHERE clause is the lock.** Postgres row-locks the row for the UPDATE.
The second worker's UPDATE waits, then re-checks the WHERE against the new row
(now `running`), matches nothing, and returns no row. There is no `SELECT`,
then `if`, then `UPDATE` race, because there is no gap between the check and
the write.

`RETURNING` gives back the updated row in the same round trip.
`attempts + 1` is computed by the database, so the increment can't be lost.

The broken version, which candidates often write in interviews:

```python
# illustration: the race this code avoids
job = await session.get(ImportJobRow, job_id)
if job.status == "queued":          # both workers see "queued"
    job.status = "running"          # both write "running"
    await session.commit()          # both run the job
```

## Optimistic locking with a version column

```python
    async def update(self, task: Task, *, expected_version: int) -> bool:
        result = await self._session.execute(
            update(TaskRow)
            .where(
                TaskRow.owner_id == task.owner_id,
                TaskRow.id == task.id,
                TaskRow.version == expected_version,
            )
```

```python
        return _affected(result) == 1
```

The API exposes the version as an `ETag`. A client sends `If-Match: "3"`. If
someone else saved version 4 first, the update matches zero rows and the API
answers `412 Precondition Failed`. Optimistic locking takes no lock while the
user is editing; it detects the conflict at write time instead. Use it when
conflicts are rare. Use pessimistic locking (`SELECT ... FOR UPDATE`) when
they are common and retrying is expensive.

The service checks the version first only to give a clear error early. The
comment says which check is the real one:

```python
        # The read above can race with another writer; the conditional UPDATE
        # (WHERE version = expected) is what actually guarantees no lost update.
```

## Fencing: "only if this attempt still owns the job"

```python
    def _running(self, job_id: UUID, attempt: int | None) -> list[Any]:
        """WHERE for "this attempt still owns the job"."""
        where = [
            ImportJobRow.id == job_id,
            ImportJobRow.status == JobStatus.RUNNING.value,
        ]
        if attempt is not None:
            where.append(ImportJobRow.attempts == attempt)
        return where
```

The attempt number acts as a **fencing token**. A slow worker whose lease ran
out, while another worker retried the job, can't overwrite the newer attempt's
result, because its `attempts = 1` no longer matches the row's `attempts = 2`.
Leases alone aren't enough: a paused process (a GC pause, a VM migration)
wakes up still believing it holds the lease. Martin Kleppmann's "How to do
distributed locking" is the classic write-up.

## Deciding in SQL with `CASE`

```python
        # One statement decides "retry later or dead" from the row itself, so
        # a worker, the sweeper and a redelivery can't disagree about the
        # attempt count. CASE evaluates against the row before the update.
        retry = and_(
            literal(retryable), ImportJobRow.attempts < ImportJobRow.max_attempts
        )
        when = available_at if available_at is not None else func.now()
```

```python
                status=case(
                    (retry, JobStatus.PENDING.value), else_=JobStatus.DEAD.value
                ),
```

Python could read `attempts` and decide, but then three different callers
would each read a value that might be stale. Pushing the decision into the
statement makes it atomic. `literal(retryable)` binds a Python `bool` as a SQL
parameter, so it can be combined with column expressions.

## Upserts: `INSERT ... ON CONFLICT`

Imports must be safe to run twice. Each imported task has an `external_key`,
and a unique index on `(owner_id, source, external_key)` turns "insert again"
into "update":

```python
        stmt = stmt.on_conflict_do_update(
            index_elements=["owner_id", "source", "external_key"],
            index_where=TaskRow.external_key.is_not(None),
```

```python
            # Only touch rows whose content changed, so a re-sync doesn't bump
            # every version.
            where=changed,
        ).returning(
            # A Postgres trick: xmax is 0 for a freshly inserted row version.
            literal_column("(xmax = 0)").label("inserted")
        )
```

- `index_where` matches the **partial** unique index, which covers only rows
  that have an external key.
- `IS DISTINCT FROM` (`is_distinct_from`) is the null-safe `!=`: `NULL !=
  'x'` is `NULL`, not true.
- `where=changed` skips rows that didn't change, so an unchanged re-sync
  writes nothing. It also means `RETURNING` leaves those rows out, which is how
  "unchanged" gets counted.
- `xmax = 0` tells inserted rows from updated ones in a single statement. It
  is a Postgres internal, so the comment is there for whoever reads it next.

Gotcha: Postgres refuses an upsert batch that hits the same row twice ("ON
CONFLICT DO UPDATE command cannot affect row a second time"). That is why
`latest_by_id` deduplicates issues before the upsert.

`on_conflict_do_nothing(...).returning(id)` is the "insert if absent, tell me
whether I inserted" variant, used for deduplicating documents by SHA-256.

## Work queues in SQL: `FOR UPDATE SKIP LOCKED`

```python
            .order_by(ImportJobRow.available_at)
            .limit(1)
            # Several sweepers can run without publishing the same job twice:
            # each locks its own row and skips rows another has locked.
            .with_for_update(skip_locked=True)
```

`FOR UPDATE` locks the selected rows until commit. `SKIP LOCKED` makes a
second sweeper skip those rows instead of waiting for them, so N sweepers
split the work rather than queueing behind each other. This pattern is how
Postgres-backed queues such as Procrastinate, Oban and graphile-worker work.

Why `limit(1)`? The sweeper publishes to the broker while it holds the lock, so
the lock lasts as long as that I/O. With 100 rows in one transaction, a worker
that received the first message waited for all 100 publishes. One row per
transaction costs more commits and keeps each lock to milliseconds.

## Savepoints: an expected failure without losing the transaction

```python
    async def add(self, source: Source) -> None:
        try:
            # A savepoint, so a duplicate doesn't abort the whole transaction.
            async with self._session.begin_nested():
```

In Postgres, any error inside a transaction aborts the whole transaction:
every later statement fails with "current transaction is aborted".
`begin_nested()` opens a `SAVEPOINT`, so an `IntegrityError` rolls back only
to that point and the caller can carry on.

Matching on the constraint *name* says which rule was broken:

```python
        except IntegrityError as exc:
            constraint = _constraint_name(exc)
            if job.source_id and constraint == "uq_import_jobs_active_source_id":
                raise SyncAlreadyActiveError(job.source_id) from exc
            if job.document_id and constraint == "uq_import_jobs_active_document_id":
                raise ParseAlreadyActiveError(job.document_id) from exc
            raise
```

The bare `raise` at the end re-raises the original for any other violation.
Never turn an *unknown* integrity error into a specific domain error.

## Partial unique indexes enforce business rules

```python
        Index(
            "uq_import_jobs_active_source_id",
            "source_id",
            unique=True,
            postgresql_where=text(f"source_id IS NOT NULL AND {ACTIVE}"),
        ),
```

"At most one *active* sync per source" can't be a plain unique constraint,
because finished jobs pile up. A partial unique index covers only the rows in
the `WHERE`. Two schedulers, or a double click, can't start two syncs, and the
application needs no locks at all. Small partial indexes on hot sets
(`status = 'pending'`) also keep the sweeper's queries fast as the table
grows.

## Keyset pagination and the limit + 1 trick

```python
        if after is not None:
            # Keyset ("cursor") pagination: one index seek, whatever the page.
            query = query.where(TaskRow.id < after)
        query = query.order_by(TaskRow.id.desc()).limit(limit)
```

```python
        # Fetch one extra row to know whether there is a next page without a
        # separate COUNT query.
        rows = await uow.tasks.page(owner_id, filters, limit=limit + 1, after=after)
    has_more = len(rows) > limit
```

`OFFSET 10000` makes the database read and throw away 10,000 rows, and rows
shift between pages under concurrent inserts. A keyset (`WHERE id < last_seen
ORDER BY id DESC`) is one index seek and is stable under inserts. The cursor
given to clients is opaque (base64 of the UUID bytes in `schemas.py`), so the
key can change later without breaking them.

## Engine and session settings that matter in production

```python
    return create_async_engine(
        settings.database_url,
        pool_size=pool_size or settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_s,
        pool_pre_ping=True,  # survive Postgres restarts: test a connection before use
        pool_recycle=1800,
        connect_args={
            "options": f"-c statement_timeout={settings.db_statement_timeout_ms}",
            "connect_timeout": 5,
            "application_name": settings.service_name,
        },
    )
```

| Setting | Why |
| --- | --- |
| `pool_size` + `max_overflow` | Caps the connections each process may hold. Multiply by the number of processes and compare with Postgres's `max_connections` (see the connection-budget postmortem). |
| `pool_timeout` | When every connection is busy, fail fast (here a 503) instead of queueing without limit. |
| `pool_pre_ping` | Checks a connection before handing it out, so a Postgres restart doesn't fail the next request. |
| `statement_timeout` | The server kills runaway queries. A client-side timeout alone leaves the query running. |
| `application_name` | `pg_stat_activity` shows which service holds which connection. |

```python
def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    # expire_on_commit=False: objects stay readable after commit, without a
    # surprise lazy reload (which can't happen implicitly under asyncio).
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
```

With asyncio, accessing an expired attribute raises `MissingGreenlet` instead
of lazily loading it. That is one of the most common async SQLAlchemy errors.
This codebase sidesteps it by converting rows to dataclasses at once.

## Migrations (Alembic)

### Index creation without a write lock

```python
def upgrade() -> None:
    # CONCURRENTLY: no write lock on import_jobs (see 7738d27283c6).
    with op.get_context().autocommit_block():
        op.create_index(
            "uq_import_jobs_active_document_id",
            "import_jobs",
            ["document_id"],
            unique=True,
```

A plain `CREATE INDEX` blocks writes to the table until it finishes, which is
an outage on a big table. `CONCURRENTLY` doesn't, but it can't run inside a
transaction, hence `autocommit_block()`. `if_not_exists=True` makes a retry
safe after a half-finished run.

### Concurrent migrators take turns

```python
        # Several app replicas may start at once: an advisory lock makes
        # concurrent `migrate` runs take turns. Session-level (not _xact_), so
        # it is still held when a migration commits early to run
        # CREATE INDEX CONCURRENTLY in an autocommit block.
        connection.exec_driver_sql("SELECT pg_advisory_lock(72061)")
```

### A test that catches drift

```python
def test_models_match_migrations(migrated: str) -> None:
    engine = create_engine(migrated)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert diff == [], (
        f"models and migrations differ; run alembic revision --autogenerate: {diff}"
    )
```

Apply every migration to a real database, then compare it with the models.
If anyone changes a model without writing a migration, CI fails. It costs
little and catches a whole class of production incidents.

## Interview checklist

- Why is "SELECT, check, UPDATE" racy, and what are the alternatives? A
  conditional UPDATE, `SELECT FOR UPDATE`, a unique constraint, or
  serializable isolation.
- Optimistic versus pessimistic locking: when to use each.
- What `SKIP LOCKED` is for.
- Why `OFFSET` pagination degrades, and how keyset pagination works.
- How do you size a connection pool across many processes?
- How do you add an index to a large, busy table safely?
- What does "current transaction is aborted" mean, and how do savepoints help?
