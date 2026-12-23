# 10. Tooling, packaging and project layout

Python tooling changed more between 2022 and 2026 than in the decade before.
For a new project the de-facto stack is **uv** (packaging and environments),
**ruff** (format and lint) and a fast type checker (here **ty**). Expect
interviewers to ask how you set up a project and keep it healthy.

## `pyproject.toml` is the single source

One file declares the package, its dependencies and every tool's
configuration ([pyproject.toml](../../pyproject.toml)). No `setup.py`, no
`requirements.txt`, no `setup.cfg`, no `tox.ini`.

### Dependencies: runtime, optional extras, dev groups

```toml
[project.optional-dependencies]
# Only the parse worker needs Docling (it pulls in torch and ML models), so the
# API image and local dev stay small. Install with `uv sync --extra parsing`.
# torch and torchvision are listed so the CPU-only index below applies to them.
parsing = ["docling>=2.158", "torch>=2.9", "torchvision>=0.24"]
```

```toml
[dependency-groups]
dev = [
    "asgi-lifespan>=2.1",
    "coverage[toml]>=7.10",
    "hypothesis>=6.173",
```

| Kind | Table | Published with the package? | Example |
| --- | --- | --- | --- |
| Runtime | `[project] dependencies` | yes | `fastapi`, `sqlalchemy` |
| Extra | `[project.optional-dependencies]` | yes, opt-in (`pip install todo-app[parsing]`) | Docling for the worker only |
| Group (PEP 735) | `[dependency-groups]` | **no**: local and CI only | pytest, ruff, ty |

Extras are features a user of the package may choose. Dependency groups are
for developers working on it. Mixing the two (`[dev]` as an extra) is an old
habit that leaks test tools into installs.

### Lock files

`uv.lock` pins every transitive dependency, with hashes, for every platform.
`pyproject.toml` says what the project *accepts* (`>=`), and the lock file
says what is actually *installed*. Docker builds use `uv sync --frozen`: fail
if the lock file is out of date rather than quietly resolving again. A
library publishes ranges; an application deploys a lock file.

### A workspace: a library living next to its app

```toml
[tool.uv.workspace]
members = ["packages/*"]

[tool.uv.sources]
action-items = { workspace = true }
```

`packages/action_items` is a separate, publishable distribution with no
dependencies, its own `pyproject.toml` and its own tests, but it is developed
in the same repo and installed in editable mode. That is the monorepo pattern
in Python: one lock file, several packages.

### Platform-specific indexes

```toml
torch = [{ index = "pytorch-cpu", marker = "sys_platform == 'linux'" }]
```

Default Linux torch wheels bundle CUDA (gigabytes). An environment marker
pulls CPU-only builds from PyTorch's own index, on Linux only. `explicit =
true` on that index means it is used only for the packages that ask for it.

### Console scripts

```toml
[project.scripts]
todo = "todo_app.entrypoints.cli:app"
```

Installing the package puts a `todo` command on `PATH` that calls that
object. Typer turns typed function signatures into a CLI.

## The `src/` layout

```text
src/todo_app/...         the importable package
tests/                   not inside the package
packages/action_items/src/action_items/
```

With `src/`, the package can't be imported straight from the project root.
Tests must run against the *installed* package, which catches "works on my
machine, but the file was never included in the wheel". It is the layout the
Python Packaging Authority recommends.

### `py.typed`

`src/todo_app/py.typed` and `packages/action_items/src/action_items/py.typed`
are empty marker files (PEP 561). They tell type checkers that the package
ships its own inline types. Without one, a typed library looks untyped to the
projects that use it.

### `__all__` and private modules

```python
from action_items._dates import parse_due
from action_items._extract import ActionItem, extract

