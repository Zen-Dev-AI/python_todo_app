# Architecture

The same business code runs behind an API, a job worker and a command line, on real services or on fakes. That works because of one rule about who may depend on whom.

## Ports and adapters

```text
entrypoints   HTTP, jobs, command line     build adapters, call services
     │
services      what the app does            depend on interfaces they define
     │
domain        data and errors              depends on nothing

adapters      Postgres, Redis, GitHub, files   satisfy those interfaces
```

A **port** is an interface the services need, written in their terms: "publish this job". An **adapter** does it with a real library. The services never import an adapter, so the arrow points inwards.

What you get:

- Tests that run without any infrastructure.
- Backends you can swap. Uploads here live in a folder or in S3, and the services can't tell which. (The interface isn't free: adding S3 also meant stating more precisely what each method promises when it fails.)
- Processes that load only what they need. The API never imports the PDF parser.

What it costs: conversion code and some indirection. For plain CRUD without background work, it's often too much.

## Unit of work

One object stands for one transaction and gives access to every repository, so changes to tasks and jobs are saved together or not at all. Commit is explicit, and leaving without it rolls back. An early return or an exception can't save half of something.

**Never keep a transaction open during slow work.** It holds a connection from a small pool, and locks that others wait for. A job claims its row in one transaction, works with none open, and saves in another. That's why some functions receive a *factory* for units of work rather than one.

## Pass functions, not class hierarchies

Two kinds of jobs share everything but the work in the middle. The classic answer is a base class with methods to override. In Python, one function that takes the varying part as an argument is shorter and hides less.

```python
# illustration: the shared steps are written once, the work is passed in
async def run(job, work):
    await claim(job)
    save_result = await work(job)  # slow, no transaction open
    async with transaction():
        await save_result()  # what work returned: saved together with "done"
        await mark_done(job)
```

What varies but isn't code, such as limits and error names, travels as a small settings object.

## Wire it in one place

Somewhere the real classes must be chosen. Do that once per process, at startup, in the **composition root**. Everything else receives what it needs. This is all "dependency injection" means, and plain arguments are enough for it. FastAPI adds a convenient form, where a route declares what it needs and gets it for each request.

A *factory* function that builds the app, instead of a global app object, keeps imports free of side effects and lets each test use its own settings.

## Settings

Read them from the environment, validate them all at startup and never change them. A process that refuses to start is easy to fix. One that fails on the first request that needs a missing value isn't. The same goes for values that only make sense together: check the relation, not just each value.

## One per process

Some things should exist once per process: a connection pool, an event loop, a loaded model. Create them on first use, not on import.

This matters most when a server **forks** worker processes. The child gets a copy of the parent's memory but not its threads, and a socket shared by two processes is chaos. So create connections and threads after the fork. The same applies to Gunicorn's `--preload` and Python's `fork` start method.

## Thin entrypoints

A route or a job handler should read its input, call one service and shape the output. Business rules that end up there can't be reused by the others.

## See it in the code

[`todo_app/`](../src/todo_app/README.md) for the map, [`services/`](../src/todo_app/services/README.md#one-runner-for-every-kind-of-job) for the job runner, [`entrypoints/api/`](../src/todo_app/entrypoints/api/README.md) and [`entrypoints/worker/`](../src/todo_app/entrypoints/worker/README.md) for the two composition roots. The decisions are in the [design](../docs/design.md#8-key-decisions-and-trade-offs).

## Questions

<details>
<summary>When are ports and adapters not worth it?</summary>

When there's one entrypoint, one database and little logic. You'd be writing conversions between identical shapes.

</details>

<details>
<summary>Why commit explicitly instead of on leaving the block?</summary>

So that forgetting something, returning early or failing all have the same safe result: nothing is saved.

</details>

<details>
<summary>What goes wrong if you open a database connection before forking?</summary>

Parent and children share one socket, and their traffic gets mixed up. Background threads don't exist in the child at all.

</details>
