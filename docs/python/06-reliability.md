# 6. Reliability patterns: idempotency, retries, leases, timeouts

Background jobs and networks fail in ways a single request never does:
messages get delivered twice or not at all, workers die mid-job, upstream APIs
throttle you. This chapter shows how the Python code turns each of those into
a safe outcome. It is the material behind "design a job system" interview
questions.

## At-least-once delivery, made harmless

[queue.py](../../src/todo_app/adapters/queue.py):

```python
        # At-least-once: acknowledge after the task finishes, and requeue the
        # message when the worker process dies mid-task.
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        # Fetch one message at a time: long parse jobs shouldn't be hoarded by
        # one busy worker while another sits idle.
        worker_prefetch_multiplier=1,
```

"Exactly once" delivery isn't on offer from a broker. You choose between
**at most once** (ack first, so a crash loses the job) and **at least once**
(ack last, so a crash re-delivers it). This app picks at least once, then makes
running a job twice harmless:

1. The message carries only a job ID. Postgres holds the state.
2. The atomic claim lets exactly one delivery run it (see
   [05-database.md](05-database.md)).
3. Writes are upserts on `external_key`, so a re-run converges on the same
   rows.

From `AGENTS.md`: *anything a job does must be safe to run twice.* That rule
is the whole design in one line.

## The outbox-style "pending" state

Committing a row and publishing a message are two systems, so they can't be
made atomic. If the API commits, then the broker is down, the job is lost.
This app commits the job as `pending` with a grace period, and a sweeper
publishes anything still pending after it:

```python
async def publish(
    uow_factory: UnitOfWorkFactory, publisher: JobPublisher, job: ImportJob
) -> bool:
    """Publish a committed job, then mark it queued. ``False`` if the broker is down.

    A failed publish isn't an error for the caller: the job stays pending and
    the sweeper publishes it once ``available_at`` has passed.
    """
```

This is the **transactional outbox** pattern in a light form: the database is
the source of truth, and a background process brings the broker in line with
it. The trade-off is that a message may be published twice (the API and the
sweeper both send it), which the claim already makes harmless.

## Leases: detecting a dead worker

A `running` job whose worker was OOM-killed would stay `running` forever. So
every claim sets `lease_expires_at`, and the sweeper treats an expired lease as
a lost worker:

```python
    async with uow_factory() as uow:
        expired = await uow.jobs.expired_leases(now, limit=batch)
        for job in expired:
            # The same transition as a failed attempt, with the same backoff.
            await uow.jobs.fail_attempt(
                job.id,
                attempt=job.attempts,
                error_code="worker_lost",
                error_detail="the lease expired: the worker died or hung",
                retryable=True,
                available_at=now + retry_delay(job.attempts),
            )
        await uow.commit()
```

Because a lost worker counts as a failed *attempt*, a document that crashes
the worker every time ends `dead` after `max_attempts`, instead of looping
forever. A poison message needs a way out.

The lease must outlive the task's hard time limit, so a live worker never
loses it:

```python
        # A lease longer than the hard limit: a live worker never loses it.
        lease=timedelta(seconds=hard_limit_s + 60),
```

## Validate the invariants between settings

Several of these guarantees depend on the relative sizes of configuration
values. If they are wrong, failures are rare and confusing. So the settings
refuse to load ([config.py](../../src/todo_app/config.py)):

```python
    @model_validator(mode="after")
    def _check_time_limits(self) -> Self:
        """soft < hard < visibility timeout, for every task.

        A redelivered message only proves its worker died (so a redelivery may
        take over the job) if no live task can hold a message that long.
        """
        for name, soft, hard in (
            ("parse", self.parse_soft_time_limit_s, self.parse_time_limit_s),
            ("sync", self.sync_soft_time_limit_s, self.sync_time_limit_s),
        ):
            if not soft < hard:
                msg = f"{name}: soft time limit {soft}s must be below the hard {hard}s"
                raise ValueError(msg)
```

**Encode cross-field assumptions as startup checks.** A process that won't
start with a clear message beats one that loses jobs once a month.

