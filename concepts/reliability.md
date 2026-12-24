# Reliability

A message can arrive twice, or never. A worker can die halfway. Another service can be down for an hour. None of this can be prevented, so the goal is that each case ends well anyway.

## At least once, and harmless twice

A queue can forget a message once it's handed over (**at most once**: a crash loses the job) or once it's finished (**at least once**: a crash repeats it). "Exactly once" isn't on offer from start to finish. What works is at-least-once delivery, plus work that does no harm when repeated.

Three things make it harmless here:

1. The message holds only an ID. The truth is in the database.
2. Starting a job is a [conditional update](databases.md#the-race), so only one worker gets it.
3. Results are [upserts](databases.md#upserts), so a second run changes nothing.

## Two systems, no shared transaction

You save a job, then send a message about it. If the process dies in between, the job is saved and nobody will ever run it. No order fixes this, because a database and a queue can't commit together.

So save the job as "not sent yet", in the same transaction as the data. If sending fails, a background task finds it later and sends it. This is a light version of the **transactional outbox**. A message may be sent twice, which is already harmless.

## Leases

If a worker dies, its job says "running" forever. So a worker gets the job only for a limited time, a *lease*, longer than the job can possibly take. An expired lease means the worker is gone. (With *heartbeats* a worker keeps renewing a short lease, so a death is noticed sooner, at the price of more writes.) A paused worker can still come back, which is what [fencing](databases.md#fencing) is for.

Count a lost worker as a failed attempt. Otherwise a document that crashes the parser, a **poison message**, crashes it forever.

## Retries

First ask whether a retry can help. A timeout or a 503: yes. "Not found" or a wrong password: no, the answer will be the same. Make retrying something an error must opt into.

Then don't make things worse:

- **Back off**: wait longer after each failure, up to a limit.
- **Add jitter**: a random part. A thousand jobs that failed together would otherwise return together and knock the service over again, the **thundering herd**. *Full* jitter picks anything from zero to the limit; *equal* jitter keeps half fixed, so no retry comes at once.
- **Listen**: if the server says when to come back, use that.

Retry at two levels. Within seconds for a blip, inside the call. Within minutes for an outage, by giving the job back so the worker can do something else.

## Safe to send again

A client sends "create a task", and the connection breaks. Did it work? With an **idempotency key**, it can simply send the request again and get the first answer.

- Save the key in the same transaction as the result.
- Also save a fingerprint of the request. The same key with different content is a bug in the client: refuse it.
- Store the answer as it was sent, so the repeat is identical.
- Let keys expire, and delete old ones in batches.

If two identical requests arrive together, the unique key makes the second wait for the first.

## Timeouts, nested

Everything that waits needs a limit: connecting, reading, the whole operation, the job, the process, getting a connection, running a query. Order them so the **inner ones fire first**. They know what went wrong; the outer ones only know that something did, and serve as a backstop.

If your guarantees depend on that order, check it when the program starts.

## Recovery under stress

Recovery code runs when the system is already in trouble. A version of this project's sweeper sent every old job again, which during a backlog doubled the queue with every pass. The better one first asks how many messages are really missing.

The same idea at the edge: when the database is down, say so at once, with a 503 and a hint when to come back. Requests that hang pile up and take the rest down too.

## See it in the code

[`services/`](../src/todo_app/services/README.md) for the job runner and idempotency keys, [`adapters/`](../src/todo_app/adapters/README.md#delivered-at-least-once) for the queue, [`adapters/sources/`](../src/todo_app/adapters/sources/README.md) for retries. What went wrong for real is in [`docs/postmortems/`](../docs/postmortems).

## Questions

<details>
<summary>Is exactly-once processing possible?</summary>

Not end to end. At-least-once delivery plus idempotent work gives the same result.

</details>

<details>
<summary>The database commit worked, but sending the message failed. Now what?</summary>

Nothing is lost if the row says it hasn't been sent: a sweeper sends it later.

</details>

<details>
<summary>Why isn't a lease enough to protect the result?</summary>

A paused worker doesn't notice that its lease ran out. The write itself must check that the worker still owns the job.

</details>

<details>
<summary>What problem does jitter solve?</summary>

Clients that failed together would otherwise all retry at the same moment.

</details>

<details>
<summary>Design an idempotency key. What are the hard parts?</summary>

Saving it together with the result, two requests at the same moment, the same key with another body, and expiry.

</details>
