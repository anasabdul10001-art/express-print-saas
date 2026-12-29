"""Buying a letter stamp spends the seller's money: never twice, and never silently."""

import time
import io
import uuid
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from pypdf import PdfReader
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.config import settings
from app.database import engine
from app.models.order import Order
from app.services import agent_idle_cache, ebay_deletion_service, internetmarke_products, internetmarke_service, label_paper_service, retention_service
from tests.test_print_jobs import _make_agent, _make_order, _make_product, _set_recipient_address

PDF = b"%PDF-1.4 stamp"
CONNECT = {"username": "kasse@example.com", "password": "geheim-123", "sender_name": "LamarConnect",
           "sender_street": "Teststr. 1", "sender_zip": "04720", "sender_city": "Döbeln", "accept_terms": True}
# An invented product: real codes and prices come from Deutsche Post's list.
PRODUCT = internetmarke_products.Product(999, "Testbrief", 100, date(2000, 1, 1), date(2999, 1, 1))
BUY = {"product_code": 999, "price_cents": 100, "accept_terms": True}


class Post:
    """Stands in for Deutsche Post."""

    def __init__(self, monkeypatch):
        self.checkouts = []
        self.checkout_error = None
        self.download_error = None
        self.wallet = 10_000
        monkeypatch.setattr(settings, "internetmarke_client_id", "id")
        monkeypatch.setattr(settings, "internetmarke_client_secret", "secret")
        monkeypatch.setattr(internetmarke_products, "PRODUCTS", (PRODUCT,))
        monkeypatch.setattr(internetmarke_service, "login",
                            lambda u, p: internetmarke_service.Session("token", self.wallet))
        monkeypatch.setattr(internetmarke_service, "create_cart", lambda session: "1234567")
        monkeypatch.setattr(internetmarke_service, "checkout", self.checkout)
        monkeypatch.setattr(internetmarke_service, "download_label", self.download)

    def checkout(self, *args):
        self.checkouts.append(args)
        if self.checkout_error:
            raise self.checkout_error
        return internetmarke_service.Checkout("https://internetmarke.deutschepost.de/x.pdf", "A001", None, 9_900)

    def download(self, link):
        if self.download_error:
            raise self.download_error
        return PDF


def _ready(client, register, agent=True):
    headers, _ = register()
    assert client.post("/internetmarke/connect", headers=headers, json=CONNECT).status_code == 200
    assert client.put("/internetmarke/page-format", headers=headers, json={"page_format_id": 1}).status_code == 200
    if agent:
        created = _make_agent(client, headers)
        if agent != "not running":
            agent_idle_cache.touch(created["id"])
    order = _make_order(client, headers, _make_product(client, headers))
    _set_recipient_address(order["id"])
    return headers, order["id"]


def _rows(sql):
    with create_engine(settings.database_url).connect() as conn:
        return conn.execute(text(sql)).fetchall()


def _buy(client, headers, order_id, **changes):
    return client.post(f"/internetmarke/orders/{order_id}/buy", headers=headers, json={**BUY, **changes})


def test_buying_pays_once_stores_the_label_and_prints_it(client, register, monkeypatch):
    post = Post(monkeypatch)
    headers, order_id = _ready(client, register)
    response = _buy(client, headers, order_id)
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "BOUGHT" and response.json()["print_job_id"]
    assert _buy(client, headers, order_id).status_code == 409
    assert len(post.checkouts) == 1
    label = client.get(f"/internetmarke/purchases/{response.json()['id']}/label", headers=headers)
    assert label.content == PDF


@pytest.mark.parametrize("changes,expected", [
    ({"accept_terms": False}, 400), ({"price_cents": 99}, 409), ({"product_code": 1}, 400)])
def test_nothing_is_bought_without_terms_the_shown_price_or_a_known_product(client, register, monkeypatch,
                                                                            changes, expected):
    post = Post(monkeypatch)
    headers, order_id = _ready(client, register)
    assert _buy(client, headers, order_id, **changes).status_code == expected
    assert post.checkouts == []


def test_too_little_money_buys_nothing(client, register, monkeypatch):
    post = Post(monkeypatch)
    headers, order_id = _ready(client, register)
    post.wallet = 50
    assert _buy(client, headers, order_id).status_code == 502
    assert post.checkouts == []


def test_a_rejected_purchase_can_be_tried_again(client, register, monkeypatch):
    post = Post(monkeypatch)
    headers, order_id = _ready(client, register)
    post.checkout_error = internetmarke_service.InternetmarkeError("abgelehnt")
    assert _buy(client, headers, order_id).status_code == 502
    post.checkout_error = None
    assert _buy(client, headers, order_id).status_code == 201


def test_an_unclear_purchase_blocks_until_the_seller_confirms(client, register, monkeypatch):
    post = Post(monkeypatch)
    headers, order_id = _ready(client, register)
    post.checkout_error = internetmarke_service.InternetmarkeOutcomeUnknown("Abbruch.")
    response = _buy(client, headers, order_id)
    assert response.status_code == 502 and "1234567" in response.json()["detail"]
    post.checkout_error = None
    assert _buy(client, headers, order_id).status_code == 409
    purchase = client.get("/internetmarke/purchases", headers=headers).json()[0]
    assert purchase["status"] == "UNKNOWN"
    assert client.post(f"/internetmarke/purchases/{purchase['id']}/not-charged", headers=headers).status_code == 200
    assert _buy(client, headers, order_id).status_code == 201


def test_a_failed_download_never_pays_again(client, register, monkeypatch):
    post = Post(monkeypatch)
    headers, order_id = _ready(client, register)
    post.download_error = internetmarke_service.InternetmarkeError("Download kaputt.")
    response = _buy(client, headers, order_id)
    assert response.status_code == 201 and response.json()["status"] == "BOUGHT"
    assert response.json()["has_label"] is False
    assert _buy(client, headers, order_id).status_code == 409
    post.download_error = None
    again = client.post(f"/internetmarke/purchases/{response.json()['id']}/fetch-label", headers=headers)
    assert again.json()["has_label"] is True and len(post.checkouts) == 1


def test_without_a_printer_the_label_is_kept_for_download(client, register, monkeypatch):
    Post(monkeypatch)
    headers, order_id = _ready(client, register, agent=False)
    response = _buy(client, headers, order_id).json()
    assert response["has_label"] is True and response["print_job_id"] is None


