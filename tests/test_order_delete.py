"""An order the seller typed in (e.g. to try the app) can be removed; imported sales cannot."""
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from app.database import SessionLocal
from app.models.order import Order
from app.models.product import Product
from app.models.sales_invoice import SalesInvoice


def _order(client, headers, quantity=2):
    pid = client.post("/products", headers=headers, json={
        "sku": "D1", "title": "D1", "selling_price": 3, "purchase_price": 1, "stock_quantity": 10}).json()["id"]
    order = client.post("/orders", headers=headers, json={"items": [{"product_id": pid, "quantity": quantity}]}).json()
    return order, pid


def _stock(pid):
    with SessionLocal() as db:
        return db.get(Product, uuid.UUID(pid)).stock_quantity


def test_own_order_is_deleted_and_stock_comes_back(client, register):
    headers, _ = register()
    order, pid = _order(client, headers)
    assert order["can_delete"] is True and _stock(pid) == 8
    assert client.delete(f"/orders/{order['id']}", headers=headers).status_code == 200
    assert client.get("/orders", headers=headers).json() == [] and _stock(pid) == 10
    assert client.delete(f"/orders/{order['id']}", headers=headers).status_code == 404
    assert _stock(pid) == 10


def test_stock_already_returned_is_not_added_twice(client, register):
    headers, _ = register()
    order, pid = _order(client, headers)
    client.patch(f"/orders/{order['id']}/refund", headers=headers, json={"item_returned_to_stock": True})
    assert _stock(pid) == 10
    assert client.delete(f"/orders/{order['id']}", headers=headers).status_code == 200
    assert _stock(pid) == 10


# recipient_name is deliberately NOT in this list any more: a full manual
# order carries the customer's address too and must stay deletable
# (see tests/test_manual_order.py). Imported orders always carry at
# least one of the markers below.
@pytest.mark.parametrize("field, value", [
    ("buyer_username", "someone"), ("ordered_at", datetime(2026, 11, 1, tzinfo=timezone.utc)),
    ("ebay_buyer_total", Decimal("6.00")), ("ebay_payment_status", "PAID"),
])
def test_imported_order_stays(client, register, field, value):
    headers, _ = register()
    order, pid = _order(client, headers)
    with SessionLocal() as db:
        setattr(db.get(Order, uuid.UUID(order["id"])), field, value)
        db.commit()
    assert client.get("/orders", headers=headers).json()[0]["can_delete"] is False
    assert client.delete(f"/orders/{order['id']}", headers=headers).status_code == 400
    assert len(client.get("/orders", headers=headers).json()) == 1 and _stock(pid) == 8


def test_other_sellers_cannot_delete_it(client, register):
    headers, _ = register()
    order, pid = _order(client, headers)
    other, _ = register(email="other@example.com")
    assert client.delete(f"/orders/{order['id']}", headers=other).status_code == 404
    assert _stock(pid) == 8


def test_order_with_an_open_invoice_stays_until_it_is_cancelled(client, register):
    headers, _ = register()
    order, pid = _order(client, headers)
    order_id = uuid.UUID(order["id"])

    def add_document(number, kind, amount, cancels_id=None):
        with SessionLocal() as db:
            document = SalesInvoice(
                tenant_id=db.get(Order, order_id).tenant_id, order_id=order_id, number=number, kind=kind,
                cancels_id=cancels_id, issue_date=date(2026, 11, 29), gross_amount=Decimal(amount),
                data="{}", pdf=b"x")
            db.add(document)
            db.commit()
            return document.id

    invoice_id = add_document("R-1", "invoice", "6")
    assert client.delete(f"/orders/{order['id']}", headers=headers).status_code == 409
    add_document("R-2", "storno", "-6", invoice_id)
    assert client.delete(f"/orders/{order['id']}", headers=headers).status_code == 200
    with SessionLocal() as db:
        assert db.query(SalesInvoice).count() == 2  # the issued documents are kept
