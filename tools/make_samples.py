"""Generate sample meeting notes as Markdown, DOCX and PDF.

    docker compose run --rm -v ./tools:/app/tools worker-parse python tools/make_samples.py

DOCX uses python-docx (installed with Docling). The PDF is written by hand:
a valid PDF with a correct cross-reference table, so any parser can read its
text layer.
"""

from pathlib import Path

OUT = Path(__file__).parent / "samples"

TITLE = "Product sync - 14 Dec 2026"
LINES = [
    "Attendees: Dana, Sam, Lee",
    "We reviewed the launch plan and the budget.",
    "Action items:",
    "- Dana to send the updated deck by Friday",
    "- Sam will book the venue",
    "- Review the budget (owner: Lee)",
    "TODO: renew the TLS certificate by 2026-12-20",
]


def markdown() -> str:
    body = "\n".join(f"\n## {line}" if line.endswith(":") else line for line in LINES)
    return f"# {TITLE}\n\n{body}\n"


def docx(path: Path) -> None:
    from docx import Document  # noqa: PLC0415

    doc = Document()
    doc.add_heading(TITLE, level=1)
    for line in LINES:
        if line.endswith(":"):
            doc.add_heading(line.rstrip(":"), level=2)
        elif line.startswith("- "):
            doc.add_paragraph(line[2:], style="List Bullet")
        else:
            doc.add_paragraph(line)
    doc.save(str(path))


def pdf(path: Path) -> None:
    def escape(text: str) -> str:
        return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    rows = [TITLE, "", *LINES]
    stream = "BT /F1 11 Tf 50 780 Td 15 TL\n"
    stream += "".join(f"({escape(row)}) Tj T*\n" for row in rows) + "ET"
    objects = [
        "<</Type/Catalog/Pages 2 0 R>>",
        "<</Type/Pages/Kids[3 0 R]/Count 1>>",
        "<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]/Contents 4 0 R"
        "/Resources<</Font<</F1 5 0 R>>>>>>",
        f"<</Length {len(stream)}>>\nstream\n{stream}\nendstream",
        "<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{offset:010d} 00000 n \n" for offset in offsets).encode()
    out += f"trailer\n<</Size {len(objects) + 1}/Root 1 0 R>>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(bytes(out))


def poison(path: Path) -> None:
    """A "PDF" that passes the magic-byte check but is garbage inside."""
    path.write_bytes(b"%PDF-1.7\n" + bytes(range(256)) * 2000)


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    (OUT / "meeting.md").write_text(markdown(), encoding="utf-8")
    docx(OUT / "meeting.docx")
    pdf(OUT / "meeting.pdf")
    poison(OUT / "poison.pdf")
    print("wrote", sorted(p.name for p in OUT.iterdir()))
