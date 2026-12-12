"""Build-time step: convert a tiny PDF so Docling downloads every model it uses."""

import time

from todo_app.adapters.parsing.docling_parser import DoclingParser

# The smallest valid one-page PDF with a line of text.
PDF = b"""%PDF-1.4
1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj
2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj
3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 144]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>endobj
4 0 obj<</Length 44>>stream
BT /F1 12 Tf 20 100 Td (TODO: warm up) Tj ET
endstream endobj
5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj
trailer<</Root 1 0 R>>
%%EOF
"""

start = time.perf_counter()
markdown = DoclingParser().to_markdown("warmup.pdf", PDF)
print(f"docling warm-up done in {time.perf_counter() - start:.1f}s: {markdown!r}")
