"""Tests for the action-items library: examples first, then properties."""

from datetime import date

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from action_items import ActionItem, extract, parse_due

MONDAY = date(2026, 12, 14)


def titles(text: str) -> list[str]:
    return [item.title for item in extract(text, reference=MONDAY)]


def test_meeting_notes() -> None:
    notes = """# Product sync, 14 Dec

Attendees: Dana, Sam, Lee

## Discussion
We talked about the launch. Dana will be on holiday next week.

## Next steps
- Dana to send the updated deck by Friday
- **Sam will book the venue**
- Review the budget (owner: Lee)
- Ask legal about the contract — @mo

## Notes
- The venue is in Berlin
TODO: renew the TLS certificate by 2026-12-20
"""
    assert extract(notes, reference=MONDAY) == [
        ActionItem(
            title="Send the updated deck",
            assignee="Dana",
            due=date(2026, 12, 18),
            line=9,
        ),
        ActionItem(title="Book the venue", assignee="Sam", due=None, line=10),
        ActionItem(title="Review the budget", assignee="Lee", due=None, line=11),
        ActionItem(
            title="Ask legal about the contract", assignee="mo", due=None, line=12
        ),
        ActionItem(
            title="Renew the TLS certificate",
            assignee=None,
            due=date(2026, 12, 20),
            line=16,
        ),
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("- [ ] Write the report", ["Write the report"]),
        ("* [ ] write the report", ["Write the report"]),
        ("1. [ ] Write the report", ["Write the report"]),
        ("- [x] Already done", []),
        ("- [X] Already done", []),
        ("Action: call the vendor", ["Call the vendor"]),
        ("Action item - call the vendor", ["Call the vendor"]),
        ("- AI: call the vendor", ["Call the vendor"]),
        ("**TODO:** fix the build", ["Fix the build"]),
        ("Follow-up: send minutes", ["Send minutes"]),
        ("Dana will review the PR.", ["Review the PR"]),
        ("@sam to update the wiki", ["Update the wiki"]),
        ("The team will meet again.", []),  # not a name
        ("Action items:\n- one\n- two\n\nOther:\n- not this", ["One", "Two"]),
        ("## To-do\n- one\nSome prose.\n- two", ["One", "Two"]),
        ("- [ ] Same\n- [ ] same", ["Same"]),  # duplicates dropped
        ("", []),
    ],
)
def test_rules(text: str, expected: list[str]) -> None:
    assert titles(text) == expected


def test_flattened_pdf_paragraph() -> None:
    """PDF layout analysis often merges a page into one paragraph."""
    text = (
        "Product sync - 14 Dec 2026 Attendees: Dana, Sam, Lee We reviewed the plan. "
        "Action items: - Dana to send the updated deck by Friday - Sam will book the "
        "venue - Review the budget (owner: Lee) TODO: renew the TLS certificate by 2026-12-20"
    )
    assert [
        (i.title, i.assignee, i.due, i.line) for i in extract(text, reference=MONDAY)
    ] == [
        ("Send the updated deck", "Dana", date(2026, 12, 18), 1),
        ("Book the venue", "Sam", None, 1),
        ("Review the budget", "Lee", None, 1),
        ("Renew the TLS certificate", None, date(2026, 12, 20), 1),
    ]


def test_short_line_with_one_dash_is_not_split() -> None:
    assert titles("- [ ] Fix login - urgent") == ["Fix login - urgent"]


def test_assignee_from_mention() -> None:
    [item] = extract("- [ ] ping @dana-k about the release", reference=MONDAY)
    assert item.assignee == "dana-k"
    assert item.title == "Ping @dana-k about the release"


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("by 2026-12-31", date(2026, 12, 31)),
        ("by today", MONDAY),
        ("due tomorrow", date(2026, 12, 15)),
        ("by Friday", date(2026, 12, 18)),
        ("by next Monday", date(2026, 12, 21)),  # never the reference day itself
        ("by Mon", date(2026, 12, 21)),
        ("by end of week", date(2026, 12, 18)),
        ("by EOW", date(2026, 12, 18)),
        ("by Dec 20", date(2026, 12, 20)),
        ("by 20 December", date(2026, 12, 20)),
        ("by Jan 5th", date(2027, 1, 5)),  # already past this year → next year
        ("by Feb 30", None),
        ("by 2026-13-01", None),
        ("on the Friday call", None),
    ],
)
def test_due_dates(phrase: str, expected: date | None) -> None:
    assert parse_due(f"Send it {phrase}", reference=MONDAY)[0] == expected


def test_no_reference_ignores_relative_dates() -> None:
    [item] = extract("- [ ] Send it by Friday")
    assert item.due is None
    assert item.title == "Send it by Friday"


# --- Properties (hypothesis generates the inputs) ------------------------------


@given(st.text())
@settings(max_examples=300)
def test_never_raises_and_items_are_sane(text: str) -> None:
    items = extract(text, reference=MONDAY)
    line_count = len(text.splitlines())
    keys = [item.title.casefold() for item in items]
    assert len(keys) == len(set(keys))
    for item in items:
        assert item.title.strip()
        assert len(item.title) <= 500
        assert 1 <= item.line <= line_count


title_text = st.text(
    alphabet=st.characters(categories=["Ll", "Lu", "Nd"], max_codepoint=0x7F),
    min_size=1,
    max_size=30,
).filter(lambda s: s[0].isalpha())


@given(st.lists(title_text, min_size=1, max_size=10, unique_by=str.casefold))
def test_every_unchecked_checkbox_is_found(words: list[str]) -> None:
    text = "\n".join(f"- [ ] {word}" for word in words)
    assert [t.casefold() for t in titles(text)] == [w.casefold() for w in words]


@given(st.dates(min_value=date(2000, 1, 1), max_value=date(2100, 1, 1)))
def test_weekday_is_always_within_a_week(reference: date) -> None:
    due, _ = parse_due("by Wednesday", reference=reference)
    assert due is not None
    assert due.weekday() == 2
    assert 1 <= (due - reference).days <= 7
