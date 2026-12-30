"""A stamp with the address next to it sits centred on the paper with clear
margin on every side - also with a fourth (Firma) address line, whose
postcode line must not drop off the bottom of the label."""

import io

from fpdf import FPDF
from PIL import Image
from pypdf import PdfReader

from app.services import label_paper_service as svc

MM = svc.MM_TO_PT
SENDER = "Anas Abdulaziz, Rosa-Luxemburg-Straße 4, 04720 Döbeln"
ADDRESS_4 = ["Philipp Kade", "Firma: Old-Skull Brothers", "Rubensweg 1", "01217 Dresden"]
ADDRESS_3 = ["Max Mustermann", "Musterstraße 12", "10115 Berlin"]
NOTE = ["1 Stück", "Regal: 11"]


def _stamp() -> bytes:
    """A Deutsche Post franking stamp on a bigger page, upright text."""
    pdf = FPDF(unit="pt", format=(210 * MM, 297 * MM))
    pdf.set_auto_page_break(False)
    pdf.set_margin(0)
    pdf.add_page()
    x, y = 20 * MM, 20 * MM
    pdf.set_font("Helvetica", "B", 11)
    pdf.text(x + 38 * MM, y + 4 * MM, "Deutsche Post")
    pdf.text(x + 38 * MM, y + 9 * MM, "IM")
    pdf.set_font("Helvetica", "", 11)
    pdf.text(x + 47 * MM, y + 9 * MM, "30.12.26")
    pdf.set_fill_color(0, 0, 0)
    for r in range(10):
        for c in range(10):
            if (r * c + r + c) % 3:
                pdf.rect(x + 30 * MM + c * 1.8 * MM, y + 12 * MM + r * 1.8 * MM, 1.8 * MM, 1.8 * MM, "F")
    pdf.set_font("Helvetica", "", 9)
    pdf.text(x + 50 * MM, y + 22 * MM, "A0 0651 D482")
    pdf.text(x + 50 * MM, y + 27 * MM, "00 0000 056A")
    return bytes(pdf.output())


def _ink_margins_mm(pdf: bytes) -> tuple[float, float, float, float]:
    """(left, top, right, bottom) clear paper around the ink, in mm."""
    page = PdfReader(io.BytesIO(pdf)).pages[0]
    paper_w, paper_h = float(page.mediabox.width) / MM, float(page.mediabox.height) / MM
    img = Image.open(io.BytesIO(svc.render_png(pdf, pixels_per_mm=4))).convert("L")
    box = img.point(lambda v: 255 if v < 200 else 0).getbbox()
    assert box
    left, top, right, bottom = (v / 4 for v in box)
    return left, top, paper_w - right, paper_h - bottom


def _placed(address, paper=(100, 150), zoom=1.8, turn=True):
    label = svc.add_note(svc.add_address(_stamp(), SENDER, address), NOTE)
    return svc.place_pdf(label, paper, zoom, turn, margin_mm=svc.SAFE_MARGIN_MM)[0]


def test_four_line_address_is_centred_with_safe_margin_at_full_zoom():
    for paper in [(100, 150), (105, 148), (62, 100), (100, 200)]:
        margins = _ink_margins_mm(_placed(ADDRESS_4, paper=paper))
        assert min(margins) >= svc.SAFE_MARGIN_MM - 0.6, (paper, margins)
        # Centred: opposite margins match within a millimetre.
        assert abs(margins[0] - margins[2]) < 1.0, (paper, margins)
        assert abs(margins[1] - margins[3]) < 1.0, (paper, margins)


def test_every_line_of_the_four_line_address_is_on_the_paper():
    text = PdfReader(io.BytesIO(_placed(ADDRESS_4))).pages[0].extract_text()
    for line in ADDRESS_4 + NOTE:
        assert line in text


def test_firma_line_does_not_make_the_label_taller_than_a_normal_address():
    def composed_height(address):
        page = PdfReader(io.BytesIO(svc.add_address(_stamp(), SENDER, address))).pages[0]
        return float(page.mediabox.height) / MM

    # One extra line, set a little smaller: well under a full line taller.
    assert composed_height(ADDRESS_4) - composed_height(ADDRESS_3) < 3.0


def test_safe_margin_shrinks_a_little_instead_of_reaching_the_edge():
    label = svc.add_note(svc.add_address(_stamp(), SENDER, ADDRESS_4), NOTE)
    tight = svc.place_pdf(label, (100, 150), 1.8, True)[0]
    safe = svc.place_pdf(label, (100, 150), 1.8, True, margin_mm=svc.SAFE_MARGIN_MM)[0]
    assert min(_ink_margins_mm(tight)) < 3
    assert min(_ink_margins_mm(safe)) >= svc.SAFE_MARGIN_MM - 0.6
