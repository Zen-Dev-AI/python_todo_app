# Observability

Everything is sent with OpenTelemetry over OTLP/HTTP to one container,
`grafana/otel-lgtm`. It bundles a Collector, Prometheus (metrics), Tempo
(traces), Loki (logs) and Grafana, which is enough for a single machine.

| What    | Where                                                    |
| ------- | -------------------------------------------------------- |
| Grafana | <http://localhost:3000> (anonymous admin, local only)    |
| Board   | Dashboards → todo-app → **todo-app**                     |
| OTLP    | `http://otel-lgtm:4318` inside Compose, `:4318` on host  |

Telemetry is switched on by `TODO_OTEL_ENABLED=true` (Compose sets it). Tests
and local runs leave it off, so they never need a Collector.

## What is instrumented

`src/todo_app/telemetry.py` sets it all up once per process:

- **FastAPI**: a server span per request. Metric
  `http_server_request_duration_seconds`, labelled by `http_route`
  (`/v1/tasks/{task_id}`, never the raw path, so it has few distinct values).
  `OTEL_SEMCONV_STABILITY_OPT_IN=http` selects these stable names. It is set
  in code, in `telemetry.setup` (`os.environ.setdefault`, before any
  instrumentation loads), so every process gets it without configuration;
  setting the variable yourself still wins. Without it the older experimental names are used, and those label
  by `http_target`.
- **SQLAlchemy**: a span per statement and `db_client_connection_count` by
  state (`used` / `idle`), per service. That is pool use you can see.
- **httpx**: a client span per GitHub call and
  `http_client_request_duration_seconds`.
- **Celery**: the API instruments Celery too. That gives an
  `apply_async/<task>` span and puts the trace context in the message headers.
  The worker's `run/<task>` span then joins the request's trace.
- **Logs**: structlog renders JSON to stdout, and the same records go to
  OTLP. `trace_id` and `span_id` are added to every line, so a log line leads
  to its trace and back.

Custom metrics (`src/todo_app/metrics.py`):

| Metric                      | Type      | Labels            | Meaning                               |
| --------------------------- | --------- | ----------------- | ------------------------------------- |
| `todo_job_attempts_total`   | counter   | `kind`, `outcome` | one per attempt a worker ran          |
| `todo_job_duration_seconds` | histogram | `kind`, `outcome` | wall time of one attempt              |
| `todo_jobs`                 | gauge     | `kind`, `status`  | rows in `import_jobs` by status       |
| `todo_queue_depth`          | gauge     | `queue`           | messages waiting in the Redis list    |

`outcome` is `succeeded`, `failed` (the job records whether it will be
retried; an unexpected exception is a retryable `failed`, logged as
`job_attempt_crashed` with its traceback), `timeout`, `rate_limited`, or
`superseded` (the attempt's lease ran out and the job was retried by someone
else, so its result was discarded). A message for a job that was already
claimed or finished is not counted: nothing ran.

The two gauges are set by the sweep task (every 30 s, from beat), so the
database is counted once per sweep, not by every process. But a gauge is
exported *per process*: every sync worker process that has ever run a sweep
keeps exporting the last values it set, each with its own `service.instance`.
Query them with `max by (kind, status) (todo_jobs)` (as the dashboard does),
never `sum`, which would count each value once per process. `todo_jobs`
covers every kind and status pair, 0 included, so a status that empties drops
to 0 instead of keeping its last count; `succeeded` isn't counted (it is all
of history).

## One upload, one trace

A Markdown upload traced through the system (Tempo, trimmed):

```text
    0.0ms   83.1ms  todo-api           POST /v1/documents
   26.7ms    0.8ms  todo-api           INSERT                  (document)
   29.1ms    0.7ms  todo-api           INSERT                  (job, in a savepoint)
   58.6ms    0.0ms  todo-api           apply_async/todo.parse_document
   66.5ms  136.9ms  todo-worker-parse  run/todo.parse_document
   66.6ms    0.8ms  todo-api           UPDATE                  (job -> queued)
  150.5ms    1.5ms  todo-worker-parse  UPDATE                  (claim)
  184.0ms    1.0ms  todo-worker-parse  INSERT                  (tasks upsert)
  186.3ms    0.5ms  todo-worker-parse  UPDATE                  (job -> succeeded)
```

The worker starts (66.5 ms) before the API has marked the job `queued`
(66.6 ms). That is the race the design expects: the claim accepts `pending`
*or* `queued`, so the order does not matter.

## Two bugs this found

1. **Traces stopped at the API.** The worker's spans had their own traces.
   Only the worker had Celery instrumented. The publishing side has to inject
   the context, so the API now calls `telemetry.instrument_celery()` too.
2. **Every task logged the first task's `job_id`.** `asyncio.Runner.run()`
   copies the current `contextvars` context *once*, on its first call, and
   reuses that copy after. Our worker keeps one `Runner` per process, so
   later tasks saw the first task's structlog context and trace parent. The
   fix is `runner.run(coro, context=contextvars.copy_context())`. A plain
   Python check shows it:

   ```python
   r = asyncio.Runner()
   for job in ("job-1", "job-2"):
       var.set(job)
       print(r.run(read_var()))  # job-1, job-1  (without context=)
   ```

   `tests/integration/test_worker.py::test_each_run_sees_the_callers_contextvars`
   keeps it fixed.

## Useful queries

```promql
# p95 latency by route
histogram_quantile(0.95, sum by (le, http_route) (
  rate(http_server_request_duration_seconds_bucket{service_name="todo-api"}[1m])))

# Jobs that gave up, by kind
max by (kind) (todo_jobs{status="dead"})
```

```logql
{service_name="todo-worker-parse"} | json | event="job_failed"
```

TraceQL, for slow parses: `{ name = "run/todo.parse_document" && duration > 5s }`.

## The dashboard

`observability/dashboards/todo.json` is generated by
`observability/build_dashboard.py`. Edit the script, not the JSON, and run it
again. Grafana loads the folder through the file provider in
`observability/grafana-dashboards.yaml` and picks up changes within a minute.
