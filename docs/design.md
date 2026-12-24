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
    api -->|write file| store[(File storage<br/>local volume or S3)]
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

```text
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

- Size: average 2 MB / 10 pages, maximum 20 MB (the API answers `413`) and,
  for a PDF, 50 pages (the worker ends the job `dead`; see section 6).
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
- First sync of a big repository: 5,000 issues / 100 per page = 50 requests, which is also
  the cap per sync (a bigger repository finishes over the next syncs). Backfilling all 50
  repos at once could need 2,500 requests: half the hourly budget. Hence sequential requests
  within a sync, a bounded number of sync processes, and rate-limit-aware backoff.

### Database

- Tasks: 10,000 users × 500 tasks ≈ 5M rows long term, ~1 KB each ≈ **5 GB** with indexes.
  Comfortably one Postgres instance; no partitioning.
- Connections: API 4 processes × (pool 5 + overflow 5) = 40; parse 2 + sync 4 processes ×
  (pool 2 + overflow 0) = 12; beat 0 (it only publishes). **~52 at most**, under Postgres's
  default `max_connections` of 100 (97 for normal users). Every process reads its pool from
  `TODO_DB_POOL_SIZE` / `TODO_DB_MAX_OVERFLOW`; `compose.yaml` sets 2 / 0 for the workers.
  Phase 7 found the workers' overflow was never limited
  ([postmortem](postmortems/2026-12-db-connection-budget.md)).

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
        text repo_owner
        text repo_name
        text etag
        timestamptz sync_cursor "newest updated_at seen"
        timestamptz last_synced_at "last successful sync"
        timestamptz last_attempted_at "last sync job created: the schedule clock"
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
        timestamptz available_at "publish / retry not before"
        timestamptz lease_expires_at "while running"
        timestamptz created_at
        timestamptz updated_at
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

Plus `idempotency_keys`: `(owner_id, key)` primary key, `request_hash`, `status_code`,
`response_body`, `created_at`, `expires_at` (24 hours after first use), for `POST /tasks`
retries. An expired key is free again: `reserve` takes it over in the same `INSERT ... ON
CONFLICT DO UPDATE ... WHERE expires_at <= now()`, and the sweeper deletes expired rows.

**Constraints and indexes that matter:**

- `tasks UNIQUE (owner_id, source, external_key) WHERE external_key IS NOT NULL`: what makes
  imports idempotent. `external_key` is `github:<owner>/<repo>:<issue_id>` or
  `document:<sha256>:<item_index>`. A re-run does `INSERT ... ON CONFLICT DO UPDATE`.
  **Known limit:** the GitHub key uses the repository's *name*, not its numeric ID. If a
  repository is renamed, GitHub redirects the old URL (`301`), which the client treats as a
  non-retryable error, so the source's syncs go `dead`; registering the new name then gives
  new keys, and every issue becomes a second task next to the old one. The fix is to store
  GitHub's repository ID on `sources` (read once when the source is added) and key on it,
  with a migration that rewrites existing keys; not done in v1.
- `tasks (owner_id, id)` and `tasks (owner_id, status, id)`: the list queries and their cursor.
- `documents UNIQUE (owner_id, sha256)`: uploading the same file twice returns the existing
  document and job instead of parsing it again. The exception: if its latest parse job is
  `dead` (or it has none), the upload starts a new parse job and restores the stored file
  from the upload's bytes. `import_jobs UNIQUE (document_id) WHERE status IN ('pending',
  'queued', 'running')` makes "one active parse per document" a database rule, so two
  re-uploads at once start one parse.
- Partial indexes for the sweeper, one per pass: `(available_at) WHERE status = 'pending'`,
  `(lease_expires_at) WHERE status = 'running'`, `(updated_at) WHERE status = 'queued'`.
  They stay small: finished jobs, the vast majority, aren't in them.
- `import_jobs UNIQUE (source_id) WHERE status IN ('pending', 'queued', 'running')`: one
  active sync per source.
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
| `POST` | `/documents` | multipart upload; `202` with the job (new document, or a `dead` one parsed again); `200` with the existing document otherwise; `413` / `415` on bad input |
| `GET` | `/documents/{id}` | metadata and latest job |
| `GET` | `/jobs/{id}` | status, attempts, error, stats |
| `GET` | `/jobs` | filter by `status`, `kind` |
| `POST` | `/sources` | register a GitHub repo |
| `GET` / `DELETE` | `/sources`, `/sources/{id}` | |
| `POST` | `/sources/{id}/sync` | `202` with the job; `409` if one is already running |
| `GET` | `/healthz` | liveness: the process is up (no dependency checks) |
| `GET` | `/readyz` | readiness: Postgres and Redis reachable (not file storage, on purpose: section 6) |

**Cursor pagination, not offset:** `OFFSET 10000` makes Postgres read and throw away 10,000
rows, and rows shift between pages when tasks are inserted. A cursor (the last row's
`id`, base64url-encoded) is a single index seek and stable. IDs are UUIDv7, so ordering by
`id` is ordering by creation time, and one column is enough for the cursor.

## 6. Background jobs

### Job state machine

```mermaid
stateDiagram-v2
    [*] --> pending: row committed
    pending --> queued: published to Redis
    queued --> running: worker picks it up
    running --> succeeded
    pending --> running: worker got the message before "queued" was written
    running --> pending: retryable error, attempts < max (available_at = now + backoff)
    running --> dead: non-retryable, or attempts = max
    running --> pending: lease expired (sweeper) or message redelivered: worker_lost
    queued --> queued: sweeper re-publishes (message lost, e.g. Redis restarted)
    succeeded --> [*]
    dead --> [*]
