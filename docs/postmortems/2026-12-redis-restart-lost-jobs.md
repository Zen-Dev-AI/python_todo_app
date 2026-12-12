# Postmortem: jobs stuck in "queued" after a Redis restart

**Date:** 2026-12-12 · **Scenario:** chaos test, Redis restarted while parse
jobs were waiting · **Severity:** jobs never finish (no data loss: the
uploads were stored)

## Summary

16 document jobs stayed `queued` indefinitely after Redis restarted. Their
Celery messages lived only in Redis, which runs without persistence, so the
restart deleted them. The sweeper repairs `pending` jobs and expired
`running` jobs, but nothing looked at `queued` ones. Postgres said "queued",
Redis had no message, and nobody noticed.

## Timeline (UTC)

| Time     | Event |
| -------- | ----- |
| 19:02:43 | 20 ten-page PDFs uploaded (`chaos/upload.js`). 2 start parsing, 16 wait in the `parse` list, 2 are reserved by the workers (prefetch). |
| 19:02:59 | `docker compose restart redis`. `LLEN parse` goes from 16 to 0. |
| 19:03:02 | Workers log `Connection to broker lost`, reconnect within 3 s. The two running parses finish normally: their result goes to Postgres, and their ack is a no-op. |
| 19:05:43 | Still 16 `queued` jobs, oldest updated 19:02:43. Workers idle, parse queue empty. |
| 19:09:06 | Fix deployed, with the requeue delay lowered to 60 s for the test. |
| 19:09:3x | Sweeper logs `stale_jobs_requeued count=16`, later `count=3` (see below). |
| 19:11:41 | All 20 jobs `succeeded`, each with `attempts = 1`. |

## Detection

On the dashboard, the *Jobs by status* panel showed `document_parse queued`
flat at 16 while *Queue depth* showed `parse` at 0. Jobs waiting, with no
messages to carry them, is exactly the inconsistency to alert on.

## Root cause

The design calls the job table the outbox: Postgres is the source of truth,
and Redis only carries "job X is ready" messages. The sweeper covered two of
the three ways those messages fail:

| Message problem                         | Job state | Covered by                     |
| --------------------------------------- | --------- | ------------------------------ |
| Never published (API died, Redis down)  | `pending` | sweeper: publish when due      |
| Taken, then the worker died             | `running` | sweeper: lease expiry          |
| Published, then lost before it was taken | `queued`  | **nothing**                    |

Redis without persistence (`--save "" --appendonly no`, chosen on purpose)
makes the third case happen on every restart. Even with AOF, `everysec` can
lose the last second, and an operator can `FLUSHALL`.

## Fix

The sweeper got a third pass: **a `queued` job nobody has claimed for
`TODO_JOB_REQUEUE_AFTER_S` (default 10 minutes) is published again**, and its
`updated_at` is reset so it isn't republished on every sweep.

- Duplicates are safe by design: the claim is a conditional
  `UPDATE ... WHERE status IN ('pending', 'queued')`, so a second message for
  the same job finds nothing to claim. The test run shows it: 3 jobs were still
  honestly waiting in the queue after the (test-only) 60 s, got a second
  message, and still ran exactly once.
- The threshold trades recovery time for duplicates. 10 minutes is longer than
  the worst queue wait measured (3 minutes for a 100-document burst), so in
  normal operation it never fires.
- A partial index `(updated_at) WHERE status = 'queued'` keeps the pass cheap.
  It was built `CONCURRENTLY`: a plain `CREATE INDEX` blocks writes to
  `import_jobs` until it finishes.
- Test: `test_sweeper_requeues_jobs_whose_message_was_lost`.

## What went well

- Celery reconnected by itself. Running tasks finished and recorded their
  result in Postgres, because the outcome never depended on the ack.
  `worker_cancel_long_running_tasks_on_connection_loss=False` is now explicit:
  Celery 6 changes the default to cancelling them.
- No document or task was lost. The stored file and the job row were enough
  to start over.

## Follow-ups

- Alert, for 5 minutes (`on()` because the two sides have different labels):

  ```promql
  sum(todo_jobs{kind="document_parse", status="queued"}) > 0
    and on() sum(todo_queue_depth{queue="parse"}) == 0
  ```
- Consider Redis AOF in production anyway. It makes this rarer; the sweeper
  makes it harmless.
