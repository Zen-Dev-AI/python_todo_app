# `scripts/`

The checks, and the tooling behind them. Most of the settings are in `pyproject.toml` at the root; this page explains the choices.

## Files

| Path                                             | What it holds                                                      |
| ------------------------------------------------ | ------------------------------------------------------------------ |
| `check.py`                                       | Every check, in order. Run it before finishing a change.           |
| `check_docs.py`                                  | Snippets still match the code, and links still work                |
| [`pyproject.toml`](../pyproject.toml)            | Dependencies, and the settings of every tool                       |
| [`uv.lock`](../uv.lock)                          | The exact version of everything                                    |
| [`.pre-commit-config.yaml`](../.pre-commit-config.yaml) | The quick checks, on every commit                           |
| [`docker/Dockerfile`](../docker/Dockerfile)      | The API image and the worker image                                 |

## Data flow

```text
check.py ─► format ─► lint ─► docs ─► types ─► tests ─► coverage      stops at the first failure
              ruff      ruff    ours    ty       pytest    (not with --fast)
```

## Key code

### One command for everything

From `check.py`:

```python
STEPS: list[tuple[str, list[str]]] = [
    ("format", ["ruff", "format", "--check", "."]),
    ("lint", ["ruff", "check", "."]),
    ("docs", ["python", "scripts/check_docs.py"]),
```

A Python script rather than a Makefile, so it runs the same on Windows.

### Snippets that can't go stale

From `check_docs.py`:

```python
        for at in range(start, len(source) - size + 1):
            if source[at : at + size] == wanted:
                start = at + size
                break
        else:
            return False
```

A code block in a README names its file on the line above (``From `jobs.py`:``) and must appear in it, in order. `# ...` marks skipped lines, and `# illustration` a made-up example. The `else` belongs to the `for`: it runs only if the loop ended without `break`.

### Optional and development dependencies

From `pyproject.toml`:

```toml
[project.optional-dependencies]
# Only the parse worker needs Docling (it pulls in torch and ML models), so the
# API image and local dev stay small. Install with `uv sync --extra parsing`.
```

An *extra* is a feature that users of the package can choose. A *dependency group* (`dev`) is for people working on it, and is never published.

### A library in the same repo

From `pyproject.toml`:

```toml
[tool.uv.workspace]
members = ["packages/*"]

[tool.uv.sources]
action-items = { workspace = true }
```

`packages/action_items` could be published on its own, yet a change to it is picked up here at once. Both share one lock file.

### Exceptions with a reason

From `pyproject.toml`:

```toml
ignore = [
    "PLR0913", # too many arguments: services take explicit dependencies
```

A rule that's switched off says why, here and in every `# noqa`. The reason lets the next person decide whether it still holds.

### A Docker layer that's rarely rebuilt

From `docker/Dockerfile`:

```dockerfile
# Dependencies first, in their own layer: it's rebuilt only when the lockfile
# changes, not on every code change.
RUN --mount=type=cache,target=/root/.cache/uv \
# ...
    uv sync --frozen --no-dev --no-install-workspace
COPY . /src
```

## Not obvious from the code

- **`--frozen` doesn't check the lock file.** It installs what the file says, even if `pyproject.toml` has moved on. `--locked` is the one that fails when they disagree.
- **PyTorch comes from its own index,** on Linux only. The default Linux wheels include CUDA: gigabytes we'd never use.
- **`src/` keeps tests honest.** The package can't be imported by accident from the root, so tests use the installed one.
- **`todo` is a real command.** `[project.scripts]` points it at the Typer app in `entrypoints/cli.py`.
- **Two images from one Dockerfile.** Only the worker's has Docling and torch, with the models downloaded at build time.
- **Containers run as a fixed user without privileges,** and `PYTHONUNBUFFERED` makes log lines appear at once.
- **Pre-commit isn't the full check.** It skips the tests. There is no CI yet, so running `check.py` is up to you.
- **Ruff leaves Markdown alone.** It would reformat quoted fragments, and they'd stop matching.

## Try it

In `src/todo_app/entrypoints/worker/tasks.py`, change the lease from `hard_limit_s + 60` to `hard_limit_s + 90`. That's valid code, so what should complain?

```sh
uv run python scripts/check_docs.py
```

The docs check fails and names the [worker README](../src/todo_app/entrypoints/worker/README.md), which quotes that line.

## Related

- [Tooling](../concepts/tooling.md): the ideas. [`tests/`](../tests/README.md): what the tests step runs.