def test_a_printer_program_that_is_not_running_gets_no_job(client, register, monkeypatch):
    Post(monkeypatch)
    headers, order_id = _ready(client, register, agent="not running")
    agent_id = client.get("/print-agents", headers=headers).json()[0]["id"]
    agent_idle_cache._polled[agent_id] = time.monotonic() - 600
    response = _buy(client, headers, order_id).json()
    assert response["has_label"] is True and response["print_job_id"] is None
    assert "läuft nicht" in response["message"]


def test_credentials_are_encrypted_and_never_returned(client, register, monkeypatch):
    Post(monkeypatch)
    headers, _ = _ready(client, register)
    status = client.get("/internetmarke/status", headers=headers).text
    assert "geheim-123" not in status and "kasse@example.com" not in status
    stored = _rows("SELECT username_encrypted, password_encrypted FROM internetmarke_accounts")[0]
    assert "geheim-123" not in stored[1] and "kasse@example.com" not in stored[0]


def test_another_seller_cannot_see_or_buy_for_the_order(client, register, monkeypatch):
    post = Post(monkeypatch)
    headers, order_id = _ready(client, register)
    purchase = _buy(client, headers, order_id).json()
    other, _ = register()
    assert client.post("/internetmarke/connect", headers=other, json=CONNECT).status_code == 200
    client.put("/internetmarke/page-format", headers=other, json={"page_format_id": 1})
    assert _buy(client, other, order_id).status_code == 404
    assert client.get(f"/internetmarke/purchases/{purchase['id']}/label", headers=other).status_code == 404
    assert len(post.checkouts) == 1


@pytest.mark.parametrize("answer,unknown", [
    (httpx.Response(400, json={"detail": "x"}), False),
    (httpx.Response(500), True),
    (httpx.Response(200, text="not json"), True),
    (httpx.ReadTimeout("slow"), True),
    (httpx.ConnectError("down"), False),
])
def test_only_a_clear_rejection_counts_as_not_charged(monkeypatch, answer, unknown):
    def post(*args, **kwargs):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(httpx, "post", post)
    with pytest.raises(internetmarke_service.InternetmarkeError) as caught:
        internetmarke_service.checkout(internetmarke_service.Session("t", None), "1", 1, 1, 1, {}, {})
    assert isinstance(caught.value, internetmarke_service.InternetmarkeOutcomeUnknown) is unknown


@pytest.mark.parametrize("link", ["http://internetmarke.deutschepost.de/a.pdf", "https://evil.example/a.pdf",
                                  "https://deutschepost.de.evil.example/a.pdf", ""])
def test_the_label_is_only_loaded_from_deutsche_post(monkeypatch, link):
    monkeypatch.setattr(httpx, "get", lambda *a, **k: pytest.fail("must not be requested"))
    with pytest.raises(internetmarke_service.InternetmarkeError):
        internetmarke_service.download_label(link)


def test_the_list_is_complete_with_kompaktbrief_first():
    offered = internetmarke_products.available(date(2026, 11, 28))
    assert len(offered) == 51 and sum(p.international for p in offered) == 14
    assert [(p.code, p.price_cents) for p in offered[:2]] == [(11, 110), (21, 180)]
    assert all(p.max_length_mm and p.max_width_mm and p.max_height_mm for p in offered)
    # from 1.1.2027 list 6.10 takes over (tests/test_internetmarke_ppl610.py)
    assert {p.code for p in internetmarke_products.available(date(2027, 1, 1))} < {p.code for p in offered}


@pytest.mark.parametrize("country,international,expected", [
    ("DE", True, 400), ("AT", False, 400), ("AT", True, 201), ("ZZ", True, 400)])
def test_postage_must_match_the_destination(client, register, monkeypatch, country, international, expected):
    post = Post(monkeypatch)
    product = internetmarke_products.Product(999, "Testbrief", 100, date(2000, 1, 1), date(2999, 1, 1),
                                             international=international)
    monkeypatch.setattr(internetmarke_products, "PRODUCTS", (product,))
    headers, order_id = _ready(client, register)
    with create_engine(settings.database_url).begin() as conn:
        conn.execute(text("UPDATE orders SET recipient_country_code = :c"), {"c": country})
    assert _buy(client, headers, order_id).status_code == expected
    assert len(post.checkouts) == (1 if expected == 201 else 0)
    if expected == 201:
        assert post.checkouts[0][6]["country"] == "AUT" and post.checkouts[0][7] == "ADDRESS_ZONE"


@pytest.mark.parametrize("cleanup", ["retention", "ebay_deletion"])
def test_the_buyer_is_removed_from_bought_stamps_but_the_cost_stays(client, register, monkeypatch, cleanup):
    Post(monkeypatch)
    headers, order_id = _ready(client, register)
    assert _buy(client, headers, order_id).status_code == 201
    with Session(engine) as db:
        if cleanup == "retention":
            retention_service.run(db, now=datetime.now(timezone.utc) + timedelta(days=91))
        else:
            ebay_deletion_service._wipe_order(db.get(Order, uuid.UUID(order_id)), db)
            db.commit()
    purchase = client.get("/internetmarke/purchases", headers=headers).json()[0]
    assert purchase["status"] == "BOUGHT" and purchase["price_cents"] == 100
    assert purchase["has_label"] is False and purchase["can_fetch_label"] is False
    assert _rows("SELECT label_pdf, label_link, voucher_id, track_id FROM internetmarke_purchases")[0] == (None,) * 4
    assert _buy(client, headers, order_id).status_code in (400, 409)  # never paid twice
    assert client.post(f"/internetmarke/purchases/{purchase['id']}/fetch-label", headers=headers).status_code == 400


def test_a_refused_login_asks_for_the_approval_without_logging_the_user_out(client, register, monkeypatch):
    Post(monkeypatch)

    def refuse(username, password):
        raise internetmarke_service.InternetmarkeError("Anmeldung abgelehnt.", 401)

    monkeypatch.setattr(internetmarke_service, "login", refuse)
    headers, _ = register()

    assert client.post("/internetmarke/connect", headers=headers, json=CONNECT).status_code == 409
    assert client.get("/internetmarke/status", headers=headers).json()["connected"] is False


def test_the_preview_never_buys_anything(client, register, monkeypatch):
    real_preview = internetmarke_service.preview
    post = Post(monkeypatch)
    sent = []

    def call(method, path, **kwargs):
        sent.append((method, path, kwargs))
        return {"link": "https://internetmarke.deutschepost.de/sample.pdf"}

    monkeypatch.setattr(internetmarke_service, "preview", real_preview)
    monkeypatch.setattr(internetmarke_service, "_call", call)
    headers, _ = register()
    assert client.post("/internetmarke/connect", headers=headers, json=CONNECT).status_code == 200

    response = client.get("/internetmarke/preview?page_format_id=81", headers=headers)

    assert response.status_code == 200 and response.content == PDF
    [(method, path, kwargs)] = sent
    assert (method, path, kwargs["params"]) == ("POST", "/app/shoppingcart/pdf", {"validate": "true"})
    assert kwargs["json"]["type"] == "AppShoppingCartPreviewPDFRequest" and kwargs["json"]["pageFormatId"] == 81
    assert post.checkouts == []
    assert _rows("select count(*) from internetmarke_purchases where status = 'BOUGHT'")[0][0] == 0


