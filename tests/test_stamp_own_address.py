"""Stamps bought without the address: NettoDesk prints the address next to the stamp, and a stamp whose
letter was never sent can be kept for the next order instead of buying a new one."""

import io
import uuid
from datetime import date, datetime, timedelta, timezone

from fpdf import FPDF
from pypdf import PdfReader
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.config import settings
from app.database import engine
from app.services import internetmarke_products, internetmarke_service, label_paper_service, retention_service
from tests.test_internetmarke import PRODUCT, Post, _buy, _ready
from tests.test_print_jobs import _make_order, _make_product, _set_recipient_address


def _stamp_pdf(turn: int = 0) -> bytes:
    """A stamp alone in the first field of a page, as Deutsche Post sends it without an address."""
    pdf = FPDF(unit="mm", format=(100, 150))
    pdf.set_auto_page_break(False)
    pdf.add_page()
    pdf.set_font("Helvetica", "", 7)
    with pdf.rotation(90 * turn, 30, 30):
        pdf.rect(10, 10, 18, 18, style="F")
        pdf.text(30, 14, "Deutsche Post")
        pdf.text(30, 19, "1,00 EUR")
    return bytes(pdf.output())


STAMP = _stamp_pdf()


class StampPost(Post):
    def download(self, link):
        if self.download_error:
            raise self.download_error
        return STAMP


def _sql(sql, **params):
    with create_engine(settings.database_url).begin() as conn:
        result = conn.execute(text(sql), params)
        return result.fetchall() if result.returns_rows else None


def _own_address_on(client, headers):
    assert client.put("/internetmarke/own-address", headers=headers, json={"own_address": True}).json() == {
        "own_address": True}


def _job_text(job_id) -> str:
    data = _sql("SELECT label_pdf_data FROM print_jobs WHERE id = :id", id=job_id)[0][0]
    return PdfReader(io.BytesIO(bytes(data))).pages[0].extract_text()


def _second_order(client, headers, name="Erika Beispiel", street="Lindenweg 3", zip_code="04720", city="Döbeln"):
    order = _make_order(client, headers, _make_product(client, headers, sku=f"SKU-{uuid.uuid4().hex[:8]}"))
    _sql("UPDATE orders SET recipient_name=:n, recipient_street1=:s, recipient_zip=:z, recipient_city=:c, "
         "recipient_country_code='DE' WHERE id=:id", n=name, s=street, z=zip_code, c=city, id=order["id"])
    return order["id"]


def _refund(order_id):
    _sql("UPDATE orders SET ebay_payment_status='FULLY_REFUNDED', status='shipped' WHERE id=:id", id=order_id)


def test_with_the_setting_the_stamp_is_bought_without_address_and_printed_with_it(client, register, monkeypatch):
    post = StampPost(monkeypatch)
    headers, order_id = _ready(client, register)
    _own_address_on(client, headers)
    bought = _buy(client, headers, order_id).json()
    session, shop, code, price, page_format, sender, receiver, layout = post.checkouts[0]
    assert layout == "FRANKING_ZONE" and receiver is None
    assert bought["own_address"] is True and bought["print_job_id"]
    words = _job_text(bought["print_job_id"])
    assert "Max Mustermann" in words and "Musterstraße 12" in words and "10115 Berlin" in words
    assert "LamarConnect, Teststr. 1, 04720 Döbeln" in words and "Deutsche Post" in words
    # The stored file stays exactly as Deutsche Post sent it (no buyer in it).
    assert bytes(_sql("SELECT label_pdf FROM internetmarke_purchases")[0][0]) == STAMP
    download = client.get(f"/internetmarke/purchases/{bought['id']}/label", headers=headers)
    assert "Max Mustermann" in PdfReader(io.BytesIO(download.content)).pages[0].extract_text()


def test_without_the_setting_deutsche_post_prints_the_address_as_before(client, register, monkeypatch):
    post = StampPost(monkeypatch)
    headers, order_id = _ready(client, register)
    assert _buy(client, headers, order_id).json()["own_address"] is False
    layout, receiver = post.checkouts[0][7], post.checkouts[0][6]
    assert layout == "ADDRESS_ZONE" and receiver["name"] == "Max Mustermann"


