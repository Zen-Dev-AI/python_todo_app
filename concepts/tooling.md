# Tooling

How a Python project is set up, installed and checked. The usual choice for a new one is **uv** for packages and environments, **ruff** for format and lint, and a type checker (here **ty**, with mypy and pyright as the established alternatives).

## One file describes the project

`pyproject.toml` holds the package, its dependencies and the settings of every tool. It replaces `setup.py`, `requirements.txt` and a handful of others.

There are three kinds of dependencies:

| Kind             | For                                                  | Published? |
| ---------------- | ---------------------------------------------------- | ---------- |
| Normal           | Everyone who installs the package                    | Yes        |
| Optional (extra) | Users who want one feature, such as PDF parsing      | Yes        |
| Group            | People working on the project: test and lint tools   | No         |

## Ranges and locks

`pyproject.toml` says what the project *accepts*. The lock file says what is *installed*: every package, including those of other packages, with an exact version and a checksum. An application is deployed from its lock file, so all machines get the same. A library publishes ranges, because it has to live alongside others.

When building an image, decide what should happen if the two files disagree. One option installs from the lock file without looking (`--frozen`), another stops with an error (`--locked`).

## A layout that catches mistakes

With the code under `src/`, Python can't import it by accident from the project folder. Tests use the *installed* package, and notice if a file was left out of it.

Several packages can live in one repo as a **workspace**: separate packages, one lock file. That suits a library which could stand alone but grows with the app.

A package tells its users three things: `__all__` names what's public, a leading underscore marks what's internal, and an empty `py.typed` file says its type hints can be used.

## Let machines do the nitpicking

A formatter ends discussions about style. A linter finds real bugs: shared default values, blocking calls in async code, dates without a time zone, errors raised without their cause. Some rules won't suit you. Switch them off, and write down why.

Check the types of tests as well. That's what keeps fakes honest.

## One command

Put every check behind one command, the same for everyone, and later for a build server. If "passes for me" and "passes for you" mean different things, the checks lose their value. A smaller, quicker set runs on each commit.

## Images

- **Dependencies before code.** Docker reuses a step if nothing above it changed, and code changes far more often than dependencies.
- **Build in one stage, run in another.** The tools for building don't belong in production.
- **Only what's needed.** Here one file builds two images, of about 400 MB and 4 GB, because only one of them parses PDFs.
- **Not as root**, and with output that isn't buffered, so logs appear right away.

## See it in the code

[`scripts/`](../scripts/README.md) explains the settings and checks used here.

## Questions

<details>
<summary><code>requirements.txt</code>, or <code>pyproject.toml</code> with a lock file?</summary>

The latter. One file states what you want, the other what you got. A `requirements.txt` mixes the two.

</details>

<details>
<summary>Extra or dependency group?</summary>

An extra is a feature for users, and is published. A group is for development only.

</details>

<details>
<summary>What does the <code>src/</code> layout protect you from?</summary>

Tests that pass because they import your working folder, while the package you publish is missing a file.

</details>

<details>
<summary>How do you keep a Docker build fast?</summary>

Install dependencies from the lock file in an early step, and copy the code after it.

</details>
