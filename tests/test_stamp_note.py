"""The stamp carries a packing note: how many pieces, and on which shelf they lie."""

import io
from types import SimpleNamespace

from fpdf import FPDF
from pypdf import PdfReader
from sqlalchemy import create_engine, text

from app.config import settings
from app.routers import internetmarke as router
from app.services import internetmarke_service, label_paper_service
from tests.test_internetmarke import Post, _buy, _ready

MM = 72 / 25.4


def _stamp() -> bytes:
    """Laid out like Deutsche Post's label: sender line, stamp block and code on top, address below."""
    pdf = FPDF(unit="mm", format=(102, 62))
    pdf.set_auto_page_break(False)
    pdf.add_page()
    pdf.set_font("Helvetica", "", 6)
    pdf.text(4, 8, "Absender, Teststrasse 1, 04720 Doebeln")
    pdf.text(6, 16, "IM 10.12.26 1,80 Deutsche Post")
    pdf.rect(52, 3, 18, 18, style="F")
    pdf.set_font("Helvetica", "", 9)
    for index, line in enumerate(["Max Mustermann", "Musterstr. 12", "10115 Berlin"]):
        pdf.text(4, 36 + index * 4.5, line)
    return bytes(pdf.output())


def _text_and_size(data: bytes):
    page = PdfReader(io.BytesIO(data)).pages[0]
    return page.extract_text(), (round(float(page.mediabox.width) / MM), round(float(page.mediabox.height) / MM))


def test_the_note_goes_into_an_empty_spot_and_the_label_keeps_its_size():
    words, size = _text_and_size(label_paper_service.add_note(_stamp(), ["2 Stück", "Regal: A3-14"]))
    assert "2 Stück" in words and "Regal: A3-14" in words and "Max Mustermann" in words
    assert size == (102, 62)


def _turned_stamp() -> bytes:
    """Deutsche Post's label for a narrow roll: all its text runs bottom-to-top."""
    pdf = FPDF(unit="mm", format=(62, 102))
    pdf.set_auto_page_break(False)
    pdf.add_page()
    pdf.set_font("Helvetica", "", 9)
    with pdf.rotation(90, 31, 51):
        pdf.text(-16, 28, "Absender, Teststrasse 1, 04720 Doebeln")
        pdf.rect(32, 23, 18, 18, style="F")
        for index, line in enumerate(["Max Mustermann", "Musterstr. 12", "10115 Berlin"]):
            pdf.text(-16, 56 + index * 4.5, line)
    return bytes(pdf.output())


def _angles(data: bytes, wanted: str) -> set:
    """pdfium's angle of the first character of each place the word is found."""
    import pypdfium2
    import pypdfium2.raw

    document = pypdfium2.PdfDocument(data)
    try:
        textpage = document[0].get_textpage()
        content = textpage.get_text_range()
        return {round(pypdfium2.raw.FPDFText_GetCharAngle(textpage.raw, content.index(word)), 2)
                for word in (wanted,) if word in content}
    finally:
        document.close()


def test_the_note_runs_the_same_way_as_the_label_text():
    noted = label_paper_service.add_note(_turned_stamp(), ["2 Stück", "Regal: A3-14"])
    assert _angles(noted, "Regal") == _angles(noted, "Max") == {4.71}  # pdfium counts clockwise
    upright = label_paper_service.add_note(_stamp(), ["2 Stück"])
    assert _angles(upright, "Stück") == {0.0}
    words, size = _text_and_size(noted)
    assert "Regal: A3-14" in words and size == (62, 102)


def test_without_room_the_note_goes_under_the_label():
    full = FPDF(unit="mm", format=(60, 30))
    full.add_page()
    full.rect(2, 2, 56, 26, style="F")
    words, size = _text_and_size(label_paper_service.add_note(bytes(full.output()), ["1 Stück"]))
    assert "1 Stück" in words and size[1] > 30
    fitted, _ = label_paper_service.place_pdf(label_paper_service.add_note(bytes(full.output()), ["1 Stück"]),
                                              (100, 150))
    assert "1 Stück" in _text_and_size(fitted)[0]


def test_letters_helvetica_does_not_know_do_not_break_it():
    words, _ = _text_and_size(label_paper_service.add_note(_stamp(), ["Regal: 货架 7"]))
    assert "Regal:" in words and "7" in words


def test_no_lines_leave_the_stamp_untouched():
    stamp = _stamp()
    assert label_paper_service.add_note(stamp, []) is stamp


def _item(quantity, shelf=None, product_shelf=None, product=True):
    return SimpleNamespace(quantity=quantity, shelf_location=shelf,
                           product=SimpleNamespace(shelf_location=product_shelf) if product else None)


def test_the_note_counts_pieces_and_names_the_current_shelf():
    order = SimpleNamespace(items=[_item(3, shelf="OLD-1", product_shelf="A3-14")])
    assert router._note_for_order(order) == ["3 Stück", "Regal: A3-14"]
    # The product was deleted: the shelf saved with the order is all there is.
    assert router._note_for_order(SimpleNamespace(items=[_item(1, shelf="B2", product=False)])) == [
        "1 Stück", "Regal: B2"]
    assert router._note_for_order(SimpleNamespace(items=[_item(2)])) == ["2 Stück"]
    assert router._note_for_order(None) == [] and router._note_for_order(SimpleNamespace(items=[])) == []


def test_several_shelves_are_listed_with_their_pieces():
    order = SimpleNamespace(items=[_item(2, product_shelf="A1"), _item(1, product_shelf="B2"),
                                   _item(1, product_shelf="A1"), _item(4)])
    assert router._note_for_order(order) == ["8 Stück", "Regal A1: 3 Stk.", "Regal B2: 1 Stk."]
    many = SimpleNamespace(items=[_item(1, product_shelf=f"F{n}") for n in range(5)])
    assert router._note_for_order(many)[-1] == "+ 2 weitere"


def test_the_printed_and_downloaded_stamp_carry_the_note(client, register, monkeypatch):
    Post(monkeypatch)
    stamp = _stamp()
    monkeypatch.setattr(internetmarke_service, "download_label", lambda link: stamp)
    headers, order_id = _ready(client, register)
    with create_engine(settings.database_url).begin() as conn:
        conn.execute(text("UPDATE products SET shelf_location = 'C7' WHERE id = "
                          "(SELECT product_id FROM order_items WHERE order_id = :id)"), {"id": order_id})
        conn.execute(text("UPDATE order_items SET quantity = 2 WHERE order_id = :id"), {"id": order_id})
    response = _buy(client, headers, order_id)
    assert response.status_code == 201, response.text
    with create_engine(settings.database_url).connect() as conn:
        printed = conn.execute(text("SELECT label_pdf_data FROM print_jobs WHERE order_id = :id"),
                               {"id": order_id}).scalar_one()
    assert "2 Stück" in _text_and_size(bytes(printed))[0] and "Regal: C7" in _text_and_size(bytes(printed))[0]
    label = client.get(f"/internetmarke/purchases/{response.json()['id']}/label", headers=headers)
    assert "Regal: C7" in _text_and_size(label.content)[0]
    with create_engine(settings.database_url).connect() as conn:
        stored = conn.execute(text("SELECT label_pdf FROM internetmarke_purchases WHERE order_id = :id"),
                              {"id": order_id}).scalar_one()
    assert bytes(stored) == stamp, "Deutsche Post's file is kept as it came"
