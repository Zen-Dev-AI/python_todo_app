"""Check that the docs still match the code. Run by ``scripts/check.py``.

- A code block outside ``docs/`` and ``concepts/`` quotes a file. The line above
  it names that file ("From `locks.py`:"), and the block must be in it, in
  order and without gaps. A line ``# ...`` stands for skipped lines.
- ``docs/`` holds commands, and ``concepts/`` ideas: no quoted code. A made-up
  example starts with ``# illustration`` and isn't compared with anything. It is
  allowed everywhere but in ``docs/``.
- Relative links and their ``#anchors`` lead somewhere, and so do paths to a
  guide in code comments.
"""

import re
import subprocess
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from posixpath import dirname, join, normpath

ROOT = Path(__file__).resolve().parents[1]

# Blocks that aren't source code: commands, output, diagrams, queries. Any other
# language, or none, counts as code, so a new one can't slip through unchecked.
NOT_CODE = {"sh", "powershell", "text", "mermaid", "promql", "logql"}
MAX_INDENT = 40
# Moved in the next steps of the docs reorganization; then this goes away.
LEGACY = ("docs/python/", "docs/observability.md")

_FENCE = re.compile(r"^(?P<indent>\s*)(?P<ticks>`{3,})(?P<lang>[\w-]*)\s*$")
_SOURCE = re.compile(r"^From `(?P<path>[^`]+)`.*:$")
_SKIPPED = re.compile(r"^\s*(?:#|//|--) \.\.\.$")
_ILLUSTRATION = re.compile(r"^\s*(?:#|//|--) illustration\b")
_LINK = re.compile(r"\[[^\]]*\]\((?P<target>[^)\s]+)\)")
_CODE_SPAN = re.compile(r"`[^`\n]*`")
_HEADING = re.compile(r"^#{1,6} +(?P<text>.+?)\s*$")
_GUIDE_PATH = re.compile(
    r"(?<![\w-])(?:docs|concepts|src|packages|scripts|tests)/[\w./-]*\.md\b"
)


@dataclass(frozen=True, slots=True, kw_only=True)
class Block:
    line: int  # of the opening fence, 1-based
    lang: str
    code: list[str]
    before: str  # the last non-blank line above the fence


@dataclass(slots=True)
class Page:
    """A Markdown file, split into its code blocks and everything else."""

    blocks: list[Block] = field(default_factory=list)
    prose: list[tuple[int, str]] = field(default_factory=list)
    unclosed: int | None = None


def read_page(text: str) -> Page:
    page = Page()
    opened: re.Match[str] | None = None
    start, before, code = 0, "", []
    for number, line in enumerate(text.splitlines(), start=1):
        fence = _FENCE.match(line)
        if opened is not None:
            if fence and not fence["lang"] and len(fence["ticks"]) >= len(opened[2]):
                page.blocks.append(
                    Block(line=start, lang=opened["lang"], code=code, before=before)
                )
                opened, before = None, ""
            else:
                code.append(line.removeprefix(opened["indent"]).rstrip())
        elif fence:
            opened, start, code = fence, number, []
        else:
            page.prose.append((number, line))
            before = line.strip() or before
    page.unclosed = start if opened is not None else None
    return page


def anchors(page: Page) -> set[str]:
    """The anchors GitHub gives the page's headings."""
    found: set[str] = set()
    for _, line in page.prose:
        if match := _HEADING.match(line):
            text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", match["text"])
            slug = re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")
            unique, n = slug, 0
            while unique in found:
                n += 1
                unique = f"{slug}-{n}"
            found.add(unique)
    return found


def quotes(snippet: Sequence[str], source: Sequence[str]) -> bool:
    """Is ``snippet`` in ``source``: same lines, same order, gaps only at ``# ...``?

    The whole snippet may be indented less than the source, by one amount.
    """
    parts: list[list[str]] = [[]]
    for line in snippet:
        if _SKIPPED.match(line):
            parts.append([])
        else:
            parts[-1].append(line)
    parts = [part for part in parts if any(part)]
    if not parts:
        return False
    source = [line.rstrip() for line in source]
    return any(_in_order(parts, source, " " * n) for n in range(MAX_INDENT + 1))