def _stamp_pdf():
    """A page like Deutsche Post's 70 x 100 mm one, with a 40 x 12 mm mark on it."""
    from PIL import Image, ImageDraw

    image = Image.new("L", (700, 1000), 255)
    ImageDraw.Draw(image).rectangle((100, 100, 499, 219), fill=0)
    out = io.BytesIO()
    image.save(out, format="PDF", resolution=254)
    return out.getvalue()


def _page_mm(pdf):
    box = PdfReader(io.BytesIO(pdf)).pages[0].mediabox
    return round(float(box.width) * 25.4 / 72), round(float(box.height) * 25.4 / 72)


def test_zoom_is_kept_and_only_reduced_when_it_would_not_fit():
    pdf = _stamp_pdf()
    assert label_paper_service.place_pdf(pdf, (100, 150), 1.0)[1] == 1.0
    assert label_paper_service.place_pdf(pdf, (100, 150), 2.0)[1] == 2.0
    # 40 mm turned along the 150 mm side fits twice; across a 62 mm paper it cannot.
    fitted, applied = label_paper_service.place_pdf(pdf, (62, 40), 2.0)
    assert applied < 1.5 and _page_mm(fitted) == (62, 40)


def test_saved_paper_settings_shape_what_is_printed(client, register, monkeypatch):
    Post(monkeypatch)
    stamp = _stamp_pdf()
    asked = []
    monkeypatch.setattr(internetmarke_service, "preview", lambda *args: asked.append(args) or stamp)
    monkeypatch.setattr(internetmarke_service, "download_label", lambda link: stamp)
    headers, order_id = _ready(client, register)

    first = client.get("/internetmarke/print-preview?paper_width_mm=100&paper_height_mm=150&zoom_percent=200",
                       headers=headers)
    assert first.status_code == 200 and first.json()["applied_percent"] == 200 and first.json()["image"]
    client.get("/internetmarke/print-preview?paper_width_mm=100&paper_height_mm=150", headers=headers)
    assert len(asked) == 1  # the sample is fetched once, not for every change

    saved = client.put("/internetmarke/print-settings", headers=headers,
                       json={"paper_width_mm": 100, "paper_height_mm": 150, "zoom_percent": 150})
    assert saved.status_code == 200
    assert client.get("/internetmarke/status", headers=headers).json()["print_settings"]["zoom_percent"] == 150

    bought = _buy(client, headers, order_id).json()
    [(printed,)] = _rows(f"select label_pdf_data from print_jobs where id = '{bought['print_job_id']}'")
    [(stored,)] = _rows("select label_pdf from internetmarke_purchases")
    assert _page_mm(bytes(printed)) == (100, 150) and bytes(stored) == stamp


def test_half_a_paper_size_is_refused(client, register, monkeypatch):
    Post(monkeypatch)
    headers, _ = _ready(client, register)
    response = client.put("/internetmarke/print-settings", headers=headers, json={"paper_width_mm": 100})
    assert response.status_code == 400


# ---- one click, automatic, and the tiers of a product ----

def _setup(client, register, monkeypatch):
    post = Post(monkeypatch)
    headers, _ = register()
    assert client.post("/internetmarke/connect", headers=headers, json=CONNECT).status_code == 200
    client.put("/internetmarke/page-format", headers=headers, json={"page_format_id": 1})
    created = _make_agent(client, headers)
    agent_idle_cache.touch(created["id"])
    post.agent = created
    return post, headers


def _order_of(client, headers, items):
    order = client.post("/orders", headers=headers,
                        json={"items": [{"product_id": p["id"], "quantity": q} for p, q in items]}).json()
    _set_recipient_address(order["id"])
    return order["id"]


def _tiers(client, headers, product, tiers):
    return client.put(f"/internetmarke/products/{product['id']}/tiers", headers=headers, json={"tiers": tiers})


def test_one_click_buys_the_stamp_for_the_ordered_quantity_and_prints(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    product = _make_product(client, headers)
    big = internetmarke_products.Product(998, "Grossbrief", 250, date(2000, 1, 1), date(2999, 1, 1))
    monkeypatch.setattr(internetmarke_products, "PRODUCTS", (PRODUCT, big))
    assert _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 999},
                                             {"min_quantity": 3, "product_code": 998}]).status_code == 200
    small_order = _order_of(client, headers, [(product, 2)])
    big_order = _order_of(client, headers, [(product, 3)])
    plans = client.get("/internetmarke/orders-plan", headers=headers).json()
    assert plans[small_order]["name"] == "Testbrief" and plans[big_order]["name"] == "Grossbrief"
    for order_id, price in ((small_order, 100), (big_order, 250)):
        response = client.post(f"/internetmarke/orders/{order_id}/print-stamp", headers=headers)
        assert response.status_code == 201, response.text
        assert response.json()["price_cents"] == price and response.json()["print_job_id"]
    assert len(post.checkouts) == 2


def test_missing_tiers_need_the_sellers_choice_also_in_a_mixed_order(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    first = _make_product(client, headers)
    _tiers(client, headers, first, [{"min_quantity": 1, "product_code": 999}])
    third = _make_product(client, headers, sku="PJ-3", title="Third")
    no_tier = _order_of(client, headers, [(third, 1)])
    assert client.post(f"/internetmarke/orders/{no_tier}/print-stamp", headers=headers).status_code == 422
    mixed = _order_of(client, headers, [(first, 1), (third, 1)])
    response = client.post(f"/internetmarke/orders/{mixed}/print-stamp", headers=headers)
    assert response.status_code == 422 and "nicht für jedes" in response.json()["detail"]
    assert post.checkouts == []


def test_tiers_by_quantity_as_the_seller_described_them(client, register, monkeypatch):
    """1-3 pieces Kompaktbrief, 4-9 Großbrief, 10 and more Maxibrief - also far above the last tier."""
    _, headers = _setup(client, register, monkeypatch)
    _letters(monkeypatch)
    product = _make_product(client, headers, stock_quantity=1000)
    assert _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 11},
                                             {"min_quantity": 4, "product_code": 21},
                                             {"min_quantity": 10, "product_code": 31}]).status_code == 200
    orders = {qty: _order_of(client, headers, [(product, qty)]) for qty in (1, 3, 4, 9, 10, 250)}
    plans = client.get("/internetmarke/orders-plan", headers=headers).json()
    assert {qty: plans[o]["name"] for qty, o in orders.items()} == {
        1: "Kompaktbrief", 3: "Kompaktbrief", 4: "Großbrief", 9: "Großbrief", 10: "Maxibrief", 250: "Maxibrief"}


