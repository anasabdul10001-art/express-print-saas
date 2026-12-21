"""
A one-page test label, generated locally - no server, no real order.

The setup window's "Testdruck" button and the menu entry print this on
the chosen printer at the chosen paper size, so a seller can see on paper
that printer, size and orientation are right before the first real label.
Built as a minimal hand-written PDF (Helvetica is one of the PDF base
fonts every renderer knows), so it needs no extra dependency.
"""

import os
import tempfile

from version import VERSION

MM_TO_PT = 72 / 25.4


def _escape(text: str) -> str:
    return text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")


def test_label_pdf(printer_name: str, paper_mm: tuple[float, float] = (100, 150)) -> bytes:
    width = paper_mm[0] * MM_TO_PT
    height = paper_mm[1] * MM_TO_PT
    lines = [
        ("NettoDesk", 22),
        ("Testdruck", 16),
        (f"Drucker: {printer_name}", 10),
        (f"Papier: {round(paper_mm[0])} x {round(paper_mm[1])} mm", 10),
        (f"Agent-Version: {VERSION}", 10),
        ("Wenn du das lesen kannst,", 10),
        ("ist der Drucker richtig eingerichtet.", 10),
    ]
    content = [f"2 w 6 6 {width - 12:.1f} {height - 12:.1f} re S"]
    y = height - 48
    for text, size in lines:
        # Rough centring: Helvetica averages about 0.55 em per character.
        x = max(10.0, (width - len(text) * size * 0.55) / 2)
        content.append(f"BT /F1 {size} Tf {x:.1f} {y:.1f} Td ({_escape(text)}) Tj ET")
        y -= size + 14
    stream = "\n".join(content).encode("latin-1", "replace")

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width:.1f} {height:.1f}] "
        f"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(pdf)
    pdf += f"xref\n0 {len(objects) + 1}\n".encode()
    pdf += b"0000000000 65535 f \n"
    for offset in offsets:
        pdf += f"{offset:010d} 00000 n \n".encode()
    pdf += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(pdf)


def print_test_label(printer_name: str, paper_mm: tuple[float, float] = (100, 150)) -> None:
    """Prints the test label; raises RuntimeError with the reason on failure."""
    from printing import print_pdf

    fd, path = tempfile.mkstemp(suffix=".pdf", prefix="nettodesk_test_")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(test_label_pdf(printer_name, paper_mm))
        print_pdf(path, printer_name, paper_mm=paper_mm)
    finally:
        if os.path.exists(path):
            os.remove(path)
