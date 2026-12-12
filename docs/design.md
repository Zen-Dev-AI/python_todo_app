# System design: python-todo-app

_Phase 0 of the [plan](plan.md). Last updated: 2026-12-12. Status: draft for review._

Written as a system design answer: requirements, estimates, data model, API, the background
job flow, failure modes and the trade-offs behind each choice. Load test results (Phase 6)
get compared with the estimates in section 3.

## 1. Requirements

### Functional

1. **Tasks via API:** create, read, update, delete and list tasks. Filter by status, source
   and due date. Paginate.
2. **Tasks from documents:** upload a PDF, DOCX or Markdown file. A background job parses it,
   extracts action items and creates one task per item. The client polls a job to see
   progress and results.
3. **Tasks from GitHub:** register a repository. A scheduled background job pulls its open
   issues and creates or updates one task per issue. A sync can also be triggered by hand.
4. **Job visibility:** every import and sync is a job with a status, attempt count, error
   and stats (tasks created / updated).

### Non-functional

- **Correct under retries:** every job may run more than once (at-least-once delivery).
  Running it twice must not create duplicate tasks.
- **Degrades, doesn't fall over:** if Redis or GitHub is down, the task API keeps working,
  and jobs catch up when the dependency comes back.
- **Isolation:** a document that crashes or hangs the parser must not block other documents
  or any GitHub sync.
- **Observable:** every request and job is traceable end to end through logs, metrics and
  traces, sharing one request or job ID.
- **Container-friendly:** API, workers, scheduler and migrations are separate processes,
  configured only through environment variables, logging JSON to stdout.

### Out of scope (v1)

Real auth (an `X-User-Id` header stands in), a frontend, writing back to GitHub, scanned
documents that need cloud OCR, LLM extraction, AWS.

## 2. Architecture

```mermaid
flowchart LR
    client([Client / k6]) -->|HTTP| api[api<br/>FastAPI + Uvicorn]
    api -->|SQL| pg[(Postgres)]
    api -->|write file| store[(File storage<br/>local volume)]
    api -->|publish| redis[(Redis broker)]
    beat[scheduler<br/>Celery beat] -->|publish| redis
    redis -->|queue: parse| wp[worker-parse<br/>Celery + Docling]
    redis -->|queue: sync| ws[worker-sync<br/>Celery + httpx]
    wp --> pg
    wp -->|read file| store
    ws --> pg
    ws -->|HTTPS| gh[GitHub API]
    api & wp & ws -.->|OTLP| otel[otel-lgtm<br/>Grafana]
```

| Process | Command (roughly) | Scales by |
| --- | --- | --- |
| `api` | `uvicorn todo_app.entrypoints.api:app --workers N` | more processes / replicas |
| `worker-parse` | `celery -A todo_app.entrypoints.worker worker -Q parse --concurrency 2` | replicas; memory bound |
| `worker-sync` | `celery ... worker -Q sync --concurrency 4` | replicas; I/O bound |
| `scheduler` | `celery ... beat` | exactly one |
| `migrate` | `todo migrate` (one-off, runs before the others start) | — |

**Code structure:** ports and adapters ("Cosmic Python"). The domain and services know nothing
about FastAPI, Celery or SQLAlchemy. Entry points (HTTP routes, Celery tasks, CLI) are thin:
they parse input, call a service inside a Unit of Work and map the result.

```
src/todo_app/
  domain/        entities, value objects, domain errors
  services/      use cases; depend on ports (Protocols) + UnitOfWork
  adapters/      db/, storage/, parsing/, sources/github/
  entrypoints/   api/, worker/, cli/
packages/action_items/   standalone extractor library (no Docling dependency)
```

## 3. Scale estimates

These are targets for a mid-sized internal tool, chosen so the numbers are big enough to
matter in the load test while still fitting on a laptop.