__all__ = ["ActionItem", "extract", "parse_due"]
```

The public API is re-exported from `__init__`. The implementation lives in
underscore modules (`_extract.py`), the conventional "internal, may change"
signal. `__all__` sets what `from action_items import *` exports, and what
tools treat as public.

## Ruff: one fast tool for format and lint

```toml
[tool.ruff.lint]
select = [
    "E", "W", "F", "I", "B", "UP", "SIM", "C4", "RUF", "N", "S", "ASYNC",
    "DTZ", "PT", "PL", "TRY", "PERF", "FURB", "LOG", "G", "T20", "ERA", "ARG",
]
```

Ruff replaces black, isort, flake8 and dozens of plugins, pyupgrade and
bandit. Rule sets worth knowing by name:

| Code | From | Catches |
| --- | --- | --- |
| `B` | flake8-bugbear | Mutable default arguments, `raise` without `from` in `except` (B904), loop-variable closures. |
| `UP` | pyupgrade | Old syntax: `Optional[X]` instead of `X \| None`, `typing.List`. |
| `S` | bandit | `assert`, `subprocess` with shell, weak random for security. |
| `ASYNC` | flake8-async | Blocking calls inside `async def`. |
| `DTZ` | flake8-datetimez | Naive datetimes. |
| `T20` | flake8-print | Stray `print()`. |
| `ERA` | eradicate | Commented-out code. |
| `PL` | pylint | Complexity, `global`, magic values. |

Ignores carry a reason, both globally and inline:

```toml
ignore = [
    "PLR0913", # too many arguments: services take explicit dependencies
```

```python
    return timedelta(seconds=random.uniform(ceiling / 2, ceiling))  # noqa: S311 (not crypto)
```

A bare `# noqa` is a code smell. One with a reason is a decision.

Per-file ignores keep rules strict where they matter:

```toml
[tool.ruff.lint.per-file-ignores]
"tests/**" = ["S", "PLR2004", "ARG", "PLC0415"]
```

## Type checking: ty

```toml
[tool.ty.analysis]
# Docling is only installed in the worker image (the `parsing` extra).
allowed-unresolved-imports = ["docling.**", "docling_core.**", "docx", "pypdfium2"]
```

ty (from Astral, like uv and ruff) checks the whole tree, tests included.
mypy and pyright are the established alternatives. The settings worth knowing
for any of them:

- Check **tests** too. Fakes then stay in step with the protocols they stand
  in for.
- `# type: ignore[code]  # reason`: give the code *and* the reason, never a
  bare ignore. From `AGENTS.md`: strict enough that `# type: ignore` needs a
  reason.
- Allowed missing imports, for optional extras only.

## One command for every check

[scripts/check.py](../../scripts/check.py):

```python
STEPS: list[tuple[str, list[str]]] = [
    ("format", ["ruff", "format", "--check", "."]),
    ("lint", ["ruff", "check", "."]),
    ("types", ["ty", "check"]),
    ("tests", [*PYTEST, "-m", "not integration"] if FAST else PYTEST),
]
```

The same script runs locally, in pre-commit and in CI, so "it passed on my
machine" means the same thing everywhere. It is a Python script rather than a
Makefile, so it runs the same on Windows. It stops at the first failure, with
a non-zero exit code.

`pre-commit` runs the fast checks on every commit (format, lint, types, no
private keys, no huge files), and the full suite runs before merging.

## Docker for Python services

From [docker/Dockerfile](../../docker/Dockerfile):

```dockerfile
# Dependencies first, in their own layer: it's rebuilt only when the lockfile
# changes, not on every code change.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=packages/action_items/pyproject.toml,target=packages/action_items/pyproject.toml \
    uv sync --frozen --no-dev --no-install-workspace
```

- **Dependencies before code**, so the slow layer is cached across code
  changes.
- **Multi-stage**: build with uv, then copy only the virtualenv into a slim
  runtime image.
- **Two targets from one file**: an API image of about 250 MB and a worker
  image of several GB (torch).
- `PYTHONUNBUFFERED=1`: logs reach `docker logs` straight away instead of
  waiting in a buffer.
- `UV_COMPILE_BYTECODE=1`: compile `.pyc` files at build time, so cold starts
  are faster.
- A fixed, unprivileged user (`uid 10001`). Never run as root.

## Interview checklist

- `requirements.txt` versus `pyproject.toml` plus a lock file. Libraries
  versus applications.
- Extras versus dependency groups.
- Why use the `src/` layout?
- What is `py.typed`?
- How do you keep a Docker build for a Python app fast and small?
- Which lint rules have caught real bugs for you? (B006 mutable defaults,
  B904, ASYNC blocking calls, DTZ naive datetimes.)
