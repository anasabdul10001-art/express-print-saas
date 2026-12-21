"""Replacement shipments (Ersatzlieferung): same order, no new revenue, only cost.

The reason codes are eBay's ReasonForRefundEnum - exactly the list eBay
shows when refunding, nothing invented.
"""
import uuid
from decimal import Decimal

from app.database import SessionLocal
from app.models.order import Order, OrderItem
from app.models.product import Product
from app.models.replacement import REPLACEMENT_REASONS, ReplacementShipment
from app.models.stock_movement import StockMovement
from app.services import euer_service, order_money


def _order(client, headers, stock=10, quantity=1, unit_cost_parts=(1, 0.5, 0.5), selling=5, sku="E1"):
    pid = client.post("/products", headers=headers, json={
        "sku": sku, "title": "Adapter", "purchase_price": unit_cost_parts[0],
        "supplier_shipping_cost": unit_cost_parts[1], "packaging_cost": unit_cost_parts[2],
        "selling_price": selling, "stock_quantity": stock}).json()["id"]
    r = client.post("/orders", headers=headers,
                    json={"external_order_ref": "25-1", "items": [{"product_id": pid, "quantity": quantity}]})
    assert r.status_code in (200, 201), r.text
    order = r.json()
    return pid, order["id"], order["items"][0]["id"]


def _replace(client, headers, oid, item_id, **overrides):
    payload = {"reason": "ITEM_NOT_RECEIVED", "note": "Umschlag leer angekommen",
               "items": [{"order_item_id": item_id, "quantity": 1}], "postage_cost": "1.10"}
    payload.update(overrides)
    return client.post(f"/orders/{oid}/replacements", headers=headers, json=payload)


def _totals(client, headers):
    return client.get("/accounting/summary", headers=headers,
                      params={"start": "2020-01-01", "end": "2029-12-31"}).json()


def test_replacement_costs_stock_and_profit_without_new_revenue(client, register):
    headers, _ = register()
    pid, oid, item_id = _order(client, headers)
    before = client.get("/orders", headers=headers).json()[0]
    assert float(before["total_profit"]) == 3 and float(before["total_amount"]) == 5

    r = _replace(client, headers, oid, item_id, idempotency_key="test-key-0001")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["reason"] == "ITEM_NOT_RECEIVED" and body["note"] == "Umschlag leer angekommen"
    # goods snapshot 1 + 0.50 + 0.50 = 2, plus 1.10 external postage
    assert float(body["goods_cost"]) == 2 and float(body["postage_cost"]) == 1.10
    assert float(body["total_cost"]) == 3.10 and body["cost_missing"] is False
    assert body["items"][0]["product_title"] == "Adapter"

    order = client.get("/orders", headers=headers).json()[0]
    # Revenue stays 5 (paid once); profit 5 - 2 original goods - 3.10 replacement.
    assert float(order["total_amount"]) == 5
    assert float(order["total_profit"]) == -0.10
    assert float(order["replacement_cost"]) == 3.10
    assert len(order["replacements"]) == 1

    product = client.get("/products", headers=headers).json()[0]
    assert product["stock_quantity"] == 8  # one sold, one sent again
    assert product["sold_quantity"] == 1  # a replacement is not a sale
    assert product["replacement_quantity"] == 1 and float(product["replacement_cost"]) == 2

    with SessionLocal() as db:
        moves = db.query(StockMovement).filter(StockMovement.reason == "replacement").all()
        assert len(moves) == 1 and moves[0].quantity_change == -1
        assert moves[0].reference == "Ersatzlieferung 25-1"

    summary = _totals(client, headers)
    t = summary["totals"]
    assert float(t["revenue"]) == 5 and float(t["goods_cost"]) == 4
    assert float(t["shipping_labels"]) == 1.10 and float(t["replacement_cost"]) == 3.10
    assert float(t["net_profit"]) == -0.10
    assert summary["replacements_by_reason"] == [{
        "reason": "ITEM_NOT_RECEIVED", "count": 1, "goods_cost": "2.00",
        "postage_cost": "1.10", "total_cost": "3.10"}]


def test_double_submit_with_same_key_sends_once(client, register):
    headers, _ = register()
    pid, oid, item_id = _order(client, headers)
    first = _replace(client, headers, oid, item_id, idempotency_key="same-key-1234")
    second = _replace(client, headers, oid, item_id, idempotency_key="same-key-1234")
    assert first.status_code == second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    with SessionLocal() as db:
        assert db.query(ReplacementShipment).count() == 1
        assert db.query(Product).one().stock_quantity == 8


def test_reason_must_be_an_ebay_refund_reason(client, register):
    headers, _ = register()
    _, oid, item_id = _order(client, headers, stock=30)
    assert len(REPLACEMENT_REASONS) == 12
    for code in REPLACEMENT_REASONS:
        r = _replace(client, headers, oid, item_id, reason=code, postage_cost="0")
        assert r.status_code == 201, (code, r.text)
    bad = _replace(client, headers, oid, item_id, reason="EMPTY_ENVELOPE")
    assert bad.status_code == 422


