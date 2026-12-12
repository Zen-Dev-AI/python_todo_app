"""Extract action items from meeting notes and other plain text or Markdown.

>>> from datetime import date
>>> [item.title for item in extract("- [ ] Send the deck to Dana", reference=date(2026, 12, 14))]
['Send the deck to Dana']
"""

from action_items._dates import parse_due
from action_items._extract import ActionItem, extract

__all__ = ["ActionItem", "extract", "parse_due"]
