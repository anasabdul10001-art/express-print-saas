"""Ersatzteil aus dem Nachrichten-Menü: same stamp as the previous ticket,
bought once, printed to the same address, recorded as a replacement."""

import time
import uuid
from pathlib import Path

from app.database import SessionLocal
from app.models.internetmarke import InternetmarkePurchase
from app.models.order import Order
from app.models.print_agent import PrintAgent
from app.models.print_job import PrintJob
from app.models.product import Product
from app.models.replacement import ReplacementShipment
from app.routers.ebay_chat import _match_order
from app.routers.internetmarke import queue_waiting_stamps
from app.services import agent_idle_cache, internetmarke_service
from tests.test_internetmarke import Post, _buy, _ready


def _shipped_order(client, headers, order_id):
    """Buy the order's own stamp, then mark it shipped like the real case."""
    assert _buy(client, headers, order_id).status_code == 201
    with SessionLocal() as db:
        order = db.get(Order, uuid.UUID(order_id))
        order.status = "shipped"
        db.commit()
    listed = client.get("/orders", headers=headers).json()[0]
    return listed["items"][0]["id"], listed


def _send(client, headers, order_id, item_id, **overrides):
    payload = {"reason": "DEFECTIVE_ITEM", "note": "Ersatzteil aus Nachrichten",
               "items": [{"order_item_id": item_id, "quantity": 1}],
               "postage_cost": "0.00", "idempotency_key": "chat-test-key-0001",
               "product_code": 999, "price_cents": 100}
    payload.update(overrides)
    return client.post(f"/orders/{order_id}/replacement-send", headers=headers, json=payload)


def _stock():
    with SessionLocal() as db:
        return db.query(Product).one().stock_quantity


def test_preview_shows_same_stamp_and_send_buys_prints_and_records_once(client, register, monkeypatch):
    post = Post(monkeypatch)
    headers, order_id = _ready(client, register)
    item_id, before = _shipped_order(client, headers, order_id)
    stock_before = _stock()

    preview = client.get(f"/orders/{order_id}/replacement-send", headers=headers)
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["ok"] is True
    assert body["stamp"] == {"product_code": 999, "name": "Testbrief",
                             "price_cents": 100, "previous_price_cents": 100}
    assert body["items"][0]["order_item_id"] == item_id
    assert len(post.checkouts) == 1  # preview buys nothing

    sent = _send(client, headers, order_id, item_id)
    assert sent.status_code == 201, sent.text
    result = sent.json()
    assert result["status"] == "BOUGHT" and result["print_job_id"]
    assert result["replacement_id"] == result["replacement"]["id"]
    assert len(post.checkouts) == 2
    # Same product and price as the previous ticket, same receiver address.
    checkout = post.checkouts[1]
    assert checkout[2] == 999 and checkout[3] == 100
    assert checkout[6]["name"] == "Max Mustermann" and checkout[6]["postalCode"] == "10115"

    with SessionLocal() as db:
        order = db.get(Order, uuid.UUID(order_id))
        assert order.status == "shipped"  # never moved back to ready_to_print
        purchases = db.query(InternetmarkePurchase).order_by(
            InternetmarkePurchase.created_at).all()
        assert len(purchases) == 2
        assert purchases[0].replacement_id is None
        assert str(purchases[1].replacement_id) == result["replacement"]["id"]
        assert db.query(ReplacementShipment).count() == 1
        assert db.query(PrintJob).count() == 2  # original label + replacement label
    assert _stock() == stock_before - 1

    after = client.get("/orders", headers=headers).json()[0]
    # Goods cost of the piece again plus the new stamp count against profit;
    # revenue does not grow.
    assert float(after["total_amount"]) == float(before["total_amount"])
    assert float(before["total_profit"]) - float(after["total_profit"]) == 11.00

    # Retry with the same key: same replacement, its stamp is reused and
    # printed again - never bought or stocked out a second time.
    again = _send(client, headers, order_id, item_id)
    assert again.status_code == 201, again.text
    assert again.json()["replacement"]["id"] == result["replacement"]["id"]
    assert len(post.checkouts) == 2
    assert _stock() == stock_before - 1
    with SessionLocal() as db:
        assert db.query(ReplacementShipment).count() == 1
        assert db.query(InternetmarkePurchase).count() == 2


def test_without_previous_ticket_nothing_is_guessed_or_bought(client, register, monkeypatch):
    post = Post(monkeypatch)
    headers, order_id = _ready(client, register)
    item_id = client.get("/orders", headers=headers).json()[0]["items"][0]["id"]

    preview = client.get(f"/orders/{order_id}/replacement-send", headers=headers).json()
    assert preview["ok"] is False and "kein vorheriges Ticket" in preview["reason"]
    assert _send(client, headers, order_id, item_id).status_code == 400
    assert post.checkouts == []
    with SessionLocal() as db:
        assert db.query(ReplacementShipment).count() == 0


