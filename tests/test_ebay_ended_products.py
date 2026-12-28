"""Products whose eBay listing ended move to their own list and come back when relisted."""

import uuid
from decimal import Decimal

import pytest

from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.models.order import Order, OrderItem
from app.models.product import Product
from app.services import ebay_ended_service, ebay_listing_service, ebay_order_service, live_sync


def _listing(item_id, sku=None, variation_skus=None):
    return {"item_id": item_id, "sku": sku, "title": "x", "price": Decimal("2"), "available": 1,
            "image_url": None, "variation_skus": variation_skus or []}


@pytest.fixture
def tenant(register, client):
    headers, _ = register()
    tenant_id = client.get("/auth/me", headers=headers).json()["tenant_id"]
    return headers, tenant_id


def _add(tenant_id, **fields):
    with SessionLocal() as db:
        product = Product(tenant_id=tenant_id, title=fields.pop("title", "P"), stock_quantity=fields.pop("qty", 3),
                          **fields)
        db.add(product)
        db.commit()
        return product.id


def _get(product_id):
    with SessionLocal() as db:
        return db.get(Product, product_id)


def test_a_listing_that_is_gone_is_marked_and_nothing_else_changes(tenant):
    _, tenant_id = tenant
    live = _add(tenant_id, sku="920000000001")
    gone = _add(tenant_id, sku="920000000002", qty=5, purchase_price=Decimal("1.50"))
    with SessionLocal() as db:
        result = ebay_ended_service.update(db, tenant_id, [_listing("920000000001")])
    assert result == {"ended": 1, "back": 0}
    assert _get(live).ebay_ended_at is None
    ended = _get(gone)
    assert ended.ebay_ended_at is not None
    # Kept for the books: still active, same stock and cost.
    assert ended.active and ended.stock_quantity == 5 and ended.purchase_price == Decimal("1.50")


def test_relisting_brings_it_back(tenant):
    _, tenant_id = tenant
    product = _add(tenant_id, sku="920000000003")
    with SessionLocal() as db:
        ebay_ended_service.update(db, tenant_id, [_listing("920000000009")])
    assert _get(product).ebay_ended_at is not None
    with SessionLocal() as db:
        assert ebay_ended_service.update(db, tenant_id, [_listing("920000000003")]) == {"ended": 0, "back": 1}
    assert _get(product).ebay_ended_at is None


def test_a_custom_sku_seen_once_is_followed_by_its_item_number(tenant):
    _, tenant_id = tenant
    product = _add(tenant_id, sku="DAC-SCHWARZ")
    with SessionLocal() as db:
        ebay_ended_service.update(db, tenant_id, [_listing("920000000004", sku="DAC-SCHWARZ")])
    assert _get(product).ebay_item_id == "920000000004"
    with SessionLocal() as db:
        ebay_ended_service.update(db, tenant_id, [_listing("920000000005")])
    assert _get(product).ebay_ended_at is not None


def test_a_variation_sku_counts_as_listed(tenant):
    _, tenant_id = tenant
    product = _add(tenant_id, sku="KABEL-WEISS")
    with SessionLocal() as db:
        ebay_ended_service.update(db, tenant_id, [_listing("920000000006", variation_skus=["KABEL-WEISS"])])
    assert _get(product).ebay_ended_at is None


def test_goods_never_on_ebay_are_left_alone(tenant):
    _, tenant_id = tenant
    shop_only = _add(tenant_id, sku="EIGENES-1")
    stock = _add(tenant_id, sku="920000000007", unlisted=True)
    with SessionLocal() as db:
        assert ebay_ended_service.update(db, tenant_id, [_listing("920000000008")]) == {"ended": 0, "back": 0}
    assert _get(shop_only).ebay_ended_at is None
    assert _get(stock).ebay_ended_at is None


def test_a_product_sold_on_ebay_counts_as_listed_before(tenant):
    _, tenant_id = tenant
    product = _add(tenant_id, sku="EIGENES-2")
    with SessionLocal() as db:
        account = EbayAccount(id=uuid.uuid4(), tenant_id=tenant_id, environment="PRODUCTION", status="CONNECTED")
        db.add(account)
        db.flush()
        order = Order(tenant_id=tenant_id, ebay_account_id=account.id, status="shipped")
        db.add(order)
        db.flush()
        db.add(OrderItem(order_id=order.id, product_id=product, quantity=1))
        db.commit()
        ebay_ended_service.update(db, tenant_id, [_listing("920000000010")])
    assert _get(product).ebay_ended_at is not None


def test_an_empty_answer_from_ebay_marks_nothing(tenant):
    _, tenant_id = tenant
    product = _add(tenant_id, sku="920000000011")
    with SessionLocal() as db:
        assert ebay_ended_service.update(db, tenant_id, []) == {"ended": 0, "back": 0}
    assert _get(product).ebay_ended_at is None


def test_live_sync_marks_it_and_the_products_list_shows_it(tenant, client, monkeypatch):
    headers, tenant_id = tenant
    monkeypatch.setattr(ebay_order_service, "sync_orders", lambda account, tenant, db: {"created": 0})
    monkeypatch.setattr(ebay_listing_service, "fetch_active_listings",
                        lambda account, db: [_listing("920000000012")])
    # The live listing has no SKU: it gets a short number, sent to eBay.
    monkeypatch.setattr(ebay_listing_service, "revise_sku",
                        lambda account, db, item, old, new: None)
    with SessionLocal() as db:
        db.add(EbayAccount(id=uuid.uuid4(), tenant_id=tenant_id, environment="PRODUCTION", status="CONNECTED"))
        db.commit()
    gone = _add(tenant_id, sku="920000000013")
    live_sync._last_run.pop(str(tenant_id), None)
    result = client.post("/ebay/live-sync", headers=headers).json()
    assert result["ended"] == 1 and result["errors"] == []
    rows = {p["sku"]: p for p in client.get("/products", headers=headers).json()}
    assert rows["920000000013"]["ebay_ended_at"] is not None
    assert rows["1"]["ebay_item_id"] == "920000000012"
    assert rows["1"]["ebay_ended_at"] is None
    assert _get(gone).active


def test_one_failing_account_marks_nothing(tenant, client, monkeypatch):
    headers, tenant_id = tenant
    monkeypatch.setattr(ebay_order_service, "sync_orders", lambda account, tenant, db: {"created": 0})
    calls = []

    def listings(account, db):
        calls.append(account.id)
        if len(calls) == 2:
            raise ValueError("eBay down")
        return [_listing("920000000014")]

    monkeypatch.setattr(ebay_listing_service, "fetch_active_listings", listings)
    with SessionLocal() as db:
        for _ in range(2):
            db.add(EbayAccount(id=uuid.uuid4(), tenant_id=tenant_id, environment="PRODUCTION", status="CONNECTED"))
        db.commit()
    product = _add(tenant_id, sku="920000000015")
    live_sync._last_run.pop(str(tenant_id), None)
    result = client.post("/ebay/live-sync", headers=headers).json()
    assert result["ended"] == 0 and result["errors"]
    assert _get(product).ebay_ended_at is None
