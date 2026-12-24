# python_todo_app

A task service built as a learning project to production standards. Tasks
come from three places:

- the **REST API**;
- **uploaded documents** (PDF, DOCX, Markdown), with action items extracted
  by a background job;
- **GitHub issues**, synced on a schedule by a background job.

It was built in phases (design, build, deploy, load test, break it, write
up), each in [docs/plan.md](docs/plan.md). The design, with its estimates and
trade-offs, is in [docs/design.md](docs/design.md).

To learn from it, start with [concepts/](concepts/README.md): the ideas in
plain words, a reading order, and questions to test yourself. Each main folder
has a `README.md` with the real code and something to try.

## Architecture

```mermaid
flowchart LR
    client([Client / k6]) -->|HTTP| api[api<br/>FastAPI + Uvicorn]
    api -->|SQL| pg[(Postgres)]
    api -->|write file| store[(File storage<br/>volume or S3)]
    api -->|publish| redis[(Redis broker)]
    beat[beat<br/>Celery beat] -->|publish| redis
    redis -->|queue: parse| wp[worker-parse<br/>Celery + Docling]
    redis -->|queue: sync| ws[worker-sync<br/>Celery + httpx]
    wp --> pg
    wp -->|read file| store
    ws --> pg
    ws -->|HTTPS| gh[GitHub API]
    api & wp & ws -.->|OTLP| otel[otel-lgtm<br/>Grafana]
```

- **Postgres is the source of truth for jobs.** Redis only carries "job X is
  ready" messages, which can be lost or duplicated. Every job state change is
  a conditional `UPDATE`, so a duplicate does nothing, and a sweeper
  republishes lost messages and recovers jobs whose worker died.
- **Ports and adapters.** Domain and services don't import FastAPI, Celery or
  SQLAlchemy. Entry points (routes, Celery tasks, CLI) are thin. The API is
  async; Celery tasks run the same async services on a per-process
  `asyncio.Runner`.
- **Every import is idempotent**: tasks are upserted on an external key
  (`github:<repo>:<issue>`, `document:<sha256>:<n>`), so running a job twice is
  harmless.
- The action-item extractor is its own package,
  [`packages/action_items`](packages/action_items), with no dependencies.

## Run it

