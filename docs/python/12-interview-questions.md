# 12. Interview questions, answered from this codebase

Short answers, each tied to a place in this repo you can point to. "In a
project I built, ..." followed by a concrete file is much stronger than a
textbook definition. Each answer is a starting point; the linked chapter
goes deeper.

## Language and typing

**What do `frozen`, `slots` and `kw_only` do on a dataclass?**
Immutability and hashability; no `__dict__`, so less memory and typo-safe
attributes; keyword-only construction. `domain/models.py` uses all three on
every entity. Change one with `dataclasses.replace`.
[Chapter 1](01-types-and-data-modeling.md)

**`Protocol` or `ABC`?**
A Protocol is structural, checked statically, and works for classes you don't
own. An ABC is nominal and checked at instantiation. The ports in
`services/ports.py` are protocols, so test fakes need no base class.
[Chapter 1](01-types-and-data-modeling.md)

**Why is the mutable-default-argument bug a bug?**
A default is evaluated once, when the function or class is defined, so every
call shares the same list. Use `None` and create the list inside the function,
or `field(default_factory=list)` in a dataclass. Ruff's B006 catches it.

**What changed about annotations in Python 3.14?**
They are evaluated lazily (PEP 649). Forward references work without quotes
or `from __future__ import annotations`. `WorkerRuntime` annotates
`Resources | None` before `Resources` is defined.

**How do generics look in modern Python?**
`class Created[T]:`, `def run[T](...)`, `type Alias = ...` (PEP 695, 3.12+),
with no `TypeVar` boilerplate.

**What is variance, in practice?**
Whether `Container[Sub]` can stand in for `Container[Base]`. Mutable
attributes are invariant; read-only ones are covariant. That is why the
`UnitOfWork` protocol exposes repositories as `@property`.
[Chapter 1](01-types-and-data-modeling.md)

## Errors

**`raise X from e`, implicit chaining, `from None`?**
`__cause__` ("direct cause"); `__context__` ("during handling of"); suppress
the context. Adapters translate with `from exc`:
`StoredFileMissingError(key) from exc` in `local.py`.
[Chapter 2](02-errors.md)

**Why isn't `CancelledError` an `Exception`?**
So `except Exception` doesn't swallow cancellation. Catch `BaseException`
only to clean up and re-raise, as `submit_document` does with its temp file.

**How would you decide whether a failed job should be retried?**
Put the policy on the exception class (`retryable`, `retry_at`), walk the
exception chain for wrapped timeouts, and treat unknown exceptions as
retryable and log them with a traceback: `classify_failure` in `jobs.py`.

## Async

**What blocks the event loop, and what do you do about it?**
CPU work and blocking I/O. Move it to a thread (`anyio.to_thread.run_sync`)
with a timeout, knowing the thread can't be cancelled. Exception: a
single-job worker process blocks on purpose, so the timeout signal can
interrupt the parse. [Chapter 3](03-async.md)

**Why not `asyncio.run()` inside each Celery task?**
Each call creates a new loop. Pooled connections are tied to the loop that
opened them, so the second task fails. Keep one `asyncio.Runner` per process.

**`gather` or `TaskGroup`?**
`gather` leaves siblings running when one fails. `TaskGroup` cancels them and
raises an `ExceptionGroup` (`except*`). Prefer `TaskGroup` in production code.

**What are contextvars for?**
Per-task state, such as a request ID on every log line. Each task runs in a
copy of the context it was created in. `WorkerRuntime.run` passes
`copy_context()` so jobs don't inherit each other's IDs.

**How do you put a timeout on several awaits together?**
`async with asyncio.timeout(s):` around the whole block. Per-request timeouts
alone don't bound the total (the GitHub fetch).

## Databases

**Two workers receive the same job. How do you make sure only one runs it?**
A single conditional `UPDATE ... WHERE status IN (...) RETURNING`. The row
lock plus the re-check of the WHERE make it atomic. `SqlJobRepository.claim`.
[Chapter 5](05-database.md)

**Optimistic or pessimistic locking?**
A version column with a conditional UPDATE, and 412 over HTTP via ETag and
If-Match: cheap when conflicts are rare. `SELECT ... FOR UPDATE` when they are
common.

**How does a slow, expired worker get stopped from overwriting a newer
attempt?**
A fencing token: the attempt number is part of the WHERE in `succeed` and
`fail_attempt`.

