"""One stock for all channels: a sale anywhere lowers the quantity everywhere. The three
platforms are pretend shops that behave like the real ones: a sale lowers their own quantity
at once, the order can turn up later."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.database import SessionLocal
from app.models.amazon_account import AmazonAccount
from app.models.channel_stock import ChannelStock
from app.models.ebay_account import EbayAccount
from app.models.order import Order, OrderItem
from app.models.product import Product
from app.models.shopify_account import ShopifyAccount
from app.models.stock_movement import StockMovement
from app.services import (amazon_listing_service, amazon_service, channel_stock_service as service, ebay_listing_service,
                          ebay_order_service, ebay_quantity_push, live_sync, order_stock, shopify_service)
from app.services.alerts_service import build_alerts


class World:
    def __init__(self, tenant_id, quantity=10):
        self.tenant_id = tenant_id
        self.quantity = {"ebay": quantity, "shopify": quantity, "amazon": quantity}
        self.orders = {"ebay": [], "shopify": [], "amazon": []}
        self.down, self.refuse, self.writes = set(), set(), []
        self.variations = 0
        self.warehouse = None
        self.no_orders = set()
        self.old = {}  # channel -> number it still shows although it was changed

    def sell(self, channel, pieces=1, order_visible=True):
        self.quantity[channel] -= pieces
        if order_visible:
            self.orders[channel].append(pieces)

    def read(self, channel):
        if channel in self.down:
            raise ValueError("down")
        return self.old.get(channel, self.quantity[channel])

    def write(self, channel, quantity):
        if channel in self.refuse:
            return "abgelehnt"
        self.writes.append((channel, quantity))
        self.quantity[channel] = quantity
        return None

    def importer(self, channel):
        def sync_orders(account, tenant_id, db):
            if channel in self.no_orders:
                raise ValueError("keine Antwort")
            count = 0
            while self.orders[channel]:
                pieces = self.orders[channel].pop()
                product = db.query(Product).filter_by(tenant_id=tenant_id, sku="A").one()
                product.stock_quantity = max(0, product.stock_quantity - pieces)
                db.add(StockMovement(tenant_id=tenant_id, product_id=product.id, quantity_change=-pieces,
                                     reason=service.SALE_REASON[channel], reference="x"))
                count += 1
            db.commit()
            return {"created": count, "products_created": 0, "skipped": 0, "skipped_reasons": [], "fees_updated": 0, "notes": [], "fee_notes": []}
        return sync_orders


@pytest.fixture
def world(register, client, monkeypatch):
    headers, _ = register()
    tenant_id = client.get("/auth/me", headers=headers).json()["tenant_id"]
    w = World(tenant_id)
    w.headers = headers
    with SessionLocal() as db:
        db.add(Product(tenant_id=tenant_id, sku="A", title="Kabel", stock_quantity=10))
        db.add(EbayAccount(tenant_id=tenant_id, environment="PRODUCTION", status="CONNECTED"))
        db.add(ShopifyAccount(tenant_id=tenant_id, shop_domain=f"{uuid.uuid4().hex}.myshopify.com", status="CONNECTED"))
        db.add(AmazonAccount(tenant_id=tenant_id, seller_id="S", status="CONNECTED"))
        db.commit()

    monkeypatch.setattr(ebay_listing_service, "fetch_active_listings", lambda account, db: [
        {"item_id": "111", "sku": "A", "title": "Kabel", "price": 2, "available": w.read("ebay"), "image_url": None,
         "variations": w.variations}])
    monkeypatch.setattr(ebay_listing_service, "revise_listings",
                        lambda account, db, items: {i: w.write("ebay", q) for i, _, q in items})

    def graphql(account, query, variables=None):
        if "productVariants(first: 100" in query:
            return {"productVariants": {"pageInfo": {"hasNextPage": False}, "nodes": [
                {"id": "gid://shopify/ProductVariant/1", "sku": "A", "price": "5.00", "inventoryQuantity": w.read("shopify"),
                 "product": {"id": "p"}, "inventoryItem": {"id": "gid://shopify/InventoryItem/7"}}]}}
        if "locations(first" in query:
            return {"locations": {"nodes": [{"id": "loc"}]}}
        row = variables["input"]["quantities"][0]
        error = "stale" if row["changeFromQuantity"] != w.quantity["shopify"] else w.write("shopify", row["quantity"])
        return {"inventorySetQuantities": {"userErrors": [{"message": error}] if error else []}}

    def call(account, db, method, path, params=None, json=None):
        if method == "GET":
            channels = [{"fulfillmentChannelCode": "DEFAULT", "quantity": w.read("amazon")}]
            if w.warehouse is not None:
                channels = [{"fulfillmentChannelCode": "AMAZON_EU", "quantity": w.warehouse}]
            return {"items": [{"sku": "A", "fulfillmentAvailability": channels, "summaries": [
                {"marketplaceId": account.marketplace_id, "productType": "CABLE"}]}]}
        error = w.write("amazon", json["patches"][0]["value"][0]["quantity"])
        return {"status": "INVALID", "issues": [{"severity": "ERROR", "message": error}]} if error else {"status": "ACCEPTED"}

    monkeypatch.setattr(shopify_service, "graphql", graphql)
    monkeypatch.setattr(amazon_listing_service, "call", call)
    for channel, module in (("ebay", ebay_order_service), ("shopify", shopify_service), ("amazon", amazon_service)):
        monkeypatch.setattr(module, "sync_orders", w.importer(channel))
    return w


def _on(client, w):
    r = client.put("/stock-sync", headers=w.headers, json={"enabled": True, "confirm": True})
    assert r.status_code == 200, r.text
    return r.json()


def _run(w, **more):
    with SessionLocal() as db:
        return service.run(db, w.tenant_id, **more)


def _stock(w):
    with SessionLocal() as db:
        return db.query(Product).filter_by(tenant_id=w.tenant_id, sku="A").one().stock_quantity


def _set_stock(w, value):
    with SessionLocal() as db:
        db.query(Product).filter_by(tenant_id=w.tenant_id, sku="A").one().stock_quantity = value
        db.commit()


def _all(n):
    return {"ebay": n, "shopify": n, "amazon": n}


@pytest.mark.parametrize("channel", ["ebay", "shopify", "amazon"])
def test_a_sale_on_one_channel_lowers_all_of_them(world, client, channel):
    _on(client, world)
    assert world.writes == []
    world.sell(channel, 3)
    result = _run(world)
    assert _stock(world) == 7 and world.quantity == _all(7)
    assert result["changed"] == 2 and channel not in [c for c, _ in world.writes]
    assert _run(world)["changed"] == 0


def test_sales_on_every_channel_at_once(world, client):
    _on(client, world)
    for pieces, channel in enumerate(("ebay", "shopify", "amazon"), start=1):
        world.sell(channel, pieces)
    _run(world)
    assert _stock(world) == 4 and world.quantity == _all(4)
    _run(world)
    assert _stock(world) == 4 and world.quantity == _all(4)


@pytest.mark.parametrize("channel", ["ebay", "amazon"])
def test_a_sale_without_an_order_yet_is_kept_back_and_counted_once(world, client, channel):
    _on(client, world)
    world.sell(channel, 2, order_visible=False)
    _run(world)
    assert _stock(world) == 10 and world.quantity == _all(8)
    _run(world)
    assert world.quantity == _all(8)
    rows = client.get("/stock-sync", headers=world.headers).json()["rows"]
    assert {r["channel"]: r["pending"] for r in rows} == {**_all(0), channel: 2}
    world.orders[channel].append(2)
    _run(world)
    assert _stock(world) == 8 and world.quantity == _all(8)
    _run(world)
    assert world.quantity == _all(8)


def test_an_unpaid_order_that_is_cancelled_frees_the_pieces(world, client):
    _on(client, world)
    world.sell("amazon", 2, order_visible=False)
    _run(world)
    world.quantity["amazon"] += 2
    _run(world)
    assert _stock(world) == 10 and world.quantity == _all(10)


def test_kept_back_pieces_are_freed_by_the_seller_or_after_a_week(world, client):
    _on(client, world)
    world.sell("ebay", 2, order_visible=False)
    _run(world)
    _run(world, release_pending=True)
    assert world.quantity == _all(10)
    world.sell("ebay", 1, order_visible=False)
    _run(world)
    assert world.quantity == _all(9)
    with SessionLocal() as db:
        db.query(ChannelStock).filter_by(tenant_id=world.tenant_id).update(
            {"pending_since": datetime.now(timezone.utc) - timedelta(days=8)})
        db.commit()
    _run(world)
    assert world.quantity == _all(10)


def test_goods_in_and_out_reach_every_channel(world, client):
    _on(client, world)
    _set_stock(world, 25)
    _run(world)
    assert world.quantity == _all(25)
    _set_stock(world, 0)
    _run(world)
    assert world.quantity == _all(0)


def test_a_channel_still_showing_the_old_number_is_no_sale(world, client):
    _on(client, world)
    world.old["amazon"] = 10
    _set_stock(world, 6)
    _run(world)
    world.writes.clear()
    _run(world)
    assert world.writes == []
    world.old["amazon"] = 9  # one sold, counted from the old number
    _run(world)
    assert world.quantity["ebay"] == world.quantity["shopify"] == 5
    del world.old["amazon"]


def test_a_number_that_never_arrives_is_sent_again(world, client):
    _on(client, world)
    world.old["amazon"] = 10
    _set_stock(world, 6)
    _run(world)
    with SessionLocal() as db:
        db.query(ChannelStock).filter_by(tenant_id=world.tenant_id, channel="amazon").update(
            {"pushed_at": datetime.now(timezone.utc) - timedelta(hours=1)})
        db.commit()
    world.writes.clear()
    _run(world)
    assert world.writes == [("amazon", 6)]


def test_a_channel_that_does_not_answer_is_left_alone_and_the_others_go_on(world, client):
    _on(client, world)
    world.down.add("ebay")
    world.sell("shopify", 4)
    result = _run(world)
    assert result["errors"] == ["eBay: down"]
    assert world.quantity == {"ebay": 10, "shopify": 6, "amazon": 6}
    world.down.clear()
    _run(world)
    assert world.quantity == _all(6)


def test_a_broken_connection_stays_visible_and_the_others_go_on(world, client):
    _on(client, world)
    with SessionLocal() as db:
        db.query(EbayAccount).filter_by(tenant_id=world.tenant_id).one().status = "ERROR"
        db.commit()
    world.sell("shopify")
    assert "neu verbinden" in _run(world)["errors"][0]
    data = client.get("/stock-sync", headers=world.headers).json()
    assert "eBay" in data["error"] and [r["quantity"] for r in data["rows"] if r["channel"] == "ebay"] == [10]
    assert world.quantity == {"ebay": 10, "shopify": 9, "amazon": 9}


def test_nothing_is_raised_while_the_orders_behind_a_low_number_are_unknown(world, client):
    world.sell("ebay", 2)  # sold before anybody ever looked
    world.quantity["shopify"] = 4
    world.no_orders.add("ebay")
    assert "keine Antwort" in _on(client, world)["errors"][0]
    _run(world)
    assert world.writes == []
    world.no_orders.clear()
    _run(world)
    assert _stock(world) == 8 and world.quantity == _all(8)


def test_missing_orders_do_not_hide_a_later_sale(world, client):
    _on(client, world)
    world.no_orders.add("ebay")
    world.sell("ebay", 2)
    _run(world)
    assert world.quantity == _all(8) and _stock(world) == 10
    world.no_orders.clear()
    _run(world)
    _run(world)
    assert world.quantity == _all(8) and _stock(world) == 8


def test_a_refused_number_is_shown_and_not_sent_every_time(world, client):
    _on(client, world)
    world.refuse.add("ebay")
    world.sell("shopify")
    assert _run(world)["failed"] == 1
    assert _run(world)["failed"] == 0
    row = next(r for r in client.get("/stock-sync", headers=world.headers).json()["rows"] if r["channel"] == "ebay")
    assert (row["status"], row["message"], row["quantity"]) == ("failed", "abgelehnt", 10)
    with SessionLocal() as db:
        assert "stock_sync_failed" in [a["type"] for a in build_alerts(db, world.tenant_id)]
    world.refuse.clear()
    world.sell("shopify")
    assert _run(world)["failed"] == 0 and world.quantity == _all(8)


def test_variations_and_amazons_warehouse_are_never_written(world, client):
    world.variations, world.warehouse = 3, 50
    _on(client, world)
    world.sell("shopify", 2)
    _run(world)
    assert world.writes == [] and _stock(world) == 8
    rows = {r["channel"]: r for r in client.get("/stock-sync", headers=world.headers).json()["rows"]}
    assert rows["ebay"]["status"] == rows["amazon"]["status"] == "unsupported" and rows["ebay"]["message"]


def test_preview_and_confirmation_come_before_anything_is_written(world, client):
    world.quantity["ebay"] = 4
    data = client.post("/stock-sync/preview", headers=world.headers).json()
    assert [(i["channel"], i["quantity"], i["stock"]) for i in data["items"]] == [("ebay", 4, 10)]
    assert client.put("/stock-sync", headers=world.headers, json={"enabled": True}).status_code == 400
    assert client.post("/stock-sync/run", headers=world.headers, json={}).status_code == 400
    assert world.writes == [] and _run(world)["ran"] is False
    _on(client, world)
    assert world.quantity == _all(10)
    client.put("/stock-sync", headers=world.headers, json={"enabled": False})
    world.sell("ebay")
    assert _run(world)["ran"] is False and world.quantity["shopify"] == 10


def test_one_account_alone_cannot_switch_it_on(world, client):
    with SessionLocal() as db:
        for model in (ShopifyAccount, AmazonAccount):
            db.query(model).filter_by(tenant_id=world.tenant_id).delete()
        db.commit()
    r = client.put("/stock-sync", headers=world.headers, json={"enabled": True, "confirm": True})
    assert r.status_code == 400 and "zwei" in r.json()["detail"]


def test_pages_and_changes_in_nettodesk_start_a_run(world, client, monkeypatch):
    _on(client, world)
    kicked = []
    monkeypatch.setattr(service, "kick", kicked.append)
    product_id = client.get("/products", headers=world.headers).json()[0]["id"]
    r = client.patch(f"/products/{product_id}", headers=world.headers, json={"stock_quantity": 3, "stock_seen": 10})
    assert r.status_code == 200 and len(kicked) == 1 and world.writes == []
    live_sync._last_run.clear()
    world.sell("ebay")
    assert client.post("/ebay/live-sync", headers=world.headers).json()["new_orders"] == 1
    world.sell("shopify")
    client.post("/shopify/sync-orders", headers=world.headers)
    world.sell("amazon")
    client.post("/amazon/sync-orders", headers=world.headers)
    assert len(kicked) == 4 and _stock(world) == 0


def test_nobody_sees_or_changes_another_sellers_numbers(world, client, register):
    _on(client, world)
    other, _ = register()
    data = client.get("/stock-sync", headers=other).json()
    assert data["enabled"] is False and data["rows"] == [] and data["accounts"] == 0


def test_the_background_round_serves_only_sellers_who_switched_it_on(world, client):
    service.run_all()
    world.sell("ebay")
    service.run_all()
    assert world.quantity["shopify"] == 10
    _on(client, world)
    world.sell("ebay")
    service.run_all()
    assert len(set(world.quantity.values())) == 1 and _stock(world) == world.quantity["ebay"]


def test_cancelled_order_gives_its_pieces_back_once_and_only_if_it_took_some(world):
    with SessionLocal() as db:
        product = db.query(Product).filter_by(tenant_id=world.tenant_id).one()
        for ref, counted in (("amazon:1", True), ("amazon:2", False)):
            order = Order(tenant_id=world.tenant_id, external_order_ref=ref, status="new")
            db.add(order)
            db.flush()
            db.add(OrderItem(order_id=order.id, product_id=product.id, quantity=2, unit_price=1))
            if counted:
                db.add(StockMovement(tenant_id=world.tenant_id, product_id=product.id, quantity_change=-2,
                                     reason="amazon_sync", reference=ref))
            db.flush()
            order_stock.give_back(db, order, "amazon_sync")
            order_stock.give_back(db, order, "amazon_sync")
        db.commit()
    assert _stock(world) == 12
