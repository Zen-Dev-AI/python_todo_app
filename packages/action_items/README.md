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