def test_the_first_tier_must_start_at_one_piece(client, register, monkeypatch):
    _, headers = _setup(client, register, monkeypatch)
    product = _make_product(client, headers)
    response = _tiers(client, headers, product, [{"min_quantity": 2, "product_code": 999}])
    assert response.status_code == 400 and "1 Stück" in response.json()["detail"]


def test_a_mixed_order_gets_the_dearest_stamp_for_all_its_pieces(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    _letters(monkeypatch)
    cable = _make_product(client, headers)
    adapter = _make_product(client, headers, sku="PJ-2", title="Adapter")
    _tiers(client, headers, cable, [{"min_quantity": 1, "product_code": 11}, {"min_quantity": 4, "product_code": 21}])
    _tiers(client, headers, adapter, [{"min_quantity": 1, "product_code": 11}])
    small = _order_of(client, headers, [(cable, 1), (adapter, 1)])
    big = _order_of(client, headers, [(cable, 2), (adapter, 2)])  # 4 pieces together
    plans = client.get("/internetmarke/orders-plan", headers=headers).json()
    assert (plans[small]["name"], plans[small]["mixed"]) == ("Kompaktbrief", True)
    assert plans[big]["name"] == "Großbrief"
    response = client.post(f"/internetmarke/orders/{big}/print-stamp", headers=headers)
    assert response.status_code == 201 and response.json()["price_cents"] == 180


def test_a_mixed_order_with_weights_also_checks_the_real_total_weight(client, register, monkeypatch):
    _, headers = _setup(client, register, monkeypatch)
    _letters(monkeypatch)
    light = _make_product(client, headers)
    heavy = _make_product(client, headers, sku="PJ-2", title="Heavy")
    for product, grams in ((light, 10), (heavy, 400)):
        client.put(f"/internetmarke/products/{product['id']}/postage-weight", headers=headers,
                   json={"piece_weight_g": grams, "packaging_g": 20, "tracked": False})
    _tiers(client, headers, light, [{"min_quantity": 1, "product_code": 11}])  # its tier alone says Kompaktbrief
    order = _order_of(client, headers, [(light, 1), (heavy, 2)])  # 10 + 800 + 20 g
    plan = client.get("/internetmarke/orders-plan", headers=headers).json()[order]
    assert (plan["name"], plan["weight_g"]) == ("Maxibrief", 830)


def test_the_stamp_and_its_price_are_stored_in_the_order(client, register, monkeypatch):
    from app.database import SessionLocal
    from app.routers import internetmarke as stamps
    _, headers = _setup(client, register, monkeypatch)
    _letters(monkeypatch)
    product = _make_product(client, headers)
    _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 11}, {"min_quantity": 4, "product_code": 21}])
    order = _order_of(client, headers, [(product, 5)])
    tenant_id = _rows("SELECT tenant_id FROM orders WHERE id = '%s'" % order)[0][0]
    with SessionLocal() as db:  # what the eBay import does as soon as the order arrives
        stamps.remember_plans(db, tenant_id, [uuid.UUID(order)])
    stored = "SELECT postage_code, postage_price_cents, postage_reason FROM orders WHERE id = '%s'" % order
    assert _rows(stored)[0] == (21, 180, None)
    _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 11}])  # seller changes the tiers
    client.get("/internetmarke/orders-plan", headers=headers)
    assert _rows(stored)[0] == (11, 110, None)
    _tiers(client, headers, product, [])
    client.get("/internetmarke/orders-plan", headers=headers)
    code, cents, reason = _rows(stored)[0]
    assert code is None and cents is None and "kein Porto" in reason


def test_automatic_mode_buys_new_orders_but_not_the_ones_needing_a_choice(client, register, monkeypatch):
    from app.database import SessionLocal
    from app.routers import internetmarke as stamps
    post, headers = _setup(client, register, monkeypatch)
    product = _make_product(client, headers)
    other = _make_product(client, headers, sku="PJ-2", title="Other")
    _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 999}])
    easy, mixed = _order_of(client, headers, [(product, 1)]), _order_of(client, headers, [(product, 1), (other, 1)])
    tenant_id = _rows("SELECT tenant_id FROM orders WHERE id = '%s'" % easy)[0][0]
    with SessionLocal() as db:
        stamps.auto_print_orders(db, tenant_id, [uuid.UUID(easy)])
    assert post.checkouts == []  # still manual
    assert client.put("/internetmarke/print-mode", headers=headers, json={"mode": "auto"}).status_code == 200
    with SessionLocal() as db:
        stamps.auto_print_orders(db, tenant_id, [uuid.UUID(easy), uuid.UUID(mixed)])
        stamps.auto_print_orders(db, tenant_id, [uuid.UUID(easy)])  # twice: never pays twice
    assert len(post.checkouts) == 1
    assert [p["order_id"] for p in client.get("/internetmarke/purchases", headers=headers).json()] == [easy]


def test_tiers_accept_only_matching_stamps_and_unique_quantities(client, register, monkeypatch):
    _, headers = _setup(client, register, monkeypatch)
    product = _make_product(client, headers)
    assert _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 12345}]).status_code == 400
    assert _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 999},
                                             {"min_quantity": 1, "product_code": 999}]).status_code == 400
    assert _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 999}]).json()["tiers"]
    assert _tiers(client, headers, product, []).json()["tiers"] == []


# ---- after printing: tell eBay ----

class _Ebay:
    """Stands in for eBay."""

    def __init__(self, monkeypatch, fulfilled=True, post_code=201):
        from app.services import ebay_order_service, stamp_ship_service
        self.sent = []
        self.fulfilled = fulfilled
        self.post_code = post_code
        monkeypatch.setattr(ebay_order_service.ebay_oauth_service, "get_valid_access_token", lambda a, d: "t")
        monkeypatch.setattr(ebay_order_service.httpx, "get", lambda *a, **k: type("R", (), {
            "status_code": 200, "text": "", "json": lambda self: {"lineItems": [{"lineItemId": "L1", "quantity": 1}]}})())
        monkeypatch.setattr(ebay_order_service.httpx, "post", self.post)
        monkeypatch.setattr(stamp_ship_service, "_ebay_says_fulfilled", lambda account, order, db: self.fulfilled)

    def post(self, url, **kw):
        self.sent.append(kw["json"])
        return type("R", (), {"status_code": self.post_code, "text": "err"})()


