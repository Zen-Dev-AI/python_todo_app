# Web APIs

A framework makes the normal case easy. What takes thought are the edges: partial updates, conflicts, errors and large uploads.

## Validate at the edge, strictly

Everything from outside is untrusted until it has been checked. Check it once, where it comes in, and turn it into types the rest of the code can rely on. Refuse unknown fields too: if they're ignored, a client with a typo is told everything went well.

List the fields of a response one by one. It's more typing, but a new private column can't slip into the API unnoticed.

## Partial updates

In a PATCH, "the field wasn't sent" and "the field was sent as null" mean different things: leave it alone, or clear it. After parsing, both look empty, so you need to know which fields were sent. Mixing them up is the most common PATCH bug.

## Two people, one resource

HTTP has [optimistic locking](databases.md#optimistic-locking) built in. A response carries an `ETag`, here the version. The client sends it back in `If-Match`, and if the resource has changed since, the answer is `412 Precondition Failed`. Nobody overwrites a change they haven't seen.

## Errors people can use

Give every error the same shape, with a standard one available in RFC 9457: a stable code for programs, a sentence for people, and the request's ID so support can find it in the logs. Never include internals.

Choose the status by who has to act:

| Status        | Meaning                                                                  |
| ------------- | ------------------------------------------------------------------------ |
| `201`         | Created                                                                  |
| `202`         | Accepted: the work continues in the background, and here's where to look |
| `400` / `422` | The request is wrong                                                     |
| `404`         | It doesn't exist, or isn't yours                                         |
| `409` / `412` | It clashes with the current state / the version you have is old          |
| `413` / `415` | Too large / a type we don't accept                                       |
| `500`         | A bug on our side                                                        |
| `502`         | A service behind us refused or failed                                    |
| `503`         | Temporarily unavailable, with `Retry-After`                              |

## Large uploads

Find out **when** your framework reads the body. Many store all of it before your code runs, and then a size check in your code protects nothing. Clients may also leave out the size. So count while receiving, and stop at the limit. In production, a proxy in front adds a first limit.

A file name and content type are claims by the client. Look at the first bytes to see what it is.

## Middleware

A Python web app is one function that gets the request, a way to receive the body and a way to send the response (ASGI). Middleware is another function of the same shape around it. By wrapping `receive` or `send`, it can count, change or stop what passes through. Order matters: the outermost sees everything.

Be careful with values that end up in logs. A request ID from outside, taken as it is, lets a client write lines into your log.

## Pages

Give clients a cursor they can't read anything into. Then what it contains is your business, and can change. The database side is [keyset pagination](databases.md#keyset-pagination).

## Alive or ready

Two different questions. *Alive*: is the process working? If not, restart it. *Ready*: can it serve requests right now? If not, send none. A dead database makes an app not ready, but a restart won't help, so the first check must not look at it.

## See it in the code

[`entrypoints/api/`](../src/todo_app/entrypoints/api/README.md) has all of it. The endpoints are in the [design](../docs/design.md#5-api).

## Questions

<details>
<summary>How do you implement PATCH correctly?</summary>

Keep track of which fields were sent, and apply only those. An explicit null clears a field.

</details>

<details>
<summary>How do you prevent lost updates over HTTP?</summary>

`ETag` on reads, `If-Match` on writes, and 412 when they differ. The final check is a conditional update in the database.

</details>

<details>
<summary>Where do you enforce a maximum upload size?</summary>

While receiving the body, before it is stored. Plus a limit in the proxy, and an exact check of the file itself.

</details>

<details>
<summary>When is 202 the right answer?</summary>

When the work takes longer than a request should. The response points to a job the client can check.

</details>
