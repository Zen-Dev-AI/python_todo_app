"""Adapts the standalone ``action_items`` library to the extractor port."""

from collections.abc import Callable
from datetime import datetime
from pathlib import PurePath

import action_items
from todo_app.adapters.parsing.pages import count_pdf_pages
from todo_app.domain.errors import DocumentTooManyPagesError
from todo_app.services.ports import DocumentParser, ExtractedItem


class RuleBasedExtractor:
    def extract(self, text: str, *, reference: datetime) -> list[ExtractedItem]:
        return [
            ExtractedItem(
                title=item.title, assignee=item.assignee, due=item.due, line=item.line
            )
            for item in action_items.extract(text, reference=reference.date())
        ]


class PlainTextParser:
    """For Markdown, Docling isn't needed: the text is already what we want.

    Used in tests and by a worker without the ``parsing`` extra.
    """

    def to_markdown(self, filename: str, data: bytes) -> str:  # noqa: ARG002 (port signature)
        return data.decode("utf-8", errors="replace")


class RoutingParser:
    """Sends Markdown straight through; everything else goes to Docling.

    Docling adds nothing for Markdown, and it re-renders it the CommonMark
    way, where a line right after a list item belongs to that item: "- a\\nTODO:
    b" would become one item. The original text is what the author wrote.

    A PDF over ``max_pages`` is refused before Docling sees it: parsing costs
    seconds per page, and one that can't finish in time would be retried.
    """

    MARKDOWN = frozenset({".md", ".markdown"})

    def __init__(
        self,
        build_default: Callable[[], DocumentParser],
        *,
        max_pages: int,
        count_pages: Callable[[bytes], int | None] = count_pdf_pages,
    ) -> None:
        self._build_default = build_default
        self._max_pages = max_pages
        self._count_pages = count_pages
        self._default: DocumentParser | None = None
        self._plain = PlainTextParser()

    def load(self) -> DocumentParser:
        """Build the default parser if it isn't yet: slow (Docling's models)."""
        if self._default is None:
            self._default = self._build_default()
        return self._default

    def to_markdown(self, filename: str, data: bytes) -> str:
        suffix = PurePath(filename).suffix.lower()
        if suffix in self.MARKDOWN:
            return self._plain.to_markdown(filename, data)
        if suffix == ".pdf":
            pages = self._count_pages(data)
            if pages is not None and pages > self._max_pages:
                raise DocumentTooManyPagesError(pages, self._max_pages)
        return self.load().to_markdown(filename, data)
