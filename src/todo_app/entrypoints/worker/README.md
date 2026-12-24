# `entrypoints/worker/`

The Celery worker. Celery calls plain functions in forked processes, and our services are async, so this folder is mostly the bridge between the two.

## Files

| File         | What it holds                                                                    |
| ------------ | -------------------------------------------------------------------------------- |
| `tasks.py`   | The Celery tasks, their time limits, and what runs when a process starts or stops |
| `runtime.py` | One event loop, connection pool and HTTP client per process                      |

## Data flow

```text
fork ─► worker_process_init: telemetry, logging, runtime(), Docling's models (parse worker)

message (a job ID) ─► task_prerun: IDs for the logs ─► parse_document / sync_source
                       ─► rt.run(service coroutine) on this process's one loop
```

## Key code

### A task is a thin wrapper

From `tasks.py`:

```python
def parse_document(self: Task, job_id: str) -> None:
    rt = runtime()
    res = rt.resources
    rt.run(
        documents.parse_document(
```

Get the runtime, call a service. Whether the job may run, and what a failure means, is decided in [`services/jobs.py`](../../services/README.md).

### One loop per process

From `runtime.py`:

```python
    global _runtime  # noqa: PLW0603 (one per process, by design)
    if _runtime is None:
        _runtime = WorkerRuntime(get_settings())
    return _runtime
```

`asyncio.run()` in every task would make a new loop each time. Pooled connections belong to the loop that opened them, so the second task would fail. The runtime is created on first use, after the fork, because sockets and threads made before it don't work in the child.

### A fresh context for every job

From `runtime.py`:

```python
        loop = self.runner.get_loop()
        task = loop.create_task(coro, context=contextvars.copy_context())
```

The obvious call is `self.runner.run(coro)`, and it has a trap. `asyncio.Runner` copies the context variables **once**, on its first run, so every later job logs the first job's ID and joins its trace. A made-up example shows it:

```python
# illustration: a Runner keeps the context of its first run
runner = asyncio.Runner()
for job in ("job-1", "job-2"):
    current_job.set(job)
    print(runner.run(read_current_job()))  # job-1, then job-1 again
```

Creating the task ourselves copies the current context each time.

### After something interrupts the loop

From `runtime.py`:

```python
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    loop.run_until_complete(task)
            raise
```

Celery's soft limit is a signal. If it arrives while the loop waits for I/O, the exception leaves the loop while the task is still alive, and the task would wake up during the next job. So cancel it and let its cleanup run.

### Two deadlines, five seconds apart

From `tasks.py`:

```python
        # A lease longer than the hard limit: a live worker never loses it.
        lease=timedelta(seconds=hard_limit_s + 60),
        time_limit_s=soft_limit_s - DEADLINE_MARGIN_S,
```

The job's own deadline fires first, inside the coroutine, where it's recorded as a timeout. The soft limit is the backstop for code that never awaits, such as Docling. The hard limit kills the process, and the lease or a redelivery recovers the job.

## Not obvious from the code

- **Celery on Windows.** The worker's process pool needs `fork`, so workers run in Linux containers. The API, the CLI and the tests run on Windows.
- **The selector loop is for Windows.** psycopg's async mode doesn't support the default Proactor loop.
- **`context=copy_context()` is only being explicit.** `create_task` copies the current context by default. Not using `Runner.run` is what fixes the bug.
- **`Resources | None` is used before `Resources` is defined.** Since Python 3.14, annotations are evaluated only when asked for, so no quotes are needed.
- **`_redelivered` matters.** It means the last holder of the message died, so a job still marked `running` can be taken over.
- **Connecting to `setup_logging`** is how you stop Celery from replacing your logging.

## Try it

In `WorkerRuntime.run`, remove `context=contextvars.copy_context()` from the `create_task` call. Will the test about context variables fail? Then make `return self.runner.run(coro)` the first line of the method. (Needs Docker.)

```sh
uv run pytest -q tests/integration/test_worker.py -k contextvars
```

The first change still passes. The second fails: the second job sees the first one's ID.

## Related

- [Async](../../../../concepts/async.md) and [reliability](../../../../concepts/reliability.md): the ideas.
- [Observability](../../../../docs/observability.md#two-bugs-this-found): how the context bug was found.
- [Worker out-of-memory postmortem](../../../../docs/postmortems/2026-12-worker-oom-slow-recovery.md).
