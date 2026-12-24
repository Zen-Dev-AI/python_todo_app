# Start here

The ideas behind this project, in plain words. You can read these pages without opening the code. Each ends with links into it and a few questions to test yourself.

- **`concepts/`** (here): the ideas.
- **A `README.md` next to the code**: how it's done, with real snippets and something to try.
- **[`docs/`](../docs)**: how to run it, the design, and what happened under load and in outages.

## Reading order

| #  | Read                                         | Then open                                                                                    |
| -- | -------------------------------------------- | -------------------------------------------------------------------------------------------- |
| 1  | [Architecture](architecture.md)              | [`todo_app/`](../src/todo_app/README.md), the map                                            |
| 2  | [One upload, step by step](one-upload.md)    | The files it names, in order                                                                 |
| 3  | [Types and data](types-and-data.md)          | [`domain/`](../src/todo_app/domain/README.md)                                                |
| 4  | [Errors](errors.md)                          | [`domain/errors.py`](../src/todo_app/domain/errors.py)                                       |
| 5  | [Databases](databases.md)                    | [`adapters/db/`](../src/todo_app/adapters/db/README.md)                                      |
| 6  | [Reliability](reliability.md)                | [`services/`](../src/todo_app/services/README.md), then [`adapters/`](../src/todo_app/adapters/README.md) |
| 7  | [Async](async.md)                            | [`entrypoints/worker/`](../src/todo_app/entrypoints/worker/README.md)                        |
| 8  | [Web APIs](web-apis.md)                      | [`entrypoints/api/`](../src/todo_app/entrypoints/api/README.md)                              |
| 9  | [Observability](observability.md)            | [`logs.py`](../src/todo_app/logs.py) and [`telemetry.py`](../src/todo_app/telemetry.py)      |
| 10 | [Testing](testing.md)                        | [`tests/`](../tests/README.md)                                                               |
| 11 | [Tooling](tooling.md)                        | [`scripts/`](../scripts/README.md)                                                           |

[Python idioms](python-idioms.md) is a page to look things up in. Three more READMEs go with the pages above: [`adapters/sources/`](../src/todo_app/adapters/sources/README.md) (GitHub), [`adapters/storage/`](../src/todo_app/adapters/storage/README.md) (files and S3) and [`packages/action_items/`](../packages/action_items/README.md) (text to tasks).

**Short on time?** Read 1, 2 and 6.
**Preparing for an interview?** Open the questions at the end of each page, answer aloud, then check. Point to a file when you can: "in a project I built..." beats a definition.

## Rebuild something

Reading shows you the answer. Rebuilding shows you the problem. Work on a branch, empty the function but keep its signature, and stop when the tests pass again.

1. **Upload limit** (a small one, no Docker). Make `BodySizeLimitMiddleware.__call__` in `middleware.py` just call the app.

   ```sh
   uv run pytest -q tests/unit/test_body_limit.py
   ```

2. **Lost messages** (medium). Make `_requeue_lost` in `services/jobs.py` return 0. The hard part is to send again only what's missing.

   ```sh
   uv run pytest -q tests/integration/test_jobs.py
   ```

3. **S3 storage** (large). Empty the methods of `S3FileStorage` and start with the tests both backends share. Then come the failures: cancelled uploads, outages and wrong credentials.

   ```sh
   uv run pytest -q tests/integration/test_storage_contract.py
   uv run pytest -q tests/integration/test_s3_storage.py
   ```

## Design questions this project can answer

- **Design a background job system.** States, at-least-once delivery, claims, leases, backoff, a sweeper, metrics for each outcome.
- **Design file upload and processing.** Streaming, a limit while receiving, checking the content, duplicates by hash, `202` and a job.
- **Design a sync with someone else's API.** ETags, paging by position, rate limits, a cap for each run.
- **How would you scale this?** Connection budgets, a queue for each kind of job, stateless API processes, workers sized by memory. See [scaling and cost](../docs/scaling-and-cost.md).