def test_einschreiben_abroad_and_special_letters_stay_with_deutsche_posts_address(client, register, monkeypatch):
    post = StampPost(monkeypatch)
    tracked = internetmarke_products.Product(998, "Testbrief Einschreiben", 300, date(2000, 1, 1), date(2999, 1, 1),
                                             tracking=True)
    monkeypatch.setattr(internetmarke_products, "PRODUCTS", (PRODUCT, tracked))
    headers, order_id = _ready(client, register)
    _own_address_on(client, headers)
    assert _buy(client, headers, order_id, product_code=998, price_cents=300).status_code == 201
    assert post.checkouts[-1][7] == "ADDRESS_ZONE"
    polish = _second_order(client, headers, name="Łukasz Wiśniewski")
    assert _buy(client, headers, polish).status_code == 201
    assert post.checkouts[-1][7] == "ADDRESS_ZONE"


def test_a_kept_stamp_goes_on_the_next_order_and_nothing_is_bought(client, register, monkeypatch):
    post = StampPost(monkeypatch)
    headers, order_id = _ready(client, register)
    _own_address_on(client, headers)
    first = _buy(client, headers, order_id).json()
    # Only for a cancelled or refunded order.
    assert client.post(f"/internetmarke/purchases/{first['id']}/keep", headers=headers).status_code == 400
    _refund(order_id)
    kept = client.post(f"/internetmarke/purchases/{first['id']}/keep", headers=headers)
    assert kept.status_code == 200 and kept.json()["spare"] is True and kept.json()["order_id"] is None
    assert kept.json()["previous_order_id"] == order_id

    next_order = _second_order(client, headers)
    reused = _buy(client, headers, next_order)
    assert reused.status_code == 201, reused.text
    assert len(post.checkouts) == 1  # no second purchase
    assert reused.json()["id"] == first["id"] and reused.json()["order_id"] == next_order
    assert "nichts neu gekauft" in reused.json()["message"]
    words = _job_text(reused.json()["print_job_id"])
    assert "Erika Beispiel" in words and "04720 Döbeln" in words and "Max Mustermann" not in words
    # Used once: the order after that buys a new one.
    third = _second_order(client, headers, name="Third Buyer")
    assert _buy(client, headers, third).status_code == 201 and len(post.checkouts) == 2


def test_a_kept_stamp_with_another_price_or_past_its_validity_is_not_used(client, register, monkeypatch):
    post = StampPost(monkeypatch)
    headers, order_id = _ready(client, register)
    _own_address_on(client, headers)
    first = _buy(client, headers, order_id).json()
    _refund(order_id)
    assert client.post(f"/internetmarke/purchases/{first['id']}/keep", headers=headers).status_code == 200
    _sql("UPDATE internetmarke_purchases SET price_cents = 95")  # bought before a price rise
    assert _buy(client, headers, _second_order(client, headers)).status_code == 201
    assert len(post.checkouts) == 2
    _sql("UPDATE internetmarke_purchases SET price_cents = 100, created_at = '2019-06-01' WHERE id = :id", id=first["id"])
    assert _buy(client, headers, _second_order(client, headers, name="Late Buyer")).status_code == 201
    assert len(post.checkouts) == 3  # valid only until the end of 2022


def test_keeping_can_be_undone_and_stops_a_waiting_print(client, register, monkeypatch):
    StampPost(monkeypatch)
    headers, order_id = _ready(client, register)
    _own_address_on(client, headers)
    first = _buy(client, headers, order_id).json()
    _refund(order_id)
    assert _sql("SELECT status FROM print_jobs WHERE id = :id", id=first["print_job_id"])[0][0] == "pending"
    assert client.post(f"/internetmarke/purchases/{first['id']}/keep", headers=headers).status_code == 200
    assert _sql("SELECT status FROM print_jobs WHERE id = :id", id=first["print_job_id"])[0][0] == "failed"
    assert client.post(f"/internetmarke/purchases/{first['id']}/print", headers=headers).status_code == 400
    undone = client.post(f"/internetmarke/purchases/{first['id']}/unkeep", headers=headers)
    assert undone.status_code == 200 and undone.json()["order_id"] == order_id and undone.json()["spare"] is False


def test_another_seller_cannot_keep_or_take_the_stamp(client, register, monkeypatch):
    post = StampPost(monkeypatch)
    headers, order_id = _ready(client, register)
    _own_address_on(client, headers)
    first = _buy(client, headers, order_id).json()
    _refund(order_id)
    other_headers, other_order = _ready(client, register)
    _own_address_on(client, other_headers)
    assert client.post(f"/internetmarke/purchases/{first['id']}/keep", headers=other_headers).status_code == 404
    assert client.post(f"/internetmarke/purchases/{first['id']}/keep", headers=headers).status_code == 200
    assert _buy(client, other_headers, other_order).status_code == 201
    assert len(post.checkouts) == 2  # the other seller bought their own


