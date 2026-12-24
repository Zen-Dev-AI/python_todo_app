# AGENTS.md

Rules for working in this repo (people and coding agents). The design is in
[docs/design.md](docs/design.md), the phases in [docs/plan.md](docs/plan.md).

## Commands

```sh
uv sync                                  # install (dev tools included)
uv run scripts/check.py                  # everything: format, lint, docs, types, tests, coverage
uv run scripts/check.py --fast           # without integration tests (no Docker needed)
uv run python scripts/check_docs.py       # README snippets and links only
uv run pytest -m "not integration"       # unit tests only
docker compose up -d --build             # the whole system; API on :8000, Grafana on :3000
docker compose -f compose.yaml -f compose.s3.yaml up -d --build   # the same, uploads on S3
docker compose run --rm migrate          # apply migrations
uv run alembic revision --autogenerate -m "..."   # new migration (Compose Postgres running)
```

Before finishing a change, `uv run scripts/check.py` must pass. Integration
tests start their own Postgres, Redis and S3 server with testcontainers (Docker needed).

## Layout

- `src/todo_app/domain`: entities and errors. No framework imports.
- `src/todo_app/services`: use cases. Depend only on `services/ports.py`.
- `src/todo_app/adapters`: Postgres, Redis/Celery, files (local or S3), Docling, GitHub.
- `src/todo_app/entrypoints`: FastAPI app, Celery worker, Typer CLI. Thin.
- `packages/action_items`: the extraction library (its own package).
- `migrations/`: Alembic. `tools/fake_github`: GitHub stand-in.
- `loadtest/`: k6. `chaos/`: fault-injection setup. `docs/`: design, results, postmortems.
- `concepts/`: the ideas, readable without the code. `README.md` in a feature
  folder: how that folder works, with snippets.

## Rules

- Python 3.14, uv only. Ruff formats and lints; ty type-checks (strict enough
  that `# type: ignore` needs a reason).
- Services take a `UnitOfWork` and ports, never a session or a client.
- Anything a job does must be safe to run twice (claims, upserts on
  `external_key`).
- Schema changes go through an Alembic migration; `test_models_match_migrations`
  fails if the models and migrations drift.
- Settings come from `TODO_*` environment variables only (`config.py`).
- Docs: each fact in one place, linked from elsewhere. Snippets from the source
  go only in feature READMEs, under a ``From `file`:`` line; `# ...` marks
  skipped lines. Made-up examples start with `# illustration`. `docs/` has
  commands only. The docs check fails when a snippet or link no longer matches,
  so changing quoted code means updating its README.
- Log with structlog, as events with fields: `log.info("job_failed", job_id=...)`.
- Ask before committing or pushing.
