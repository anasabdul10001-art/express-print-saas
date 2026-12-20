"""Manual order creation, stock decrement, and profit calculation."""
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.database import SessionLocal
from app.models.order import Order

BERLIN = ZoneInfo("Europe/Berlin")


def _make_product(client, headers, **overrides):
    payload = {"sku": "ORD-SKU", "title": "Order Test Product", "purchase_price": 10, "selling_price": 25, "stock_quantity": 5}
    payload.update(overrides)
    return client.post("/products", headers=headers, json=payload).json()


def test_create_order_decrements_stock_and_computes_profit(client, register):
    headers, _ = register()
    product = _make_product(client, headers)

    response = client.post("/orders", headers=headers, json={"items": [{"product_id": product["id"], "quantity": 2}]})
    assert response.status_code == 201
    body = response.json()
    assert float(body["total_profit"]) == 30  # 2 * (25 - 10)
    assert float(body["total_amount"]) == 50  # 2 * 25, no refund
    assert body["recipient_address"] is None  # manual orders never have one
    assert body["status"] == "new"

    updated_product = client.get(f"/products/{product['id']}", headers=headers).json()
    assert updated_product["stock_quantity"] == 3


def test_create_order_rejects_insufficient_stock(client, register):
    headers, _ = register()
    product = _make_product(client, headers, stock_quantity=1)

    response = client.post("/orders", headers=headers, json={"items": [{"product_id": product["id"], "quantity": 5}]})
    assert response.status_code == 400

    # Stock must be untouched - the whole order failed before anything committed.
    unchanged = client.get(f"/products/{product['id']}", headers=headers).json()
    assert unchanged["stock_quantity"] == 1


def test_order_summary_reflects_todays_orders(client, register):
    headers, _ = register()
    product = _make_product(client, headers)
    client.post("/orders", headers=headers, json={"items": [{"product_id": product["id"], "quantity": 1}]})

    summary = client.get("/orders/summary", headers=headers).json()
    assert summary["orders_today"] == 1
    assert float(summary["profit_today"]) == 15  # 25 - 10
    assert float(summary["revenue_today"]) == 25
    assert float(summary["fees_today"]) == 0
    assert float(summary["shipping_today"]) == 0
    assert float(summary["goods_today"]) == 10
    assert summary["orders_yesterday"] == 0
    assert float(summary["profit_yesterday"]) == 0
    assert summary["open_orders"] == 1  # the new order still has to ship
    assert summary["total_stock"] == 4  # 5 - 1 sold
    assert summary["low_stock_products"] == 1  # 4 left is low (1..5)


def test_order_summary_breakdown_yesterday_open_and_stock(client, register):
    headers, _ = register()
    product = _make_product(client, headers, stock_quantity=10)
    # Shelf neighbours: low at the threshold (5) and below it (3); sold out (0)
    # and comfortably stocked (6) are not low.
    for sku, stock in (("LOW-3", 3), ("OUT-0", 0), ("LOW-5", 5), ("OK-6", 6)):
        _make_product(client, headers, sku=sku, stock_quantity=stock)

    today_id = client.post("/orders", headers=headers,
                           json={"items": [{"product_id": product["id"], "quantity": 1}]}).json()["id"]
    yesterday_id = client.post("/orders", headers=headers,
                               json={"items": [{"product_id": product["id"], "quantity": 1}]}).json()["id"]
    yesterday_noon = (datetime.now(BERLIN) - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
    with SessionLocal() as db:
        todays = db.query(Order).filter(Order.id == today_id).one()
        todays.ebay_fees = Decimal("2.50")
        todays.shipping_label_cost = Decimal("1.80")
        todays.return_shipping_cost = Decimal("0.70")
        todays.refund_amount = Decimal("5.00")
        yesterdays = db.query(Order).filter(Order.id == yesterday_id).one()
        yesterdays.ordered_at = yesterday_noon
        yesterdays.status = "shipped"  # no longer open
        db.commit()

    # Another tenant's order and shelf must not leak into the numbers.
    headers_b, _ = register()
    product_b = _make_product(client, headers_b, sku="B-1", stock_quantity=4)
    client.post("/orders", headers=headers_b, json={"items": [{"product_id": product_b["id"], "quantity": 1}]})

    summary = client.get("/orders/summary", headers=headers).json()
    assert summary["orders_today"] == 1
    assert Decimal(summary["revenue_today"]) == Decimal("20.00")   # 25 paid - 5 refunded
    assert Decimal(summary["fees_today"]) == Decimal("2.50")
    assert Decimal(summary["shipping_today"]) == Decimal("2.50")   # 1.80 label + 0.70 return shipping
    assert Decimal(summary["goods_today"]) == Decimal("10.00")
    # The breakdown reconciles with the profit it explains.
    assert (Decimal(summary["revenue_today"]) - Decimal(summary["fees_today"])
            - Decimal(summary["shipping_today"]) - Decimal(summary["goods_today"])
            == Decimal(summary["profit_today"]) == Decimal("5.00"))
    assert summary["orders_yesterday"] == 1
    assert Decimal(summary["profit_yesterday"]) == Decimal("15.00")  # 25 - 10, no fees/labels
    assert summary["open_orders"] == 1  # today's new order; yesterday's is shipped
    assert summary["total_stock"] == 8 + 3 + 0 + 5 + 6  # main product: 10 - 2 sold
    assert summary["low_stock_products"] == 2  # the 3- and 5-unit products only

    # The latest-orders amount is revenue minus refund, like revenue_today.
    orders = client.get("/orders", headers=headers).json()
    amounts = {o["id"]: Decimal(o["total_amount"]) for o in orders}
    assert amounts[today_id] == Decimal("20.00")
    assert amounts[yesterday_id] == Decimal("25.00")


def test_orders_are_isolated_per_tenant(client, register):
    headers_a, _ = register()
    headers_b, _ = register()

    product_a = _make_product(client, headers_a)
    client.post("/orders", headers=headers_a, json={"items": [{"product_id": product_a["id"], "quantity": 1}]})

    orders_for_b = client.get("/orders", headers=headers_b).json()
    assert orders_for_b == []

    orders_for_a = client.get("/orders", headers=headers_a).json()
    assert len(orders_for_a) == 1