def test_a_stamp_bought_with_deutsche_posts_address_cannot_be_kept(client, register, monkeypatch):
    StampPost(monkeypatch)
    headers, order_id = _ready(client, register)
    first = _buy(client, headers, order_id).json()
    _refund(order_id)
    assert client.post(f"/internetmarke/purchases/{first['id']}/keep", headers=headers).status_code == 400


def test_the_file_of_a_kept_stamp_is_not_deleted_while_it_waits(client, register, monkeypatch):
    StampPost(monkeypatch)
    headers, order_id = _ready(client, register)
    _own_address_on(client, headers)
    first = _buy(client, headers, order_id).json()
    _refund(order_id)
    assert client.post(f"/internetmarke/purchases/{first['id']}/keep", headers=headers).status_code == 200
    with Session(engine) as db:
        retention_service.run(db, now=datetime.now(timezone.utc) + timedelta(days=200))
    assert _sql("SELECT label_pdf IS NOT NULL FROM internetmarke_purchases")[0][0] is True
    # Given to a new order, it is kept 90 days from then like a new stamp.
    assert _buy(client, headers, _second_order(client, headers)).status_code == 201
    _sql("UPDATE internetmarke_purchases SET created_at = now() - interval '300 days'")
    with Session(engine) as db:
        retention_service.run(db, now=datetime.now(timezone.utc) + timedelta(days=30))
    assert _sql("SELECT label_pdf IS NOT NULL FROM internetmarke_purchases")[0][0] is True


def test_the_address_goes_next_to_a_sideways_stamp_upright():
    import pypdfium2
    for turn in range(4):
        label = label_paper_service.add_address(_stamp_pdf(turn), "Absender, Str. 1, 04720 Döbeln",
                                                ["Max Mustermann", "Musterstraße 12", "10115 Berlin"])
        document = pypdfium2.PdfDocument(label)
        try:
            assert label_paper_service._text_turns(document[0]) == 0
        finally:
            document.close()


def test_an_address_the_label_font_cannot_print_exactly_is_refused():
    for line in ("Łukasz", "Иван", "Tab\there"):
        try:
            label_paper_service.add_address(STAMP, "Absender", [line])
        except ValueError:
            continue
        raise AssertionError(f"accepted {line!r}")


def test_automatic_mode_uses_a_kept_stamp_and_prints_it_when_the_program_is_back(client, register, monkeypatch):
    import time
    from app.database import SessionLocal
    from app.routers import internetmarke as stamps
    from app.services import agent_idle_cache
    from tests.test_internetmarke import CONNECT, _order_of, _tiers
    from tests.test_print_jobs import _make_agent
    post = StampPost(monkeypatch)
    headers, _ = register()
    assert client.post("/internetmarke/connect", headers=headers, json=CONNECT).status_code == 200
    client.put("/internetmarke/page-format", headers=headers, json={"page_format_id": 1})
    agent = _make_agent(client, headers)
    agent_idle_cache.touch(agent["id"])
    _own_address_on(client, headers)
    product = _make_product(client, headers)
    _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 999}])
    assert client.put("/internetmarke/print-mode", headers=headers, json={"mode": "auto"}).status_code == 200
    first = _order_of(client, headers, [(product, 1)])
    tenant_id = _sql("SELECT tenant_id FROM orders WHERE id = :id", id=first)[0][0]
    with SessionLocal() as db:
        stamps.auto_print_orders(db, tenant_id, [uuid.UUID(first)])
    assert len(post.checkouts) == 1
    purchase_id = _sql("SELECT id FROM internetmarke_purchases")[0][0]
    _refund(first)
    assert client.post(f"/internetmarke/purchases/{purchase_id}/keep", headers=headers).status_code == 200

    second = _order_of(client, headers, [(product, 1)])
    _sql("UPDATE orders SET recipient_name = 'Erika Beispiel' WHERE id = :id", id=second)
    agent_idle_cache._polled[agent["id"]] = time.monotonic() - 600  # laptop off
    with SessionLocal() as db:
        stamps.auto_print_orders(db, tenant_id, [uuid.UUID(second)])
    assert len(post.checkouts) == 1  # the kept stamp, nothing bought
    assert _sql("SELECT awaiting_print_since IS NOT NULL FROM internetmarke_purchases")[0][0] is True
    job = client.get(f"/print-agents/{agent['id']}/next-job", headers={"Authorization": f"Bearer {agent['api_key']}"})
    assert job.status_code == 200, job.text
    rows = _sql("SELECT id FROM print_jobs WHERE order_id = :id", id=second)
    assert len(rows) == 1 and "Erika Beispiel" in _job_text(rows[0][0])