**How do you make an import idempotent?**
A unique key per external item, and `INSERT ... ON CONFLICT DO UPDATE`
guarded by `IS DISTINCT FROM`, so unchanged rows aren't touched.
`upsert_external`.

**Why is `OFFSET` pagination slow, and what replaces it?**
The database reads and discards the skipped rows. Keyset pagination: `WHERE
id < :last ORDER BY id DESC LIMIT n+1`, with an opaque cursor.

**How do you enforce "only one active X per Y"?**
A partial unique index: `uq_import_jobs_active_source_id`.

**How do several processes share one job table without double processing?**
`SELECT ... FOR UPDATE SKIP LOCKED`.

**How do you add an index to a busy table?**
`CREATE INDEX CONCURRENTLY`, outside a transaction (Alembic's
`autocommit_block`), with `IF NOT EXISTS` so a retry is safe.

## Reliability and distributed systems

**Exactly-once processing?**
It doesn't exist end to end. Use at-least-once delivery (late ack, requeue on
worker loss) plus idempotent handlers: an atomic claim and upserts.
[Chapter 6](06-reliability.md)

**The DB commit succeeded, the publish failed. Now what?**
The job stays `pending`, and a sweeper publishes due pending jobs: the
outbox idea. Duplicate publishes are harmless because of the claim.

**Design idempotency keys for a POST endpoint.**
Reserve the key and do the write in one transaction; store a request
fingerprint and the rendered response; same key with a different body is a
422; give keys a TTL, purge in batches. `services/tasks.py`.

**Why add jitter to backoff?**
To avoid the thundering herd: jobs that failed together retry at different
times. `retry_delay` uses equal jitter, capped at 15 minutes.

**How do you detect a dead worker?**
A lease (`lease_expires_at`), longer than the hard time limit, and a sweeper
that ends expired attempts as `worker_lost`. Because it counts as an attempt,
poison messages end up dead.

**What timeouts does a request need?**
Connect and read, the whole operation, the job deadline, the soft and hard
process limits, broker publish, pool checkout, and the DB statement. Inner
layers fire first; outer ones are backstops. [Chapter 6](06-reliability.md)

## Web APIs

**How do you implement PATCH?**
`model_fields_set` / `model_dump(exclude_unset=True)`, to tell "not sent"
from "sent as null". `TaskUpdate`. [Chapter 7](07-web-apis.md)

**Where do you enforce a maximum upload size?**
While the body is being received (ASGI middleware counting `receive()`
bytes), because `UploadFile` has buffered everything before the route runs.
Plus a proxy limit and an exact check in the service.

**Pure ASGI middleware or `BaseHTTPMiddleware`?**
Pure ASGI: no extra task, streaming works, contextvars propagate. It is just
`(scope, receive, send)`.

**What goes in an error response?**
A stable machine-readable code, a human-readable detail, a request ID, the
right status, `Retry-After` for 503s, and nothing internal (RFC 9457).

## Testing

**Fakes or mocks?**
Fakes of your own ports, checked against the protocol, with failure modes
built in. Mocks for awkward edges. Assert outcomes, not calls.
[Chapter 9](09-testing.md)

**How do you test SQL?**
A real Postgres (testcontainers), the real migrations, truncation between
tests, and concurrency tests with `asyncio.gather`.

**How do you know a test actually tests something?**
Break the code it covers and watch the test fail.

## Tooling

**How do you set up a new Python project in 2026?**
`uv init`, `pyproject.toml`, the `src/` layout, a lock file, ruff for format
and lint, a type checker, pytest with strict settings, pre-commit, and one
`check` script that CI runs too. [Chapter 10](10-tooling-and-packaging.md)

**Extras or dependency groups?**
Extras are opt-in features for users and are published. Groups (PEP 735) are
for development only.

## System design prompts this repo can answer

- "Design a background job system": the job state machine, at-least-once
  delivery, claims, leases, backoff, the sweeper, metrics per outcome.
- "Design file upload and processing": streaming, a size limit while
  receiving, content sniffing, deduplication by hash, 202 with a job to poll.
- "Design an incremental sync with a third-party API": ETags and 304,
  keyset `since` cursors, rate-limit-aware retries, a cap per run.
- "How would you scale this?": connection budgets, queues per job kind,
  stateless API replicas, workers sized by memory (Docling).

`docs/design.md` has the full reasoning behind each, and `docs/postmortems/`
has what went wrong and how it was found.
