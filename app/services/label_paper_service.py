"""DHL labels come on a 105 x 203 mm page; this fits them to the seller's paper.

Same cropping and placement as print-agent/label_fit.py (which is shipped inside
the Windows program and cannot be imported by the server). The page is rebuilt
with pypdf, so text and barcodes stay sharp vector content.
"""

import io
import math
import threading

import pypdfium2
import pypdfium2.raw
from fpdf import FPDF
from PIL import Image
from pypdf import PageObject, PdfReader, PdfWriter, Transformation
from pypdf.generic import RectangleObject

MM_TO_PT = 72 / 25.4
RENDER_SCALE = 3
INK_THRESHOLD = 200
MARGIN_MM = 2
# Stamps with the address printed next to them keep this much clear paper on
# every side: label printers feed a few millimetres off, and content that
# reaches to 2 mm of the edge comes out shifted with its last line and the
# stamp's numbers cut off. Centred with this margin, the whole label is a
# little smaller and nothing sits at the edge.
SAFE_MARGIN_MM = 7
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
              turn: bool = False, margin_mm: float = MARGIN_MM) -> tuple[bytes, float]:
    """
    (pdf, applied zoom). The printed content is cut out and centred on the paper,
    with margin_mm of clear paper kept on every side.
    zoom None fills the paper; otherwise the content keeps that size (1 = as in the
    original) and is only made smaller when it would not fit - nothing is cut off.
    turn adds a quarter turn to the orientation that fits best.
    """
    paper_w = paper_mm[0] * MM_TO_PT
    paper_h = paper_mm[1] * MM_TO_PT
    # Never let the margin eat the paper itself on a very small label.
    margin = min(margin_mm, paper_mm[0] / 4, paper_mm[1] / 4) * MM_TO_PT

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


# A note (pieces, shelf) written onto a stamp: kept clear of everything printed and
# framed, so it never reads as a line of the address.
NOTE_GRID_MM = 1
NOTE_GAP_MM = 5
NOTE_PADDING_MM = 1.2
NOTE_MIN_PT = 6
NOTE_MAX_PT = 11
NOTE_LINE_HEIGHT = 1.2


def _free_spots(blocked: list[list[bool]]):
    """Every maximal empty rectangle of a grid, as (column, row, columns, rows)."""
    rows = len(blocked)
    columns = len(blocked[0]) if rows else 0
    heights = [0] * columns
    for row in range(rows):
        for column in range(columns):
            heights[column] = 0 if blocked[row][column] else heights[column] + 1
        stack: list[tuple[int, int]] = []  # (start column, height)
        for column in range(columns + 1):
            height = heights[column] if column < columns else 0
            start = column
            while stack and stack[-1][1] >= height:
                start, bar = stack.pop()
                if bar:
                    yield start, row - bar + 1, column - start, bar
            stack.append((start, height))


def _note_size(lines: list[str], width_pt: float, height_pt: float) -> float:
    """The largest font size (pt) at which the framed lines fit, 0 if not even the smallest."""
    measure = FPDF(unit="pt")
    measure.set_font("Helvetica", "B", 1)
    padding = 2 * NOTE_PADDING_MM * MM_TO_PT
    widest = max(measure.get_string_width(line) for line in lines) or 1
    size = min(NOTE_MAX_PT, (width_pt - padding) / widest,
               (height_pt - padding) / (len(lines) * NOTE_LINE_HEIGHT))
    return size if size >= NOTE_MIN_PT else 0


def _note_frame_height(lines: list[str], size: float) -> float:
    return len(lines) * size * NOTE_LINE_HEIGHT + 2 * NOTE_PADDING_MM * MM_TO_PT


def _note_frame_width(lines: list[str], size: float) -> float:
    measure = FPDF(unit="pt")
    measure.set_font("Helvetica", "B", size)
    return max(measure.get_string_width(line) for line in lines) + 2 * NOTE_PADDING_MM * MM_TO_PT


def _note_footprint(lines: list[str], size: float, turns: int) -> tuple[float, float]:
    """(width, height) the framed note takes on the page, turned by quarter turns."""
    width, height = _note_frame_width(lines, size), _note_frame_height(lines, size)
    return (height, width) if turns % 2 else (width, height)


