"""The extraction rules.

A line is an action item when it matches one of these, in order:

1. An unchecked Markdown checkbox: ``- [ ] Send the deck``. Checked ones
   (``- [x]``) are done, so they're skipped.
2. A marker prefix: ``TODO:``, ``Action:``, ``Action item:``, ``AI:``,
   ``Follow-up:`` (case-insensitive, optionally bulleted).
3. A list item under an "Action items", "Next steps", "To do" or "Follow-ups"
   heading, until the next heading.
4. A list item phrased as "<Name> will/to <do something>" (``- Dana to send
   the deck``), or ``@handle ...``.

For each item we also look for an assignee and a due date.

The work is a pipeline of generators: ``_lines`` yields cleaned lines,
``_candidates`` yields the ones that match a rule, and ``extract`` turns those
into ``ActionItem``s and drops duplicates. Each stage pulls one line at a time
from the previous one, so nothing is materialised until the final list.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date

from action_items._dates import parse_due

MAX_TITLE = 500


@dataclass(frozen=True, slots=True, kw_only=True)
class ActionItem:
    title: str
    assignee: str | None = None
    due: date | None = None
    line: int  # 1-based line number in the input


_HEADING = re.compile(
    r"^\s{0,3}(?:#{1,6}\s+(?P<md>.+?)\s*#*\s*$|(?P<colon>[^:\-*\d].{0,40}):\s*$)"
)
_SECTION = re.compile(
    r"^\W*(action\s*items?|next\s*steps?|to\s*-?\s*dos?|follow[\s-]*ups?|actions)\W*$",
    re.IGNORECASE,
)
_BULLET = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")
_CHECKBOX = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\[(?P<mark>[ xX])\]\s+(?P<text>.+)$")
_MARKER = re.compile(
    r"^\s*(?:(?:[-*+]|\d+[.)])\s+)?(?:\*\*|__)?"
    r"(?:todo|action(?:\s*item)?|ai|follow[\s-]*up)\s*(?:\*\*|__)?\s*[:\-\u2013]\s*(?:\*\*|__)?\s*(?P<text>.+)$",
    re.IGNORECASE,
)
_NAME = r"[A-Z][a-z]+(?:\s[A-Z][a-z]+)?"
_PERSON_WILL = re.compile(
    rf"^(?P<who>@[\w-]+|{_NAME})\s+(?:will|to|should|needs\s+to)\s+(?P<what>.+)$"
)
_MENTION = re.compile(r"(?<![\w@])@(?P<handle>[A-Za-z0-9][\w-]{0,38})")
_OWNER_SUFFIX = re.compile(rf"\s*[(\[](?:owner:\s*)?(?P<who>{_NAME}|@[\w-]+)[)\]]\s*$")
_DASH_OWNER = re.compile(rf"\s+[\u2014\u2013-]\s+(?P<who>{_NAME}|@[\w-]+)\s*$")
_EMPHASIS = re.compile(r"(\*\*|__|`)")


@dataclass(frozen=True, slots=True)
class _Line:
    number: int
    text: str


# PDF text often comes out of layout analysis as one long paragraph:
# "...the budget. Action items: - Dana to send the deck - Sam will book
# the venue TODO: renew the certificate". These split such a line back into
# the pieces a person would have written on separate lines.
_INLINE_BULLET = re.compile(r"\s+(?=[-\u2022*]\s+\S)")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z@])")
_INLINE_MARKER = re.compile(
    r"\s+(?=(?:TODO|Action(?:\s+item)?|AI|Follow[\s-]*up)\s*:)", re.IGNORECASE
)
_LONG_LINE = 120


def _split_flattened(text: str) -> list[str]:
    """Split a paragraph that flattened several lines into one, else keep it."""
    bullets = len(_INLINE_BULLET.findall(text))
    if len(text) < _LONG_LINE and bullets < 2:
        return [text]
    parts = [text]
    for pattern in (_INLINE_MARKER, _INLINE_BULLET, _SENTENCE_END):
        parts = [
            piece for part in parts for piece in pattern.split(part) if piece.strip()
        ]
    return parts


def _lines(text: str) -> Iterator[_Line]:
    for number, raw in enumerate(text.splitlines(), start=1):
        if stripped := raw.rstrip():
            for piece in _split_flattened(stripped):
                yield _Line(number, piece)


def _heading_text(line: str) -> str | None:
    if _BULLET.match(line):
        return None
    match = _HEADING.match(line)
    if match is None:
        return None
    return match.group("md") or match.group("colon")


def _candidates(text: str) -> Iterator[tuple[_Line, str, str | None]]:
    """Yield (line, item text, assignee hint) for each line matching a rule."""
    in_section = False
    for line in _lines(text):
        if (heading := _heading_text(line.text)) is not None:
            in_section = bool(_SECTION.match(_EMPHASIS.sub("", heading)))
            continue

        if match := _CHECKBOX.match(line.text):
            if match.group("mark") == " ":
                yield line, match.group("text"), None
            continue
        if match := _MARKER.match(line.text):
            yield line, match.group("text"), None
            continue

        bullet = _BULLET.match(line.text)
        body = line.text[bullet.end() :] if bullet else line.text
        if match := _PERSON_WILL.match(_EMPHASIS.sub("", body)):
            yield line, match.group("what"), match.group("who")
        elif in_section and bullet:
            yield line, body, None


def _clean(text: str) -> str:
    text = _EMPHASIS.sub("", text)
    text = " ".join(text.split())
    return text.strip(" .;,-\u2013\u2014")  # incl. en and em dashes


def _assignee(text: str, hint: str | None) -> tuple[str | None, str]:
    """Find who owns the item; return it and the text with the owner removed."""
    if hint:
        return hint.removeprefix("@"), text
    for pattern in (_OWNER_SUFFIX, _DASH_OWNER):
        if match := pattern.search(text):
            return match.group("who").removeprefix("@"), text[: match.start()]
    if match := _MENTION.search(text):
        return match.group("handle"), text
    return None, text


def extract(text: str, *, reference: date | None = None) -> list[ActionItem]:
    """Extract action items from ``text``.

    ``reference`` is the date relative due dates ("by Friday") count from;
    without one, relative dates are ignored but absolute ones still parse.
    """
    items: list[ActionItem] = []
    seen: set[str] = set()
    for line, raw, hint in _candidates(text):
        assignee, rest = _assignee(raw, hint)
        due = None
        if reference is not None:
            due, match = parse_due(rest, reference=reference)
            if match is not None:
                rest = rest[: match.start()] + rest[match.end() :]
        title = _clean(rest)[:MAX_TITLE]
        if not title:
            continue
        # A capital first letter reads better as a task title, and makes
        # "send deck" and "Send deck" one item.
        title = title[0].upper() + title[1:]
        if (key := title.casefold()) in seen:
            continue
        seen.add(key)
        items.append(
            ActionItem(title=title, assignee=assignee, due=due, line=line.number)
        )
    return items
