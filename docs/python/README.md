# Professional Python, from this codebase

These guides teach the Python that matters on the job and in interviews,
using real code from this repo rather than toy examples. They skip the basics
(syntax, built-in types, how to write a function) and go straight to the
patterns, trade-offs and pitfalls that separate production code from
tutorial code.

Every snippet is copied from a file in this repo, linked near it, unless it is
marked `# illustration`. When the code changes, the snippets may drift: the
source is always the authority.

## Chapters

| # | Chapter | Covers |
| --- | --- | --- |
| 1 | [Types and data modelling](01-types-and-data-modeling.md) | Dataclass flags, `StrEnum`, `Protocol` and variance, PEP 695 generics, `type` aliases, `ClassVar`, lazy annotations (3.14), `TYPE_CHECKING`, `Annotated`, UUIDv7, aware datetimes |
| 2 | [Errors and exceptions](02-errors.md) | Exception hierarchies with policy, `raise from`, walking the chain, `Exception` versus `BaseException`, translating at boundaries, catch-alls |
| 3 | [Async Python](03-async.md) | What blocks, `to_thread`, `asyncio.timeout`, async context managers and generators, one loop per process, contextvars, `gather` versus `TaskGroup` |
| 4 | [Architecture patterns](04-architecture.md) | Ports and adapters, Unit of Work, callbacks instead of class hierarchies, FastAPI `Depends`, composition root, app factory, fork safety |
| 5 | [Databases](05-database.md) | SQLAlchemy 2 typed models, atomic claims, optimistic locking, fencing, upserts, `SKIP LOCKED`, savepoints, partial unique indexes, keyset pagination, pool settings, safe migrations |
| 6 | [Reliability](06-reliability.md) | At-least-once delivery, outbox, leases, config invariants, backoff with jitter, retry classification, idempotency keys, timeouts at every layer |
| 7 | [Web APIs](07-web-apis.md) | Pydantic v2 strictness, PATCH semantics, ETag and If-Match, RFC 9457 errors, pure ASGI middleware, upload limits, content sniffing, cursors |
| 8 | [Observability](08-observability.md) | structlog pipelines, contextvars, library loggers, OpenTelemetry metrics and cardinality, sampling, fork-safe setup |
| 9 | [Testing](09-testing.md) | Strict pytest, fakes versus mocks, testcontainers, anyio, race tests, time_machine, respx, Hypothesis, polyfactory, monkeypatch |
| 10 | [Tooling and packaging](10-tooling-and-packaging.md) | `pyproject.toml`, uv, lock files, extras versus groups, workspaces, `src/` layout, `py.typed`, ruff rule sets, ty, Docker |
| 11 | [Idioms](11-idioms.md) | Walrus, `match` with guards, generator pipelines, comprehensions, dict merge, `removeprefix`, format specs, verbose regex, `nonlocal`, `contextlib` |
| 12 | [Interview questions](12-interview-questions.md) | Short answers tied to files in this repo, plus system design prompts |

## How to use them

- **Learning:** read chapters 1 to 4 in order, with the source open beside
  them. Then pick from 5 to 11 by interest.
- **Interview prep:** start at [chapter 12](12-interview-questions.md). For
  each question, explain it aloud using the linked file, then read the chapter
  behind it.
- **On the job:** each chapter ends with a checklist of questions a reviewer
  or interviewer might ask about that area.

## Where the code lives

| Folder | What | Most instructive files |
| --- | --- | --- |
| `src/todo_app/domain` | Dataclasses and errors | `models.py`, `errors.py` |
| `src/todo_app/services` | Use cases, ports | `ports.py`, `jobs.py`, `tasks.py` |
| `src/todo_app/adapters` | Postgres, Celery, GitHub, files | `db/repositories.py`, `sources/github.py` |
| `src/todo_app/entrypoints` | FastAPI, Celery tasks, CLI | `api/middleware.py`, `worker/runtime.py` |
| `packages/action_items` | A standalone library | `_extract.py`, `_dates.py` |
| `tests` | Unit and integration tests | `fakes.py`, `integration/conftest.py` |

The system-level reasoning (why Postgres is the source of truth, how the job
state machine works, what was load-tested) is in
[design.md](../design.md), and what went wrong is in
[postmortems/](../postmortems/).
