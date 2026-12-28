"""Smart alerts, and the shipped status they depend on."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.models.order import Order
from app.models.product import Product
from app.services import alerts_service
from app.services.ebay_order_service import _apply_fulfillment


def _product(client, headers, sku, stock, price=10, cost=1):
    body = {"sku": sku, "title": f"Artikel {sku}", "selling_price": price, "stock_quantity": stock}
    if cost is not None:
        body["purchase_price"] = cost
    return client.post("/products", headers=headers, json=body).json()["id"]


def _order(client, headers, product_id, quantity=1, hours_old=0, ref="R1", **fields):
    order_id = client.post("/orders", headers=headers, json={
        "external_order_ref": ref, "items": [{"product_id": product_id, "quantity": quantity}]}).json()["id"]
    with SessionLocal() as db:
        order = db.get(Order, order_id)
        order.ordered_at = datetime.now(timezone.utc) - timedelta(hours=hours_old)
        for name, value in fields.items():
            setattr(order, name, value)
        db.commit()
    return order_id


def _alerts(client, headers):
    response = client.get("/alerts", headers=headers)
    assert response.status_code == 200, response.text
    return {a["type"]: a for a in response.json()}


def test_nothing_to_report_for_a_new_account(client, register):
    headers, _ = register()
    assert _alerts(client, headers) == {}


def test_requires_login(client):
    assert client.get("/alerts").status_code in (401, 403)


def test_unshipped_only_between_one_day_and_two_weeks(client, register):
    headers, _ = register()
    pid = _product(client, headers, "A", 1000)
    _order(client, headers, pid, ref="fresh", hours_old=2)
    _order(client, headers, pid, ref="late", hours_old=50)
    _order(client, headers, pid, ref="ancient", hours_old=24 * 20)
    _order(client, headers, pid, ref="done", hours_old=50, status="shipped")
    _order(client, headers, pid, ref="refunded", hours_old=50, ebay_payment_status="FULLY_REFUNDED")
    alert = _alerts(client, headers)["unshipped"]
    assert alert["count"] == 1 and alert["items"] == ["late (seit 2 Tg.)"]


def test_every_entry_links_to_exactly_its_order_or_product(client, register):
    headers, _ = register()
    pid = _product(client, headers, "A", 1000)
    older = _order(client, headers, pid, ref="older", hours_old=80)
    newer = _order(client, headers, pid, ref="newer", hours_old=30)
    unpriced = [_product(client, headers, f"N{i}", 5, cost=None) for i in range(7)]
    alerts = _alerts(client, headers)
    assert alerts["unshipped"]["links"] == [f"orders.html?order={older}", f"orders.html?order={newer}"]
    assert alerts["unshipped"]["link"] == f"orders.html?order={older},{newer}"
    # The bell gets all of them, not only the first five, and the alert's own link shows them together.
    missing = alerts["missing_cost"]
    assert sorted(missing["links"]) == sorted(f"products.html?product={p}" for p in unpriced)
    assert len(missing["items"]) == missing["count"] == 7
    assert set(missing["link"].removeprefix("products.html?product=").split(",")) == set(unpriced)


def test_the_email_list_stays_short(client, register):
    headers, _ = register()
    for i in range(7):
        _product(client, headers, f"N{i}", 5, cost=None)
    tenant_id = client.get("/tenants/me", headers=headers).json()["id"]
    with SessionLocal() as db:
        alert = alerts_service.build_alerts(db, tenant_id)[0]
    assert alert["count"] == 7 and len(alert["items"]) == len(alert["links"]) == 5


def test_out_of_stock_and_low_stock_follow_sales(client, register):
    headers, _ = register()
    empty = _product(client, headers, "EMPTY", 2)
    low = _product(client, headers, "LOW", 13)      # sells 10 in 30 days, 3 left -> about 9 days
    plenty = _product(client, headers, "PLENTY", 100)
    _product(client, headers, "UNSOLD", 0)          # never sold: no alert
    _order(client, headers, empty, 2, ref="1")
    _order(client, headers, low, 10, ref="2")
    _order(client, headers, plenty, 1, ref="3")
    alerts = _alerts(client, headers)
    assert alerts["out_of_stock"]["count"] == 1 and "EMPTY" in alerts["out_of_stock"]["items"][0]
    assert alerts["low_stock"]["items"] == ["Artikel LOW (3 Stück, reicht ca. 9 Tg.)"]


def test_loss_and_missing_cost(client, register):
    headers, _ = register()
    losing = _product(client, headers, "L", 100, price=2, cost=5)
    unknown = _product(client, headers, "U", 100, cost=None)
    _order(client, headers, losing, ref="minus")
    _order(client, headers, unknown, ref="unknown")
    alerts = _alerts(client, headers)
    assert alerts["loss"]["items"] == ["minus: -3,00 €"]
    assert alerts["missing_cost"]["items"] == ["Artikel U"]


def test_broken_and_expiring_connections_and_tenant_isolation(client, register):
    headers, _ = register()
    other, _ = register()
    tenant_id = client.get("/auth/me", headers=headers).json()["tenant_id"]
    with SessionLocal() as db:
        db.add(EbayAccount(tenant_id=tenant_id, ebay_user_id="kaputt", status="ERROR"))
        db.add(EbayAccount(tenant_id=tenant_id, ebay_user_id="bald", status="CONNECTED",
                           refresh_token_expires_at=datetime.now(timezone.utc) + timedelta(days=5, hours=1)))
        db.add(EbayAccount(tenant_id=tenant_id, ebay_user_id="getrennt", status="DISCONNECTED"))
        db.commit()
    alerts = _alerts(client, headers)
    assert alerts["connection_error"]["items"] == ["eBay: kaputt"]
    assert alerts["connection_error"]["links"] == ["dashboard.html#ebay-connection"]
    assert alerts["connection_expiring"]["items"] == ["eBay: bald (noch 5 Tg.)"]
    assert _alerts(client, other) == {}


def test_critical_alerts_come_first(client, register):
    headers, _ = register()
    pid = _product(client, headers, "X", 100, cost=None)
    _order(client, headers, pid, hours_old=48)
    severities = [a["severity"] for a in client.get("/alerts", headers=headers).json()]
    assert severities == ["critical", "info"]


def test_ebay_fulfilled_orders_become_shipped():
    order = Order(status="new")
    _apply_fulfillment(order, {"orderFulfillmentStatus": "IN_PROGRESS"})
    assert order.status == "new"
    _apply_fulfillment(order, {"orderFulfillmentStatus": "FULFILLED"})
    assert order.status == "shipped"
    canceled = Order(status="canceled")
    _apply_fulfillment(canceled, {"orderFulfillmentStatus": "FULFILLED"})
    assert canceled.status == "canceled"


def test_weak_listing_warns_before_renewal(client, register):
    headers, _ = register()
    soon = _product(client, headers, "SOON", 100)      # ends in 2 days, 0 sold
    later = _product(client, headers, "LATER", 100)    # ends in 6 days, 1 sold
    strong = _product(client, headers, "STRONG", 100)  # ends in 2 days, sells well
    far = _product(client, headers, "FAR", 100)        # ends in 20 days, 0 sold
    _order(client, headers, later, 1, ref="w1")
    _order(client, headers, strong, 5, ref="w2")
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        for pid, days, item in ((soon, 2, "111111111111"), (later, 6, "222222222222"),
                                (strong, 2, "333333333333"), (far, 20, "444444444444")):
            product = db.get(Product, pid)
            product.ebay_item_id = item
            product.ebay_listing_end_at = now + timedelta(days=days, hours=1)
        db.commit()
    alerts = _alerts(client, headers)
    assert alerts["weak_listing_soon"]["severity"] == "critical"
    assert alerts["weak_listing_soon"]["links"] == [f"products.html?product={soon}&weak=1"]
    assert "nur 0 verkauft" in alerts["weak_listing_soon"]["items"][0]
    assert alerts["weak_listing"]["links"] == [f"products.html?product={later}&weak=1"]
    assert "nur 1 verkauft" in alerts["weak_listing"]["items"][0]


def test_weak_listing_variations_warn_once(client, register):
    headers, _ = register()
    white = _product(client, headers, "W-1", 100)
    black = _product(client, headers, "B-1", 100)
    _order(client, headers, white, 1, ref="v1")
    _order(client, headers, black, 1, ref="v2")  # together 2 sold: still weak, one warning
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        for pid in (white, black):
            product = db.get(Product, pid)
            product.ebay_item_id = "555555555555"
            product.ebay_listing_end_at = now + timedelta(days=5, hours=1)
        db.commit()
    alert = _alerts(client, headers)["weak_listing"]
    assert alert["count"] == 1 and "nur 2 verkauft" in alert["items"][0]


def test_listing_end_time_is_parsed_and_stored(client, register):
    from app.services import ebay_ended_service, ebay_listing_service

    xml = """<?xml version="1.0"?><GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">
    <Ack>Success</Ack><ActiveList><PaginationResult><TotalNumberOfPages>1</TotalNumberOfPages></PaginationResult>
    <ItemArray><Item><ItemID>123456789012</ItemID><SKU>ABC</SKU><Title>T</Title>
    <Quantity>10</Quantity><QuantityAvailable>9</QuantityAvailable>
    <SellingStatus><CurrentPrice>2.99</CurrentPrice><QuantitySold>1</QuantitySold></SellingStatus>
    <ListingDetails><StartTime>2026-12-01T10:00:00.000Z</StartTime>
    <EndTime>2027-01-01T10:00:00.000Z</EndTime></ListingDetails></Item></ItemArray></ActiveList>
    </GetMyeBaySellingResponse>"""
    listings, _ = ebay_listing_service.parse_active_list(xml)
    assert listings[0]["end_time"] == datetime(2027, 1, 1, 10, tzinfo=timezone.utc)

    headers, _ = register()
    pid = _product(client, headers, "ABC", 10)
    tenant_id = client.get("/auth/me", headers=headers).json()["tenant_id"]
    with SessionLocal() as db:
        ebay_ended_service.update(db, tenant_id, listings)
        product = db.get(Product, pid)
        assert product.ebay_listing_end_at == datetime(2027, 1, 1, 10, tzinfo=timezone.utc)


def test_editor_xml_carries_title_and_description():
    from app.services import ebay_listing_editor

    xml = ebay_listing_editor.build_xml("123", [], None, None, None,
                                        title="Neuer Titel", description="Text ]]> mehr")
    assert "<Title>Neuer Titel</Title>" in xml
    assert "<Description><![CDATA[Text ]]]]><![CDATA[> mehr]]></Description>" in xml
