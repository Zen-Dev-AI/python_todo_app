"""Docling: PDF / DOCX / Markdown → Markdown.

Imported only by the parse worker (Docling pulls in torch). The converter loads
ML models when it's built, which takes seconds, so build it once per process
and reuse it.
"""

from io import BytesIO
from typing import TYPE_CHECKING

from todo_app.domain.errors import DocumentParseError

if TYPE_CHECKING:
    from docling.document_converter import DocumentConverter


class DoclingParser:
    def __init__(self, *, ocr: bool = False) -> None:
        from docling.datamodel.base_models import InputFormat  # noqa: PLC0415
        from docling.datamodel.pipeline_options import PdfPipelineOptions  # noqa: PLC0415
        from docling.document_converter import (  # noqa: PLC0415
            DocumentConverter,
            PdfFormatOption,
        )

        # OCR is for scanned pages; born-digital PDFs (most meeting notes)
        # don't need it, and it is the slowest stage by far.
        pdf_options = PdfPipelineOptions(do_ocr=ocr)
        self._converter: DocumentConverter = DocumentConverter(
            allowed_formats=[InputFormat.PDF, InputFormat.DOCX, InputFormat.MD],
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=pdf_options)
            },
        )

    def warm_up(self) -> None:
        """Load the PDF pipeline's models now instead of on the first document.

        Otherwise the first document each process parses pays several seconds
        of model loading inside its time limit (found in chaos testing).
        """
        from docling.datamodel.base_models import InputFormat  # noqa: PLC0415

        self._converter.initialize_pipeline(InputFormat.PDF)

    def to_markdown(self, filename: str, data: bytes) -> str:
        from docling.datamodel.base_models import ConversionStatus  # noqa: PLC0415
        from docling.exceptions import ConversionError  # noqa: PLC0415
        from docling_core.types.io import DocumentStream  # noqa: PLC0415

        try:
            result = self._converter.convert(
                DocumentStream(name=filename, stream=BytesIO(data)),
                raises_on_error=True,
            )
        except ConversionError as exc:
            raise DocumentParseError(f"{filename}: {exc}") from exc
        if result.status not in {
            ConversionStatus.SUCCESS,
            ConversionStatus.PARTIAL_SUCCESS,
        }:
            raise DocumentParseError(f"{filename}: conversion {result.status.value}")
        return result.document.export_to_markdown()
