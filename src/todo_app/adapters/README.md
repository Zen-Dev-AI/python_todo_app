# `adapters/`

The outside world, behind the interfaces in [`services/ports.py`](../services/ports.py). Each adapter turns a library's calls and errors into ours. This page covers the job queue and document parsing; the larger adapters have their own.

## Files

| Path                                | Port                                  | Talks to                                   |
| ----------------------------------- | ------------------------------------- | ------------------------------------------ |
| [`db/`](db/README.md)               | `UnitOfWork` and the repositories     | Postgres, with SQLAlchemy                  |
| [`sources/`](sources/README.md)     | `IssueSource`                         | The GitHub API, with httpx                 |
| [`storage/`](storage/README.md)     | `FileStorage`                         | A local directory or an S3 bucket          |
| `queue.py`                          | `JobPublisher`                        | Redis, through Celery                      |
| `parsing/extractor.py`              | `DocumentParser`, `ActionItemExtractor` | Chooses a parser; wraps `action_items`   |
| `parsing/docling_parser.py`         | `DocumentParser`                      | Docling (PDF and DOCX to Markdown)         |
| `parsing/pages.py`                  | (used by the extractor)               | pdfium, to count a PDF's pages             |

## Data flow

```text
publish(job) ─► a thread: send_task ─► Redis list "parse" or "sync" ─► a worker

file ─► RoutingParser ─┬─ .md ────────────────────────────► text as it is
                       ├─ .pdf over the page limit ───────► refused
                       └─ other ─► Docling ─► Markdown ───► action_items ─► items
```

## Key code

### Delivered at least once

From `queue.py`:

```python
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        # Fetch one message at a time: long parse jobs shouldn't be hoarded by
        # one busy worker while another sits idle.
        worker_prefetch_multiplier=1,
```

By default Celery acknowledges a message before running it, so a crash loses the job. Here the acknowledgement comes last, and a crash delivers the message again. The [claim](db/README.md#the-where-clause-is-the-lock) makes the duplicates harmless.

### A blocking call with a deadline

From `queue.py`:

```python
            with anyio.fail_after(self._timeout_s):
                await anyio.to_thread.run_sync(send, abandon_on_cancel=True)
        except (TimeoutError, KombuError, OperationalError, OSError) as exc:
            raise DependencyUnavailableError(f"broker unavailable: {exc!r}") from exc
```

`send_task` does blocking network I/O, which would freeze every other request on the event loop, so it runs in a thread. Python can't cancel a thread: `abandon_on_cancel` only stops waiting for it. `send` is a `functools.partial`, because `run_sync` takes a function and no keyword arguments for it.

### Docling only when it's needed

From `parsing/extractor.py`:

```python
    def load(self) -> DocumentParser:
        """Build the default parser if it isn't yet: slow (Docling's models)."""
        if self._default is None:
            self._default = self._build_default()
        return self._default
```

`RoutingParser` gets a function that builds the parser, not the parser. Markdown never triggers it, so tests and the sync worker don't need Docling installed.

From `parsing/docling_parser.py`:

```python
if TYPE_CHECKING:
    from docling.document_converter import DocumentConverter
```

`TYPE_CHECKING` is false when the program runs, so this import exists only for the type checker. The real one is inside `__init__`.

## Not obvious from the code

- **The API publishes by task name.** Importing the task function would import the worker, and with it Docling and torch.
- **The message holds only the job ID.** State is read from Postgres, so an old message can't bring old data.
- **`visibility_timeout` must outlast every task.** Redis hands an unacknowledged message to someone else after it. `Settings` refuses a value that's too short.
- **`queue_depth` doesn't create the queue.** A passive declare only asks about it.
- **The page limit is checked before Docling runs.** Counting takes milliseconds; parsing takes over a second per page, and a document that can't finish in time would fail again on every retry.
- **Markdown skips Docling for correctness too.** Docling re-renders it, and a line right after a list item would be merged into that item.
- **Models are loaded when the worker process starts.** Otherwise the first document would pay for it out of its own time limit.

## Try it

In `parsing/extractor.py`, change `pages > self._max_pages` to `>=`. Will any test notice a difference of one page?

```sh
uv run pytest -q tests/unit/test_documents.py
```

`test_documents_within_the_page_limit_are_parsed` fails for the PDF with exactly 50 pages. Tests at the exact limit are the ones that catch this kind of slip.

## Related

- [Architecture](../../../concepts/architecture.md) and [reliability](../../../concepts/reliability.md): the ideas.
- [`packages/action_items/`](../../../packages/action_items/README.md): the extraction rules.
- [Redis restart postmortem](../../../docs/postmortems/2026-12-redis-restart-lost-jobs.md).