def test_low_balance_records_nothing_and_retry_after_topup_works(client, register, monkeypatch):
    post = Post(monkeypatch)
    headers, order_id = _ready(client, register)
    item_id, _before = _shipped_order(client, headers, order_id)
    stock_before = _stock()

    post.wallet = 50  # less than the 1,00 € stamp
    refused = _send(client, headers, order_id, item_id)
    assert refused.status_code == 502
    assert "nichts eingetragen" in refused.json()["detail"]
    assert len(post.checkouts) == 1
    assert _stock() == stock_before
    with SessionLocal() as db:
        assert db.query(ReplacementShipment).count() == 0

    post.wallet = 10_000
    assert _send(client, headers, order_id, item_id).status_code == 201
    assert len(post.checkouts) == 2


def test_wrong_stamp_or_price_is_refused_before_recording(client, register, monkeypatch):
    post = Post(monkeypatch)
    headers, order_id = _ready(client, register)
    item_id, _before = _shipped_order(client, headers, order_id)
    assert _send(client, headers, order_id, item_id, price_cents=99).status_code == 409
    assert _send(client, headers, order_id, item_id, product_code=1).status_code == 409
    assert len(post.checkouts) == 1
    with SessionLocal() as db:
        assert db.query(ReplacementShipment).count() == 0


def test_offline_agent_prints_the_bought_replacement_stamp_when_it_returns(client, register, monkeypatch):
    Post(monkeypatch)
    headers, order_id = _ready(client, register, agent="not running")
    # Past the restart grace period: the program really is not running.
    agent_id = client.get("/print-agents", headers=headers).json()[0]["id"]
    agent_idle_cache._polled[agent_id] = time.monotonic() - 600
    item_id, _before = _shipped_order(client, headers, order_id)

    sent = _send(client, headers, order_id, item_id)
    assert sent.status_code == 201, sent.text
    assert sent.json()["print_job_id"] is None
    assert "Druckprogramm läuft nicht" in sent.json()["message"]
    with SessionLocal() as db:
        purchase = (db.query(InternetmarkePurchase)
                    .filter(InternetmarkePurchase.replacement_id.isnot(None)).one())
        assert purchase.awaiting_print_since is not None
        agent = db.query(PrintAgent).one()
        assert queue_waiting_stamps(db, agent) == 1
        assert db.query(PrintJob).count() == 1  # only the replacement job
        assert db.get(Order, uuid.UUID(order_id)).status == "shipped"


def test_unclear_checkout_never_buys_twice_on_retry(client, register, monkeypatch):
    post = Post(monkeypatch)
    headers, order_id = _ready(client, register)
    item_id, _before = _shipped_order(client, headers, order_id)
    stock_before = _stock()

    post.checkout_error = internetmarke_service.InternetmarkeOutcomeUnknown("Abbruch.")
    assert _send(client, headers, order_id, item_id).status_code == 502
    post.checkout_error = None
    retry = _send(client, headers, order_id, item_id)
    assert retry.status_code == 409
    assert "nicht erneut kaufen" in retry.json()["detail"]
    assert len(post.checkouts) == 2  # original + the unclear one, no third
    assert _stock() == stock_before - 1  # recorded once, not twice
    with SessionLocal() as db:
        assert db.query(ReplacementShipment).count() == 1


def test_chat_order_carries_its_id_for_the_menu():
    order = {"id": "order-1", "ref": "20-15570-62626", "ordered_at": None,
             "status": "shipped", "packed": True, "tracking_number": None,
             "buyer": "buyer1", "account_id": "acc-1", "item_ids": set(),
             "items": [], "shipping_address": {}}
    found = _match_order({"partner": "buyer1", "account_id": "acc-1", "item_id": None}, [order])
    assert found["id"] == "order-1"


def test_menu_item_and_confirmation_dialog_are_in_the_page():
    page = (Path(__file__).resolve().parents[1] / "frontend/app/ebay-tools.html").read_text(encoding="utf-8")
    assert "Ersatzteil senden" in page
    assert "sendReplacementFromChat" in page
    assert "Keine Bestellung zu diesem Gespräch gefunden" in page
    # The executing click goes through the in-page Sind-Sie-sicher dialog.
    assert 'askConfirm(' in page and '"Ersatzteil senden")' in page
    # "Stück" belongs to the quantity field, not the product name: the item
    # line ends with name + Regal, the quantity carries its own label.
    assert "– Stück" not in page
    assert '<div class="nd-confirm-item">${esc(it.title)}' in page
    assert "<label>Stückzahl" in page
