# action-items

Extract action items (title, assignee, due date) from meeting notes and other
plain text or Markdown. Rule-based, deterministic, no dependencies.

```python
# illustration: notes in, action items out
from datetime import date
from action_items import extract

notes = """
## Next steps
- Dana to send the deck by Friday
- [ ] Book the venue (owner: Sam)
TODO: renew the TLS certificate by 2026-12-20
"""
for item in extract(notes, reference=date(2026, 12, 14)):
    print(item)
```

Rules: unchecked Markdown checkboxes; `TODO:` / `Action:` / `AI:` / `Follow-up:`
markers; list items under an "Action items", "Next steps", "To do" or
"Follow-ups" heading; "<Name> will / to <verb> ..." items; `@mentions`.

Due dates: ISO dates, weekdays, `today`, `tomorrow`, `end of week`, `Dec 20`,
`20 December`, each after `by`, `due`, `before`, `until` or `on`.

Text flattened by PDF layout analysis ("... Action items: - Dana to send the
deck - Sam will book the venue TODO: renew ...") is split back into lines
before the rules run, so PDFs extract like their source document.

## How it works

| File           | What it holds                                                          |
| -------------- | ---------------------------------------------------------------------- |
| `__init__.py`  | The public API: `extract`, `parse_due`, `ActionItem`                   |
| `_extract.py`  | The rules, and the pipeline that applies them                          |
| `_dates.py`    | Due dates the way people write them                                    |
| `py.typed`     | An empty file that tells type checkers the package has types           |

```text
text ─► _lines: split, unflatten ─► _candidates: which rule matches? ─► extract:
        owner, due date, clean title ─► drop duplicates ─► list[ActionItem]
```

A leading underscore means "internal, may change". `__all__` in `__init__.py` names what's public.

### A pipeline of generators

From `src/action_items/_extract.py`:

```python
def _lines(text: str) -> Iterator[_Line]:
    for number, raw in enumerate(text.splitlines(), start=1):
        if stripped := raw.rstrip():
            for piece in _split_flattened(stripped):
                yield _Line(number, piece)
```

Each stage pulls one line at a time from the one before. `_candidates` also has to remember whether it's inside an "Action items" section. In a generator that's a local variable; otherwise it would take a class.

From `src/action_items/_extract.py`:

```python
        parts = [
            piece for part in parts for piece in pattern.split(part) if piece.strip()
        ]
```

A nested comprehension flattens a list of lists. Read the `for`s left to right, as if they were nested loops.

### A pattern you can read

From `src/action_items/_dates.py`:

```python
    rf"""
    \b(?:by|due|before|until|on)\s+(?:(?:next|this)\s+)?
    (?P<when>
        (?P<iso>\d{{4}}-\d{{2}}-\d{{2}})
```

`re.VERBOSE` ignores whitespace, so the pattern can be laid out like code. In an `rf` string, real braces are doubled. Named groups (`(?P<iso>...)`) say which form matched.

From `src/action_items/_dates.py`:

```python
_MONTH = "|".join(sorted(_MONTHS, key=len, reverse=True))
```

Longest first, or "sep" would match the start of "sept".

### Days until a weekday

From `src/action_items/_dates.py`:

```python
    days = (weekday - reference.weekday()) % 7 or 7
```

Python's `%` is never negative for a positive divisor, so this counts forward: from Friday to Monday is `-4 % 7`, which is 3. If the day is today, that gives 0, and `or 7` makes it next week.

### Not obvious from the code

- **The rules are tried in order.** A checkbox wins over a marker, and a marker over a list item in a section.
- **`casefold()`, not `lower()`,** decides what's a duplicate. It also handles other languages: "ß" equals "ss".
- **`removeprefix("@")`** removes one exact prefix. `lstrip("@")` would remove any number of them.
- **`_MONTHS |= {...}`** merges short month names into the dict of long ones; on a clash the right side wins.
- **Relative dates need a `reference`.** Without one, no due date is looked for at all.

### Try it

In `_next_weekday`, remove `or 7`. What should "by Monday" mean in notes written on a Monday?

```sh
uv run pytest -q packages/action_items/tests
```

Three tests fail. One of them, `test_weekday_is_always_within_a_week`, states a rule and lets Hypothesis look for a date that breaks it.

## Building and publishing

From the repository root:

```sh
uv build --package action-items --out-dir dist/action-items
uv publish --index testpypi dist/action-items/*   # needs a TestPyPI API token
```

`uv publish` reads the token from `UV_PUBLISH_TOKEN`. The `testpypi` index is
defined in the root `pyproject.toml`. Package names are global on (Test)PyPI:
if `action-items` is taken, change `name` in `packages/action_items/pyproject.toml`
and add `module-name = "action_items"` under `[tool.uv.build-backend]`, so the
import name stays the same.
