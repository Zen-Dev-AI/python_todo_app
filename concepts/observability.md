# Observability

When something goes wrong in production you can't attach a debugger. You have only what the system told you beforehand.

## Three kinds of evidence

| Kind        | Answers                             | Example                                 |
| ----------- | ----------------------------------- | --------------------------------------- |
| **Metrics** | Is something wrong, and since when? | Failed jobs per minute                  |
| **Traces**  | Where did this request spend time?  | 80 ms in the API, 2 s parsing           |
| **Logs**    | What exactly happened?              | This job, this error, this traceback    |

They're most useful when connected: a trace ID on every log line lets you jump from one to the other.

## Log events, not sentences

```python
# illustration: the same event twice; only one can be searched by field
log.warning(f"Job {job.id} failed after {n} tries: {error}")
log.warning("job_failed", job_id=job.id, attempt=n, error_code=error.code)
```

The second has a fixed name you can count, and fields you can filter on. Write one JSON object per line to standard output, and let something else collect it. Shorten what comes from outside: an error text from another service can be huge.

Libraries log too, usually through Python's own `logging`. Send both through one pipeline, or half your lines will look different and lack the request ID.

## Context without passing it around

Set the request ID once at the edge, in a [context variable](async.md#context-that-follows-the-work). A step in the log pipeline adds it to every line, including those from code that has never heard of requests. Clear it afterwards, because processes are reused. For context within one function, bind it to a local logger instead.

## Metrics and labels

Each combination of label values is stored as its own series. "Outcome" has five values and is fine. "User ID" has a million, and can bring down the metrics system. This is called **cardinality**. IDs belong in logs and traces.

Two more traps:

- **A gauge keeps its last value.** If you only report statuses that have jobs, the last failed job stays on the dashboard after it's gone. Report the zeros.
- **Histograms need buckets that fit your data.** If everything lands in one, you learn nothing.

Measure durations with a clock that only goes forward (`perf_counter`), not with the time of day.

## Traces and sampling

A trace is a tree of timed steps, and it can cross processes if its ID travels with the message. Both sides must take part: the sender puts the ID in, the receiver picks it up.

Keeping every trace is expensive, so keep a share. If the first service decides and the others follow (*head-based* sampling), you never get half a trace, but you also can't choose the interesting ones. *Tail-based* sampling decides at the end, when it's known which were slow or failed. It has to hold everything until then.

## Don't break the app you're watching

Telemetry should do nothing at all when it's switched off, send its data in the background and never raise an error into the app. Those background threads bring two rules: start them [after a fork](architecture.md#one-per-process), and flush before the process exits, or you lose the seconds that explain the crash.

## See it in the code

[`todo_app/`](../src/todo_app/README.md) has the setup. [Observability in this system](../docs/observability.md) lists what's measured, with a real trace and two bugs it uncovered.

## Questions

<details>
<summary>How does every log line get a request ID without passing it around?</summary>

A context variable set by the middleware, and a log processor that adds it.

</details>

<details>
<summary>What is cardinality, and why does it matter?</summary>

The number of different label combinations of a metric. Each one is stored separately, so one label with unlimited values can overload the system.

</details>

<details>
<summary>Head-based or tail-based sampling?</summary>

Head: cheap and simple, decided at the start. Tail: keeps the slow and failed ones, but needs a component that buffers whole traces.

</details>
