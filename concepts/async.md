# Async

Most async bugs come from four things: what blocks the loop, which loop owns a connection, what cancellation does, and how context travels.

## One thread, taking turns

An event loop runs one coroutine until it reaches an `await` that really has to wait, then switches to another. So async helps when a program mostly *waits*. It does nothing for heavy computation, and one blocking call stops everyone on that loop.

Ask two things about every call: **does it block, and does that matter here?**

## Work that blocks

Send it to a thread, with a deadline. Python can't cancel a thread, so a timeout only means you stop waiting; the call itself needs its own limit.

The second question matters just as much. A worker process that handles one job at a time has nobody else to serve, so blocking is fine there. In this project it's even necessary: the signal that enforces the time limit can only interrupt Python code on the main thread.

## Timeouts

`asyncio.timeout` cancels the block when time is up, and turns that into a `TimeoutError`. Prefer it to `wait_for`, because it covers several steps. A timeout on each request isn't enough: fifty requests of nine seconds never break a ten-second limit.

## Streams

An async generator produces values one at a time, and can wrap another one. Reading an upload, measuring it, hashing it and storing it become stages that pull chunks from each other. Nothing holds the whole file, and an error raised in one stage stops all of them.

An async context manager pairs a start with an end. Written as a generator, everything before `yield` is the start, and a `finally` after it always runs.

## One loop per process

A pooled connection belongs to the loop that opened it. `asyncio.run()` makes a new loop and closes it again, so calling it once per job breaks on the second job. Keep one loop for the life of the process. The same bug appears whenever an async client is stored in a global and used from a fresh `asyncio.run()`.

## Cancellation

Cancelling a task raises `CancelledError` at its next `await`. Clean up and let it continue upwards.

The cleanup itself may need to `await`, and that can be cancelled too. A *shield* holds cancellation off until it's done. Give shielded code a deadline, since nobody can stop it.

A signal is rougher. It raises wherever the main thread happens to be, perhaps inside the loop itself while your task is only waiting. The task is then still alive, and has to be cancelled and finished by hand.

## Context that follows the work

Context variables hold values for "the current request", such as its ID. Each task gets a copy of the context it was created in, so concurrent requests don't see each other's. The copy is made when the task is created, which is worth knowing if something creates tasks, or reuses a context, for you.

## Doing several things at once

|                    | `gather`                          | `TaskGroup`                              |
| ------------------ | --------------------------------- | ---------------------------------------- |
| If one fails       | The others keep running           | The others are cancelled                 |
| You get            | Results in order, or the first error | An `ExceptionGroup` (use `except*`)   |

Prefer `TaskGroup`: it leaves nothing running unnoticed. And check that concurrency helps at all. When each request depends on the one before, or the server asks you not to, one at a time is the right design.

## See it in the code

[`entrypoints/worker/`](../src/todo_app/entrypoints/worker/README.md) for the loop, the context and the signal; [`adapters/`](../src/todo_app/adapters/README.md#a-blocking-call-with-a-deadline) for a blocking call; [`services/`](../src/todo_app/services/README.md#checking-an-upload-while-it-streams) for streaming; [`adapters/storage/`](../src/todo_app/adapters/storage/README.md) for shielding.

## Questions

<details>
<summary>What blocks an event loop, and what do you do about it?</summary>

Heavy computation and ordinary blocking I/O. Move it to a thread with a deadline, or to another process if it's real computation, since threads share one interpreter lock in the standard build.

</details>

<details>
<summary>Why does <code>asyncio.run()</code> in every Celery task fail?</summary>

Each call makes a new loop, but the database pool still holds connections that belong to the old, closed one.

</details>

<details>
<summary>What are context variables for?</summary>

Values that belong to the current task, such as a request ID on every log line, without passing them through every function.

</details>

<details>
<summary>How do you put one timeout around several awaits?</summary>

`async with asyncio.timeout(seconds):` around the whole block.

</details>