```

Every transition is a conditional update. The claim is `UPDATE import_jobs SET status =
'running', attempts = attempts + 1, lease_expires_at = :until WHERE id = :id AND attempts <
max_attempts AND (status = 'queued' OR (status = 'pending' AND (attempts = 0 OR available_at
<= now())))`. If it updates zero rows, the job isn't this message's to run (a duplicate
delivery, or a finished job), and the worker exits without doing anything. A `pending` job
that has never run is claimable because the worker can receive the message before the API
has marked the job `queued` (the trace in [observability.md](observability.md) shows exactly
that); a `pending` job waiting out a retry backoff is not, so a stale duplicate can't start
the retry early.

Every way an attempt can end badly (an error, an expired lease, a redelivery proving the
worker died) goes through one statement, `fail_attempt`: `SET status = CASE WHEN :retryable
AND attempts < max_attempts THEN 'pending' ELSE 'dead' END, ...`. The database decides from
the row itself, so a worker, the sweeper and a redelivery can't disagree about the count.
`succeed` and `fail_attempt` are fenced with `AND attempts = :attempt`: an attempt whose
lease ran out, and whose job was retried by someone else, can't overwrite the newer
attempt's outcome. It finds zero rows, rolls back its writes and logs
`job_attempt_superseded`.

Retries don't go through Celery's retry mechanism. A retryable failure puts the job back to
`pending` with `available_at` in the future, and the sweeper publishes it when that time
comes. The backoff is exponential with **equal jitter**: half the delay fixed, half random
(15–30 s, 30–60 s, 60–120 s, ..., at most 15 minutes), so jobs that failed together don't
retry together. Full jitter (0 to the ceiling) would spread them wider but can retry almost
at once. A rate limit retries at GitHub's reset time instead. Attempts are counted in
Postgres, so they survive worker crashes.

**One attempt runner for every kind.** `jobs.run_attempt` claims the job, runs the kind's
body (load the document or source, do the work), then saves the results and marks the job
`succeeded` in one transaction; or classifies the exception and calls `fail`. The policy is
on the errors (`DomainError.retryable` and `retry_at`): a broken or unsupported document, a
missing document, file or source are not retryable; GitHub `5xx` and timeouts are; a rate
limit carries its reset time. An unexpected exception (a bug, a database error) is
retryable and logged with its traceback. A timeout anywhere in the exception chain wins,
because libraries wrap it ([postmortem](postmortems/2026-12-parse-timeout-misclassified.md)).

### Enqueueing: commit first, then publish

The API writes the document and job row, **commits**, then publishes the Celery message.
Publishing inside the transaction would be wrong: the worker could receive the message before
the commit and not find the row.

The gap: if the process dies, or Redis is down, between the commit and the publish, the job
stays `pending` forever. The **sweeper** (a beat task every 30 seconds) closes that gap. It
does four things:

1. `running` jobs whose `lease_expires_at` has passed (the worker died or hung) end their
   attempt as `worker_lost`: back to `pending` with the same backoff as any failure, or
   `dead` when out of attempts.
2. `pending` jobs whose `available_at` has passed (30 s publish grace, or a retry's backoff)
   are published.
3. `queued` jobs nobody claimed for 10 minutes *may* have lost their message. This one was
   added after the Redis chaos test
   ([postmortem](postmortems/2026-12-redis-restart-lost-jobs.md)). During an honest backlog
   every queued job is that old, so the sweeper first compares, per queue, the number of
   `queued` jobs with the messages the broker holds (`queue_depth`), and re-publishes only
   the difference, oldest first. Which job's message is missing can't be known; guessing
   wrong costs one harmless duplicate.
4. Expired idempotency keys are deleted.

The sweeper publishes each job in its own short transaction: lock the row (`FOR UPDATE SKIP
LOCKED`, so two sweepers never send the same job), publish, mark it, commit. A worker that
receives the message at once waits for that one commit, not for a batch of 100. The order
matters: published but not marked (a crash) means a duplicate next time, which the claim
makes harmless; marked but not published would lose the job. The lock is held across the
publish (milliseconds, at most `TODO_BROKER_PUBLISH_TIMEOUT_S`) because otherwise a worker
could claim the job, fail and put it back to `pending` before the sweeper's update, which
would mark it `queued` with no message behind it. Counting `queued` jobs and asking the
broker for its depth hold no locks; each stale job is checked again once locked. The cost is
a transaction per job, up to 100 a sweep.

This is a lighter version of the transactional outbox pattern; the job table *is* the outbox.

### Celery settings that matter

| Setting | Value | Why |
| --- | --- | --- |
| `task_acks_late` | `True` | Ack after the task finishes, so a crashed worker's task gets redelivered |
| `task_reject_on_worker_lost` | `True` | Requeue when the worker process is killed (e.g. OOM) |
| `worker_prefetch_multiplier` | `1` | Don't let one worker hoard long parse jobs |
| `task_soft_time_limit` / `task_time_limit` | parse: 300 s / 360 s; sync: 120 s / 150 s | Bounds a hanging job. The job body also runs under its own `asyncio.timeout`, 5 s before the soft limit, so an async job (a sync waiting on GitHub) records `sync_timeout` itself: the soft limit is a signal, and one that lands while the event loop waits on I/O can't be caught inside the job. The soft limit is the backstop, and what interrupts CPU-bound Docling (`parse_timeout`). The hard limit kills the process; the redelivery takes over |
| `worker_max_tasks_per_child` | parse: 50 | Recycle processes to contain memory growth from the ML models |
| `broker_transport_options.visibility_timeout` | 3,600 s (`TODO_BROKER_VISIBILITY_TIMEOUT_S`) | Must exceed the longest task, or Redis redelivers a task that is still running, and the redelivery would take over a live job. `Settings` refuses to start if any hard time limit is at or above it |
| `task_ignore_result` | `True` | Job state lives in Postgres; no result backend needed |
| task routes | `parse`, `sync` queues | A burst of documents can't delay syncs, and vice versa. The sweeper and the sync scheduler also run on `sync` (see below) |

**The maintenance tasks share the `sync` queue.** `sweep_jobs` and `enqueue_due_syncs` run
on the sync worker. So a slow GitHub, which keeps all four sync processes busy for up to their
time limit, delays the sweeper, and with it the recovery of *parse* jobs (lost messages,
expired leases) by up to ~2.5 minutes. Kept because the alternative, a third queue, needs
its own worker process for two tasks that take milliseconds; the delay is bounded by the
sync time limit, and nothing is lost meanwhile. If it ever matters, route both to a
`maintenance` queue and add it to one worker's `-Q`.

### Document import flow

1. `POST /documents`: stream the upload to storage while computing SHA-256 and enforcing the
   20 MB limit; sniff the real file type (not just the declared `Content-Type`). The limit
   is enforced twice (see "Upload size limit" below).
2. Insert `documents` + `import_jobs (pending)`, commit, publish to `parse`, mark `queued`.
3. Worker: `run_attempt` claims the job (`queued → running`), loads the document and its
   file, converts it with Docling to a `DoclingDocument`, and exports Markdown.
4. Run the `ActionItemExtractor` over the Markdown → a list of `ActionItem(title, assignee,
   due, source_line)`.
5. Upsert tasks by `external_key`, record stats, mark `succeeded` — all in one transaction.

**Upload size limit.** FastAPI's `UploadFile` reads and spools the whole multipart body
(into memory, then a temp file) *before* the route runs, so a check in the route comes after
the bytes are already on the server; and a chunked request has no `Content-Length` to check
up front. So the limit is enforced while the body is received, by `BodySizeLimitMiddleware`
(`entrypoints/api/middleware.py`): it wraps the ASGI `receive` and counts bytes for `POST
/v1/documents`. A declared `Content-Length` over the limit gets `413` without reading
anything; otherwise reading stops at the limit (20 MB + 64 KB for the multipart framing) and
the client gets a problem-JSON `413` with `Connection: close`. The service then enforces the
exact file size while it streams the file to storage.

Why a middleware and not a streaming multipart parser on `request.stream()` (the other
option): the middleware is ~60 lines, keeps FastAPI's form parsing and OpenAPI schema, and
bounds what is buffered, which is the security problem. The cost is one extra copy: the file
is spooled by Starlette and then copied to storage. Streaming straight to storage would save
that copy (and disk space on the API host) for big uploads, at the price of owning the
multipart parsing; worth it if uploads grow well past 20 MB.

**File storage.** Uploads live behind the `FileStorage` port (save, read, move, delete), with
two adapters that pass the same contract tests. `TODO_STORAGE_BACKEND=local` (the default)
is a directory that the API and the parse worker share, so it works on one machine only.
`s3` is a bucket (`TODO_S3_BUCKET`; the app refuses to start without it), or an S3-compatible
server (`TODO_S3_ENDPOINT_URL`). Credentials and region are not settings: the AWS SDK finds
them itself, which on EKS is the pod's IAM role. `compose.s3.yaml` runs the whole app this
way, with no shared volume.

- **Saving** streams in 5 MB parts (a multipart upload); a smaller file is one request. A
  failed or cancelled save aborts the upload and deletes the object. The requests that start
  and finish an upload are waited for even when the save is cancelled: cut off halfway, S3
  could hold an upload whose ID we never learned, or make the object after the clean-up.
- **Moving** is a copy, then a delete, because S3 has no rename. A crash in between leaves
  both files, and moving again finishes it. Moving again after it finished raises
  `StoredFileMissingError` and leaves the target alone. If only the delete fails, the move
  counts as done and `s3_move_left_source` is logged. No caller repeats a move: each upload
  has new keys, and a failed one is answered with an error after its files are removed.
- **Errors.** Outages, timeouts and throttling are retryable (`dependency_unavailable`): an
  upload answers `503`, a parse job backs off. Denied access, missing credentials and a
  missing bucket are not (`upstream_rejected`): `502`, and the job is `dead`. A missing
  object is `document_file_missing`, as on disk. The SDK makes 3 attempts; connecting may
  take 3 s, reading 10 s, and one operation 30 s with its retries. Clean-up gets 5 s.
- **Not in `/readyz`.** Every API instance uses the same bucket, so an S3 outage would take
  them all out of the load balancer, and the task API, which doesn't need S3, with them.
- **The bucket needs**, for the app's role: `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject`
  and `s3:AbortMultipartUpload` on its objects, and `s3:ListBucket` on the bucket (without
  that one, S3 reports a missing object as `403`, not `404`). And two lifecycle rules, for
  what a killed process can't clean up: abort incomplete multipart uploads after a day, and
  expire `tmp/` after a day (a file is there only during its own upload request).
- **If the transaction after the move fails** or is cancelled before its commit starts, the
  API deletes the moved file and answers with the original error. Once the commit has
  started, it keeps the file, even if the commit fails: when the connection drops during
  `COMMIT`, Postgres may have committed anyway, and a row without its file is worse than a
  file without a row. Asking Postgres afterwards wouldn't settle it: it is probably still
  unreachable, and "no such row" could mean "not committed yet". The kept file is logged as
  `upload_kept_after_failed_commit`. If the commit did succeed, the sweeper publishes the
  job, and a client that retries gets the same document.
- **Still possible:** a file under `documents/` that no row points to, on either backend. It
  takes a process killed between the move and the commit, a commit that failed after it
  started, or a clean-up that failed too (the storage is down, or a request was cancelled
  while deleting a duplicate's copy). The file is never read, only stored.

**Page limit.** A PDF over 50 pages (`TODO_MAX_DOCUMENT_PAGES`) ends its job `dead` on the
first attempt with `document_too_many_pages`. The parse worker checks it, not the API: the
API has no PDF library, and the `202` is already the contract for "accepted, watch the job".
pdfium, which Docling installs, reads the count in milliseconds, before Docling starts.
Without the limit a 200-page PDF (320 s at 1.6 s/page) would hit the 300 s time limit, which
is retryable, and use 15 minutes of parse time before giving up. A DOCX has no page count
until a word processor lays it out, so it is bounded only by the 20 MB and the time limit.

**Extraction rules (v1):** Markdown checkboxes (`- [ ] ...`), lines starting with `TODO:`,
`Action:` or `AI:`, list items under an "Action items" / "Next steps" heading, and
"`<Name>` will `<verb>` ..." sentences. Assignee and due date parsed when present ("by
Friday" resolved against the document's upload time, in UTC; a due date becomes 17:00 UTC
that day). There are no per-user time zones in v1. The
extractor lives in `packages/action_items` and takes plain text, so it's testable with
hypothesis and publishable on its own; an LLM implementation of the same `Protocol` can
replace it later.

### GitHub sync flow

1. Beat runs `enqueue_due_syncs` every minute: for each enabled source whose
   `last_attempted_at` is older than 15 minutes (or never set) and with no active job, create
   a job, set `last_attempted_at`, and publish it to `sync`. The clock is the last *attempt*,
   not the last success, so a source that keeps failing waits a full interval between tries
   ([postmortem](postmortems/2026-12-github-outage-retry-storm.md)). A partial unique index (`source_id WHERE status IN ('pending',
   'queued', 'running')`) makes "one active sync per source" a database rule, not a race.
2. Worker: `GET /repos/{owner}/{repo}/issues?state=all&sort=updated&direction=asc&since=<cursor>
   &per_page=100` with `If-None-Match: <etag>`. `304` → nothing to do, the cursor stays. The
   cursor is the `updated_at` of the last item read, from GitHub's own clock (not ours, so
   clock skew can't skip issues). The issues API returns pull requests too: they don't
   become tasks, but they do move the cursor.
3. Keep one copy per issue ID (the newest), then upsert tasks by `external_key`; closed
   issue → task `done`. Unchanged rows aren't rewritten (`ON CONFLICT ... DO UPDATE ...
   WHERE ... IS DISTINCT FROM`). The dedupe matters: Postgres refuses an upsert that touches
   the same row twice in one statement.
4. Save the new ETag and cursor in the same transaction as the upserts.

One job syncs one repository. Pages are read **in order, by keyset**: each request asks for
`since=<updated_at of the last issue read>` instead of the next page number. The list is
sorted by `updated_at`, so an issue edited during the sync jumps to the end. With page
numbers, everything after it shifts back one place, and the issue at a page boundary is
never read; the cursor then moves past it for good. (The first version fetched pages 2..N
concurrently by number and had exactly this bug.) By keyset, the edited issue simply comes
again later and is deduplicated. Only a full page with a single timestamp falls back to
`page=N+1`. Requests are sequential: each depends on the last, and GitHub asks clients not
to send concurrent requests. The whole sync runs under `asyncio.timeout`.

At most 50 requests (5,000 items, pull requests included) per sync. Past that, the sync
stops, logs `github_sync_truncated`, and saves the cursor at the last *item* it read; the
rest arrive in the next syncs (15 minutes apart).

The cursor and the ETag have to count pull requests, or a sync gets stuck for good. The
first version saved the newest *issue's* `updated_at`, and failed two ways:

- 100+ pull requests updated after the last issue: page 1 is all pull requests and never
  changes, so its ETag always matches, and a new issue on page 2 is never read.
- 5,000 pull requests in a row: the cursor never moves, so every sync stops at the same
  place.

A third case has the same cause as the first: a bulk edit can give 100+ items one timestamp,
which fills page 1 even with the right cursor. So the ETag is saved only when page 1 was the
whole result. After a sync of several pages the next one sends no ETag and costs a normal
request or two; a quiet repository is back to free `304`s one sync later.

What remains: more than 5,000 items sharing one second can't be passed (the cursor is a
timestamp), and an item edited *while* a page-by-number fallback is stepping through one
timestamp can shift its neighbour out of the read. Both need a bulk edit of a kind we haven't
seen; the first is visible as a repeating `github_sync_truncated`.

Retries (tenacity, exponential backoff with jitter) on connection errors and `5xx`; on
`403`/`429` with `x-ratelimit-remaining: 0` the job is rescheduled for `x-ratelimit-reset`
instead of retrying blindly.

`since` is inclusive, so the sync after a change re-fetches the newest issue once (an
unchanged row, so no write); the one after that is a `304`. The ETag belongs to the URL,
which includes `since`.

### Async in Celery

Celery tasks are plain synchronous functions. The API is async, and so are the services and
repositories (one code path, not two). Each Celery worker process creates one
`asyncio.Runner` when it starts (the `worker_process_init` signal) and runs each task's
coroutine on it. Calling `asyncio.run()` per task instead would create a new event loop each
time, and pooled async DB connections can't be shared between event loops.

Docling itself is synchronous and CPU-bound. The parse body calls it directly, inside the
coroutine, which blocks the event loop on purpose: a worker process runs one task at a time
(prefork pool), so nothing else is waiting on that loop, and Celery's soft time limit (a
signal) interrupts running Python code cleanly. If a signal does land while the loop waits
on I/O, `WorkerRuntime.run` cancels the coroutine it leaves behind, so it can't resume
during the next task.

## 7. Failure modes

| Failure | What happens | Mitigation | Break-it scenario |
| --- | --- | --- | --- |
| Redis down when the API publishes | Publish raises after the commit | Catch it, return `202` anyway with the job `pending`; the sweeper publishes when Redis is back. `/readyz` reports not-ready | ✔ |
| Redis down while workers run | Workers lose the broker connection; without persistence, waiting messages are gone | Celery reconnects; running tasks finish and record their result in Postgres; the sweeper republishes jobs `queued` for 10 minutes ([postmortem](postmortems/2026-12-redis-restart-lost-jobs.md)) | ✔ |
| Worker killed mid-task (OOM, deploy) | Task never acked | `acks_late` + `reject_on_worker_lost` redeliver it at once; a redelivered message takes over the `running` job (attempts still counted); upserts make the rerun safe ([postmortem](postmortems/2026-12-worker-oom-slow-recovery.md)) | ✔ |
| Poison document (hangs or crashes the parser) | Redelivered forever | Time limits (timeouts found even when Docling wraps them); `attempts` counted in Postgres (survives crashes, unlike Celery's in-memory retry count); at `max_attempts` → `dead`; unparseable files are `dead` on the first try ([postmortem](postmortems/2026-12-parse-timeout-misclassified.md)) | ✔ |
| Duplicate delivery | Same job runs twice | Conditional claim (a job in retry backoff can't be claimed early); upserts on `external_key`; `succeed` / `fail` fenced by the attempt number | — |
| GitHub slow or failing | Sync tasks hang or error | httpx timeouts, tenacity backoff with jitter, `asyncio.timeout` per sync and per attempt (recorded as `sync_timeout`), soft time limit; one job per repository, so one failing repo doesn't affect the others; a failed source waits a full interval before the next try ([postmortem](postmortems/2026-12-github-outage-retry-storm.md)) | ✔ |
| GitHub rate limit | `403` / `429` | Honour `x-ratelimit-reset` / `Retry-After`; ETags keep steady-state usage near zero | — |
| DB connection exhaustion | Requests wait on the pool, then time out | Bounded pool sizes, `pool_timeout` → `503` with `Retry-After` instead of hanging; connection budget in section 3, set in `compose.yaml` ([postmortem](postmortems/2026-12-db-connection-budget.md)) | ✔ |
| Postgres down | Everything that writes fails | `/readyz` fails; API returns `503` (`pool_timeout`, then `DependencyUnavailableError`). In a worker, an attempt that fails on the database is recorded as a retryable failure if Postgres still answers the `fail` write. If it doesn't, the task raises and Celery acks the message anyway: the job stays `queued` (claim failed) or `running` (it ran), and recovery waits for the sweeper once Postgres is back: the stale-`queued` pass after 10 minutes, or the lease (parse 7 min, sync 3.5 min) | — |
| Huge or malicious upload | Memory, disk, zip bomb in a DOCX | Body cut off at 20 MB + 64 KB *while it is received*, chunked uploads included (`BodySizeLimitMiddleware`); exact 20 MB cap while streaming to storage; file-type sniffing; 50-page limit for PDFs before Docling runs; parse time and memory limits | ✔ (tests) |
| S3 down or throttling | Uploads and parsing fail; the task API doesn't | Bounded SDK retries and deadlines; uploads answer `503` with `Retry-After`; parse jobs retry with backoff; `/readyz` stays green on purpose (section 6) | ✔ (tests) |
| Slow client upload | Holds an API worker | Async API: an upload in progress doesn't block other requests | — |

## 8. Key decisions and trade-offs

| Decision | Why | Given up |
| --- | --- | --- |
| Celery + Redis | The industry default; learning its sharp edges is the point | Native async (Taskiq), transactional enqueue (Procrastinate), a dead-letter queue (Dramatiq) |
| Job state in Postgres, no result backend | One source of truth the API can read even when Redis is down | Celery's built-in result API |
| Commit, then publish, plus a sweeper | Simple, and the job table doubles as the outbox | ~30 s delay when a publish fails; 10 minutes when a message is lost after publishing |
| Async API, sync Celery tasks over an `asyncio.Runner` | One async code path for services and repositories | Some glue code; must take care with event-loop-bound resources |
| psycopg 3 for everything | One driver, both sync (Alembic) and async (app) | asyncpg is somewhat faster |
| Two queues, two worker services | Parsing (CPU, memory heavy) can't starve syncs | One more process to run; the sweeper shares the `sync` queue, so a GitHub outage delays parse-job recovery by up to a sync time limit (section 6) |
| Keyset pagination for GitHub, one request at a time | An issue edited mid-sync can't be skipped | A big first sync is slower than fetching pages in parallel |
| `aiobotocore` for S3 | The AWS SDK's own credential chain (IAM roles), error codes and retries, async; multipart uploads can be aborted explicitly | It pins `botocore` to a slightly older version, and brings `aiohttp` next to `httpx` |
| Upload limit in an ASGI middleware | Cuts oversized bodies off while they arrive, chunked ones too, with little code | The file is spooled, then copied to storage (section 6) |
| Docling, full install | Best layout quality on PDFs and DOCX | 3.9 GB worker image, ~4.5 s model load per process, ~1.4 GB per process (measured) |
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