def _text_turns(pdfium_page) -> int:
    """How most characters on the page are turned, in quarter turns counterclockwise (0 without text).
    Deutsche Post's labels run their text sideways, and the note has to read the same way."""
    textpage = pdfium_page.get_textpage()
    try:
        votes = [0, 0, 0, 0]
        for index in range(textpage.count_chars()):
            angle = pypdfium2.raw.FPDFText_GetCharAngle(textpage.raw, index)  # radians, clockwise
            if angle >= 0:
                votes[(4 - round(angle / (math.pi / 2))) % 4] += 1
    finally:
        textpage.close()
    return max(range(4), key=votes.__getitem__) if any(votes) else 0


def _note_overlay(lines: list[str], size: float, turns: int, page_w: float, page_h: float,
                  left: float, top: float) -> bytes:
    """A page_w x page_h pt page holding the framed lines, turned; (left, top) is the corner of
    the space they take, from the top-left."""
    pdf = FPDF(unit="pt", format=(page_w, page_h))
    pdf.set_auto_page_break(False)
    pdf.set_margin(0)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", size)
    padding = NOTE_PADDING_MM * MM_TO_PT
    line_h = size * NOTE_LINE_HEIGHT
    width, height = _note_frame_width(lines, size), _note_frame_height(lines, size)
    space_w, space_h = _note_footprint(lines, size, turns)
    center_x, center_y = left + space_w / 2, top + space_h / 2
    frame_left, frame_top = center_x - width / 2, center_y - height / 2
    pdf.set_line_width(0.6)
    with pdf.rotation(90 * turns, center_x, center_y):
        pdf.rect(frame_left, frame_top, width, height)
        for index, line in enumerate(lines):
            pdf.text(frame_left + padding, frame_top + padding + index * line_h + size * 0.95, line)
    return bytes(pdf.output())


def _printable(line: str) -> str:
    """Helvetica in a PDF knows Latin-1 only; anything else becomes '?' rather than failing."""
    return line.encode("latin-1", "replace").decode("latin-1")


def add_note(pdf: bytes, lines: list[str]) -> bytes:
    """
    Writes a few short lines onto every page, in the empty spot where they can be
    largest, at least NOTE_GAP_MM away from anything printed, turned the way the
    page's own text runs. Where no spot is big enough, the note goes just under the printed area
    (the label then gets a little smaller on the paper).
    """
    lines = [_printable(line) for line in lines if line]
    if not lines:
        return pdf

    reader = PdfReader(io.BytesIO(pdf))
    writer = PdfWriter()
    with _RENDER_LOCK:  # pdfium must not be used by two threads at once
        rendered = pypdfium2.PdfDocument(pdf)
        try:
            pictures = []
            for index in range(len(reader.pages)):
                page = rendered[index]
                gray = page.render(scale=RENDER_SCALE, rotation=0, may_draw_forms=False).to_pil().convert("L")
                pictures.append((gray.point(lambda value: 255 if value < INK_THRESHOLD else 0), page.get_bbox(),
                                 _text_turns(page)))
        finally:
            rendered.close()

    cell_pt = NOTE_GRID_MM * MM_TO_PT
    gap = round(NOTE_GAP_MM / NOTE_GRID_MM)
    for source, (ink, (page_left, page_bottom, page_right, page_top), turns) in zip(reader.pages, pictures):
        box = find_content_box(ink, round(CROP_MARK_BAND_MM * MM_TO_PT * RENDER_SCALE))
        if not box:
            writer.add_page(source)
            continue
        columns = max(1, int((box[2] - box[0]) / (cell_pt * RENDER_SCALE)))
        rows = max(1, int((box[3] - box[1]) / (cell_pt * RENDER_SCALE)))
        grid = ink.crop(box).resize((columns, rows), Image.Resampling.BOX)
        inked = [[grid.getpixel((c, r)) > 0 for c in range(columns)] for r in range(rows)]
        blocked = [[any(inked[rr][cc]
                        for rr in range(max(0, r - gap), min(rows, r + gap + 1))
                        for cc in range(max(0, c - gap), min(columns, c + gap + 1)))
                    for c in range(columns)] for r in range(rows)]

        best = None  # (size, bottom row, right column)
        for column, row, width, height in _free_spots(blocked):
            along, across = (height, width) if turns % 2 else (width, height)
            size = _note_size(lines, along * cell_pt, across * cell_pt)
            # Equal sizes: the spot further down, then further right - away from the sender line.
            if size and (best is None or (size, row + height, column + width) > best):
                best = (size, row + height, column + width)

        target = writer.add_page(source)  # pypdf merges only into pages that belong to a writer
        page_w, page_h = page_right - page_left, page_top - page_bottom
        box_left, box_top = box[0] / RENDER_SCALE, box[1] / RENDER_SCALE
        overlay_h = page_h
        if best:
            # In the spot's bottom-right corner: as far as possible from what is printed above and left of it.
            size, bottom_row, right_column = best
            space_w, space_h = _note_footprint(lines, size, turns)
            left = box_left + right_column * cell_pt - space_w
            top = box_top + bottom_row * cell_pt - space_h
        else:
            size = NOTE_MIN_PT * 1.5
            left = box_left
            top = box[3] / RENDER_SCALE + NOTE_GAP_MM * MM_TO_PT
            overlay_h = max(page_h, top + _note_footprint(lines, size, turns)[1] + MM_TO_PT)
            if overlay_h > page_h:
                # Room under the page for the note, so it is drawn and the paper fitting sees it.
                target.mediabox = RectangleObject((page_left, page_top - overlay_h, page_right, page_top))
                target.cropbox = target.mediabox

        overlay = PdfReader(io.BytesIO(_note_overlay(lines, size, turns, page_w, overlay_h, left, top))).pages[0]
        target.merge_transformed_page(overlay, Transformation().translate(page_left, page_top - overlay_h))

    result = io.BytesIO()
    writer.write(result)
    return result.getvalue()


