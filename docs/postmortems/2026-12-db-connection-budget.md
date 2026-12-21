# Postmortem: connection exhaustion, and a budget that existed only on paper

**Date:** 2026-12-12 · **Scenario:** chaos test, Postgres `max_connections`
lowered while the API is pushed past its limit · **Severity:** 5 % of
requests failed with `503` while it lasted; recovered on its own

## Summary

With Postgres limited to 20 connections and the breakpoint load test running,
1,346 requests failed with `FATAL: sorry, too many clients already`, mapped to
`503 Service Unavailable` with `Retry-After: 5`. The API degraded the way it
should. Looking into it turned up two real problems:

1. **The connection budget in the design wasn't implemented.** design.md
   gives each worker process 2 connections (about 52 worst case). The worker
   code did pass a pool size of 2, but nothing limited its overflow, so each
   worker process could hold 2 + 5 (the default `TODO_DB_MAX_OVERFLOW`) = 7.
   Worst case: 4 × 10 (API) + 2 × 7 (parse) + 4 × 7 (sync) = **82**, against
   97 available. Not over the limit on paper, but with 30 more connections
   than the design said, and at `max_connections=20` far over.

   *(Corrected after review: an earlier version of this postmortem said the
   workers ran 5 + 5, for 100 worst case. The code passed `pool_size=2`; only
   the overflow was unlimited.)*
2. **The app connects as a superuser.** The image's `POSTGRES_USER` (`todo`)
   is a superuser, and the app uses it. Postgres keeps 3 connections for
   superusers (`superuser_reserved_connections`) so an admin can always get
   in during exactly this kind of incident. The app took those too, and
   `psql` was locked out along with everyone else.

## What happened, in numbers

| Run                                    | Failed requests | "too many clients" | Pool timeouts |
| -------------------------------------- | --------------- | ------------------ | ------------- |
| `max_connections=20`, breakpoint load  | 5.1 %           | 1,346              | 8             |
| `max_connections=60`, budget applied   | 0.05 %          | **0**              | 17            |

In normal operation the system uses few connections. At 287 req/s, every
process together held **18**: requests are short, and a pool only opens
connections it needs at the same moment. The budget only matters in overload,
which is when it matters most.

The 17 failures in the second run are pool timeouts (5 s) past the API's CPU
knee (see [load-test.md](../load-test.md)): requests waited for a CPU while
holding a connection. Shedding load with a 503 there is correct.

## Fix

- `compose.yaml` sets `TODO_DB_POOL_SIZE=2` and `TODO_DB_MAX_OVERFLOW=0` for both
  workers, with the budget written next to it. (The hard-coded `pool_size=2`
  in the worker was removed after review, so these settings are the one
  place the worker pool is sized.)

  | Service      | Processes | Pool + overflow | Max |
  | ------------ | --------- | --------------- | --- |
  | api          | 4         | 5 + 5           | 40  |
  | worker-parse | 2         | 2 + 0           | 4   |
  | worker-sync  | 4         | 2 + 0           | 8   |
  | **total**    |           |                 | **52** of 97 |

  A Celery worker process runs one task at a time and uses one connection at
  a time, so 2 is already slack.
- design.md's budget now points here.

## What went well

- No hangs. `pool_timeout=5` fails fast, the error handler turns
  `DependencyUnavailableError` into `503` + `Retry-After`, and `/readyz`
  reported healthy again as soon as load dropped.
- `pool_pre_ping=True` meant no request failed on a stale connection after the
  Postgres restarts this test needed.

## Follow-ups (not done)

- **Run the app as a non-superuser role** with only `SELECT, INSERT, UPDATE,
  DELETE` on its tables, and keep the owner role for migrations. That gives
  back the reserved admin connections and limits what a SQL injection could
  do. It needs an init script for the role and `ALTER DEFAULT PRIVILEGES` so
  new tables are covered; existing volumes need it applied by hand.
- Scaling the API to more replicas multiplies its 40. Past two or three
  replicas, put PgBouncer (transaction pooling) in front of Postgres instead
  of growing `max_connections`.