def _in_order(parts: list[list[str]], source: list[str], indent: str) -> bool:
    start = 0
    for part in parts:
        wanted = [indent + line if line else "" for line in _trim(part)]
        size = len(wanted)
        for at in range(start, len(source) - size + 1):
            if source[at : at + size] == wanted:
                start = at + size
                break
        else:
            return False
    return True


def _trim(lines: list[str]) -> list[str]:
    """Without the blank lines at both ends (around a ``# ...``)."""
    filled = [i for i, line in enumerate(lines) if line]
    return lines[filled[0] : filled[-1] + 1]


def _check_block(root: Path, files: set[str], name: str, block: Block) -> str | None:
    if not block.lang:
        return "a code block needs a language"
    if name.startswith("docs/"):
        return "no code in docs/: quote it in the README next to the code"
    if block.code and _ILLUSTRATION.match(block.code[0]):
        return None
    if name.startswith("concepts/"):
        return (
            "no quoted code in concepts/; start a made-up example with # illustration"
        )
    return _check_quote(root, files, name, block)


def _check_quote(root: Path, files: set[str], name: str, block: Block) -> str | None:
    named = _SOURCE.match(block.before)
    if named is None:
        return "name the source on the line above: From `file.py`:"
    candidates = (normpath(join(dirname(name), named["path"])), named["path"])
    path = next((p for p in candidates if p in files), None)
    if path is None:
        return f"quoted file not found: {named['path']}"
    source = (root / path).read_text(encoding="utf-8").splitlines()
    if not quotes(block.code, source):
        return f"the snippet doesn't match {path}"
    return None


def _check_links(
    name: str, page: Page, pages: dict[str, Page], places: set[str]
) -> Iterator[tuple[int, str]]:
    for number, line in page.prose:
        for match in _LINK.finditer(_CODE_SPAN.sub("", line)):
            target, _, anchor = match["target"].partition("#")
            if re.match(r"[a-z]+:", target):
                continue
            path = normpath(join(dirname(name), target)) if target else name
            if path not in places:
                yield number, f"broken link: {match['target']}"
            elif anchor and path in pages and anchor not in anchors(pages[path]):
                yield number, f"no such heading: {match['target']}"


def check(root: Path, files: set[str]) -> list[str]:
    """Every problem, as ``path:line: message``. ``files``: relative, with ``/``."""
    pages = {
        name: read_page((root / name).read_text(encoding="utf-8"))
        for name in files
        if name.endswith(".md")
    }
    # Compared with this set and not the disk, whose case may not matter.
    places = files | {"."}
    for name in files:
        while name := dirname(name):
            places.add(name)

    problems: list[tuple[str, int, str]] = []
    for name, page in pages.items():
        if name.startswith(LEGACY):
            continue
        if page.unclosed is not None:
            problems.append((name, page.unclosed, "this code block is never closed"))
        problems.extend(
            (name, block.line, message)
            for block in page.blocks
            if block.lang not in NOT_CODE
            and (message := _check_block(root, files, name, block))
        )
        problems.extend((name, *p) for p in _check_links(name, page, pages, places))

    for name in files:
        if name.startswith(LEGACY):
            continue
        try:
            text = (root / name).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue  # a PDF, an image
        for number, line in enumerate(text.splitlines(), start=1):
            # Links were checked above, relative to their page.
            rest = _LINK.sub("", line) if name.endswith(".md") else line
            problems.extend(
                (name, number, f"no such guide: {path}")
                for path in _GUIDE_PATH.findall(rest)
                if path not in files
            )
    return [f"{name}:{line}: {message}" for name, line, message in sorted(problems)]


def repo_files(root: Path) -> set[str]:
    """Tracked files and new ones, but not ignored or deleted ones."""
    command = ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    listed = subprocess.run(command, cwd=root, check=True, capture_output=True)  # noqa: S603
    names = listed.stdout.decode().split("\0")
    return {name for name in names if name and (root / name).is_file()}


def main() -> int:
    files = repo_files(ROOT)
    problems = check(ROOT, files)
    for problem in problems:
        print(problem, file=sys.stderr)
    pages = sum(name.endswith(".md") for name in files)
    print(f"{pages} pages checked, {len(problems)} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