## Retries with exponential backoff and jitter

```python
def retry_delay(attempt: int) -> timedelta:
    """Exponential backoff with "equal jitter": 15-30 s, 30-60 s, 60-120 s, ...

    Half the ceiling is fixed and half random. (Full jitter, 0 to the
    ceiling, spreads retries wider but can retry almost at once.) Jitter
    spreads retries out, so jobs that failed together (say, during an
    outage) don't all retry at the same instant and cause a second outage.
    """
    ceiling = min(RETRY_MAX_S, RETRY_BASE_S * 2 ** max(attempt - 1, 0))
    return timedelta(seconds=random.uniform(ceiling / 2, ceiling))  # noqa: S311 (not crypto)
```

- **Exponential**: back off harder the longer the failure lasts.
- **Capped**: never wait an absurd time (here 15 minutes).
- **Jittered**: without it, a thousand jobs that failed during one outage all
  retry at the same instant, the **thundering herd**, and knock the
  dependency over again. See the GitHub retry-storm postmortem in
  `docs/postmortems/`.
- `random` versus `secrets`: ruff's `S311` warns that `random` isn't
  cryptographically secure. That is fine for jitter, so the `noqa` says so. Use
  `secrets` for tokens.

There are **two levels** of retry, and they are different tools:

| Level | Where | For |
| --- | --- | --- |
| In-process (tenacity) | `github.py`, `_get` | A blip: a reset connection, one 502. Seconds. |
| Job-level (`fail_attempt` + backoff) | `jobs.py` | An outage: minutes. The worker moves on to other jobs meanwhile. |

tenacity, scoped to errors worth retrying:

```python
        retrying = AsyncRetrying(
            stop=stop_after_attempt(self._attempts),
            wait=wait_exponential_jitter(multiplier=0.5, max=5),
            retry=retry_if_exception(lambda e: isinstance(e, _TransientError)),
            reraise=True,
        )
```

`retry_if_exception` with a private `_TransientError` makes retrying
**opt-in**. A 404 or a bad token fails at once, because retrying won't change
the answer.

## Classify before you retry

Not every failure deserves a retry. The GitHub adapter sorts responses into
categories that map onto domain errors
([github.py](../../src/todo_app/adapters/sources/github.py)):

```python
        if response.status_code in {200, 304}:
            return response
        if (reset_at := _rate_limit_reset(response)) is not None:
            raise RateLimitedError(
                f"GitHub rate limit; resets at {reset_at.isoformat()}",
                reset_at=reset_at,
            )
        if response.status_code == 404:
            raise UpstreamNotFoundError(f"GitHub: {path} not found")
        if response.status_code >= 500:
            log.warning("github_server_error", path=path, status=response.status_code)
            raise _TransientError(f"HTTP {response.status_code}")
        # Other 4xx (bad token, forbidden repo): retrying won't help.
        raise UpstreamRejectedError(
            f"GitHub returned HTTP {response.status_code} for {path}"
        )
```

A rate limit is retried **at the reset time**, not on the backoff schedule:

```python
    available_at = failure.retry_at or utcnow() + retry_delay(job.attempts)
```

Reading `Retry-After` correctly takes care. It can be a number of seconds or
an HTTP date:

```python
    if retry_after := response.headers.get("retry-after"):
        if retry_after.isdigit():
            return datetime.now(UTC) + timedelta(seconds=int(retry_after))
        return parsedate_to_datetime(retry_after)
```

## Idempotency keys for POST

A client times out and retries `POST /v1/tasks`. Without protection, the
retry creates a second task. With an `Idempotency-Key` header, the second
request gets the first one's response replayed
([tasks.py](../../src/todo_app/services/tasks.py)):

```python
            # Reserving the key and creating the task happen in one transaction:
            # either both are saved or neither is. A concurrent request with the
            # same key blocks on the unique index until this one commits.
            stored = await uow.idempotency.reserve(
                owner_id, idempotency_key, fingerprint, ttl=IDEMPOTENCY_TTL
            )
            if stored is not None:
                if stored.request_hash != fingerprint:
                    raise IdempotencyKeyReusedError(idempotency_key)
                return Created(task, replayed=stored)
```