def test_validation_stock_and_order_state(client, register):
    headers, _ = register()
    # stock 1, sold 1 -> nothing left for a replacement
    _, oid, item_id = _order(client, headers, stock=1)
    r = _replace(client, headers, oid, item_id)
    assert r.status_code == 400 and "Lagerbestand" in r.json()["detail"]

    _, oid2, item2 = _order(client, headers, stock=5, quantity=2, sku="E2")
    too_many = _replace(client, headers, oid2, item2,
                        items=[{"order_item_id": item2, "quantity": 3}])
    assert too_many.status_code == 422
    foreign_item = _replace(client, headers, oid2, item_id)  # line of the other order
    assert foreign_item.status_code == 422
    unknown = _replace(client, headers, str(uuid.uuid4()), item2)
    assert unknown.status_code == 404

    # Fully refunded / canceled orders get no replacement.
    assert client.patch(f"/orders/{oid2}/refund", headers=headers,
                        json={"refund_amount": 10}).status_code == 200
    assert _replace(client, headers, oid2, item2).status_code == 400
    with SessionLocal() as db:
        order = db.query(Order).filter(Order.id == uuid.UUID(oid2)).one()
        order.status = "canceled"
        order.refund_amount = None
        db.commit()
    assert _replace(client, headers, oid2, item2).status_code == 400


def test_tenant_isolation(client, register):
    h1, _ = register()
    h2, _ = register()
    _, oid, item_id = _order(client, h1)
    assert _replace(client, h2, oid, item_id).status_code == 404
    assert _replace(client, h1, oid, item_id).status_code == 201
    assert client.get("/orders", headers=h2).json() == []
    assert _totals(client, h2)["replacements_by_reason"] == []


def test_cost_falls_back_to_current_product_cost_and_missing_cost_is_flagged(client, register):
    headers, _ = register()
    pid, oid, item_id = _order(client, headers)
    with SessionLocal() as db:
        # Original line has no cost snapshot; the product knows 2.00 today.
        db.query(OrderItem).filter(OrderItem.id == uuid.UUID(item_id)).update(
            {OrderItem.purchase_price: None})
        db.commit()
    r = _replace(client, headers, oid, item_id, postage_cost="0")
    assert r.status_code == 201 and float(r.json()["goods_cost"]) == 2

    # No snapshot and no product cost: recorded, but flagged, profit unknown.
    headers2, _ = register()
    pid2 = client.post("/products", headers=headers2, json={
        "sku": "E2", "title": "Ohne Kosten", "selling_price": 5, "stock_quantity": 5}).json()["id"]
    order2 = client.post("/orders", headers=headers2,
                         json={"items": [{"product_id": pid2, "quantity": 1}]}).json()
    r2 = _replace(client, headers2, order2["id"], order2["items"][0]["id"], postage_cost="0")
    assert r2.status_code == 201 and r2.json()["cost_missing"] is True
    listed = client.get("/orders", headers=headers2).json()[0]
    assert listed["total_profit"] is None
    assert _totals(client, headers2)["totals"]["orders_missing_cost"] == 1


def test_nettoDesk_stamp_is_not_counted_twice(client, register):
    """Postage entered on the replacement is external only; the order's own
    stamp cost stays a separate, single amount in the label costs."""
    headers, _ = register()
    _, oid, item_id = _order(client, headers)
    with SessionLocal() as db:
        order = db.query(Order).filter(Order.id == uuid.UUID(oid)).one()
        order.own_label_cost = Decimal("1.80")  # a label already counted for this order
        db.commit()
        assert order_money.labels(order) == Decimal("1.80")
    r = _replace(client, headers, oid, item_id, postage_cost="0")
    assert r.status_code == 201
    t = _totals(client, headers)["totals"]
    assert float(t["shipping_labels"]) == 1.80  # unchanged, not doubled


def test_euer_counts_external_postage_once_not_the_goods(client, register):
    headers, _ = register()
    tenant_id = client.get("/auth/me", headers=headers).json()["tenant_id"]
    _, oid, item_id = _order(client, headers)
    assert _replace(client, headers, oid, item_id).status_code == 201
    from datetime import date, timedelta
    today = date.today()
    with SessionLocal() as db:
        rows, _checks = euer_service.entries(
            db, uuid.UUID(tenant_id), today - timedelta(days=1), today + timedelta(days=1))
    labels = [row for row in rows if row["kind"] == "labels"]
    assert len(labels) == 1 and labels[0]["amount"] == Decimal("1.10")
    assert "Ersatzlieferung" in labels[0]["text"]
    # The replacement goods are not booked again: they counted as a purchase.
    assert not [row for row in rows if row["kind"] == "goods"]


def test_manual_order_with_replacement_cannot_be_deleted(client, register):
    headers, _ = register()
    _, oid, item_id = _order(client, headers)
    assert _replace(client, headers, oid, item_id).status_code == 201
    r = client.delete(f"/orders/{oid}", headers=headers)
    assert r.status_code == 409
