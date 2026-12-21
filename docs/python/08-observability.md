# 8. Logging, metrics and tracing in Python

`print` and `logging.info(f"...")` don't scale past one process. Production
services log **events with fields**, attach request and trace IDs
automatically, and keep observability code from crashing or slowing the app.
See also [docs/observability.md](../observability.md) for what is measured.

## Structured logging: events, not sentences

From `AGENTS.md`: *log with structlog, as events with fields.*

```python
    log.warning(
        "job_failed",
        job_id=str(job.id),
        kind=job.kind,
        attempt=job.attempts,
        max_attempts=job.max_attempts,
        error_code=failure.code,
        error=failure.detail[:500],
        outcome=status,
    )
```

The event name is a constant (`job_failed`), easy to search and count. The
variables are fields, so a log backend can filter `error_code="parse_timeout"`
without regexes. Each line on stdout is one JSON object. Compare
`log.warning(f"Job {job.id} failed: {e}")`: every variable is buried in the
text.

Truncate fields that come from outside (`[:500]`). An upstream error body can
be megabytes.

### One pipeline for your logs and every library's

Uvicorn, Celery, SQLAlchemy and httpx all use stdlib `logging`. The
configuration sends both through the same processors, so every line has the
same keys ([logs.py](../../src/todo_app/logs.py)):

```python
    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        _add_otel_ids,
        structlog.processors.StackInfoRenderer(),
    ]
```

```python
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            renderer,
        ],
    )
```

- A **processor** is a function `(logger, method_name, event_dict) ->
  event_dict`. The chain enriches the event step by step, then a renderer
  serialises it.
- `foreign_pre_chain` runs the shared processors on records that came from
  stdlib loggers ("foreign" to structlog).
- `JSONRenderer` in production, `ConsoleRenderer` for local work. That is
  chosen by a setting, so the code never changes.

Take over library loggers instead of fighting them:

```python
    # Uvicorn installs its own handlers; let its records reach the root instead.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lib_logger = logging.getLogger(name)
        lib_logger.handlers.clear()
        lib_logger.propagate = True
```

And in the worker, take over from Celery:

```python
@signals.setup_logging.connect
def _setup_logging(**_: Any) -> None:
    # Connecting to this signal stops Celery from configuring logging itself.
```

### Context that follows the request: contextvars

```python
        # contextvars are per-task, so concurrent requests never see each
        # other's values; clear first in case this task handled one before.
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id, owner_id=owner)
```

Bind once, at the edge: the middleware for HTTP, the `task_prerun` signal for
Celery. `merge_contextvars` then adds those fields to **every** log line in
that request, including lines from deep inside services that know nothing
about requests. No logger objects passed around, no thread-local hacks. Clear
the context at the end, because workers reuse processes and threads.

### `bind` for local context

```python
    bound = log.bind(job_id=str(job.id), kind=job.kind, attempt=job.attempts)
```

`bind` returns a **new** logger with the extra fields; the original is
unchanged. It is useful within one function. Contextvars are for context that
crosses function boundaries.

### Exceptions in logs

```python
        if failure.unexpected:
            bound.exception("job_attempt_crashed")
```

`log.exception(...)` logs at error level and includes the current traceback,
and must be called inside an `except` block. Outside one, pass
`exc_info=exc`, as the API's catch-all handler does.

### Making logs work with another library's handler

The OpenTelemetry log handler expects plain `LogRecord`s, but structlog passes
the event dict through `record.msg`. A filter makes a flattened copy, using a
3.12 feature: a filter may now *return a new record*:

```python
    Since Python 3.12 a filter may return a new ``LogRecord``: the handler it is
    attached to uses that one, while other handlers still get the original.
    """
```

It also avoids overwriting built-in record attributes, a subtle trap:

```python
# Attributes every LogRecord has. A structlog field with one of these names
# (``filename``, ``module``...) must not overwrite the real attribute.
_RECORD_ATTRS = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime"}
```

`vars(logging.makeLogRecord({}))` lists the attributes by asking a real
record, instead of hard-coding a list that would drift between Python
versions.

