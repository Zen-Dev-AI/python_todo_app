# Postmortem: an OOM-killed worker left its job stuck for minutes

**Date:** 2026-12-12 · **Scenario:** chaos test, parse worker limited to 600 MB
(`chaos/compose.oom.yaml`) · **Severity:** slow recovery (about 21 minutes
until a crashing document is given up on); no wrong results

## Summary

When the kernel kills a Celery child mid-task, Celery redelivers the message
at once (`task_acks_late` + `task_reject_on_worker_lost`). The redelivered
message reached a worker within milliseconds, but the job row still said
`running`, so the claim refused it as a duplicate and dropped the message. The
job then sat until its lease expired: parse lease = hard time limit (360 s) +
60 s = **7 minutes per attempt**. A document that OOMs every time needed three
of those, plus backoff, to end `dead`.

After the fix, the same document ended `dead` after its 3 attempts in
**50 seconds**.

## Timeline (UTC, after the fix)

| Time     | Event |
| -------- | ----- |
| 19:12:54 | One 10-page PDF uploaded. |
| 19:13:08 | `ForkPoolWorker-2 exited with 'signal 9 (SIGKILL)'`; `WorkerLostError`. |
| 19:13:08 | Message redelivered; `job_taken_over attempt=2`. |
| 19:13:21 | Killed again; `job_taken_over attempt=3`. |
| 19:13:41 | Killed again; redelivered; `job_killed_worker_lost`. The final redelivery logs `job_not_claimable redelivered=true` and is dropped. |
| 19:13:44 | Job `dead`, `error_code = worker_lost`, "the worker died on all 3 attempts". |

## Root cause

Two mechanisms each handled half of the problem:

- **Celery** knows the worker died and redelivers the message, but it can't
  touch our job row.
- **The job table** knows the job is "running", but it has no way to learn
  that the process running it is gone, except by waiting for the lease.

The conditional claim (`WHERE status IN ('pending', 'queued')`) is right for
plain duplicates, which must not steal a job that is really running. It was
too strict for this one case.

## Fix

A redelivered message may **take over** a running job. The claim accepts
`running` too when `delivery_info["redelivered"]` is set, and it still counts
the attempt and refuses at `max_attempts`, marking the job `dead` with
`worker_lost`. That limit matters: without it, a document that kills every
worker would loop forever through instant redeliveries.

Why is a redelivery proof that the previous holder is gone? Redis redelivers
in three cases:

1. `reject_on_worker_lost`: the child died. That is the case here.
2. The visibility timeout (1 hour) passed without an ack. Every task has a
   hard time limit far below 1 hour, so the original attempt was killed long
   before.
3. A worker shut down with messages prefetched but not started. Those jobs
   were never claimed (`queued`), so the normal claim handles them.

That argument depends on `time_limit < visibility_timeout`. A comment in
`adapters/queue.py` says so; changing either setting means rechecking it.

The flag was checked against the real system, not assumed: kombu's Redis
transport sets `delivery_info["redelivered"] = True` when it restores a
rejected message (`_do_restore_message`). The log line
`job_not_claimable redelivered=true` above comes from that flag.

Tests: `test_redelivered_message_takes_over_until_attempts_run_out`,
`test_redelivery_of_a_finished_job_is_ignored`.

## Related finding

With 1 GB the worker did *not* run out of memory: Docling needs about 1.4 GB
per process at peak, measured during the load test. The 6 GB limit leaves
plenty of room (see [load-test.md](../load-test.md)).

Since Docling's models now load when a process starts (see the
[slow-parse postmortem](2026-12-parse-timeout-misclassified.md)), a memory limit
below one process's model size would kill children *at startup* instead, in a
restart loop. The jobs would then wait in `queued` until memory is fixed,
which the stale-queued sweep from the
[Redis postmortem](2026-12-redis-restart-lost-jobs.md) covers. Alert on
`celery` restarting children (`ForkPoolWorker ... exited with 'signal 9'`) in
the logs.

## Follow-ups

- Lease length is still the recovery time when a whole *container* dies (the
  main process too: no redelivery until the visibility timeout). A heartbeat
  that renews a short lease while a task runs would shrink that; not worth
  it yet.
