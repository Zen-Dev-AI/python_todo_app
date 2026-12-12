# Implementation plan

_Last updated: 2026-12-12_

A Python service where "todo" is a simple domain and the learning is in how it's built.
Tasks come from three places: the API, uploaded documents (action items extracted) and
external APIs (GitHub issues). Imports and syncs run as background jobs.

Design: [design.md](design.md). Goals: the
[Python proficiency checklist](../../zen_dev_projects_planning/topics/learning/python-proficiency.md).

## Scope

**In:** everything runs locally in Docker Compose.

**Out for now:** AWS, CDK, CI/CD, frontend, real auth. The services stay container-friendly
(API, workers and scheduled jobs as separate processes, config from the environment), so
deploying them later (ECS, or Kubernetes in eks-platform) needs no code changes.

## Stack

| Concern | Pick |
| --- | --- |
| Runtime | Python 3.14 (standard build, not free-threaded) |
| Web | FastAPI, Uvicorn, Pydantic v2, pydantic-settings |
| Database | Postgres 18, SQLAlchemy 2.1 (async in the API), Alembic, psycopg 3 |
| Background jobs | Celery 5.7, Redis broker, Celery beat for schedules |
| Parsing | Docling (full install, ML models baked into the worker image) |
| HTTP, retries | httpx, tenacity |
| Logs, telemetry | structlog, OpenTelemetry → `grafana/otel-lgtm` (Grafana, logs, metrics, traces) |
| Tooling | uv, Ruff, ty (Pyright as fallback), pytest, pre-commit |
| Tests | pytest, anyio plugin, testcontainers, polyfactory, hypothesis, respx, time-machine, coverage.py |
| Load, faults | k6, Toxiproxy |

## Status (2026-12-12)

All eight phases are built and verified against the Compose stack. Where the
result differs from the plan:

- **Phase 3:** the `action-items` package builds (`uv build --package
  action-items`), and a `testpypi` index is configured, but it isn't published:
  that needs a TestPyPI account and token. See
  [its README](../packages/action_items/README.md).
- **Phase 4:** one sync job per repository rather than several repositories
  in one task. `TaskGroup` + semaphore fetch a repository's pages concurrently
  instead. Simpler retries and isolation; same concurrency lessons.
- **Phase 5:** [observability.md](observability.md). Building it found two
  bugs (traces cut at the broker; `asyncio.Runner` reusing the first task's
  context).
- **Phase 6:** [load-test.md](load-test.md). All API targets met; the
  2-minute job-lag target is missed for a 100-document burst (CPU bound).
- **Phase 7:** [chaos.md](chaos.md), five postmortems in
  [postmortems/](postmortems/). Two follow-ups left open on purpose: run the
  app as a non-superuser database role, and decide whether parse timeouts
  should be retried.

## Phases

| # | Phase | Done means | Checklist items |
| --- | --- | --- | --- |
| 0 | **Design** | `docs/design.md`: requirements, scale estimates, data model, API, job flow, failure modes, decisions | — |
| 1 | **Bootstrap** | uv project, Ruff, ty, pytest, pre-commit; one `check` command runs them all; settings from env; structlog JSON logs; `/healthz` and `/readyz`; Compose brings up API, Postgres and Redis healthy; `AGENTS.md` lists the check commands | §6 pyproject, uv; §5 pre-commit; §3 lifespan; §1 `pathlib`, `logging` |
| 2 | **Core task API** | CRUD with filters and cursor pagination; Alembic migrations tested up and down; repository + Unit of Work + service layer; RFC 9457 errors; `Idempotency-Key` on POST; optimistic locking with `If-Match`; integration tests on real Postgres | §4 all; §1 dataclasses, Enum, `Protocol`, generics, `Annotated`, `Self`, exception hierarchies, `raise from`; §3 `Depends`, middleware; §5 fixtures, parametrize, polyfactory, hypothesis, testcontainers, coverage |
| 3 | **Jobs + document import** | Upload → stored file → job row → `parse` queue → Docling → extractor → tasks. Job status endpoint; retries, time limits, sweeper; a poison document ends `dead`. The extractor is its own workspace package, published to TestPyPI | §1 generators, context managers, decorators, `TypedDict`, `Literal`; §2 processes vs threads; §6 uv workspaces, build backends, publishing |
| 4 | **GitHub sync** | Async httpx client with ETags, pagination and rate-limit handling; tenacity retries; repos synced concurrently with `TaskGroup` + semaphore under `asyncio.timeout`; upsert on external key; beat schedules due syncs | §2 TaskGroup, cancellation, timeout, semaphores, anyio; §3 tenacity; §5 respx, time-machine; §1 `zoneinfo`, `ExceptionGroup` / `except*` |
| 5 | **Observability** | OTel traces across API → Celery → DB and httpx; request and job IDs on every log line; RED metrics, queue depth, job duration; one trace shows a whole upload | §3 OpenTelemetry; §1 `contextvars` |
| 6 | **Load test** | k6 scenarios (CRUD mix, upload burst, sync storm) against Compose with fixed CPU and memory limits; p50/p95, error rate and queue lag compared with the design's estimates | §1 GIL (why the API runs several processes) |
| 7 | **Break it** | About five scenarios, each found through logs, metrics and traces, fixed, and written up in `docs/postmortems/`: slow or failing GitHub (Toxiproxy), Redis down, DB connection exhaustion, poison PDF, worker OOM-killed mid-task | §2 cancellation under failure; §1 error handling |
| 8 | **Write-up** | README with architecture diagram, key decisions, load test numbers and links to the postmortems | — |

Out of scope from the checklist: Django, Data & AI (§8). The only CLI is a small Typer one
(`todo migrate`, `todo enqueue-due-syncs`).

## Decided

- 2026-12-12: Celery (not Taskiq / Procrastinate), for learning the industry default.
- 2026-12-12: Docling, full install; image size is fine for now.
- 2026-12-12: Action items: rules first, behind an `ActionItemExtractor` interface so an LLM
  version can replace them later.
- 2026-12-12: No real auth: `owner_id` from an `X-User-Id` header.
- 2026-12-12: GitHub sync is one-way (pull issues); one token from the environment.
- 2026-12-12: Local dev in Docker Compose (Celery workers don't run on Windows).
- 2026-12-12: AWS, CDK and CI/CD removed for now.