Needs Docker and [uv](https://docs.astral.sh/uv/).

```sh
docker compose up -d --build       # API :8000, Grafana :3000, fake GitHub :9000
curl localhost:8000/readyz
```

Uploads go to a volume the API and worker share. To run on S3 instead (a local
S3-compatible server, no shared volume), add the overlay:

```sh
docker compose -f compose.yaml -f compose.s3.yaml up -d --build
```

The first build takes a while: the worker image is 3.9 GB (CPU-only torch and
Docling's models, downloaded at build time).

```sh
H='X-User-Id: alice'
curl -H "$H" -H 'Content-Type: application/json' localhost:8000/v1/tasks -d '{"title": "Write the README"}'
curl -H "$H" -F file=@notes.pdf localhost:8000/v1/documents          # 202 + a job to poll
curl -H "$H" localhost:8000/v1/jobs/<job id>
curl -H "$H" -H 'Content-Type: application/json' localhost:8000/v1/sources \
     -d '{"repo_owner": "acme", "repo_name": "api"}'                  # synced every 15 minutes
```

`X-User-Id` stands in for authentication: every query is scoped by owner, so
real auth only changes how that value is obtained. API docs:
<http://localhost:8000/docs>. GitHub is a local fake by default; set
`TODO_GITHUB_API_URL=https://api.github.com` and `TODO_GITHUB_TOKEN` for the
real one.

Development:

```sh
uv sync
uv run scripts/check.py            # format, lint, types, tests (Docker for integration tests), coverage
uv run scripts/check.py --fast     # no Docker
uv run pre-commit install
```

## Numbers

From [docs/load-test.md](docs/load-test.md), on a laptop with the CPU limits
in `compose.yaml`:

| | Target | Measured |
| --- | --- | --- |
| Task API reads at 200 req/s | p95 < 100 ms | **7.4 ms** |
| Task API writes at 20 req/s | p95 < 200 ms | **20.0 ms** |
| Errors | < 0.1 % | **0 %** |
| API capacity, 2 CPUs (p95 ≈ 100 ms) | 15 req/s peak | **~360 req/s** (~570 without tracing) |
| Document parse | ~1 s/page | **1.6 s/page**, 1.4 GB per process |
| 100 documents at once, job lag p95 | < 2 min | **3 min** (queue wait; CPU bound) |
| Repeat GitHub syncs answered by ETag | most | **100 %** `304` |

Tracing every request costs about a third of the API's throughput; sampling
10 % of traces wins most of it back (`TODO_OTEL_TRACE_SAMPLE_RATIO`).

## What broke, and what changed

Each failure was caused on purpose, found through the dashboard, logs and
traces, fixed with a regression test, and written up
([docs/chaos.md](docs/chaos.md)):

- [Redis restart lost queued jobs for good](docs/postmortems/2026-12-redis-restart-lost-jobs.md):
  the sweeper now republishes jobs queued for too long.
- [An OOM-killed worker's job waited out a 7-minute lease](docs/postmortems/2026-12-worker-oom-slow-recovery.md):
  a redelivered message now takes the job over at once.
- [The connection budget existed only in the design](docs/postmortems/2026-12-db-connection-budget.md),
  and the app connects as a superuser.
- [A GitHub outage became a retry loop](docs/postmortems/2026-12-github-outage-retry-storm.md):
  scheduling now counts attempts, not successes.
- [Parse timeouts were hidden inside Docling's errors](docs/postmortems/2026-12-parse-timeout-misclassified.md),
  and model loading counted against the time limit.

Building the observability found two more
([docs/observability.md](docs/observability.md)): traces stopped at the
broker, and `asyncio.Runner` leaked the first task's context into every later
one.

## At 10x

What breaks first at ten times the design load, from the load test numbers
([docs/scaling-and-cost.md](docs/scaling-and-cost.md)):

1. **Parsing**, which is already at capacity at 1x. 10x needs about 22 processes
   on 44 CPUs, so: more workers scaled on queue depth, on several hosts, with
   uploads on S3 (`TODO_STORAGE_BACKEND=s3`) in place of the shared volume.
2. **Database connections**, because of those workers: 92 of 97. Add PgBouncer.
3. **GitHub's rate limit**, only when backfilling many big repositories at once.

The API doesn't break: 150 req/s is well under the ~360 it handled on 2 CPUs.

## Cost

About **$390 a month** on AWS at the design load, on-demand, with a single-AZ
database. It's an estimate, nothing is deployed. The parse worker is $144 of it
and idle most of the day; scaling it to zero would save about $126.
[Assumptions, prices and sources](docs/scaling-and-cost.md#monthly-cost-on-aws).

## My role

<!-- TODO(Mo): write this section. -->

## What I'd do differently

<!-- TODO(Mo): write this section. -->

## Key decisions

Full table in [design.md, section 8](docs/design.md#8-key-decisions-and-trade-offs).

| Decision | Why | Given up |
| --- | --- | --- |
| Celery + Redis | The industry default; learning its sharp edges is the point | Native async, transactional enqueue |
| Job state in Postgres, commit then publish, sweeper | One source of truth; the job table is the outbox | Up to 10 minutes to recover a lost message |
| Async API, sync Celery tasks over `asyncio.Runner` | One async code path for services and repositories | Glue code; event-loop-bound resources need care |
| Two queues, two worker services | Parsing (CPU, memory) can't starve syncs | One more process |
| Docling, full install | Best layout quality on PDFs and DOCX | 3.9 GB image, 1.4 GB per process |
| UUIDv7 keys, cursor pagination | Index-friendly, time-ordered; constant cost per page | No "jump to page 50" |
| Optimistic locking (`If-Match`), `Idempotency-Key` | Lost updates and retried POSTs are caught without locks | Clients send a version / key |

## Layout

```text
src/todo_app/
  domain/          entities, errors (no framework imports)
  services/        use cases; ports.py holds the interfaces they depend on
  adapters/        Postgres, Redis/Celery, files, Docling, GitHub
  entrypoints/     api/ (FastAPI), worker/ (Celery), cli.py (Typer)
packages/action_items/   the extraction library
migrations/        Alembic
observability/     Grafana dashboard (generated by build_dashboard.py)
loadtest/          k6 scenarios
chaos/             Toxiproxy overlay and fault-injection helpers
tools/             fake GitHub, sample documents
docs/              design, plan, results, scaling and cost, postmortems
concepts/          the ideas, in reading order
scripts/           the checks
```

Stack: Python 3.14, FastAPI, Pydantic v2, SQLAlchemy 2 + Alembic on Postgres
18, Celery 5.7 with Redis 8, Docling, httpx, tenacity, structlog,
OpenTelemetry, uv, Ruff, ty, pytest, k6, Toxiproxy.
