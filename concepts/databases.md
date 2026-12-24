# Databases

The hard part of using a database isn't the ORM. It's two processes touching the same row at the same moment. The answer in this project is always the same: **let the database decide**, in one statement or one constraint.

## The race

```python
# illustration: both workers see "queued", and both run the job
job = load(job_id)
if job.status == "queued":
    job.status = "running"
    save(job)
```

Between the check and the write there's a gap, and with enough traffic someone falls into it. A *conditional update* closes it: "set this to running **where** it's still queued". The database locks the row, so the second worker waits, checks the condition again, matches nothing and knows it lost.

The alternatives: lock the row while reading it (`SELECT ... FOR UPDATE`), a unique constraint, or a stricter isolation level with retries.

## Optimistic locking

Two people edit the same task. Locking it while one of them thinks would be absurd, so give the row a version number. Saving says "where the version is still 3"; if someone was faster, nothing matches and you report a conflict. Use this when conflicts are rare. When they're common and expensive to redo, lock first (*pessimistic* locking).

## Fencing

A worker has a job for five minutes, freezes for six, then wakes up and saves. It doesn't know that someone else took over. A lease alone can't prevent this. A number that grows with each attempt can: the save says "where I'm still attempt 1". That number is a *fencing token*. Martin Kleppmann's article "How to do distributed locking" is the classic explanation.

## Decide where the data is

If the next state depends on the row, compute it in the statement (`CASE`, `attempts + 1`), not from a value you read earlier. Several callers then can't disagree.

## Upserts

"Insert, or update if it exists" makes an import safe to repeat. It needs a unique key that identifies the item in its source. Two details:

- `NULL != 'x'` is neither true nor false. Compare with `IS DISTINCT FROM`.
- Postgres refuses a batch that contains the same key twice, so remove duplicates first.

## A table as a queue

`FOR UPDATE SKIP LOCKED` gives each worker a row nobody else holds, without waiting. Whole job systems are built on it. Hold the lock briefly: whatever you do before the commit, others wait for.

## Rules in the schema

A constraint holds for every code path, including the one written next year. A *partial* unique index covers only some rows, which expresses "one **active** sync per source" while finished ones pile up. Partial indexes are also small, so they suit queries for a few busy rows in a big table.

Enums are stored as text with a CHECK constraint. Changing the list is then an ordinary migration, while Postgres's own enum types are awkward to change.

## Savepoints

After an error, Postgres refuses everything else in that transaction ("current transaction is aborted"). If you expect an insert might fail, put a savepoint around it; only that part is undone. Then check *which* constraint failed, and pass on any you didn't expect.

## Keyset pagination

`OFFSET 10000` reads ten thousand rows and throws them away, and if rows are added meanwhile, pages overlap or skip. "Give me 20 after this ID" goes straight to the place in the index and stays correct. The price: you can go to the next page, but not to page 57.

## Connections

A pool limits how many connections one process holds. Multiply by the number of processes, and compare with what the server allows. When the pool is empty, fail fast rather than letting requests pile up. Set a time limit for statements on the **server**: if only the client gives up, the query keeps running. And test a connection before using it, so a database restart doesn't break the next request.

## Changing the schema safely

- A normal index build blocks writes until it's done. Postgres can build it `CONCURRENTLY` instead, outside a transaction.
- If several copies of the app start together, let the migrations take turns with an advisory lock.
- Test that the models and the migrations describe the same schema.

## See it in the code

[`adapters/db/`](../src/todo_app/adapters/db/README.md) has all of it. The data model is in the [design](../docs/design.md#4-data-model).

## Questions

<details>
<summary>Two workers receive the same job. How does only one run it?</summary>

One conditional UPDATE that returns the row. Whoever gets a row back runs the job.

</details>

<details>
<summary>How do you enforce "only one active X per Y"?</summary>

A partial unique index on Y, limited to active rows. Checking first in code has the same gap as above.

</details>

<details>
<summary>Why is a high <code>OFFSET</code> slow, and what replaces it?</summary>

The database has to read all the skipped rows. Keyset pagination starts from the last seen key.

</details>

<details>
<summary>How do you add an index to a large, busy table?</summary>

Concurrently, outside a transaction, with "if not exists" so it can be repeated. After a failure, check for an invalid index left behind.

</details>

<details>
<summary>How do you size a connection pool?</summary>

From the server's limit backwards: total connections, minus some for administrators, divided over all processes.

</details>
