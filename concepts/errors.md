# Errors

Catching an exception is easy. The design question is **where** an error becomes meaningful, and what the code there should know about it.

## One family, with a policy

Give the errors your application raises on purpose a common base class. Catching that base then means "something we refused deliberately", and never hides a `KeyError` from a bug.

Each class carries what others need to act on:

- a **stable code** for programs, separate from the message for people;
- **whether a retry can help**, and when;
- the values involved, as attributes.

The code that handles errors then asks the error. A new kind of error needs no change there, only its own class.

What an error shouldn't know is who is listening. An HTTP status belongs to the API, which maps errors to statuses in one table.

## Translate at the boundary

A service that has to handle `FileNotFoundError` knows its files are on a disk. So the storage adapter turns that into "stored file missing", and an S3 adapter can raise the same. Do it once, where the library is used.

Keep the original attached:

| Form                          | The traceback says                                   | Use it                                     |
| ----------------------------- | ---------------------------------------------------- | ------------------------------------------ |
| `raise New() from exc`        | "direct cause"                                       | When you translate                         |
| `raise New()` in an `except`  | "During handling ... another exception occurred"     | Never on purpose: it looks like your handler crashed |
| `raise New() from None`       | Only the new one                                     | Rarely: it hides the cause                 |

## Look inside

Libraries do this too, sometimes without thinking of you: a time limit goes into a PDF parser and comes out as "pipeline failed". The original is still there, linked through `__cause__` or `__context__`. When the exact reason matters, walk that chain, and watch for loops in it.

## `Exception` isn't everything

```text
BaseException
├── KeyboardInterrupt
├── SystemExit
├── asyncio.CancelledError
└── Exception
    └── everything else
```

The first three mean "stop", not "something failed". They sit outside `Exception` so that `except Exception` doesn't swallow them. Catch `BaseException` only to clean up and raise again. `finally` also runs on cancellation, but it runs on success too, so it can't do "undo this only if it failed".

## Expected and unexpected

"Document not found" is a normal outcome. A stack trace for it is noise. An exception outside your own family is a bug or an outage: log it with the traceback, and in a background job, try again, since an outage passes.

Catch *everything* in only one kind of place: the outermost edge, such as the HTTP handler or the job runner. It logs all the details and tells the client none of them. Anywhere else, a broad `except` hides bugs.

## Two tools with a catch

- **`assert`** states what can't happen unless the calling code is wrong. Python removes it when run with `-O`, so never use it to check input.
- **An exception as a signal** is sometimes the only way out of code you don't own, such as a framework that is busy reading a request. Name it and explain it.

A context manager's exit method sees the exception that's leaving. If it returns true, the exception disappears. That is how `contextlib.suppress` works, and it's almost never what you want by accident.

## See it in the code

[`domain/`](../src/todo_app/domain/README.md#errors-that-carry-their-own-policy) for the family, [`services/`](../src/todo_app/services/README.md#deciding-what-a-failure-means) for the chain, [`adapters/storage/`](../src/todo_app/adapters/storage/README.md#s3s-errors-in-our-words) for translation, [`entrypoints/api/`](../src/todo_app/entrypoints/api/README.md#one-shape-for-every-error) for the edge.

## Questions

<details>
<summary>Why isn't <code>CancelledError</code> an <code>Exception</code>?</summary>

Because broad `except Exception` handlers used to swallow it, and then the task couldn't be cancelled. It moved in Python 3.8.

</details>

<details>
<summary>How do you decide whether a failed job should be retried?</summary>

Look for a timeout anywhere in the chain, then ask the error for its own policy. Treat what you don't recognise as retryable, with a limit on attempts, and log it with a traceback.

</details>

<details>
<summary>Why define your own exceptions at all?</summary>

So callers can catch at the right level, act on codes instead of texts, and not depend on the library underneath.

</details>
