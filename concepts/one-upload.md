# One upload, step by step

One request through every file it touches: a PDF with meeting notes, from `POST /v1/documents` to saved tasks. Keep the files open while you read. The same trip as a timed trace is in [observability](../docs/observability.md#one-upload-one-trace).

```text
client ─► API ─► storage, Postgres ─► Redis ─► worker ─► Docling ─► action_items ─► Postgres
           └─► 202 and a job to follow
```

## In the API

1. **[`entrypoints/api/middleware.py`](../src/todo_app/entrypoints/api/middleware.py)**: `RequestContextMiddleware` gives the request an ID, which will be on every log line. `BodySizeLimitMiddleware` counts the bytes as they arrive.
2. **[`entrypoints/api/routes/imports.py`](../src/todo_app/entrypoints/api/routes/imports.py)**: `upload_document` runs once the body is in. **[`deps.py`](../src/todo_app/entrypoints/api/deps.py)** has supplied the user's ID and the container of long-lived objects.
3. **[`services/documents.py`](../src/todo_app/services/documents.py)**: `submit_document` reads the upload in chunks. As they pass, it measures them, hashes them and keeps the first bytes.
4. **[`adapters/storage/`](../src/todo_app/adapters/storage/README.md)**: `save` writes the chunks to a temporary key. Back in the service, `sniff` checks that the file really is a PDF, and `move` puts it in its final place.
5. **[`adapters/db/session.py`](../src/todo_app/adapters/db/session.py)** opens a transaction, and **[`repositories.py`](../src/todo_app/adapters/db/repositories.py)** inserts the document and a job with status `pending`. Then: commit. If this user has uploaded the same file before, its hash is already there, so no second document is made: the existing one is returned with a `200`, or parsed again if its last job ended as `dead`.
6. **[`services/jobs.py`](../src/todo_app/services/jobs.py)**: `publish` hands the job to **[`adapters/queue.py`](../src/todo_app/adapters/queue.py)**, which sends its ID to Redis, and then marks it `queued`.
7. **[`entrypoints/api/schemas.py`](../src/todo_app/entrypoints/api/schemas.py)** shapes the answer: `202`, with the document and its job.

## In the worker

8. **[`entrypoints/worker/tasks.py`](../src/todo_app/entrypoints/worker/tasks.py)**: Celery calls `parse_document` with the job's ID, and nothing else.
9. **[`entrypoints/worker/runtime.py`](../src/todo_app/entrypoints/worker/runtime.py)**: `run` starts the async service on this process's event loop.
10. **[`services/jobs.py`](../src/todo_app/services/jobs.py)**: `run_attempt` claims the job. If another worker already has it, this one stops here.
11. **[`services/documents.py`](../src/todo_app/services/documents.py)**: the `body` of `parse_document` loads the row and reads the file from storage. No transaction is open from here on.
12. **[`adapters/parsing/extractor.py`](../src/todo_app/adapters/parsing/extractor.py)** checks the number of pages, and **[`docling_parser.py`](../src/todo_app/adapters/parsing/docling_parser.py)** turns the PDF into Markdown.
13. **[`packages/action_items`](../packages/action_items/README.md)** finds the action items in that text, and `extract_tasks` makes tasks of them.
14. **[`repositories.py`](../src/todo_app/adapters/db/repositories.py)**: `upsert_external` writes the tasks and `succeed` finishes the job, in one transaction.

The client asks for `/v1/jobs/<id>` until it says `succeeded`, then finds the tasks in `/v1/tasks`.

## What if it breaks here?

| After step      | What happens                    | How it ends well                                                   |
| --------------- | ------------------------------- | ------------------------------------------------------------------ |
| 1               | The file is too large           | `413`, and reading stops                                           |
| 4               | Saving or moving the file fails | Whatever was stored is deleted, also if the request is cancelled   |
| 4               | The database is down            | `503`, and the stored file is deleted                              |
| 5               | The commit gets no answer       | The file is kept, because the document may have been saved         |
| 5               | Redis is down                   | Still `202`: the job stays `pending`, and the sweeper sends it     |
| 6               | Redis loses the message         | The sweeper notices one is missing and sends it again              |
| 6               | The message arrives twice       | Only one claim succeeds                                            |
| 10              | The worker is killed            | The message comes back, or the lease expires; a new attempt starts |
| 12              | The PDF is broken               | The job ends as `dead`, without a retry                            |
| 13              | The database is down            | The attempt can't be recorded either; the lease expires, then a retry |
| 14              | The worker dies before "done" reaches Redis | The message returns, finds a finished job and does nothing |

The sweeper is `sweep` in [`services/jobs.py`](../src/todo_app/services/jobs.py), run by Celery beat every 30 seconds.

## Questions

<details>
<summary>Why is the job saved before the message is sent, and not after?</summary>

The worker could receive the message before the job exists. And if saving failed, a message would point to nothing.

</details>

<details>
<summary>A worker can receive the job before step 6 marks it <code>queued</code>. Is that a problem?</summary>

No. A job that's `pending` and has never run can be claimed too. The trace in the observability guide shows this happening.

</details>

<details>
<summary>Why are the tasks and the "succeeded" status saved in one transaction?</summary>

Otherwise a crash between them leaves tasks from a job that looks unfinished, or a finished job without tasks.

</details>
