"""A variation listing is one listing in NettoDesk, not three products.

Publishing creates one product per variation SKU (white 12, black 13), all
sharing the eBay item number. The listing import used to add a parent row
on top (SKU = item number, stock = listing total), so the same pieces were
counted twice and the products page showed three rows for one listing.
"""

from decimal import Decimal

import pytest

from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.models.product import Product
from app.services import ebay_listing_service, ebay_stock_service

ITEM = "920300611237"
TITLE = "USB-C auf 3,5 mm Adapter Nylon Kopfhörer Buchse"


@pytest.fixture
def tenant(register, client):
    headers, _ = register()
    tenant_id = client.get("/auth/me", headers=headers).json()["tenant_id"]
    return headers, tenant_id


def _add(tenant_id, **fields):
    with SessionLocal() as db:
        product = Product(tenant_id=tenant_id, title=fields.pop("title", TITLE),
                          stock_quantity=fields.pop("qty", 100), **fields)
        db.add(product)
        db.commit()
        return product.id


def _variations(tenant_id, **overrides):
    white = _add(tenant_id, sku="12", title=f"{TITLE} – Farbe: Weiß",
                 ebay_item_id=ITEM, selling_price=Decimal("2.99"),
                 purchase_price=Decimal("0.38"), **overrides)
    black = _add(tenant_id, sku="13", title=f"{TITLE} – Farbe: Schwarz",
                 ebay_item_id=ITEM, selling_price=Decimal("2.99"),
                 purchase_price=Decimal("0.38"), **overrides)
    return white, black


def _parent(tenant_id, **fields):
    return _add(tenant_id, sku=ITEM, qty=200, ebay_item_id=ITEM,
                selling_price=Decimal("2.99"), **fields)


def _listing(**overrides):
    listing = {"item_id": ITEM, "sku": None, "title": TITLE, "price": Decimal("2.99"),
               "available": 200, "image_url": None, "variation_skus": ["12", "13"],
               "variations": 2}
    listing.update(overrides)
    return listing


def _all(tenant_id):
    with SessionLocal() as db:
        return {p.sku: p for p in db.query(Product).filter(Product.tenant_id == tenant_id).all()}


def test_import_creates_no_parent_next_to_variations(tenant):
    _, tenant_id = tenant
    _variations(tenant_id)
    with SessionLocal() as db:
        result = ebay_listing_service.import_listings(None, tenant_id, db, [_listing()])
    assert result["products_created"] == 0
    assert set(_all(tenant_id)) == {"12", "13"}


def test_import_links_variations_known_by_sku_only(tenant):
    _, tenant_id = tenant
    _add(tenant_id, sku="12", title=f"{TITLE} – Farbe: Weiß")
    _add(tenant_id, sku="13", title=f"{TITLE} – Farbe: Schwarz")
    with SessionLocal() as db:
        result = ebay_listing_service.import_listings(None, tenant_id, db, [_listing()])
    assert result["products_created"] == 0
    assert {p.ebay_item_id for p in _all(tenant_id).values()} == {ITEM}


def test_import_merges_an_existing_duplicate_parent(tenant):
    _, tenant_id = tenant
    _variations(tenant_id)
    _parent(tenant_id)
    with SessionLocal() as db:
        result = ebay_listing_service.import_listings(None, tenant_id, db, [_listing()])
    assert result["parents_merged"] == 1
    rows = _all(tenant_id)
    parent = rows[ITEM]
    # Kept for the books (orders may point at it), but no longer a product
    # of its own and its doubled stock is gone.
    assert parent.merged_into is not None and not parent.active
    assert parent.stock_quantity == 0
    assert rows["12"].stock_quantity == 100 and rows["13"].stock_quantity == 100


def test_parent_cost_is_kept_on_variations_without_cost(tenant):
    _, tenant_id = tenant
    _add(tenant_id, sku="12", title=f"{TITLE} – Farbe: Weiß", ebay_item_id=ITEM)
    _add(tenant_id, sku="13", title=f"{TITLE} – Farbe: Schwarz", ebay_item_id=ITEM)
    _parent(tenant_id, purchase_price=Decimal("0.38"),
            supplier_shipping_cost=Decimal("0.14"))
    with SessionLocal() as db:
        ebay_listing_service.import_listings(None, tenant_id, db, [_listing()])
    rows = _all(tenant_id)
    assert rows["12"].purchase_price == Decimal("0.38")
    assert rows["13"].supplier_shipping_cost == Decimal("0.14")


def test_products_list_shows_variations_without_the_parent(tenant, client):
    headers, tenant_id = tenant
    _variations(tenant_id)
    _parent(tenant_id)
    rows = client.get("/products", headers=headers).json()
    assert [p["sku"] for p in rows] == ["13", "12"] or [p["sku"] for p in rows] == ["12", "13"]
    assert sum(p["stock_quantity"] for p in rows) == 200
    # Searching the item number finds the whole listing.
    found = client.get(f"/products?search={ITEM}", headers=headers).json()
    assert {p["sku"] for p in found} == {"12", "13"}


def test_a_parent_alone_is_still_a_product(tenant, client):
    headers, tenant_id = tenant
    _parent(tenant_id)
    rows = client.get("/products", headers=headers).json()
    assert [p["sku"] for p in rows] == [ITEM]


def test_bulk_price_skips_the_parent(tenant, client):
    headers, tenant_id = tenant
    _variations(tenant_id)
    _parent(tenant_id)
    result = client.post("/products/bulk-price", headers=headers,
                         json={"mode": "amount", "value": 1, "dry_run": False}).json()
    assert result["changed"] == 2
    rows = _all(tenant_id)
    assert rows["12"].selling_price == Decimal("3.99")
    assert rows[ITEM].selling_price == Decimal("2.99")


def test_stock_match_never_writes_the_total_onto_the_parent(tenant):
    _, tenant_id = tenant
    _variations(tenant_id)
    _parent(tenant_id)
    with SessionLocal() as db:
        compared = ebay_stock_service.compare(db, tenant_id, [_listing(available=190)])
    assert compared["items"] == []


def test_listing_editor_opens_from_a_variation_product(tenant, client, monkeypatch):
    headers, tenant_id = tenant
    white, _ = _variations(tenant_id)
    with SessionLocal() as db:
        db.add(EbayAccount(tenant_id=tenant_id, environment="PRODUCTION", status="CONNECTED"))
        db.commit()
    seen = {}

    def fake_variations(account, db, item_id):
        seen["item_id"] = item_id
        return {"item_id": item_id, "item_sku": None, "price": "2.99", "quantity": "200",
                "sold": "0", "listing_type": "FixedPriceItem", "title": TITLE,
                "description": "", "pictures": [], "picture_name": "Farbe",
                "picture_sets": {},
                "variations": [
                    {"sku": "12", "price": "2.99", "quantity": 100, "sold": 0,
                     "specifics": {"Farbe": "Weiß"}},
                    {"sku": "13", "price": "2.99", "quantity": 100, "sold": 0,
                     "specifics": {"Farbe": "Schwarz"}}]}

    monkeypatch.setattr(ebay_listing_service, "get_item_variations", fake_variations)
    response = client.get(f"/ebay/listing-editor/{white}", headers=headers)
    assert response.status_code == 200
    assert seen["item_id"] == ITEM
    assert [v["sku"] for v in response.json()["variations"]] == ["12", "13"]