def render_png(pdf: bytes, pixels_per_mm: float = 4) -> bytes:
    """The first page as a picture, for the on-screen preview."""
    return render_png_pages(pdf, pixels_per_mm)[0]


def render_png_pages(pdf: bytes, pixels_per_mm: float = 12) -> list[bytes]:
    """Every page as a high-resolution PNG (12 px/mm is about 300 dpi,
    label-printer resolution). Browser printing uses these pictures: an
    <img> is loaded before window.print() fires, unlike Chrome's PDF
    viewer, whose print dialog raced the load and showed a blank page."""
    pages = []
    with _RENDER_LOCK:
        document = pypdfium2.PdfDocument(pdf)
        try:
            for index in range(len(document)):
                image = document[index].render(
                    scale=pixels_per_mm / MM_TO_PT).to_pil().convert("L")
                result = io.BytesIO()
                image.save(result, format="PNG", optimize=True)
                pages.append(result.getvalue())
        finally:
            document.close()
    return pages


def fit_label(pdf: bytes, paper: str) -> tuple[bytes, int]:
    """
    (label, rotation for the print agent). A fitted page is already upright on the
    paper; an untouched one keeps the quarter turn print jobs have always had.
    """
    size = PAPERS.get(paper)
    if not size:
        return pdf, 90
    return fit_pdf(pdf, size), 0


# A stamp bought without an address ("FRANKING_ZONE") gets the address printed next to it here, so the
# same stamp can go on another letter if the first one was never sent. The stamp itself is copied
# unchanged (same size, nothing drawn over it); only its position on the label is ours.
ADDRESS_MARGIN_MM = 3
ADDRESS_GAP_MM = 3
ADDRESS_PT = 10
ADDRESS_MIN_PT = 8
SENDER_PT = 6
ADDRESS_LINE_HEIGHT = 1.25
ADDRESS_MAX_TEXT_MM = 95


def printable_in_label(text: str) -> bool:
    """True if the PDF's built-in font can print it exactly (Latin-1, no control characters)."""
    try:
        text.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return all(ord(c) >= 32 and not 127 <= ord(c) < 160 for c in text)


def _text_width(text: str, style: str, size: float) -> float:
    measure = FPDF(unit="pt")
    measure.set_font("Helvetica", style, size)
    return measure.get_string_width(text)


