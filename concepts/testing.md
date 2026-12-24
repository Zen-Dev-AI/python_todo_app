# Testing

A good suite is fast where it can be and real where it has to be. The test of a test is simple: does it fail when the code is wrong?

## Fakes, mocks and the real thing

A **fake** is a small working version of something, such as a broker that keeps messages in a list. A **mock** records calls and gives prepared answers.

- With a fake, you check the *outcome*: "the job is waiting". With a mock, it's tempting to check the *calls*: "publish was called once". Such tests break when you rewrite the code, even if it still works.
- A fake can have a switch for trouble: "the broker is down now".
- A type checker keeps a fake in step with the interface. A mock accepts any call, including ones that no longer exist.

Mocks still fit when the call itself is what matters, or when a fake would be too much work.

**Don't fake what you're relying on.** If the guarantee is a unique index or a row lock, only a real database can show that it holds. Containers make a throwaway one easy.

## A clean start for each test

Start expensive things once per run, and clean up between tests. Emptying the tables is simple and always correct. Wrapping each test in a transaction and rolling it back is faster, but fails when the code itself commits or uses several connections.

## Races, time and the network

These three make tests unreliable unless you control them.

- **Races:** cause one on purpose. Start several attempts at once, each with its own connection, and check that exactly one wins.
- **Time:** pass the clock in as an argument, or replace it for the test. Never `sleep` and hope. Remember that the database has a clock of its own.
- **Network:** answer requests inside the process. Check what was *sent* too. For behaviour over several requests, such as paging, a small fake server is more honest than a list of prepared answers.

## Rules instead of examples

With property-based testing you state something that's always true, such as "decoding undoes encoding", and the tool looks for a counterexample. When it finds one, it reduces it to the simplest. Round trips are a good place to start; "never crashes on any text" is another.

For a handful of known cases, a parametrized test lists them like a table, and reports each separately.

## Strict settings

Let the tools fail loudly: unknown markers are errors and so are warnings. A test that quietly doesn't run is worse than none.

Measure coverage by branch. With line coverage, an `if` that is always true looks fully tested. Coverage shows what was never run. It can't show that anything was checked.

## Prove the test

Break the code on purpose, watch the test fail, then undo it. Every "Try it" in this repo does exactly that. Sometimes nothing fails, and that's the interesting case: either a test is missing, or the line isn't needed. Tools for *mutation testing* automate the idea.

An example in a docstring can be run as a test too (a **doctest**), so it can't quietly become wrong. Here nothing runs them automatically yet.

## See it in the code

[`tests/`](../tests/README.md) has the fakes, fixtures and techniques.

## Questions

<details>
<summary>Fakes or mocks?</summary>

Fakes for your own interfaces, and check outcomes. Mocks for the few cases where the call is what you want to test.

</details>

<details>
<summary>How do you test code that uses a database?</summary>

Against a real one in a container, with the real migrations, cleaned between tests.

</details>

<details>
<summary>How do you test a race condition?</summary>

Run several attempts at the same time against the real database, and check that exactly one succeeded.

</details>

<details>
<summary>What does branch coverage catch that line coverage doesn't?</summary>

An `if` without `else` that was never false. All its lines ran, but one path didn't.

</details>