**Assumptions:** 10,000 users, 1,000 active per day. Each active user makes ~100 task API
calls a day, 90% reads. 1,000 documents uploaded a day. 50 GitHub repositories synced every
15 minutes. Peak hour = 4× the average hour; traffic is concentrated in an 8-hour workday.

### Task API

- 1,000 users × 100 calls = 100,000 calls/day.
- Over an 8-hour day: 100,000 / 28,800 s ≈ **3.5 req/s average**, ~**15 req/s** at 4× peak.
- The load test target goes well past that: **200 req/s reads, 20 req/s writes**, to find
  where the system breaks rather than prove it copes with normal traffic.
- Latency targets (on Compose, fixed resource limits): **p95 < 100 ms reads, < 200 ms
  writes**, error rate < 0.1%.

### Documents

- Size: average 2 MB / 10 pages, maximum 20 MB / 50 pages (enforced; larger → `413`).
- Storage: 1,000 × 2 MB = **2 GB/day**, ~60 GB/month. Retention: originals deleted after 30
  days (later; v1 keeps them).
- Parse cost: Docling on CPU with layout models, assume **~1 s/page**. Average document ≈ 10 s,
  worst case ≈ 50 s (and a pathological one may hang; see time limits).
- Throughput: peak hour ≈ 1,000 × 4 / 8 = 500 documents × 10 s = 5,000 CPU-seconds/hour
  ≈ **1.4 parse processes busy**. Two parse processes cover the peak; a burst queues up and
  drains, which the load test measures as queue lag.
- Memory: Docling + models ≈ 2–3 GB per process (to be measured in Phase 3). Two processes →
  the `worker-parse` container needs ~6 GB. This is the most expensive part of the system.
- Output: ~5 action items per document → 5,000 new tasks/day.
- End-to-end target: upload accepted p95 < 1 s; **job finished p95 < 2 minutes** at peak.

### GitHub sync

- 50 repos × 4 syncs/hour = **200 sync runs/hour**, each at least one request.
- GitHub allows 5,000 requests/hour per token. Conditional requests (`If-None-Match` with the
  stored ETag) that come back `304 Not Modified` don't count against that limit, so a steady
  state uses very little of it.
- First sync of a big repository: 5,000 issues / 100 per page = 50 requests. Backfilling all
  50 repos at once could need 2,500 requests: half the hourly budget. Hence a concurrency
  limit (semaphore) and rate-limit-aware backoff.

### Database

- Tasks: 10,000 users × 500 tasks ≈ 5M rows long term, ~1 KB each ≈ **5 GB** with indexes.
  Comfortably one Postgres instance; no partitioning.
- Connections: API 4 processes × (pool 5 + overflow 5) = 40; parse 2 + sync 4 processes ×
  pool 2 = 12; beat ~1. **~55 at most**, under Postgres's default `max_connections` of 100.
  Phase 7 lowers that limit on purpose to cause exhaustion.

## 4. Data model

