# `todo_app/`

The service itself. This page covers the map of the package and the four modules every process shares: settings, logs, metrics and tracing. Each folder below has its own README.

## Files

| Path                                       | What it holds                                                          |
| ------------------------------------------ | ---------------------------------------------------------------------- |
| [`domain/`](domain/README.md)              | Entities and errors. Imports no framework.                             |
| [`services/`](services/README.md)          | Use cases, and the ports they depend on.                               |
| [`adapters/`](adapters/README.md)          | Postgres, Celery, GitHub, file storage and Docling, behind those ports |
| [`entrypoints/api/`](entrypoints/api/README.md)       | The FastAPI app                                             |
| [`entrypoints/worker/`](entrypoints/worker/README.md) | The Celery worker                                           |
| `entrypoints/cli.py`                       | `todo migrate`, `todo sweep`, `todo enqueue-due-syncs`                 |
| `config.py`                                | Settings, from `TODO_*` environment variables only                     |
| `logs.py`                                  | One log format for our code and every library                          |
| `metrics.py`                               | The custom metrics and the functions that record them                  |
| `telemetry.py`                             | OpenTelemetry setup: traces, metrics and logs over OTLP                |

## Data flow

```text
entrypoints ──call──▶ services ──depend on──▶ services/ports.py
     │                    │                         ▲
     │ build              ▼                         │ satisfy
     └──────▶ adapters  domain                   adapters

log call ─► shared processors (request ID, trace ID, time) ─► JSON on stdout
                                                           └► OTLP collector, if on
```

## Key code

### Settings that refuse to load

From `config.py`:

```python
            if hard >= self.broker_visibility_timeout_s:
                msg = (
                    f"{name}: time limit {hard}s must be below the broker "
                    f"visibility timeout {self.broker_visibility_timeout_s}s"
                )
                raise ValueError(msg)
```

Job recovery relies on `soft limit < hard limit < visibility timeout`. If someone breaks that order in an environment file, jobs would run twice, rarely and confusingly. A `model_validator` checks it, so the process stops at startup with a clear message instead.

From `config.py`:

```python
@lru_cache(maxsize=1)
def get_settings() -> Settings:
```

`lru_cache` on a function without arguments makes a lazy singleton: the environment is read on first use, not on import. Tests skip it and build `Settings(...)` directly. Don't use it on methods: the cache holds `self`, so instances are never freed.

### One pipeline for every log line

From `logs.py`:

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

A processor takes the event dict and returns it, changed. Our own log calls go through the `shared` list. `foreign_pre_chain` runs the same list on records from standard `logging` (Uvicorn, Celery, SQLAlchemy), so every line has the same keys.

From `logs.py`:

```python
    ctx = trace.get_current_span().get_span_context()
    if ctx.is_valid:
        event_dict["trace_id"] = format(ctx.trace_id, "032x")
```

`032x` is hex, padded with zeros to 32 digits: the format Grafana needs to link a log line to its trace.

### Metrics with few labels

From `metrics.py`:

```python
def record_job(kind: JobKind, outcome: str, seconds: float) -> None:
    attributes = {"kind": kind.value, "outcome": outcome}
    job_duration.record(seconds, attributes)
    jobs_finished.add(1, attributes)
```

`kind` and `outcome` have a handful of values each. Every new label value is a new time series, so a job ID never goes here; it belongs in logs and traces. `job_duration` also sets its own buckets (0.1 s to 300 s), because the defaults don't fit jobs.

### Sampling whole traces

From `telemetry.py`:

```python
    # ParentBased: a worker keeps a span exactly when the API kept the trace,
    # so sampled traces stay whole across services.
    sampler = ParentBased(TraceIdRatioBased(settings.otel_trace_sample_ratio))
```

## Not obvious from the code

- **Telemetry costs nothing when it's off.** `metrics.py` uses only the OpenTelemetry API, whose instruments do nothing until an SDK is installed. `telemetry.setup` imports the SDK inside the function, so it isn't even loaded.
- **`setup` runs after the fork.** The exporters use background threads, and threads don't survive `fork()`. The worker calls it in each child process.
- **`setup` can be called twice.** Celery's signals can fire more than once, so `_enabled` makes the second call do nothing.
- **Flush before exit.** Exporters send in batches. Without `telemetry.shutdown()`, the last few seconds are lost, and those usually explain the crash.
- **structlog and the OpenTelemetry handler don't fit together.** structlog passes a dict where the handler expects text. `FlattenStructlogRecords` gives the handler a plain copy of the record (a filter may return a new record since Python 3.12) and leaves the original alone.
- **Secrets are `SecretStr`.** The GitHub token prints as `**********`; reading it takes an explicit `.get_secret_value()`.
- **A blank `.env` value isn't "unset".** An empty `TODO_S3_BUCKET` is an empty string, so the storage check uses `not self.s3_bucket`, not `is None`.

## Try it

Ask for a parse time limit longer than the broker's visibility timeout (3600 s):

```sh
uv run python -c "from todo_app.config import Settings; Settings(parse_time_limit_s=4000)"
```

Predict which rule stops it, and what would go wrong in production without that rule. You should see "time limit 4000s must be below the broker visibility timeout 3600s".

## Related

- [Architecture](../../concepts/architecture.md) and [observability](../../concepts/observability.md): the ideas.
- [Observability in this system](../../docs/observability.md): what is measured, and useful queries.