def _printed_stamp_order(client, register, monkeypatch):
    import uuid as _uuid
    from app.database import SessionLocal
    from app.models.ebay_account import EbayAccount
    post, headers = _setup(client, register, monkeypatch)
    created = post.agent
    product = _make_product(client, headers)
    _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 999}])
    order_id = _order_of(client, headers, [(product, 1)])
    tenant_id = _rows("SELECT tenant_id FROM orders WHERE id = '%s'" % order_id)[0][0]
    with SessionLocal() as db:
        account = EbayAccount(id=_uuid.uuid4(), tenant_id=tenant_id, environment="PRODUCTION", status="CONNECTED")
        db.add(account)
        db.commit()
        db.execute(text("UPDATE orders SET external_order_ref='12-34567-89012', ebay_account_id=:a WHERE id=:o"),
                   {"a": account.id, "o": order_id})
        db.commit()
    response = client.post(f"/internetmarke/orders/{order_id}/print-stamp", headers=headers).json()
    return headers, order_id, response, created


def _status_of(order_id):
    return _rows("SELECT status FROM orders WHERE id = '%s'" % order_id)[0][0]


def test_after_printing_the_order_is_reported_to_ebay_with_the_stamp_number(client, register, monkeypatch):
    ebay = _Ebay(monkeypatch)
    headers, order_id, bought, agent = _printed_stamp_order(client, register, monkeypatch)
    assert bought["print_job_id"] and _status_of(order_id) == "ready_to_print"
    agent_headers = {"Authorization": f"Bearer {agent['api_key']}"}
    done = client.patch(f"/print-jobs/{bought['print_job_id']}/status", headers=agent_headers, json={"status": "printed"})
    assert done.status_code == 200
    assert ebay.sent[0]["trackingNumber"] == "A001" and ebay.sent[0]["shippingCarrierCode"] == "DEUTSCHE_POST"
    assert _status_of(order_id) == "shipped"


def test_a_failed_print_is_not_reported_to_ebay(client, register, monkeypatch):
    ebay = _Ebay(monkeypatch)
    headers, order_id, bought, agent = _printed_stamp_order(client, register, monkeypatch)
    agent_headers = {"Authorization": f"Bearer {agent['api_key']}"}
    client.patch(f"/print-jobs/{bought['print_job_id']}/status", headers=agent_headers, json={"status": "failed"})
    assert ebay.sent == [] and _status_of(order_id) == "ready_to_print"


def test_when_ebay_does_not_show_it_as_shipped_the_order_stays_printed(client, register, monkeypatch):
    ebay = _Ebay(monkeypatch, fulfilled=False)
    headers, order_id, bought, agent = _printed_stamp_order(client, register, monkeypatch)
    agent_headers = {"Authorization": f"Bearer {agent['api_key']}"}
    client.patch(f"/print-jobs/{bought['print_job_id']}/status", headers=agent_headers, json={"status": "printed"})
    assert len(ebay.sent) == 1 and _status_of(order_id) == "printed"


def test_when_ebay_refuses_the_order_stays_printed(client, register, monkeypatch):
    ebay = _Ebay(monkeypatch, post_code=400)
    headers, order_id, bought, agent = _printed_stamp_order(client, register, monkeypatch)
    agent_headers = {"Authorization": f"Bearer {agent['api_key']}"}
    client.patch(f"/print-jobs/{bought['print_job_id']}/status", headers=agent_headers, json={"status": "printed"})
    assert _status_of(order_id) == "printed"


def _report_error(client, headers, order_id):
    orders = client.get("/orders", headers=headers).json()
    return next(o for o in orders if o["id"] == order_id)["ebay_report_error"]


def test_a_lapsed_ebay_connection_is_shown_and_the_report_can_be_sent_again(client, register, monkeypatch):
    from app.services import ebay_order_service
    ebay = _Ebay(monkeypatch)

    def lapsed(account, db):
        raise ValueError('ebay_token_refresh_failed: {"error":"invalid_grant"}')

    monkeypatch.setattr(ebay_order_service.ebay_oauth_service, "get_valid_access_token", lapsed)
    headers, order_id, bought, agent = _printed_stamp_order(client, register, monkeypatch)
    agent_headers = {"Authorization": f"Bearer {agent['api_key']}"}
    client.patch(f"/print-jobs/{bought['print_job_id']}/status", headers=agent_headers, json={"status": "printed"})
    assert ebay.sent == [] and _status_of(order_id) == "printed"
    assert "eBay neu verbinden" in _report_error(client, headers, order_id)

    # still not connected: the retry says why and changes nothing
    again = client.post(f"/internetmarke/orders/{order_id}/report-to-ebay", headers=headers)
    assert again.status_code == 502 and "eBay neu verbinden" in again.json()["detail"]

    # connected again: the retry reports the stamp number and the warning is gone
    monkeypatch.setattr(ebay_order_service.ebay_oauth_service, "get_valid_access_token", lambda a, d: "t")
    done = client.post(f"/internetmarke/orders/{order_id}/report-to-ebay", headers=headers)
    assert done.status_code == 200 and done.json()["status"] == "shipped"
    assert ebay.sent[0]["trackingNumber"] == "A001" and _status_of(order_id) == "shipped"
    assert _report_error(client, headers, order_id) is None
    # reporting a shipped order again sends nothing
    assert client.post(f"/internetmarke/orders/{order_id}/report-to-ebay", headers=headers).status_code == 200
    assert len(ebay.sent) == 1


def test_a_refused_report_keeps_eBays_reason_for_the_seller(client, register, monkeypatch):
    _Ebay(monkeypatch, post_code=400)
    headers, order_id, bought, agent = _printed_stamp_order(client, register, monkeypatch)
    agent_headers = {"Authorization": f"Bearer {agent['api_key']}"}
    client.patch(f"/print-jobs/{bought['print_job_id']}/status", headers=agent_headers, json={"status": "printed"})
    assert _report_error(client, headers, order_id).startswith("eBay hat die Versandmeldung abgelehnt")