The details that make it correct:

- **The same transaction** as the write, so a crash can't leave a reserved
  key with no task, or a task with no key.
- **A request fingerprint.** The same key with a *different* body is a client
  bug, so it gets a 422 rather than a silent replay. The fingerprint must be
  canonical:

```python
def request_fingerprint(payload: Mapping[str, Any]) -> str:
    """A stable hash of a request body, to detect a reused Idempotency-Key."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()
```

`sort_keys` and fixed separators make equal dicts serialise identically.
`default=str` handles datetimes and enums.

- **A TTL.** Keys expire after 24 hours, an expired key can be reused (the
  upsert takes the row over only `where expires_at <= now()`), and the sweeper
  purges old rows in batches.
- **Byte-identical replays.** The stored body is rendered by the API's own
  serializer (`render=`), so a replay is exactly what the first response was.

## Timeouts at every layer

A timeout missing anywhere means a stuck caller somewhere. This app has
several layers, each with its own job:

| Layer | Setting | Bounds |
| --- | --- | --- |
| HTTP connect / read | `httpx.Timeout(timeout_s, connect=min(timeout_s, 3.0))` | One GitHub request. |
| Whole sync | `asyncio.timeout(self._sync_timeout_s)` | All pages together. |
| Job body | `asyncio.timeout(policy.time_limit_s)` | One attempt, raised *inside* the coroutine so it is recorded as a timeout. |
| Celery soft limit | `soft_time_limit=` | A signal: interrupts CPU-bound code (Docling). |
| Celery hard limit | `time_limit=` | Kills the process. The lease and redelivery recover the job. |
| Broker publish | `anyio.fail_after(self._timeout_s)` | The API's wait on Redis. |
| DB pool checkout | `pool_timeout` | Waiting for a free connection, which becomes a 503. |
| DB statement | `statement_timeout` (server side) | Runaway queries. |

The job body's deadline sits a few seconds **under** the soft limit on
purpose:

```python
# The job body's own deadline sits this far under the task's soft time limit.
# The deadline is an asyncio timeout, raised inside the coroutine, so the
# attempt is recorded as a timeout. Celery's soft limit is a signal: if it
# lands while the event loop waits on I/O, it escapes the loop and the job is
# left to its lease. It stays as the backstop for code that ignores the
# deadline, such as Docling parsing (CPU-bound: the signal interrupts that).
DEADLINE_MARGIN_S = 5
```

Nest the timeouts: the inner layers fire first and give precise errors; the
outer ones are backstops.

## Load-aware recovery, not blind recovery

The sweeper re-publishes `queued` jobs whose message may be lost. The naive
version re-publishes every job queued longer than ten minutes. During a
backlog, that is *every* job, every sweep, so the queue doubles with
duplicates. The fixed version compares the database with the broker:

```python
            missing = queued[kind] - depth
            if missing <= 0:
                log.info(
                    "queued_jobs_waiting", kind=kind, queued=queued[kind], depth=depth
                )
                continue
            republish.extend(candidates[:missing])  # oldest first
```

Recovery code runs exactly when the system is already under stress. Make sure
it doesn't add to the load.

## Graceful degradation at the API

When the database is down, requests fail fast with `503` and `Retry-After`.
They don't hang or return a vague 500:

```python
    headers = {"Retry-After": "5"} if status == HTTPStatus.SERVICE_UNAVAILABLE else None
```

A 503 with `Retry-After` tells well-behaved clients and load balancers to back
off. A 500 says "bug". That distinction is also what alerts are built on.

## Interview checklist

- At-least-once versus at-most-once delivery. Why is exactly-once really
  "at least once plus idempotence"?
- Design an idempotency-key system. Where is the key stored? What happens with
  concurrent duplicates, and how do keys expire?
- What problem does jitter solve? Full jitter versus equal jitter.
- Leases versus heartbeats. Why do you need fencing tokens as well?
- Which failures should be retried, and which shouldn't?
- List the timeouts in a request path, from client to database.
