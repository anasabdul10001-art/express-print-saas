"""DHL labels come on a 105 x 203 mm page; this fits them to the seller's paper.

Same cropping and placement as print-agent/label_fit.py (which is shipped inside
the Windows program and cannot be imported by the server). The page is rebuilt
with pypdf, so text and barcodes stay sharp vector content.
"""

import io
import threading

import pypdfium2
from PIL import Image
from pypdf import PageObject, PdfReader, PdfWriter, Transformation
from pypdf.generic import RectangleObject

MM_TO_PT = 72 / 25.4
RENDER_SCALE = 3
INK_THRESHOLD = 200
MARGIN_MM = 2
PADDING_PT = 1
# eBay's corner crop marks reach about 5 mm in from the content's edge, and the
# label's own text starts just past that.
CROP_MARK_BAND_MM = 5.5

_RENDER_LOCK = threading.Lock()


def find_content_box(ink: Image.Image, band: int) -> tuple[int, int, int, int] | None:
    """
    (left, top, right, bottom) of the ink in a mode "L" image where ink is
    non-zero. Crop marks are left out only when all four corners hold ink and
    the edges between them are empty, so a label that really does reach its
    corners is never cut.
    """
    box = ink.getbbox()
    if not box:
        return None

    left, top, right, bottom = box
    if right - left <= 2 * band or bottom - top <= 2 * band:
        return box

    def has_ink(x0: int, y0: int, x1: int, y1: int) -> bool:
        return ink.crop((x0, y0, x1, y1)).getbbox() is not None

    corners_inked = (
        has_ink(left, top, left + band, top + band)
        and has_ink(right - band, top, right, top + band)
        and has_ink(left, bottom - band, left + band, bottom)
        and has_ink(right - band, bottom - band, right, bottom)
    )
    edges_empty = not (
        has_ink(left + band, top, right - band, top + band)
        or has_ink(left + band, bottom - band, right - band, bottom)
        or has_ink(left, top + band, left + band, bottom - band)
        or has_ink(right - band, top + band, right, bottom - band)
    )
    if not (corners_inked and edges_empty):
        return box

    inner = ink.crop((left + band, top + band, right - band, bottom - band)).getbbox()
    if not inner:
        return box
    return (left + band + inner[0], top + band + inner[1], left + band + inner[2], top + band + inner[3])


def compute_placement(
    label_w: float, label_h: float, paper_w: float, paper_h: float, margin: float
) -> tuple[bool, float, float, float]:
    """(rotate, scale, x, y): the largest fit, turned 90 degrees if that's bigger."""
    avail_w = paper_w - 2 * margin
    avail_h = paper_h - 2 * margin
    straight = min(avail_w / label_w, avail_h / label_h)
    turned = min(avail_w / label_h, avail_h / label_w)
    rotate = turned > straight
    scale = turned if rotate else straight
    drawn_w = (label_h if rotate else label_w) * scale
    drawn_h = (label_w if rotate else label_h) * scale
    left = (paper_w - drawn_w) / 2
    bottom = (paper_h - drawn_h) / 2
    # A 90-degree turn pivots around the label's bottom-left corner, which then
    # sits at the drawn area's bottom-right.
    return rotate, scale, left + drawn_w if rotate else left, bottom


def _page_content_box(pdfium_page) -> tuple[float, float, float, float] | None:
    """(left, bottom, right, top) in PDF points, or None for a blank page."""
    # rotation=0 draws the page's raw content, matching the coordinates pypdf
    # transforms. The default would apply the page's /Rotate first.
    gray = pdfium_page.render(scale=RENDER_SCALE, rotation=0, may_draw_forms=False).to_pil().convert("L")
    ink = gray.point(lambda value: 255 if value < INK_THRESHOLD else 0)
    box = find_content_box(ink, round(CROP_MARK_BAND_MM * MM_TO_PT * RENDER_SCALE))
    if not box:
        return None

    page_left, _, _, page_top = pdfium_page.get_bbox()
    return (
        page_left + box[0] / RENDER_SCALE - PADDING_PT,
        page_top - box[3] / RENDER_SCALE - PADDING_PT,
        page_left + box[2] / RENDER_SCALE + PADDING_PT,
        page_top - box[1] / RENDER_SCALE + PADDING_PT,
    )


