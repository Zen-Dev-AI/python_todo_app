# Postmortem: parse timeouts recorded as generic errors, and model loading inside the time limit

**Date:** 2026-12-12 · **Scenario:** chaos test, parse time limits lowered to
4 s soft / 8 s hard and a 30-page PDF as a stand-in for a document that makes
the parser hang (`chaos/compose.slow-parse.yaml`) · **Severity:** wrong error
codes, and a time limit that measured the wrong thing

## Summary

The job ended `dead` after 3 attempts, as it should. But:

1. **Every timeout was recorded as `parse_error`**, not `parse_timeout`. The
   Celery soft time limit raises `SoftTimeLimitExceeded` wherever the code
   happens to be, here inside Docling. Docling catches exceptions in its
   pipelines and raises its own: `RuntimeError: Pipeline StandardPdfPipeline
   failed`. Our `except SoftTimeLimitExceeded` never saw it, and the generic
   branch logged it as an unexpected crash.
2. **Attempt 1 timed out while loading models**: `RuntimeError: Failed to
   load model from /opt/hf/...: SoftTimeLimitExceeded()`. Each worker process
   loaded Docling's models (about 4.5 s) on its first document, inside that
   document's time limit. With the real 300 s limit that's a small skew. But
   it means the first document after every process start (and every 50
   documents: `--max-tasks-per-child 50`) is slower and could time out where
   another wouldn't.

## Root cause

- Assuming an exception type survives a third-party library. It usually
  doesn't. What does survive is the exception *chain*: Python records the
  original as `__cause__` (`raise X from e`) or `__context__` (raising inside
  an `except` block). Both appeared here:

  ```text
  billiard.exceptions.SoftTimeLimitExceeded: SoftTimeLimitExceeded()
  The above exception was the direct cause of the following exception:
  RuntimeError: Pipeline StandardPdfPipeline failed
  ```

- Lazy loading, which is right for the API (it never parses), was also used
  in the worker, where parsing is the whole job.

## Fix

- `classify_parse_failure()` in `entrypoints/worker/tasks.py` walks the chain
  (`__cause__` or `__context__`, guarding against cycles) looking for
  `SoftTimeLimitExceeded`, then decides code, retryability and metric outcome
  in one place:

  | Exception                             | Code                    | Retry |
  | ------------------------------------- | ----------------------- | ----- |
  | Time limit anywhere in the chain      | `parse_timeout`         | yes   |
  | `DocumentParseError` / unsupported    | `document_parse_failed` | no    |
  | Anything else (logged with traceback) | `parse_error`           | yes   |

  Test: `test_timeouts_are_found_inside_wrapped_errors` (both chain kinds,
  including `raise ... from None`, which hides the context from tracebacks
  but still records it).
- Parse workers load Docling when each process starts
  (`TODO_WORKER_PRELOAD_PARSER=true` → `worker_process_init` →
  `DocumentConverter.initialize_pipeline`). After the fix: `docling_loaded
  seconds=4.5` at startup, and all three attempts end `parse_timeout`.
  The trade-off is memory: an idle parse worker now holds the models (1.46 GB
  instead of 0.2 GB).

## Open question

Is a timeout worth retrying? A document that hangs the parser will probably
hang it again, and 3 attempts at the real 300 s limit tie up a worker process
for 15 minutes. A timeout can also be load (CPU contention), which a retry
fixes. It stays retryable for now; the `todo_job_attempts_total{outcome="timeout"}`
metric will say whether retries ever succeed.
