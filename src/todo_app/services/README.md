# `services/`

The use cases: what the app does, whoever asks. The API, the Celery worker and the CLI all call these functions. They depend on the interfaces in `ports.py` and never on a database session, an HTTP client or Celery.

## Files

| File           | What it holds                                                                              |
| -------------- | ------------------------------------------------------------------------------------------ |
| `ports.py`     | The interfaces (`Protocol`s) that adapters and test fakes satisfy                          |
| `jobs.py`      | The life of any background job: publish, claim, run, fail, retry, sweep                    |
| `documents.py` | Upload a document; parse it into tasks (in a worker)                                       |
| `sources.py`   | Register GitHub repositories, schedule syncs, run one                                      |
| `tasks.py`     | Create, read, list, update and delete tasks; idempotency keys                              |

## Data flow

```text
submit_document ─► commit job (pending) ─► publish ─► queued
                                              │ broker down: stays pending
                                              ▼
worker: run_attempt ─► claim ─► body: slow work, no transaction open
                                  │
                                  ├─ ok ──► one transaction: save results + succeeded
                                  └─ fails ► classify ► pending again (backoff), or dead

sweep, every 30 s ─► expired leases, unpublished jobs, lost messages, old keys
```

## Key code

### One runner for every kind of job

Parsing a document and syncing a repository share everything but the work itself. `run_attempt` owns the shared part and takes the work as a function.

From `jobs.py`:

```python
type Completion = Callable[[UnitOfWork], Awaitable[dict[str, int]]]
"""Writes an attempt's results inside the transaction that marks it succeeded."""

type AttemptBody = Callable[[ImportJob], Awaitable[Completion]]
"""Loads what the job needs and does the work; returns how to save the result."""
```

The body does the slow work outside any transaction and returns a second function, a closure that remembers the result. The runner calls that one inside the transaction that ends the job:

From `jobs.py`:

```python
            async with uow_factory() as uow:
                stats = await complete(uow)
                finished = await uow.jobs.succeed(
                    job.id, attempt=job.attempts, stats=stats
                )
                if finished:
                    await uow.commit()
```

If this attempt lost the job meanwhile, `succeed` matches no row, nothing is committed, and its tasks disappear with it.

### Deciding what a failure means

From `jobs.py`:

```python
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        yield current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
```

Libraries wrap what they catch: Docling turned Celery's time limit into a `RuntimeError`, and [timeouts were recorded as broken documents](../../../docs/postmortems/2026-12-parse-timeout-misclassified.md). `_chain` yields the exception and everything inside it, so a timeout is found at any depth. After timeouts, a `DomainError` brings its own policy; anything else is a bug or an outage, so it's retried and logged with a traceback.

### Lost messages, without a flood

From `jobs.py`:

```python
        missing = queued[kind] - depth
        if missing <= 0:
            log.info("queued_jobs_waiting", kind=kind, queued=queued[kind], depth=depth)
            continue
        republish.extend(candidates[:missing])  # oldest first
```

A job queued for a long time is usually just waiting. The sweeper compares what Postgres says is queued with what the broker holds, and re-sends only the difference.

### Checking an upload while it streams

From `documents.py`:

```python
        nonlocal size
        async for chunk in chunks:
            size += len(chunk)
            if size > limits.max_bytes:
                raise DocumentTooLargeError(limits.max_bytes)
            hasher.update(chunk)
```

`counted` is an async generator around the upload: storage pulls chunks through it, so the file is measured and hashed on the way and never held in memory. `nonlocal` is needed because `size += ...` assigns; `hasher.update` only changes an object.

From `documents.py`:

```python
    match expected:
        case DocumentType.PDF if head.startswith(b"%PDF-"):
            return expected
        case DocumentType.DOCX if head.startswith(b"PK\x03\x04"):  # a ZIP archive
            return expected
```

The name and `Content-Type` are the client's claims; the first bytes are evidence. Dotted names in a `case` are compared. A bare name would match anything.

### Cleaning up when cancelled

From `documents.py`:

```python
    except BaseException:  # not Exception: also clean up on cancellation
        # Both: a move may have copied the file before it failed.
        await _discard(storage, tmp_key, document.storage_key)
        raise
```

A cancelled request raises `CancelledError`, which isn't an `Exception`. Catching `BaseException` is right only to clean up and raise again.

### A POST that's safe to repeat

From `tasks.py`:

```python
            stored = await uow.idempotency.reserve(
                owner_id, idempotency_key, fingerprint, ttl=IDEMPOTENCY_TTL
            )
            if stored is not None:
                if stored.request_hash != fingerprint:
                    raise IdempotencyKeyReusedError(idempotency_key)
                return Created(task, replayed=stored)
```

The key and the task are saved in one transaction. The fingerprint is a hash of the body as JSON with sorted keys, so the same key with a different body is refused rather than answered with the wrong task.

## Not obvious from the code

- **`uow` or `uow_factory`?** Simple use cases get one unit of work: one transaction. Jobs get a factory, because they need several, with slow work between them.
- **A failed publish isn't an error.** The job is already committed as `pending`, so the upload still answers 202 and the sweeper sends the message later.
- **Publish first, mark second.** A crash in between sends a message twice, which is harmless. The other order would lose the job.
- **Parsing blocks the event loop on purpose.** A worker process runs one job, and Celery's time limit is a signal that can only interrupt Python code on the main thread.
- **The slow work gets the deadline, not the job.** `time_limit_s` sits just under Celery's soft limit, so a timeout is normally raised inside the coroutine, where it can be recorded.
- **Celery gets in through arguments.** `timeout_types` and `record` carry Celery's exception and the metrics, so this folder never imports either.
- **`UnitOfWork` exposes repositories as read-only properties.** That lets an implementation use a narrower type; a plain attribute wouldn't ([variance](../../../concepts/types-and-data.md#variance)).
- **Backoff has jitter.** `retry_delay` roughly doubles each wait, up to 15 minutes, and makes half of it random, so jobs that failed together don't all come back together.
- **Lists fetch one extra row.** `limit + 1` rows tell whether there's a next page without a `COUNT`.
- **`Created[T]`** is a generic class in the 3.12 syntax: no `TypeVar`.

## Try it

In `classify_failure`, replace `_chain(exc)` with `[exc]`. Which failures are still recognised as timeouts, and which aren't?

```sh
uv run pytest -q tests/unit/test_documents.py
```

Only `test_timeouts_are_found_inside_wrapped_errors` fails: a plain timeout still works, which is how the original bug went unnoticed.

## Related

- [Reliability](../../../concepts/reliability.md), [async](../../../concepts/async.md) and [architecture](../../../concepts/architecture.md): the ideas.
- [Design, section 6](../../../docs/design.md): the job states. [`adapters/db/`](../adapters/db/README.md): the SQL behind claims and fencing.