# What the seller can choose in the settings. "original" leaves DHL's file untouched.
PAPERS = {"100x150": (100, 150), "105x148": (105, 148), "100x200": (100, 200), "original": None}


def fit_pdf(pdf: bytes, paper_mm: tuple[float, float]) -> bytes:
    """Raises ValueError if the PDF has nothing on it to print."""
    return place_pdf(pdf, paper_mm)[0]


def place_pdf(pdf: bytes, paper_mm: tuple[float, float], zoom: float | None = None,
              turn: bool = False) -> tuple[bytes, float]:
    """
    (pdf, applied zoom). The printed content is cut out and centred on the paper.
    zoom None fills the paper; otherwise the content keeps that size (1 = as in the
    original) and is only made smaller when it would not fit - nothing is cut off.
    turn adds a quarter turn to the orientation that fits best.
    """
    paper_w = paper_mm[0] * MM_TO_PT
    paper_h = paper_mm[1] * MM_TO_PT
    margin = MARGIN_MM * MM_TO_PT

    reader = PdfReader(io.BytesIO(pdf))
    writer = PdfWriter()
    applied = 1.0
    with _RENDER_LOCK:  # pdfium must not be used by two threads at once
        rendered = pypdfium2.PdfDocument(pdf)
        try:
            boxes = [_page_content_box(rendered[index]) for index in range(len(reader.pages))]
        finally:
            rendered.close()

    for source, box in zip(reader.pages, boxes):
        if not box:
            continue
        left, bottom, right, top = box
        width, height = right - left, top - bottom
        rotate, scale, x, y = compute_placement(width, height, paper_w, paper_h, margin)
        if zoom is not None or turn:
            rotate = rotate != turn
            drawn_w, drawn_h = (height, width) if rotate else (width, height)
            largest = min((paper_w - 2 * margin) / drawn_w, (paper_h - 2 * margin) / drawn_h)
            scale = largest if zoom is None else min(zoom, largest)
            x = (paper_w - drawn_w * scale) / 2 + (drawn_w * scale if rotate else 0)
            y = (paper_h - drawn_h * scale) / 2
        applied = scale

        rectangle = RectangleObject((left, bottom, right, top))
        source.mediabox = rectangle
        source.cropbox = rectangle
        source.trimbox = rectangle

        transform = Transformation().translate(-left, -bottom).scale(scale)
        if rotate:
            transform = transform.rotate(90)
        transform = transform.translate(x, y)

        target = PageObject.create_blank_page(width=paper_w, height=paper_h)
        target.merge_transformed_page(source, transform)
        writer.add_page(target)

    if len(writer.pages) == 0:
        raise ValueError("Das PDF enthält nichts zum Drucken.")

    result = io.BytesIO()
    writer.write(result)
    return result.getvalue(), applied


def render_png(pdf: bytes, pixels_per_mm: float = 4) -> bytes:
    """The first page as a picture, for the on-screen preview."""
    with _RENDER_LOCK:
        document = pypdfium2.PdfDocument(pdf)
        try:
            image = document[0].render(scale=pixels_per_mm / MM_TO_PT).to_pil()
        finally:
            document.close()
    result = io.BytesIO()
    image.save(result, format="PNG")
    return result.getvalue()


def fit_label(pdf: bytes, paper: str) -> tuple[bytes, int]:
    """
    (label, rotation for the print agent). A fitted page is already upright on the
    paper; an untouched one keeps the quarter turn print jobs have always had.
    """
    size = PAPERS.get(paper)
    if not size:
        return pdf, 90
    return fit_pdf(pdf, size), 0
