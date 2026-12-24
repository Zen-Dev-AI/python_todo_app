"""The docs check itself: what it accepts, and that it fails when it should."""

from pathlib import Path

import pytest
from scripts.check_docs import anchors, check, quotes, read_page

SOURCE = """\
def first():
    a = 1

    return a


def second():
    return 2
"""


def run(tmp_path: Path, **pages: str) -> list[str]:
    """Check a small repo; ``feature__README`` is the page feature/README.md."""
    contents = {f"{k.replace('__', '/')}.md": v for k, v in pages.items()}
    contents["feature/code.py"] = SOURCE
    for name, text in contents.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    return check(tmp_path, set(contents))


def snippet(code: str, *, source: str = "From `code.py`:", lang: str = "python") -> str:
    return f"{source}\n\n```{lang}\n{code}\n```\n"


@pytest.mark.parametrize(
    "code",
    [
        "def first():\n    a = 1",
        "a = 1\n\nreturn a",  # dedented
        "def first():\n    # ...\n    return a",
        "def first():\n# ...\ndef second():",
    ],
)
def test_matching_snippets(code: str) -> None:
    assert quotes(code.splitlines(), SOURCE.splitlines())


@pytest.mark.parametrize(
    "code",
    [
        "a = 2",
        "def first():\n    return a",  # a gap that isn't marked
        "def second():\n# ...\ndef first():",  # wrong order
        "def first():\na = 1",  # indentation changed inside the snippet
        "a = 1\n\n\nreturn a",
        "return",  # part of a line
        "# ...",
    ],
)
def test_drifted_snippets(code: str) -> None:
    assert not quotes(code.splitlines(), SOURCE.splitlines())


def test_a_snippet_names_its_file(tmp_path: Path) -> None:
    good = snippet("return 2")
    from_root = snippet("return 2", source="From `feature/code.py`, in `second`:")
    assert run(tmp_path, feature__README=good + from_root) == []


@pytest.mark.parametrize(
    ("page", "message"),
    [
        (snippet("return 3"), "doesn't match feature/code.py"),
        (snippet("return 2", source="Like this:"), "name the source"),
        (snippet("return 2", source="From `gone.py`:"), "not found: gone.py"),
        (snippet("return 2", lang=""), "needs a language"),
        ("```python\nreturn 2\n", "never closed"),
        ("[x](gone.py)", "broken link"),
        ("[x](CODE.py)", "broken link"),  # GitHub's paths are case-sensitive
        ("[x](#gone)", "no such heading"),
        ("See `docs/{}.md`.".format("gone"), "no such guide"),
    ],
)
def test_problems(tmp_path: Path, page: str, message: str) -> None:
    (problem,) = run(tmp_path, feature__README=page)
    assert problem.startswith("feature/README.md:")
    assert message in problem


def test_code_in_docs_and_concepts(tmp_path: Path) -> None:
    quoted = snippet("return 2", source="From `feature/code.py`:")
    made_up = snippet("# illustration: a race\nanything()")
    command = snippet("uv run x", lang="sh")
    problems = run(
        tmp_path,
        docs__quoted=quoted,
        docs__made_up=made_up,
        docs__command=command,
        concepts__quoted=quoted,
        concepts__made_up=made_up,
        feature__README=made_up,
    )
    assert [p.partition(".md:")[0] for p in problems] == [
        "concepts/quoted",
        "docs/made_up",
        "docs/quoted",
    ]


def test_links_between_pages(tmp_path: Path) -> None:
    target = "# Title\n\n## `run()`: one try, again\n\n```sh\n# not a heading\n```\n"
    links = (
        "[a](../feature/code.py) [`b`](../feature) [c](https://example.com/x)\n"
        "[d](b.md#run-one-try-again) `[not](a-link)`\n"
    )
    assert run(tmp_path, concepts__a=links, concepts__b=target) == []
    assert run(tmp_path, concepts__a="[d](b.md#not-a-heading)", concepts__b=target)


def test_repeated_headings_are_numbered() -> None:
    assert anchors(read_page("## Files\n\n## Files\n")) == {"files", "files-1"}


def test_comments_that_point_to_a_guide(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    here = "/".join(("docs", "here.md"))  # joined: this file is checked too
    gone = "/".join(("docs", "gone.md"))
    (tmp_path / here).write_text("# Here\n")
    comment = "# see {}, section 2\n"
    (tmp_path / "ok.py").write_text(comment.format(here))
    (tmp_path / "bad.py").write_text(comment.format(gone))
    (tmp_path / "x.pdf").write_bytes(b"%PDF-\xff\xfe")
    files = {here, "ok.py", "bad.py", "x.pdf"}
    assert check(tmp_path, files) == [f"bad.py:1: no such guide: {gone}"]