def add_address(stamp_pdf: bytes, sender_line: str, receiver_lines: list[str]) -> bytes:
    """
    One label: the stamp at the top right (turned upright if Deutsche Post sent it sideways), the
    sender line and the receiver's address under it. Raises ValueError if the stamp file shows
    nothing or a line cannot be printed exactly - an address must never come out wrong.
    """
    lines = [line.strip() for line in receiver_lines if line and line.strip()]
    sender_line = (sender_line or "").strip()
    if not lines or not all(printable_in_label(line) for line in lines + [sender_line]):
        raise ValueError("address cannot be printed exactly")

    reader = PdfReader(io.BytesIO(stamp_pdf))
    with _RENDER_LOCK:  # pdfium must not be used by two threads at once
        rendered = pypdfium2.PdfDocument(stamp_pdf)
        try:
            page = rendered[0]
            box = _page_content_box(page)
            turns = _text_turns(page)
        finally:
            rendered.close()
    if not box:
        raise ValueError("the stamp file shows nothing")

    left, bottom, right, top = box
    width, height = right - left, top - bottom
    stamp_w, stamp_h = (height, width) if turns % 2 else (width, height)

    # A fourth line (a "Firma:" line, say) must not push the postcode line
    # further down the label than on a normal three-line address: the block
    # is set a little smaller instead, so the whole label stays centred.
    size = ADDRESS_PT if len(lines) <= 3 else max(ADDRESS_MIN_PT, ADDRESS_PT - (len(lines) - 3))
    widest = lambda s: max(_text_width(line, "", s) for line in lines)  # noqa: E731
    while size > ADDRESS_MIN_PT and widest(size) > ADDRESS_MAX_TEXT_MM * MM_TO_PT:
        size -= 0.5
    sender_size = SENDER_PT
    text_w = max(widest(size), _text_width(sender_line, "", sender_size) if sender_line else 0)

    margin, gap = ADDRESS_MARGIN_MM * MM_TO_PT, ADDRESS_GAP_MM * MM_TO_PT
    page_w = max(stamp_w, text_w) + 2 * margin
    sender_h = sender_size * ADDRESS_LINE_HEIGHT if sender_line else 0
    address_h = len(lines) * size * ADDRESS_LINE_HEIGHT
    page_h = margin + stamp_h + gap + sender_h + (gap / 2 if sender_line else 0) + address_h + margin

    # The stamp, cut out of Deutsche Post's page and turned upright, in the top-right corner.
    source = reader.pages[0]
    rectangle = RectangleObject((left, bottom, right, top))
    source.mediabox = rectangle
    source.cropbox = rectangle
    source.trimbox = rectangle
    transform = Transformation().translate(-left, -bottom)
    quarter = turns % 4
    if quarter == 1:
        transform = transform.rotate(-90).translate(0, width)
    elif quarter == 2:
        transform = transform.rotate(180).translate(width, height)
    elif quarter == 3:
        transform = transform.rotate(90).translate(height, 0)
    transform = transform.translate(page_w - margin - stamp_w, page_h - margin - stamp_h)

    writer = PdfWriter()
    target = writer.add_page(PageObject.create_blank_page(width=page_w, height=page_h))
    target.merge_transformed_page(source, transform)

    # The address, as text (sharp, and readable by the sorting machines).
    text_pdf = FPDF(unit="pt", format=(page_w, page_h))
    text_pdf.set_auto_page_break(False)
    text_pdf.set_margin(0)
    text_pdf.add_page()
    y = margin + stamp_h + gap
    if sender_line:
        text_pdf.set_font("Helvetica", "", sender_size)
        text_pdf.text(margin, y + sender_size * 0.95, sender_line)
        text_pdf.set_line_width(0.3)
        underline = y + sender_size * 1.15
        text_pdf.line(margin, underline, margin + _text_width(sender_line, "", sender_size), underline)
        y += sender_h + gap / 2
    text_pdf.set_font("Helvetica", "", size)
    for index, line in enumerate(lines):
        text_pdf.text(margin, y + index * size * ADDRESS_LINE_HEIGHT + size * 0.95, line)
    target.merge_page(PdfReader(io.BytesIO(bytes(text_pdf.output()))).pages[0])

    result = io.BytesIO()
    writer.write(result)
    return result.getvalue()
