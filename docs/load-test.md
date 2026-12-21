# Load test results

Phase 6: k6 against the Compose stack on one machine, compared with the
estimates in [design.md, section 3](design.md#3-scale-estimates).

## Setup

- Windows 11, 16 logical CPUs, Docker Desktop (WSL 2). k6 1.5 runs on the
  host and reaches the API through Docker's port forwarding, so every number
  includes that hop. k6 shares the machine's CPU with the system under test.
- Resource limits from `compose.yaml`: API 2 CPUs / 1 GB (4 Uvicorn
  processes), parse worker 4 CPUs / 6 GB (2 processes), sync worker 1 CPU
  (4 processes), Postgres 2 CPUs / 1 GB, Redis 1 CPU.
- Telemetry on with every trace kept, unless a row says otherwise.
- Scripts are in `loadtest/`. Raw k6 summaries are written to
  `loadtest/results/`: the k6 summaries (`*.json`, a few hundred KB) are
  committed; the per-request CSVs (about 250 MB) stay local only and are
  git-ignored. `loadtest/knee.py` turns a CSV run into
  10-second buckets.

```sh
k6 run loadtest/crud.js                                     # 200 reads/s + 20 writes/s, 2 min
k6 run -e MODE=breakpoint --out csv=loadtest/results/bp.csv loadtest/crud.js
python loadtest/knee.py loadtest/results/bp.csv
k6 run loadtest/upload_burst.js                             # 100 documents at once
k6 run loadtest/sync_storm.js                               # 50 repositories at once
```

All three scenarios use *arrival-rate* or fixed-iteration executors.
Arrival-rate executors start requests on a timer whether or not the earlier
ones have finished (an "open model"). A closed model, with N users looping,
slows down along with the server and hides how bad latency gets.

## Results against the targets

| Target (design §3)                    | Result                                   |                |
| ------------------------------------- | ---------------------------------------- | -------------- |
| Reads p95 < 100 ms at 200 req/s       | **7.4 ms** (p99 18.9 ms)                 | met            |
| Writes p95 < 200 ms at 20 req/s       | **20.0 ms** (p99 33.0 ms)                | met            |
| Error rate < 0.1 %                    | **0 %** of 34,447 requests               | met            |
| Upload accepted p95 < 1 s             | **259 ms** during a 50-way upload burst  | met            |
| Job finished p95 < 2 min at peak      | **183 s** for a 100-document burst       | **missed**, see below |
| Sync: steady state mostly free (304s) | **100 of 100** syncs were `304`          | met            |

### Task API: where it breaks

The breakpoint run ramps reads from 100 to 2,000 req/s and stops once p95
passes 1 s. Server-side p95 from Prometheus, 4 API processes on 2 CPUs:

| Configuration                         | p95 < 20 ms up to | p95 ≈ 100 ms at | Gives way at |
| ------------------------------------- | ----------------- | --------------- | ------------ |
| Telemetry off                         | ~500 req/s        | ~570 req/s      | ~750 req/s   |
| Telemetry on, 10 % of traces kept     | ~370 req/s        | ~430 req/s      | ~600 req/s   |
| Telemetry on, every trace kept        | ~300 req/s        | ~360 req/s      | ~500 req/s   |

Raw data: these numbers were read from Prometheus, which isn't kept between
runs. The k6 side of each run is in `loadtest/results/bp-*.csv`, local only
(see above); `crud-breakpoint*.json` are their committed summaries.

The ceiling is CPU: the API container sits at its 2-CPU limit while Postgres
stays under 40 %. Pool waits (`QueuePool limit ... timed out`) appear only
past the knee: requests hold a connection while waiting for CPU. A bigger
pool would not help.

**Instrumentation costs about a third of the API's capacity** when every
trace is kept. That is a span per request, plus spans per SQL statement and
pool checkout, all exported in the background. Most of the cost is the spans:
keeping 10 % of traces wins most of it back. Hence
`TODO_OTEL_TRACE_SAMPLE_RATIO` (default 1.0 locally, where every trace is
useful; production would use something like 0.1). The sampler is
`ParentBased`, so the workers follow the API's decision and a kept trace stays
whole.

The design's peak is 15 req/s. The API copes with 20× that on 2 CPUs.

**The GIL, in practice.** One Python process runs Python code on one core at
a time, so one Uvicorn process can't use both CPUs however much `async` it
does. Async helps with *waiting* (database, network), not with CPU. That is
why the API runs 4 processes on 2 CPUs: two to use the cores, and spares so
one process stuck in a slow request doesn't stall a whole core's share of
traffic. Python 3.14 has a free-threaded build without the GIL, but the
libraries here (psycopg's C parts, Pydantic's core, Docling's torch) aren't
all ready for it, and processes are the proven way to scale this kind of
service.

### Document parsing

100 uploads, 80 % five-page PDFs and 20 % Markdown, 50 at a time:

| Measure             | p50     | p95     | max     |
| ------------------- | ------- | ------- | ------- |
| Upload (API)        | 112 ms  | 259 ms  | 276 ms  |
| Wait in the queue   | 156 s   | 176 s   | 178 s   |
| Parse (5-page PDF)  | 7.0 s   | 9.7 s   | 14.1 s  |
| Job lag (end to end)| 163 s   | 183 s   | 186 s   |

No job died or got lost.

Compared with the estimates:

- **Parse cost**: about **1.6 s per page** (7.9 s per 5-page PDF), against the
  1 s/page assumed. Markdown skips Docling entirely (10 ms).
- **Throughput**: the two processes keep all 4 CPUs busy (390 %; torch uses
  several threads per process). That gives about 15 five-page PDFs a minute.
  At 1.6 s/page the design's peak (500 documents × 10 pages an hour) needs
  8,000 CPU-seconds an hour, about 2.2 processes' worth. So the parse worker
  sits at roughly its peak capacity, not with the margin the design assumed.
- **Memory**: about **1.4 GB per process** (2.9 GB for the container at
  peak), not 2–3 GB. The 6 GB limit could be 4 GB.
- **Job lag**: the 2-minute target assumed traffic spread over an hour. A
  burst of 100 documents is 200 CPU-minutes of 5-page PDFs arriving at
  once. It queues and drains in under 6 minutes, which is what the design
  expected, but the target doesn't hold for a burst. Queue wait is 95 % of
  the lag: more parse processes (CPUs) is the only lever, and
  `todo_queue_depth{queue="parse"}` is the metric to scale on.

### GitHub sync storm

50 repositories, all asked to sync at the same moment, with the fake GitHub
answering in 200 ms. Each first sync is 250 issues on 3 pages (2 and 3
fetched concurrently, as the client did then; it now reads pages one at a
time by keyset, see design.md section 6, so a cold first sync of 3 pages
takes about one more round trip):

| Run                | Sync lag p50 | p95   | `POST /sync` p95 |
| ------------------ | ------------ | ----- | ---------------- |
| First, cold API    | 3.9 s        | 6.1 s | 648 ms           |
| Again, warm        | 1.9 s        | 2.6 s | 179 ms           |

- Lag matches the model: 50 jobs over 4 sync processes is about 13 rounds of
  ~0.5 s (page 1, then pages 2–3 together). The warm run (all `304`) is one
  request per sync either way, so it is unchanged. The warm run's raw
  summary is `loadtest/results/sync-storm-50.json`; the cold run's wasn't kept.
- The second run was **100 % `304 Not Modified`**: free on GitHub's rate limit.
- `POST /sync` was slow on the cold run: 50 requests at the same instant on
  freshly started processes. A trace shows the time in `connect` spans:
  opening the first Postgres connections, and the second checkout of a
  request waiting for the pool. Warm, it's 179 ms p95.
- `since` is inclusive. The sync right after a change fetches the newest issue
  again (an unchanged row, so no write); the sync after that is a `304`.

## What changed because of these runs

- **The structlog → OpenTelemetry log handler warned on every log line.** It
  produced 70,000 warnings in one run and every API log arrived in Loki as a
  dict. Fixed with a filter that flattens structlog's records for that
  handler only (`FlattenStructlogRecords` in `logs.py`). See
  [observability.md](observability.md).
- **Trace sampling** became a setting (`TODO_OTEL_TRACE_SAMPLE_RATIO`).
- **Stable HTTP metric names** (`OTEL_SEMCONV_STABILITY_OPT_IN=http`) are set in
  code: the dashboard depends on them.
- The design's connection budget assumed a worker pool of 2. Nothing set it;
  see the [postmortem](postmortems/2026-12-db-connection-budget.md).
