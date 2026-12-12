# Postmortem: a GitHub outage became a retry loop

**Date:** 2026-12-12 · **Scenario:** chaos test, 12 s of latency on every
GitHub response (Toxiproxy, `chaos/compose.chaos.yaml`) · **Severity:** load
on a struggling dependency; no wrong results

## Summary

Each sync job handled the slow GitHub correctly: 10 s read timeouts, 3 tries
with jittered backoff (tenacity), then the job went back to `pending` with a
growing delay, and after 3 job attempts it was `dead`. 9 requests over 3.3
minutes.

The scheduler undid that restraint. A source is due when `last_synced_at` is
older than 15 minutes, and a failed sync never updates `last_synced_at`. So
**29 seconds after the job died, the next scheduler run created a new one**,
and every source would do the same for as long as the outage lasted. With 50
repositories that is about 110 requests a minute at a service that is already
failing. That's how an outage turns into a retry storm.

## Timeline (UTC)

| Time     | Event |
| -------- | ----- |
| 19:20:41 | Latency toxic added (12 s on every response); sync requested. |
| 19:21:14 | Attempt 1 fails: `GitHub unavailable after 3 attempts: ReadTimeout`. `pending`, next try at +21 s. |
| 19:22:31 | Attempt 2 fails the same way. |
| 19:24:00 | Attempt 3 fails; job `dead`. |
| 19:24:29 | Scheduler creates a new sync job for the same source. |

## Root cause

"When should this source sync next?" was answered with "when did it last
*succeed*?". For a healthy source the two are the same. For a failing one,
success never comes, so it is always due.

## Fix

Sources gained `last_attempted_at`, set in the same transaction that creates
a sync job, from the scheduler or from `POST /sources/{id}/sync`. The
scheduler's "due" query uses it instead of `last_synced_at`. A source whose
sync failed now waits a full interval (15 minutes) before the next try, like
everyone else.

- Migration `schedule syncs by last attempt` adds the column and backfills it
  from `last_synced_at`. Without the backfill every source would look
  never-attempted after the deploy and they'd all sync in the same minute: a
  smaller storm of its own.
- The partial index moved from `last_synced_at` to `last_attempted_at`.
- Test: `test_a_failing_source_waits_a_full_interval`.

## What went well

- Timeouts were bounded at every level: httpx 10 s per request, tenacity 3
  tries, `asyncio.timeout` 90 s per sync, Celery soft limit 120 s. Nothing
  hung.
- One job per repository: a failing repository can't fail or slow down the
  others' jobs.
- Rate limits are handled separately: a `403`/`429` with
  `x-ratelimit-remaining: 0` reschedules the job for GitHub's reset time.

## Follow-ups

- Per-source exponential backoff across jobs (15 min, 30 min, 1 h...) if real
  outages show 15 minutes is still too eager. A circuit breaker shared by all
  sources would go further, but one GitHub status page outage a year doesn't
  justify it yet.
