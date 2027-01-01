"""Short product numbers (1, 2, 3, ...) instead of the long eBay item
number as SKU, synced to eBay in the same operation. There is no shelf
place (Regalplatz) any more: the SKU is the one number, and a short SKU
a product already carries is kept."""

import uuid
from datetime import datetime, timezone

from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.models.product import Product
from app.services import ebay_listing_service


def _tenant(client, headers):
    return uuid.UUID(client.get("/auth/me", headers=headers).json()["tenant_id"])


def _product(db, tenant_id, sku, title="Produkt", **kw):
    product = Product(tenant_id=tenant_id, sku=sku, title=title, **kw)
    db.add(product)
    db.commit()
    return product.id


def _account(db, tenant_id):
    db.add(EbayAccount(tenant_id=tenant_id, ebay_user_id="seller",
                       environment="PRODUCTION", status="CONNECTED"))
    db.commit()


def _petar_like(client, register):
    """Short SKUs already in place (incl. a 3-pack "5-3"), products still
    carrying the long eBay item number, and a scheduled product (SKU 14)
    whose number stays reserved."""
    headers, _ = register()
    tenant_id = _tenant(client, headers)
    with SessionLocal() as db:
        _account(db, tenant_id)
        _product(db, tenant_id, "1", "Aux Weiß", ebay_item_id="920300611237")
        _product(db, tenant_id, "2", "Aux Schwarz", ebay_item_id="920300611237")
        _product(db, tenant_id, "5", "USB-C Stecker", ebay_item_id="920131669100")
        _product(db, tenant_id, "5-3", "USB-C Stecker 3 Stück", ebay_item_id="920317219721")
        _product(db, tenant_id, "11", "Hub", ebay_item_id="920316246191")
        _product(db, tenant_id, "920145964090", "Ladekabel", ebay_item_id="920145964090")
        _product(db, tenant_id, "14", "OTG geplant", ebay_item_id="920302291835",
                 ebay_ended_at=datetime.now(timezone.utc))
    return headers, tenant_id


def test_preview_keeps_short_sku_and_fills_lowest_free(client, register):
    headers, _ = _petar_like(client, register)
    r = client.post("/products/renumber-skus", headers=headers, json={"dry_run": True})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["applied"] is False
    mapping = {i["title"]: (i["old_sku"], i["new_sku"]) for i in data["items"]}
    assert mapping == {
        "Aux Weiß": ("1", "1"),
        "Aux Schwarz": ("2", "2"),
        "USB-C Stecker": ("5", "5"),
        "USB-C Stecker 3 Stück": ("5-3", "5-3"),
        "Hub": ("11", "11"),
        # Lowest free number; 14 stays reserved for the scheduled product.
        "Ladekabel": ("920145964090", "3"),
    }
    assert data["changed"] == 1 and data["unchanged"] == 5
    assert all("shelf" not in i for i in data["items"])
    # Preview writes nothing.
    skus = {p["sku"] for p in client.get("/products", headers=headers).json()}
    assert "920145964090" in skus and "3" not in skus


def test_apply_sends_each_number_to_ebay_and_saves(client, register, monkeypatch):
    headers, tenant_id = _petar_like(client, register)
    calls = []
    monkeypatch.setattr(ebay_listing_service, "revise_sku",
                        lambda a, db, item, old, new: calls.append((item, old, new)) or None)
    r = client.post("/products/renumber-skus", headers=headers, json={"dry_run": False})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["changed"] == 1 and data["unchanged"] == 5
    assert data["failed"] == [] and data["skipped"] == []
    # Every offered product was sent, unchanged ones included, so a number
    # eBay never got is healed. The scheduled product was not touched.
    assert ("920145964090", "920145964090", "3") in calls
    assert ("920317219721", "5-3", "5-3") in calls
    assert all(item != "920302291835" for item, _, _ in calls)
    with SessionLocal() as db:
        skus = {p.title: p.sku for p in db.query(Product).filter_by(tenant_id=tenant_id)}
    assert skus == {"Aux Weiß": "1", "Aux Schwarz": "2", "USB-C Stecker": "5",
                    "USB-C Stecker 3 Stück": "5-3", "Hub": "11",
                    "Ladekabel": "3", "OTG geplant": "14"}


def test_ebay_refusal_leaves_product_unchanged_on_both_sides(client, register, monkeypatch):
    headers, tenant_id = _petar_like(client, register)

    def refuse_one(account, db, item, old, new):
        return "eBay sagt nein" if item == "920145964090" else None

    monkeypatch.setattr(ebay_listing_service, "revise_sku", refuse_one)
    data = client.post("/products/renumber-skus", headers=headers,
                       json={"dry_run": False}).json()
    assert [f["title"] for f in data["failed"]] == ["Ladekabel"]
    assert "eBay sagt nein" in data["failed"][0]["error"]
    with SessionLocal() as db:
        skus = {p.title: p.sku for p in db.query(Product).filter_by(tenant_id=tenant_id)}
    assert skus["Ladekabel"] == "920145964090"
    assert len(set(skus.values())) == len(skus)


def test_reserved_number_of_scheduled_product_not_handed_out(client, register):
    headers, _ = register()
    tenant_id = _tenant(client, headers)
    with SessionLocal() as db:
        _product(db, tenant_id, "1", "Geplant", ebay_item_id="920000000009",
                 ebay_ended_at=datetime.now(timezone.utc),
                 ebay_listing_end_at=datetime(2027, 1, 5, tzinfo=timezone.utc))
        _product(db, tenant_id, "920000000001", "Neu", ebay_item_id="920000000001")
    data = client.post("/products/renumber-skus", headers=headers,
                       json={"dry_run": True}).json()
    assert [(i["title"], i["new_sku"]) for i in data["items"]] == [("Neu", "2")]
    assert data["reserved_freed"] == []


def test_create_without_sku_gets_next_short_number(client, register):
    headers, _ = register()
    first = client.post("/products", headers=headers, json={"title": "A"}).json()
    second = client.post("/products", headers=headers,
                         json={"title": "B", "sku": ""}).json()
    assert (first["sku"], second["sku"]) == ("1", "2")
    own = client.post("/products", headers=headers,
                      json={"title": "C", "sku": "MEINE-SKU"}).json()
    assert own["sku"] == "MEINE-SKU"  # a trader's own SKU is kept
    assert "shelf_location" not in own
