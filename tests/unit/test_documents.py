"""Upload handling without a database: sniffing, limits, cleanup."""

from datetime import timedelta

import pytest

from tests.conftest import chunks_of
from tests.fakes import FakePublisher, MemoryStorage, TextParser
from todo_app.domain.errors import (
    DocumentTooLargeError,
    DocumentTooManyPagesError,
    UnsupportedDocumentError,
)
from todo_app.domain.models import DocumentType
from todo_app.services import documents, jobs
from todo_app.services.ports import UnitOfWork


@pytest.mark.parametrize(
    ("filename", "head", "expected"),
    [
        ("notes.pdf", b"%PDF-1.7 ...", DocumentType.PDF),
        ("notes.PDF", b"%PDF-1.4", DocumentType.PDF),
        ("notes.docx", b"PK\x03\x04rest", DocumentType.DOCX),
        ("notes.md", b"# Title", DocumentType.MARKDOWN),
        ("notes.markdown", b"text", DocumentType.MARKDOWN),
    ],
)
def test_sniff_accepts(filename: str, head: bytes, expected: DocumentType) -> None:
    assert documents.sniff(filename, head) is expected


@pytest.mark.parametrize(
    ("filename", "head"),
    [
        ("notes.exe", b"MZ"),
        ("notes", b"# no extension"),
        ("fake.pdf", b"# actually markdown"),
        ("fake.docx", b"%PDF-1.4"),
        ("binary.md", b"\x00\x01\x02"),
        ("empty.md", b""),
    ],
)
def test_sniff_rejects(filename: str, head: bytes) -> None:
    with pytest.raises(UnsupportedDocumentError):
        documents.sniff(filename, head)


class ExplodingUow:
    """The database must not be touched when the upload is rejected."""

    def __call__(self) -> UnitOfWork:
        raise AssertionError("unit of work used")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("data", "filename", "error"),
    [
        (b"x" * 101, "big.md", DocumentTooLargeError),
        (b"MZ" * 10, "virus.pdf", UnsupportedDocumentError),
    ],
)
async def test_rejected_uploads_leave_nothing_behind(
    storage: MemoryStorage,
    publisher: FakePublisher,
    data: bytes,
    filename: str,
    error: type[Exception],
) -> None:
    limits = documents.UploadLimits(
        max_bytes=100, max_attempts=3, publish_grace=timedelta(0)
    )
    with pytest.raises(error):
        await documents.submit_document(
            ExplodingUow(),
            storage,
            publisher,
            owner_id="alice",
            filename=filename,
            chunks=chunks_of(data),
            limits=limits,
        )
    assert storage.files == {}
    assert publisher.published == []


def test_routing_parser_skips_docling_for_markdown() -> None:
    from todo_app.adapters.parsing.extractor import RoutingParser

    built: list[str] = []

    class Docling:
        def to_markdown(self, filename: str, data: bytes) -> str:
            return f"docling:{filename}"

    def build() -> Docling:
        built.append("yes")
        return Docling()

    parser = RoutingParser(build, max_pages=50, count_pages=lambda _: 1)
    assert parser.to_markdown("notes.MD", b"- a\nTODO: b") == "- a\nTODO: b"
    assert built == []  # Docling not even loaded
    assert parser.to_markdown("notes.pdf", b"%PDF") == "docling:notes.pdf"
    assert parser.to_markdown("notes.docx", b"PK") == "docling:notes.docx"
    assert built == ["yes"]  # built once, reused


def test_a_pdf_over_the_page_limit_never_reaches_docling() -> None:
    from todo_app.adapters.parsing.extractor import RoutingParser

    def build() -> TextParser:
        raise AssertionError("Docling loaded")

    parser = RoutingParser(build, max_pages=50, count_pages=lambda _: 51)
    with pytest.raises(DocumentTooManyPagesError, match="51 pages; the limit is 50"):
        parser.to_markdown("Long.PDF", b"%PDF-")


@pytest.mark.parametrize(
    ("filename", "pages"), [("a.pdf", 50), ("broken.pdf", None), ("a.docx", 999)]
)
def test_documents_within_the_page_limit_are_parsed(
    filename: str, pages: int | None
) -> None:
    """At the limit; a PDF pdfium can't open (Docling reports it better); and
    a DOCX, which has no pages to count."""
    from todo_app.adapters.parsing.extractor import RoutingParser

    parser = RoutingParser(TextParser, max_pages=50, count_pages=lambda _: pages)
    assert parser.to_markdown(filename, b"text") == "text"


def blank_pdf(pages: int) -> bytes:
    kids = " ".join(f"{n} 0 R" for n in range(3, pages + 3))
    objects = [
        "<</Type/Catalog/Pages 2 0 R>>",
        f"<</Type/Pages/Kids[{kids}]/Count {pages}>>",
        *["<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]>>"] * pages,
    ]
    body = "".join(f"{n} 0 obj\n{o}\nendobj\n" for n, o in enumerate(objects, 1))
    return f"%PDF-1.4\n{body}trailer\n<</Root 1 0 R>>\n%%EOF\n".encode()


@pytest.mark.docling
def test_counting_the_pages_of_a_real_pdf() -> None:
    """Run with `uv run --with pypdfium2 python -m pytest -m docling`."""
    pytest.importorskip("pypdfium2")
    from todo_app.adapters.parsing.pages import count_pdf_pages

    assert count_pdf_pages(blank_pdf(51)) == 51
    assert count_pdf_pages(b"%PDF-1.7\n" + bytes(range(256))) is None


def test_timeouts_are_found_inside_wrapped_errors() -> None:
    """Docling wraps the soft time limit in its own RuntimeError."""
    from celery.exceptions import SoftTimeLimitExceeded

    from todo_app.domain.errors import DocumentParseError
    from todo_app.services.jobs import classify_failure

    def classify_parse_failure(exc: Exception, limit: float) -> jobs.Failure:
        return classify_failure(
            exc,
            prefix="parse",
            time_limit_s=limit,
            timeout_types=(SoftTimeLimitExceeded,),
        )

    def wrapped(*, explicit: bool) -> Exception:
        try:
            try:
                raise SoftTimeLimitExceeded  # noqa: TRY301
            except SoftTimeLimitExceeded as inner:
                if explicit:
                    raise RuntimeError("Pipeline StandardPdfPipeline failed") from inner
                raise RuntimeError("Failed to load model") from None
        except RuntimeError as outer:
            return outer
        raise AssertionError

    by_cause = classify_parse_failure(wrapped(explicit=True), 300)
    assert (by_cause.code, by_cause.retryable, by_cause.outcome) == (
        "parse_timeout",
        True,
        "timeout",
    )
    # "from None" hides the context from tracebacks but keeps __context__.
    assert classify_parse_failure(wrapped(explicit=False), 300).code == "parse_timeout"

    bad = classify_parse_failure(DocumentParseError("x.pdf: broken"), 300)
    assert (bad.code, bad.retryable, bad.unexpected) == (
        "document_parse_failed",
        False,
        False,
    )

    other = classify_parse_failure(ValueError("boom"), 300)
    assert (other.code, other.retryable, other.unexpected) == (
        "parse_error",
        True,
        True,
    )