def test_a_report_not_shown_by_ebay_is_flagged(client, register, monkeypatch):
    _Ebay(monkeypatch, fulfilled=False)
    headers, order_id, bought, agent = _printed_stamp_order(client, register, monkeypatch)
    agent_headers = {"Authorization": f"Bearer {agent['api_key']}"}
    client.patch(f"/print-jobs/{bought['print_job_id']}/status", headers=agent_headers, json={"status": "printed"})
    assert "nicht als versendet" in _report_error(client, headers, order_id)


def test_only_printed_orders_of_the_seller_can_be_reported(client, register, monkeypatch):
    ebay = _Ebay(monkeypatch)
    headers, order_id, bought, agent = _printed_stamp_order(client, register, monkeypatch)
    # bought, not printed yet
    assert client.post(f"/internetmarke/orders/{order_id}/report-to-ebay", headers=headers).status_code == 400
    other, _ = register()
    assert client.post(f"/internetmarke/orders/{order_id}/report-to-ebay", headers=other).status_code == 404
    assert ebay.sent == []


def test_a_reconnected_account_for_the_same_ebay_user_is_used(client, register, monkeypatch):
    import uuid as _uuid
    from app.database import SessionLocal
    from app.models.ebay_account import EbayAccount
    from app.services import stamp_ship_service
    ebay = _Ebay(monkeypatch)
    used = []
    monkeypatch.setattr(stamp_ship_service.ebay_order_service, "mark_order_shipped",
                        lambda account, order, number, carrier, db: used.append(account.id) or setattr(order, "status", "shipped"))
    headers, order_id, bought, agent = _printed_stamp_order(client, register, monkeypatch)
    with SessionLocal() as db:
        old_id, tenant_id = db.execute(text("SELECT ebay_account_id, tenant_id FROM orders WHERE id=:o"), {"o": order_id}).one()
        db.execute(text("UPDATE ebay_accounts SET status='ERROR', ebay_user_id='lamar' WHERE id=:a"), {"a": old_id})
        fresh = EbayAccount(id=_uuid.uuid4(), tenant_id=tenant_id, environment="PRODUCTION", status="CONNECTED",
                            ebay_user_id="lamar")
        db.add(fresh)
        db.commit()
        fresh_id = fresh.id
    assert stamp_ship_service.ship_printed_order(order_id) == "shipped"
    assert used == [fresh_id]


def test_without_the_stamp_number_option_ebay_is_told_only_that_it_shipped(client, register, monkeypatch):
    ebay = _Ebay(monkeypatch)
    headers, order_id, bought, agent = _printed_stamp_order(client, register, monkeypatch)
    r = client.put("/internetmarke/send-stamp-number", headers=headers, json={"send": False})
    assert r.status_code == 200 and client.get("/internetmarke/status", headers=headers).json()["send_stamp_number"] is False
    agent_headers = {"Authorization": f"Bearer {agent['api_key']}"}
    client.patch(f"/print-jobs/{bought['print_job_id']}/status", headers=agent_headers, json={"status": "printed"})
    assert "trackingNumber" not in ebay.sent[0] and "shippingCarrierCode" not in ebay.sent[0]
    assert "shippedDate" in ebay.sent[0] and _status_of(order_id) == "shipped"


def test_a_stamp_with_a_real_tracking_number_sends_that_number_even_without_the_stamp_number_option(client, register, monkeypatch):
    ebay = _Ebay(monkeypatch)
    monkeypatch.setattr(Post, "checkout", lambda self, *a: internetmarke_service.Checkout(
        "https://internetmarke.deutschepost.de/x.pdf", "A001", "RT123456789DE", 9_900))
    headers, order_id, bought, agent = _printed_stamp_order(client, register, monkeypatch)
    client.put("/internetmarke/send-stamp-number", headers=headers, json={"send": False})
    agent_headers = {"Authorization": f"Bearer {agent['api_key']}"}
    client.patch(f"/print-jobs/{bought['print_job_id']}/status", headers=agent_headers, json={"status": "printed"})
    assert ebay.sent[0]["trackingNumber"] == "RT123456789DE" and ebay.sent[0]["shippingCarrierCode"] == "DEUTSCHE_POST"


def test_the_stamp_chosen_next_to_the_order_is_bought_instead_of_the_tier(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    product = _make_product(client, headers)
    big = internetmarke_products.Product(998, "Grossbrief", 250, date(2000, 1, 1), date(2999, 1, 1))
    monkeypatch.setattr(internetmarke_products, "PRODUCTS", (PRODUCT, big))
    _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 999}])
    order_id = _order_of(client, headers, [(product, 1)])
    plan = client.get("/internetmarke/orders-plan", headers=headers).json()[order_id]
    assert plan["code"] == 999 and plan["price_cents"] == 100
    # a price the seller did not see is refused, nothing is bought
    stale = client.post(f"/internetmarke/orders/{order_id}/print-stamp", headers=headers,
                        json={"product_code": 998, "price_cents": 200})
    assert stale.status_code == 409 and post.checkouts == []
    response = client.post(f"/internetmarke/orders/{order_id}/print-stamp", headers=headers,
                           json={"product_code": 998, "price_cents": 250})
    assert response.status_code == 201, response.text
    assert response.json()["price_cents"] == 250 and response.json()["print_job_id"]
    assert len(post.checkouts) == 1


