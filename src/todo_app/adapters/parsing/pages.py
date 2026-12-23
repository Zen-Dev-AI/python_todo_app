"""Counting a PDF's pages without parsing it."""


def count_pdf_pages(data: bytes) -> int | None:
    """How many pages a PDF has, or ``None`` if it can't be opened.

    pdfium reads the page tree only, so this takes milliseconds, where Docling
    takes over a second per page. It comes with Docling (the `parsing` extra).
    """
    import pypdfium2  # noqa: PLC0415 (only the parse worker has it)

    try:
        pdf = pypdfium2.PdfDocument(data)
    except pypdfium2.PdfiumError:
        return None  # broken or encrypted: Docling's error says more
    try:
        return len(pdf)
    finally:
        pdf.close()