## Metrics: OpenTelemetry API, which is a no-op until configured

[metrics.py](../../src/todo_app/metrics.py):

```python
_meter = metrics.get_meter("todo_app")

job_duration = _meter.create_histogram(
    "todo.job.duration",
    unit="s",
    description="Time a worker spent on one job attempt",
    explicit_bucket_boundaries_advisory=[0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300],
)
```

```python
def record_job(kind: JobKind, outcome: str, seconds: float) -> None:
    attributes = {"kind": kind.value, "outcome": outcome}
    job_duration.record(seconds, attributes)
    jobs_finished.add(1, attributes)
```

- The **API** package (`opentelemetry-api`) is light, and every instrument is
  a no-op until an SDK is installed. Application code records
  unconditionally; tests and local runs pay almost nothing.
- **Bucket boundaries** to match your data: jobs take 0.1 s to 300 s, and the
  default buckets would put most of them into a few bins.
- **Keep attribute cardinality low.** `kind` and `outcome` have a handful of
  values. Never put an ID (`job_id`, `user_id`) in a metric label: every
  distinct value creates a new time series. IDs belong in logs and traces.
- Measure durations with `time.perf_counter()`, which is monotonic and high
  resolution. `time.time()` can jump when the clock is adjusted.

### Gauges need their zeros

```python
        # Every pair, 0 where there are no rows: a gauge that is only set when
        # rows exist would keep reporting its last value after they're gone.
```

A gauge keeps its last value. If the last `dead` job is deleted and nobody
sets the gauge to 0, the dashboard shows "3 dead jobs" forever. `dict.fromkeys`
and a nested comprehension build the full set of keys with zeros.

## Tracing: set up lazily, after the fork

[telemetry.py](../../src/todo_app/telemetry.py):

```python
def setup(settings: Settings, *, service_name: str) -> None:
    """Install tracer, meter and logger providers. Call once per process."""
    global _enabled, _log_handler  # noqa: PLW0603 (process-wide, like the SDK itself)
    if not settings.otel_enabled or _enabled:
        return
```

- **Idempotent** (`or _enabled`): Celery signals can fire more than once.
- **Imported inside the function**, so the SDK and exporters load only when
  telemetry is on.
- **Called after fork.** Batch exporters run background threads, which don't
  survive `fork()`, so the worker calls `setup` in `worker_process_init`.

```python
    # ParentBased: a worker keeps a span exactly when the API kept the trace,
    # so sampled traces stay whole across services.
    sampler = ParentBased(TraceIdRatioBased(settings.otel_trace_sample_ratio))
```

**Head-based sampling** decides at the root span. `ParentBased` makes every
later service respect that decision, so you never get half a trace. Trace
context crosses Redis in Celery message headers (the Celery instrumentation
adds them), which is how one trace runs from the upload, through the queue, to
the worker.

### Linking logs to traces

```python
def _add_otel_ids(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    """Add the current trace and span IDs, so logs link to traces in Grafana."""
    # Imported here so logging works even when OpenTelemetry isn't set up.
    from opentelemetry import trace  # noqa: PLC0415

    ctx = trace.get_current_span().get_span_context()
    if ctx.is_valid:
        event_dict["trace_id"] = format(ctx.trace_id, "032x")
        event_dict["span_id"] = format(ctx.span_id, "016x")
    return event_dict
```

`format(n, "032x")` is a 32-digit, zero-padded hex number: the W3C
trace-context format that Grafana and Tempo expect.

### Flush before exit

```python
def shutdown() -> None:
    """Flush buffered spans, metrics and logs (call before a process exits)."""
    for provider in _providers:
        provider.shutdown()
```

Batch processors buffer data. A process that exits without flushing loses the
last few seconds of telemetry, which is usually the part that explains the
crash.

## Interview checklist

- Why structured logs? What fields belong on every line?
- How do you get a request ID onto every log line without passing it
  everywhere?
- Logs versus metrics versus traces: which answers which question?
- What is metric cardinality, and why can it take down a metrics backend?
- Head-based versus tail-based sampling.
- What breaks when you fork a process that has background threads?
