"""Run every check the project requires before a change is done.

uv run scripts/check.py           # format, lint, docs, types, tests + coverage
uv run scripts/check.py --fast    # skip the integration tests (no Docker)
"""

import subprocess
import sys

FAST = "--fast" in sys.argv[1:]
PYTEST = ["coverage", "run", "-m", "pytest", "-q"]

STEPS: list[tuple[str, list[str]]] = [
    ("format", ["ruff", "format", "--check", "."]),
    ("lint", ["ruff", "check", "."]),
    ("docs", ["python", "scripts/check_docs.py"]),
    ("types", ["ty", "check"]),
    ("tests", [*PYTEST, "-m", "not integration"] if FAST else PYTEST),
]
if not FAST:
    STEPS.append(("coverage", ["coverage", "report"]))


def main() -> int:
    for name, command in STEPS:
        print(f"\n=== {name}: {' '.join(command)}", flush=True)
        if subprocess.run(command, check=False).returncode != 0:  # noqa: S603
            print(f"\n{name} failed", file=sys.stderr)
            return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