def test_a_chosen_stamp_works_without_tiers_but_must_fit_the_country(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    abroad = internetmarke_products.Product(997, "Brief International", 180, date(2000, 1, 1), date(2999, 1, 1),
                                            international=True)
    monkeypatch.setattr(internetmarke_products, "PRODUCTS", (PRODUCT, abroad))
    first = _make_product(client, headers)
    second = _make_product(client, headers, sku="PJ-2", title="Second")
    mixed = _order_of(client, headers, [(first, 1), (second, 1)])
    wrong = client.post(f"/internetmarke/orders/{mixed}/print-stamp", headers=headers,
                        json={"product_code": 997, "price_cents": 180})
    assert wrong.status_code == 400 and post.checkouts == []
    response = client.post(f"/internetmarke/orders/{mixed}/print-stamp", headers=headers,
                           json={"product_code": 999, "price_cents": 100})
    assert response.status_code == 201, response.text


# ---- stamp by weight ----

def _letters(monkeypatch):
    """A small price list with the letter formats the weight rule chooses from."""
    def letter(code, name, cents, max_g, height, tracking=False):
        return internetmarke_products.Product(code, name, cents, date(2000, 1, 1), date(2999, 1, 1), tracking=tracking,
                                              max_weight_g=max_g, max_height_mm=height)
    monkeypatch.setattr(internetmarke_products, "PRODUCTS", (
        letter(11, "Kompaktbrief", 110, 50, 10), letter(21, "Großbrief", 180, 500, 20),
        letter(31, "Maxibrief", 290, 1000, 50),
        letter(1012, "Kompaktbrief Integral + EINSCHREIBEN EINWURF", 345, 50, 10, True)))

def test_weight_picks_the_cheapest_stamp_that_fits(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    _letters(monkeypatch)
    product = _make_product(client, headers)
    put = client.put(f"/internetmarke/products/{product['id']}/postage-weight", headers=headers,
                     json={"piece_weight_g": 40, "packaging_g": 10, "tracked": False})
    assert put.status_code == 200
    assert client.get(f"/internetmarke/products/{product['id']}/postage-weight", headers=headers).json() == {
        "piece_weight_g": 40, "packaging_g": 10, "tracked": False}
    one, two = (_order_of(client, headers, [(product, n)]) for n in (1, 2))
    plans = client.get("/internetmarke/orders-plan", headers=headers).json()
    assert (plans[one]["name"], plans[one]["weight_g"]) == ("Kompaktbrief", 50)
    assert (plans[two]["name"], plans[two]["weight_g"]) == ("Großbrief", 90)
    client.put(f"/internetmarke/products/{product['id']}/postage-weight", headers=headers,
               json={"piece_weight_g": 300, "packaging_g": 10, "tracked": False})
    plans = client.get("/internetmarke/orders-plan", headers=headers).json()
    assert (plans[two]["name"], plans[two]["weight_g"]) == ("Maxibrief", 610)


def test_weight_with_tracking_picks_an_einschreiben(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    _letters(monkeypatch)
    product = _make_product(client, headers)
    client.put(f"/internetmarke/products/{product['id']}/postage-weight", headers=headers,
               json={"piece_weight_g": 40, "packaging_g": 10, "tracked": True})
    order = _order_of(client, headers, [(product, 1)])
    plan = client.get("/internetmarke/orders-plan", headers=headers).json()[order]
    assert "EINSCHREIBEN EINWURF" in plan["name"] and plan["name"].startswith("Kompaktbrief")


def test_own_tiers_win_over_the_weight(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    product = _make_product(client, headers)
    client.put(f"/internetmarke/products/{product['id']}/postage-weight", headers=headers,
               json={"piece_weight_g": 40, "packaging_g": 10, "tracked": False})
    _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 999}])
    order = _order_of(client, headers, [(product, 1)])
    assert client.get("/internetmarke/orders-plan", headers=headers).json()[order]["name"] == "Testbrief"


def test_too_heavy_for_any_stamp_needs_the_sellers_choice(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    product = _make_product(client, headers)
    client.put(f"/internetmarke/products/{product['id']}/postage-weight", headers=headers,
               json={"piece_weight_g": 1500, "packaging_g": 100, "tracked": False})
    order = _order_of(client, headers, [(product, 2)])
    assert client.post(f"/internetmarke/orders/{order}/print-stamp", headers=headers).status_code == 422
    assert post.checkouts == []


# ---- the seller's usual stamp ----

def test_the_default_stamp_applies_only_where_the_product_has_nothing_of_its_own(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    _letters(monkeypatch)
    product = _make_product(client, headers)
    order = _order_of(client, headers, [(product, 1)])
    assert client.get("/internetmarke/orders-plan", headers=headers).json()[order]["ok"] is False
    saved = client.put("/internetmarke/default-postage", headers=headers, json={"product_code": 11})
    assert saved.status_code == 200
    assert client.get("/internetmarke/status", headers=headers).json()["default_product_code"] == 11
    plan = client.get("/internetmarke/orders-plan", headers=headers).json()[order]
    assert (plan["name"], plan["is_default"]) == ("Kompaktbrief", True)
    client.put(f"/internetmarke/products/{product['id']}/postage-weight", headers=headers,
               json={"piece_weight_g": 100, "packaging_g": 10, "tracked": False})
    plan = client.get("/internetmarke/orders-plan", headers=headers).json()[order]
    assert (plan["name"], plan["is_default"]) == ("Großbrief", False)


def test_the_default_stamp_is_bought_unattended_in_automatic_mode(client, register, monkeypatch):
    # Automatic mode plus a usual stamp the seller chose is a decided plan:
    # bought by itself instead of waiting silently for a click (2026-12-29).
    from app.database import SessionLocal
    from app.routers import internetmarke as stamps
    post, headers = _setup(client, register, monkeypatch)
    _letters(monkeypatch)
    product = _make_product(client, headers)
    order = _order_of(client, headers, [(product, 1)])
    client.put("/internetmarke/default-postage", headers=headers, json={"product_code": 11})
    assert client.put("/internetmarke/print-mode", headers=headers, json={"mode": "auto"}).status_code == 200
    tenant_id = _rows("SELECT tenant_id FROM orders WHERE id = '%s'" % order)[0][0]
    with SessionLocal() as db:
        stamps.auto_print_orders(db, tenant_id, [uuid.UUID(order)])
    assert len(post.checkouts) == 1


def test_an_unknown_default_stamp_is_refused(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    _letters(monkeypatch)
    assert client.put("/internetmarke/default-postage", headers=headers, json={"product_code": 5}).status_code == 400


# ---- stamps bought automatically while the print program was off ----

def _auto_setup(client, register, monkeypatch, orders=1):
    from app.database import SessionLocal
    from app.routers import internetmarke as stamps
    post, headers = _setup(client, register, monkeypatch)
    product = _make_product(client, headers)
    _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 999}])
    assert client.put("/internetmarke/print-mode", headers=headers, json={"mode": "auto"}).status_code == 200
    order_ids = [_order_of(client, headers, [(product, 1)]) for _ in range(orders)]
    tenant_id = _rows("SELECT tenant_id FROM orders WHERE id = '%s'" % order_ids[0])[0][0]
    agent_idle_cache._polled[post.agent["id"]] = time.monotonic() - 600  # laptop off
    with SessionLocal() as db:
        stamps.auto_print_orders(db, tenant_id, [uuid.UUID(o) for o in order_ids])
    return post, headers, order_ids


def _poll(client, agent):
    return client.get(f"/print-agents/{agent['id']}/next-job",
                      headers={"Authorization": f"Bearer {agent['api_key']}"})


def _jobs():
    return _rows("SELECT order_id, label_pdf_data, status FROM print_jobs ORDER BY created_at")


def test_a_stamp_bought_while_the_program_was_off_prints_when_it_comes_back(client, register, monkeypatch):
    post, headers, (order_id,) = _auto_setup(client, register, monkeypatch)
    assert len(post.checkouts) == 1 and _jobs() == []
    assert _rows("SELECT awaiting_print_since IS NOT NULL FROM internetmarke_purchases")[0][0] is True
    job = _poll(client, post.agent)  # the program starts again
    assert job.status_code == 200, job.text
    assert [str(row[0]) for row in _jobs()] == [order_id] and _status_of(order_id) == "ready_to_print"
    assert _poll(client, post.agent).status_code == 204  # printed once, never twice
    assert len(_jobs()) == 1 and len(post.checkouts) == 1  # nothing bought again
    assert _rows("SELECT awaiting_print_since FROM internetmarke_purchases")[0][0] is None


def test_each_waiting_stamp_goes_with_its_own_order_oldest_first(client, register, monkeypatch):
    post, headers, order_ids = _auto_setup(client, register, monkeypatch, orders=3)
    labels = {}
    for number, (purchase_id, order_id) in enumerate(_rows(
            "SELECT id, order_id FROM internetmarke_purchases ORDER BY created_at")):
        labels[str(order_id)] = b"%PDF-1.4 stamp for order " + str(number).encode()
        with engine.begin() as conn:
            conn.execute(text("UPDATE internetmarke_purchases SET label_pdf = :pdf, created_at = now() - :age * interval '1 minute' "
                              "WHERE id = :id"), {"pdf": labels[str(order_id)], "age": 10 - number, "id": purchase_id})
    sent = [_poll(client, post.agent).json()["id"] for _ in order_ids]
    assert len(set(sent)) == 3 and _poll(client, post.agent).status_code == 204
    jobs = _jobs()
    assert [str(order) for order, _, _ in jobs] == [str(o) for o, in _rows(
        "SELECT order_id FROM internetmarke_purchases ORDER BY created_at")]
    for order, label, _ in jobs:
        assert bytes(label) == labels[str(order)]  # the label of exactly this order's stamp


def test_a_manual_purchase_with_the_program_off_is_not_printed_later(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    product = _make_product(client, headers)
    _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 999}])
    order_id = _order_of(client, headers, [(product, 1)])
    agent_idle_cache._polled[post.agent["id"]] = time.monotonic() - 600
    bought = client.post(f"/internetmarke/orders/{order_id}/print-stamp", headers=headers).json()
    assert bought["print_job_id"] is None and "läuft nicht" in bought["message"]  # the seller got the PDF
    assert _poll(client, post.agent).status_code == 204 and _jobs() == []