All IDs are UUIDv7 (time-ordered, so B-tree inserts stay at the end of the index; Python
3.14's `uuid.uuid7()` generates them). All timestamps are `timestamptz`, stored in UTC.

```mermaid
erDiagram
    documents ||--o{ import_jobs : "parsed by"
    sources ||--o{ import_jobs : "synced by"
    import_jobs ||--o{ tasks : "created / updated"
    documents {
        uuid id PK
        text owner_id
        text filename
        text content_type
        bigint size_bytes
        text sha256
        text storage_key
        timestamptz created_at
    }
    sources {
        uuid id PK
        text owner_id
        text provider "github"
        jsonb config "owner, repo"
        text etag
        timestamptz last_synced_at
        bool enabled
    }
    import_jobs {
        uuid id PK
        text owner_id
        text kind "document_parse | github_sync"
        text status
        int attempts
        int max_attempts
        uuid document_id FK
        uuid source_id FK
        text error_code
        text error_detail
        jsonb stats
        timestamptz created_at
        timestamptz started_at
        timestamptz finished_at
    }
    tasks {
        uuid id PK
        text owner_id
        text title
        text description
        text status "todo | in_progress | done"
        timestamptz due_at
        text source "api | document | github"
        text external_key
        uuid import_job_id FK
        int version
        timestamptz created_at
        timestamptz updated_at
    }
```

Plus `idempotency_keys (owner_id, key) PK, request_hash, response_status, response_body,
expires_at` for `POST` retries.

**Constraints and indexes that matter:**

- `tasks UNIQUE (owner_id, source, external_key) WHERE external_key IS NOT NULL`: what makes
  imports idempotent. `external_key` is `github:<repo_id>:<issue_id>` or
  `document:<sha256>:<item_index>`. A re-run does `INSERT ... ON CONFLICT DO UPDATE`.
- `tasks (owner_id, status, created_at, id)`: the main list query and its cursor.
- `documents UNIQUE (owner_id, sha256)`: uploading the same file twice returns the existing
  document and job instead of parsing it again.
- `import_jobs (status, created_at)`: for the sweeper.
- `tasks.version`: optimistic locking. `PATCH` requires `If-Match: "<version>"` and the update
  is `... WHERE id = :id AND version = :expected`; zero rows updated → `412`.

## 5. API

All routes under `/v1`, JSON, and every request needs `X-User-Id` (stand-in for auth).
Errors use RFC 9457 `application/problem+json` with a stable `type` per domain error.

| Method | Path | Notes |
| --- | --- | --- |
| `POST` | `/tasks` | `Idempotency-Key` honoured; `201` |
| `GET` | `/tasks` | `status`, `source`, `due_before`, `limit`, `cursor`; returns `next_cursor` |
| `GET` | `/tasks/{id}` | `ETag: "<version>"` |
| `PATCH` | `/tasks/{id}` | requires `If-Match`; `412` on conflict |
| `DELETE` | `/tasks/{id}` | `204` |
| `POST` | `/documents` | multipart upload; `202` with the job; `413` / `415` on bad input |
| `GET` | `/documents/{id}` | metadata and latest job |
| `GET` | `/jobs/{id}` | status, attempts, error, stats |
| `GET` | `/jobs` | filter by `status`, `kind` |
| `POST` | `/sources` | register a GitHub repo |
| `GET` / `DELETE` | `/sources`, `/sources/{id}` | |
| `POST` | `/sources/{id}/sync` | `202` with the job; `409` if one is already running |
| `GET` | `/healthz` | liveness: the process is up (no dependency checks) |
| `GET` | `/readyz` | readiness: Postgres and Redis reachable |

**Cursor pagination, not offset:** `OFFSET 10000` makes Postgres read and throw away 10,000
rows, and rows shift between pages when tasks are inserted. A cursor (the last row's
`(created_at, id)`, base64-encoded) is a single index seek and stable.

## 6. Background jobs

### Job state machine

```mermaid
stateDiagram-v2
    [*] --> pending: row committed
    pending --> queued: published to Redis
    queued --> running: worker picks it up
    running --> succeeded
    running --> queued: retryable error, attempts < max
    running --> dead: non-retryable, or attempts = max
    pending --> queued: sweeper re-publishes (publish failed)
    running --> queued: sweeper (worker died, lease expired)
    succeeded --> [*]
    dead --> [*]
```

Every transition is a conditional update, e.g. `UPDATE import_jobs SET status = 'running',
attempts = attempts + 1, started_at = now() WHERE id = :id AND status = 'queued'`. If it
updates zero rows, another worker already has the job (a duplicate delivery), and this one
exits without doing anything.

### Enqueueing: commit first, then publish

The API writes the document and job row, **commits**, then publishes the Celery message.
Publishing inside the transaction would be wrong: the worker could receive the message before
the commit and not find the row.

The gap: if the process dies, or Redis is down, between the commit and the publish, the job
stays `pending` forever. The **sweeper** (a beat task every minute) closes that gap: it
re-publishes jobs `pending` for more than a minute, and requeues `running` jobs whose
`started_at` is older than the hard time limit (the worker died). This is a lighter version of
the transactional outbox pattern; the job table *is* the outbox.

### Celery settings that matter

| Setting | Value | Why |
| --- | --- | --- |
| `task_acks_late` | `True` | Ack after the task finishes, so a crashed worker's task gets redelivered |
| `task_reject_on_worker_lost` | `True` | Requeue when the worker process is killed (e.g. OOM) |
| `worker_prefetch_multiplier` | `1` | Don't let one worker hoard long parse jobs |
| `task_soft_time_limit` / `task_time_limit` | parse: 300 s / 360 s; sync: 120 s / 150 s | Bounds a hanging document; soft limit raises inside the task so it can record the failure |
| `worker_max_tasks_per_child` | parse: 50 | Recycle processes to contain memory growth from the ML models |
| `broker_transport_options.visibility_timeout` | 3,600 s | Must exceed the longest task, or Redis redelivers a task that is still running |
| `task_ignore_result` | `True` | Job state lives in Postgres; no result backend needed |
| task routes | `parse`, `sync` queues | A burst of documents can't delay syncs, and vice versa |

### Document import flow

1. `POST /documents`: stream the upload to storage while computing SHA-256 and enforcing the
   20 MB limit; sniff the real file type (not just the declared `Content-Type`).
2. Insert `documents` + `import_jobs (pending)`, commit, publish to `parse`, mark `queued`.
3. Worker: claim the job (`queued → running`), convert with Docling to a `DoclingDocument`,
   export to Markdown.
4. Run the `ActionItemExtractor` over the Markdown → a list of `ActionItem(title, assignee,
   due, source_line)`.
5. Upsert tasks by `external_key`, record stats, mark `succeeded` — all in one transaction.

**Extraction rules (v1):** Markdown checkboxes (`- [ ] ...`), lines starting with `TODO:`,
`Action:` or `AI:`, list items under an "Action items" / "Next steps" heading, and
"`<Name>` will `<verb>` ..." sentences. Assignee and due date parsed when present ("by
Friday" resolved against the document's upload time and the user's time zone). The
extractor lives in `packages/action_items` and takes plain text, so it's testable with
hypothesis and publishable on its own; an LLM implementation of the same `Protocol` can
replace it later.

### GitHub sync flow

1. Beat runs `enqueue_due_syncs` every minute: for each enabled source whose
   `last_synced_at` is older than 15 minutes and with no job running, create a job and
   publish it to `sync`.
2. Worker: `GET /repos/{owner}/{repo}/issues?state=all&since=<last_synced_at>&per_page=100`
   with `If-None-Match: <etag>`. `304` → nothing to do. Otherwise follow `Link` headers for
   pagination; skip entries that are pull requests (the issues API returns both).
3. Upsert tasks by `external_key`; closed issue → task `done`.
4. Save the new ETag and `last_synced_at` in the same transaction as the upserts.

Several sources are synced concurrently inside one task run with `asyncio.TaskGroup`, limited
by an `asyncio.Semaphore` and bounded by `asyncio.timeout`. Retries (tenacity) on connection
errors, `5xx` and `429`; on `403` with `x-ratelimit-remaining: 0`, wait until
`x-ratelimit-reset` instead of retrying blindly.

### Async in Celery

Celery tasks are plain synchronous functions. The API is async, and so are the services and
repositories (one code path, not two). Each Celery worker process creates one
`asyncio.Runner` when it starts (the `worker_process_init` signal) and runs each task's
coroutine on it. Calling `asyncio.run()` per task instead would create a new event loop each
time, and pooled async DB connections can't be shared between event loops.

Docling itself is synchronous and CPU-bound, so the parse task calls it directly in the
worker process (prefork pool: one task per process, so blocking is fine there).

## 7. Failure modes

| Failure | What happens | Mitigation | Break-it scenario |
| --- | --- | --- | --- |
| Redis down when the API publishes | Publish raises after the commit | Catch it, return `202` anyway with the job `pending`; the sweeper publishes when Redis is back. `/readyz` reports not-ready | ✔ |
| Redis down while workers run | Workers lose the broker connection | Celery reconnects; unacked tasks are redelivered | ✔ |
| Worker killed mid-task (OOM, deploy) | Task never acked | `acks_late` + `reject_on_worker_lost` redeliver it; conditional state update + upserts make the rerun safe | ✔ |
| Poison document (hangs or crashes the parser) | Redelivered forever | Time limits; `attempts` counted in Postgres (survives crashes, unlike Celery's in-memory retry count); at `max_attempts` → `dead` | ✔ |
| Duplicate delivery | Same job runs twice | Conditional `queued → running` claim; upserts on `external_key` | — |
| GitHub slow or failing | Sync tasks hang or error | httpx timeouts, tenacity backoff with jitter, `asyncio.timeout` per repo, soft time limit; one failing repo doesn't fail the others (`except*` over the task group) | ✔ |
| GitHub rate limit | `403` / `429` | Honour `x-ratelimit-reset` / `Retry-After`; ETags keep steady-state usage near zero | — |
| DB connection exhaustion | Requests wait on the pool, then time out | Bounded pool sizes, `pool_timeout` → `503` with `Retry-After` instead of hanging; connection budget in section 3 | ✔ |
| Postgres down | Everything that writes fails | `/readyz` fails; API returns `503`; workers' tasks fail and retry with backoff | — |
| Huge or malicious upload | Memory, disk, zip bomb in a DOCX | Streamed upload with 20 MB cap; file-type sniffing; parse time and memory limits | — |
| Slow client upload | Holds an API worker | Async API: an upload in progress doesn't block other requests | — |

## 8. Key decisions and trade-offs

| Decision | Why | Given up |
| --- | --- | --- |
| Celery + Redis | The industry default; learning its sharp edges is the point | Native async (Taskiq), transactional enqueue (Procrastinate), a dead-letter queue (Dramatiq) |
| Job state in Postgres, no result backend | One source of truth the API can read even when Redis is down | Celery's built-in result API |
| Commit, then publish, plus a sweeper | Simple, and the job table doubles as the outbox | Up to a minute's delay when a publish fails |
| Async API, sync Celery tasks over an `asyncio.Runner` | One async code path for services and repositories | Some glue code; must take care with event-loop-bound resources |
| psycopg 3 for everything | One driver, both sync (Alembic) and async (app) | asyncpg is somewhat faster |
| Two queues, two worker services | Parsing (CPU, memory heavy) can't starve syncs | One more process to run |
| Docling, full install | Best layout quality on PDFs and DOCX | Multi-GB worker image, slow start, ~2–3 GB per process |
| Rule-based extraction behind a `Protocol` | Deterministic, free, testable; swap in an LLM later | Misses action items written as free-form prose |
| UUIDv7 keys | Safe to expose, generated in the app, index-friendly | 16 bytes vs 8 for `bigint` |
| Cursor pagination | Constant cost per page, stable while rows are added | No "jump to page 50" |
| Optimistic locking with `If-Match` | Lost updates are caught without holding locks | Clients must send the version |
| Celery beat for schedules | Learn Celery's scheduler; schedules live with the code | Exactly one beat may run. On Kubernetes, a CronJob running `todo enqueue-due-syncs` replaces it |
| `X-User-Id` header for owner | Every query is scoped by owner from day one, so adding real auth is an adapter change | Anyone can claim any user (fine locally) |

## 9. Open questions

- Docling's real speed and memory per page on this machine (measure in Phase 3; update
  section 3).
- Whether rule-based extraction is good enough on real meeting notes (collect ~20 sample
  documents in Phase 3 as test fixtures).
- Task API latency on Compose vs the targets (Phase 6).
