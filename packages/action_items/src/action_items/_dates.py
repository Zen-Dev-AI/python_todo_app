"""Due dates written the way people write them in notes.

Understands: ``by 2026-12-20``, ``by Friday``, ``due tomorrow``, ``by today``,
``by end of week`` / ``EOW``, ``by Dec 20`` and ``by 20 December``. Relative
dates resolve against a reference date (usually the meeting date).
"""

import calendar
import re
from datetime import date, timedelta

# calendar gives locale-independent English names: ["", "January", ...].
_MONTHS = {
    name.lower(): number for number, name in enumerate(calendar.month_name) if name
}
_MONTHS |= {
    name.lower(): number for number, name in enumerate(calendar.month_abbr) if name
}
_MONTHS["sept"] = 9
_WEEKDAYS = {name.lower(): number for number, name in enumerate(calendar.day_name)}
_WEEKDAYS |= {name.lower(): number for number, name in enumerate(calendar.day_abbr)}

_MONTH = "|".join(sorted(_MONTHS, key=len, reverse=True))
_WEEKDAY = "|".join(sorted(_WEEKDAYS, key=len, reverse=True))

# Each pattern starts with a trigger word, so "Friday's meeting" isn't a due date.
DUE_PATTERN = re.compile(
    rf"""
    \b(?:by|due|before|until|on)\s+(?:(?:next|this)\s+)?
    (?P<when>
        (?P<iso>\d{{4}}-\d{{2}}-\d{{2}})
      | (?P<rel>today|tomorrow|end\s+of\s+(?:the\s+)?week|eow)
      | (?P<weekday>{_WEEKDAY})
      | (?P<md_month>{_MONTH})\.?\s+(?P<md_day>\d{{1,2}})(?:st|nd|rd|th)?
      | (?P<dm_day>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<dm_month>{_MONTH})
    )\b
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _next_weekday(reference: date, weekday: int) -> date:
    """The next ``weekday`` strictly after ``reference`` (Monday is 0)."""
    days = (weekday - reference.weekday()) % 7 or 7
    return reference + timedelta(days=days)


def _month_day(reference: date, month: int, day: int) -> date | None:
    """``month``/``day`` in the reference year, or next year if already past."""
    for year in (reference.year, reference.year + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:  # e.g. February 30
            return None
        if candidate >= reference:
            return candidate
    return None


def parse_due(
    text: str, *, reference: date
) -> tuple[date | None, re.Match[str] | None]:
    """Find a due date in ``text``. Returns the date and the match (to strip it)."""
    match = DUE_PATTERN.search(text)
    if match is None:
        return None, None
    groups = match.groupdict()
    due: date | None = None
    if iso := groups["iso"]:
        try:
            due = date.fromisoformat(iso)
        except ValueError:
            due = None
    elif rel := groups["rel"]:
        rel = " ".join(rel.lower().split())
        if rel == "today":
            due = reference
        elif rel == "tomorrow":
            due = reference + timedelta(days=1)
        else:  # end of week: the coming Friday (today, if it's Friday)
            due = reference + timedelta(
                days=(calendar.FRIDAY - reference.weekday()) % 7
            )
    elif weekday := groups["weekday"]:
        due = _next_weekday(reference, _WEEKDAYS[weekday.lower()])
    elif month := groups["md_month"] or groups["dm_month"]:
        day = int(groups["md_day"] or groups["dm_day"])
        due = _month_day(reference, _MONTHS[month.lower().rstrip(".")], day)
    return (due, match) if due else (None, None)