@pytest.mark.parametrize("change", [
    "UPDATE orders SET status = 'shipped'",
    "UPDATE orders SET status = 'canceled'",
    "UPDATE orders SET ebay_payment_status = 'FULLY_REFUNDED'",
    "UPDATE internetmarke_purchases SET awaiting_print_since = now() - interval '49 hours'",
])
def test_a_waiting_stamp_is_not_printed_when_the_order_moved_on_or_it_is_old(client, register, monkeypatch, change):
    post, headers, (order_id,) = _auto_setup(client, register, monkeypatch)
    with engine.begin() as conn:
        conn.execute(text(change))
    assert _poll(client, post.agent).status_code == 204 and _jobs() == []
    assert _rows("SELECT awaiting_print_since FROM internetmarke_purchases")[0][0] is None


def test_printing_it_with_the_button_first_means_it_is_not_printed_again(client, register, monkeypatch):
    post, headers, (order_id,) = _auto_setup(client, register, monkeypatch)
    agent_idle_cache.touch(post.agent["id"])  # program running again, the seller presses the button
    purchase_id = client.get("/internetmarke/purchases", headers=headers).json()[0]["id"]
    assert client.post(f"/internetmarke/purchases/{purchase_id}/print", headers=headers).status_code == 200
    assert _poll(client, post.agent).status_code == 200  # the button's job
    assert _poll(client, post.agent).status_code == 204 and len(_jobs()) == 1


def test_a_kept_stamp_given_to_a_new_order_is_reported_without_its_old_number(client, register, monkeypatch):
    """eBay accepts a number once; a kept stamp's number was already sent for the order it was bought for."""
    ebay = _Ebay(monkeypatch)
    headers, order_id, bought, agent = _printed_stamp_order(client, register, monkeypatch)
    from app.database import SessionLocal
    with SessionLocal() as db:
        db.execute(text("UPDATE internetmarke_purchases SET reassigned_at = now() WHERE order_id = :o"), {"o": order_id})
        db.commit()
    agent_headers = {"Authorization": f"Bearer {agent['api_key']}"}
    client.patch(f"/print-jobs/{bought['print_job_id']}/status", headers=agent_headers, json={"status": "printed"})
    assert len(ebay.sent) == 1
    assert "trackingNumber" not in ebay.sent[0] and "shippingCarrierCode" not in ebay.sent[0]
    assert _status_of(order_id) == "shipped" and _report_error(client, headers, order_id) is None


def test_a_number_ebay_already_knows_is_reported_again_without_it(client, register, monkeypatch):
    ebay = _Ebay(monkeypatch)
    answers = [(400, '{"errors":[{"errorId":32320,"domain":"API_FULFILLMENT","category":"REQUEST",'
                     '"message":"Tracking number already used. However the fulfillment has been marked as shipped."}]}'),
               (201, "")]

    def post(url, **kw):
        ebay.sent.append(kw["json"])
        code, body = answers.pop(0)
        return type("R", (), {"status_code": code, "text": body})()

    from app.services import ebay_order_service
    monkeypatch.setattr(ebay_order_service.httpx, "post", post)
    headers, order_id, bought, agent = _printed_stamp_order(client, register, monkeypatch)
    agent_headers = {"Authorization": f"Bearer {agent['api_key']}"}
    client.patch(f"/print-jobs/{bought['print_job_id']}/status", headers=agent_headers, json={"status": "printed"})
    assert ebay.sent[0]["trackingNumber"] == "A001"
    assert len(ebay.sent) == 2 and "trackingNumber" not in ebay.sent[1]
    assert _status_of(order_id) == "shipped" and _report_error(client, headers, order_id) is None


def test_other_refusals_are_not_retried_without_the_number(client, register, monkeypatch):
    ebay = _Ebay(monkeypatch, post_code=400)
    headers, order_id, bought, agent = _printed_stamp_order(client, register, monkeypatch)
    agent_headers = {"Authorization": f"Bearer {agent['api_key']}"}
    client.patch(f"/print-jobs/{bought['print_job_id']}/status", headers=agent_headers, json={"status": "printed"})
    assert len(ebay.sent) == 1 and _status_of(order_id) == "printed"
