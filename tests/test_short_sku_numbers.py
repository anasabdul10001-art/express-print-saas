"""Short product numbers (1, 2, 3, ...; shelf place where entered) instead
of the long eBay item number as SKU, synced to eBay in the same operation."""
import uuid
from datetime import datetime, timezone

from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.models.product import Product
from app.models.user import User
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
    """Shelf places 1,2,3,11,12 + one without shelf + a scheduled product
    (ended at eBay, SKU 14) that must keep its number reserved."""
    headers, _ = register()
    tenant_id = _tenant(client, headers)
    with SessionLocal() as db:
        _account(db, tenant_id)
        _product(db, tenant_id, "12", "Aux Weiß", shelf_location="1", ebay_item_id="920300611237")
        _product(db, tenant_id, "13", "Aux Schwarz", shelf_location="2", ebay_item_id="920300611237")
        _product(db, tenant_id, "920218558787", "Aux 8-Pin", shelf_location="3", ebay_item_id="920218558787")
        _product(db, tenant_id, "11", "Hub", shelf_location="11", ebay_item_id="920259331290")
        _product(db, tenant_id, "920262564198", "2 in 1", shelf_location="12", ebay_item_id="920262564198")
        _product(db, tenant_id, "920145964090", "Ladekabel", ebay_item_id="920145964090")
        _product(db, tenant_id, "14", "OTG geplant", ebay_item_id="920302291835",
                 ebay_ended_at=datetime.now(timezone.utc))
    return headers, tenant_id


def test_preview_number_is_shelf_place_variants_separate(client, register):
    headers, _ = _petar_like(client, register)
    r = client.post("/products/renumber-skus", headers=headers, json={"dry_run": True})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["applied"] is False
    mapping = {i["title"]: (i["old_sku"], i["new_sku"]) for i in data["items"]}
    assert mapping == {
        "Aux Weiß": ("12", "1"),
        "Aux Schwarz": ("13", "2"),
        "Aux 8-Pin": ("920218558787", "3"),
        "Hub": ("11", "11"),
        "2 in 1": ("920262564198", "12"),
        "Ladekabel": ("920145964090", "13"),  # after the highest, 14 stays reserved
    }
    assert data["changed"] == 5 and data["unchanged"] == 1
    # Preview writes nothing.
    skus = {p["sku"] for p in client.get("/products", headers=headers).json()}
    assert "920218558787" in skus and "3" not in skus


def test_apply_sends_each_number_to_ebay_and_saves(client, register, monkeypatch):
    headers, tenant_id = _petar_like(client, register)
    calls = []
    monkeypatch.setattr(ebay_listing_service, "revise_sku",
                        lambda a, db, item, old, new: calls.append((item, old, new)) or None)
    r = client.post("/products/renumber-skus", headers=headers, json={"dry_run": False})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["changed"] == 5 and data["unchanged"] == 1
    assert data["failed"] == [] and data["skipped"] == []
    # Every offered product was sent, the unchanged Hub (11) included, so a
    # number eBay never got is healed. The scheduled product was not touched.
    assert ("920300611237", "12", "1") in calls
    assert ("920300611237", "13", "2") in calls
    assert ("920259331290", "11", "11") in calls
    assert all(item != "920302291835" for item, _, _ in calls)
    with SessionLocal() as db:
        skus = {p.title: p.sku for p in db.query(Product).filter_by(tenant_id=tenant_id)}
    assert skus == {"Aux Weiß": "1", "Aux Schwarz": "2", "Aux 8-Pin": "3", "Hub": "11",
                    "2 in 1": "12", "Ladekabel": "13", "OTG geplant": "14"}


def test_ebay_refusal_leaves_product_unchanged_on_both_sides(client, register, monkeypatch):
    headers, tenant_id = _petar_like(client, register)

    def refuse_one(account, db, item, old, new):
        return "eBay sagt nein" if item == "920218558787" else None

    monkeypatch.setattr(ebay_listing_service, "revise_sku", refuse_one)
    data = client.post("/products/renumber-skus", headers=headers,
                       json={"dry_run": False}).json()
    assert [f["title"] for f in data["failed"]] == ["Aux 8-Pin"]
    assert "eBay sagt nein" in data["failed"][0]["error"]
    with SessionLocal() as db:
        skus = {p.title: p.sku for p in db.query(Product).filter_by(tenant_id=tenant_id)}
    # Refused product keeps its old number; the others still renumbered,
    # and no number is used twice.
    assert skus["Aux 8-Pin"] == "920218558787"
    assert skus["Aux Weiß"] == "1" and skus["Ladekabel"] == "13"
    assert len(set(skus.values())) == len(skus)


def test_dependent_product_skipped_when_number_stays_held(client, register, monkeypatch):
    headers, _ = register()
    tenant_id = _tenant(client, headers)
    with SessionLocal() as db:
        _account(db, tenant_id)
        # A (shelf 1) wants number 1, still held by B (SKU 1, shelf 2 -> 2).
        _product(db, tenant_id, "920000000001", "A", shelf_location="1", ebay_item_id="920000000001")
        _product(db, tenant_id, "1", "B", shelf_location="2", ebay_item_id="920000000002")

    def refuse_b(account, db, item, old, new):
        return "nein" if item == "920000000002" else None

    monkeypatch.setattr(ebay_listing_service, "revise_sku", refuse_b)
    data = client.post("/products/renumber-skus", headers=headers,
                       json={"dry_run": False}).json()
    assert [f["title"] for f in data["failed"]] == ["B"]
    assert [s["title"] for s in data["skipped"]] == ["A"]
    skus = {p["title"]: p["sku"] for p in client.get("/products", headers=headers).json()}
    assert skus == {"A": "920000000001", "B": "1"}  # never two products with number 1


def test_no_shelf_places_numbers_from_one(client, register, monkeypatch):
    headers, _ = register()
    tenant_id = _tenant(client, headers)
    with SessionLocal() as db:
        _product(db, tenant_id, "920000000003", "C")
        _product(db, tenant_id, "920000000001", "A")
        _product(db, tenant_id, "MEINE-SKU", "B")
    data = client.post("/products/renumber-skus", headers=headers,
                       json={"dry_run": True}).json()
    assert [i["new_sku"] for i in data["items"]] == ["1", "2", "3"]


def test_reserved_number_of_ended_product_not_handed_out(client, register):
    headers, _ = register()
    tenant_id = _tenant(client, headers)
    with SessionLocal() as db:
        _product(db, tenant_id, "1", "Beendet", ebay_item_id="920000000009",
                 ebay_ended_at=datetime.now(timezone.utc))
        _product(db, tenant_id, "920000000001", "Neu", shelf_location="1",
                 ebay_item_id="920000000001")
    data = client.post("/products/renumber-skus", headers=headers,
                       json={"dry_run": True}).json()
    assert [(i["title"], i["new_sku"]) for i in data["items"]] == [("Neu", "2")]


def test_create_without_sku_gets_next_short_number(client, register):
    headers, _ = register()
    first = client.post("/products", headers=headers, json={"title": "A"}).json()
    second = client.post("/products", headers=headers,
                         json={"title": "B", "sku": ""}).json()
    assert (first["sku"], second["sku"]) == ("1", "2")
    own = client.post("/products", headers=headers,
                      json={"title": "C", "sku": "MEINE-SKU"}).json()
    assert own["sku"] == "MEINE-SKU"  # a trader's own SKU is kept


def test_import_assigns_short_number_and_sends_it(client, register, monkeypatch):
    headers, _ = register()
    tenant_id = _tenant(client, headers)
    with SessionLocal() as db:
        _account(db, tenant_id)
        _product(db, tenant_id, "14", "Vorhanden")
    calls = []
    monkeypatch.setattr(ebay_listing_service, "revise_sku",
                        lambda a, db, item, old, new: calls.append((item, old, new)) or None)
    with SessionLocal() as db:
        account = db.query(EbayAccount).first()
        result = ebay_listing_service.import_listings(account, tenant_id, db, [
            {"item_id": "920000000100", "sku": None, "title": "Ohne SKU", "price": None,
             "available": 3, "image_url": None, "variation_skus": []},
            {"item_id": "920000000101", "sku": "EIGENE-SKU", "title": "Mit SKU", "price": None,
             "available": 1, "image_url": None, "variation_skus": []},
        ])
    assert result["short_numbers_assigned"] == 1 and result["sku_not_sent"] == []
    assert calls == [("920000000100", "920000000100", "15")]  # after the highest (14)
    with SessionLocal() as db:
        skus = {p.title: p.sku for p in db.query(Product).filter_by(tenant_id=tenant_id)}
    assert skus["Ohne SKU"] == "15" and skus["Mit SKU"] == "EIGENE-SKU"


def test_import_reports_number_ebay_refused(client, register, monkeypatch):
    headers, _ = register()
    tenant_id = _tenant(client, headers)
    with SessionLocal() as db:
        _account(db, tenant_id)
    monkeypatch.setattr(ebay_listing_service, "revise_sku",
                        lambda a, db, item, old, new: "eBay sagt nein")
    with SessionLocal() as db:
        account = db.query(EbayAccount).first()
        result = ebay_listing_service.import_listings(account, tenant_id, db, [
            {"item_id": "920000000100", "sku": None, "title": "Ohne SKU", "price": None,
             "available": 3, "image_url": None, "variation_skus": []},
        ])
    # Short number kept in NettoDesk, failure named -- never silent.
    assert result["sku_not_sent"][0]["sku"] == "1"
    assert "eBay sagt nein" in result["sku_not_sent"][0]["error"]
    with SessionLocal() as db:
        product = db.query(Product).filter_by(tenant_id=tenant_id).one()
    assert product.sku == "1" and product.ebay_item_id == "920000000100"


def test_csv_import_without_sku_assigns_short_number(client, register):
    headers, _ = register()
    csv_text = ("Artikelnummer;Titel;Menge;Preis\n"
                "920000000200;Adapter;5;2,99\n"
                "920000000201;Kabel;2;3,49\n")
    # Give the second row an own SKU via a second file shape is overkill;
    # both rows have no SKU column, both must get short numbers.
    r = client.post("/products/import-ebay-csv?dry_run=false", headers=headers,
                    files={"file": ("aktiv.csv", csv_text.encode(), "text/csv")})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["created"] == 2 and data["short_numbers_assigned"] == 2
    products = client.get("/products", headers=headers).json()
    assert sorted(p["sku"] for p in products) == ["1", "2"]
    assert {p["ebay_item_id"] for p in products} == {"920000000200", "920000000201"}
    # Importing the same file again creates nothing twice.
    again = client.post("/products/import-ebay-csv?dry_run=false", headers=headers,
                        files={"file": ("aktiv.csv", csv_text.encode(), "text/csv")}).json()
    assert again["created"] == 0


def test_products_page_has_renumber_button_with_confirmation():
    html = open("frontend/app/products.html", encoding="utf-8").read()
    assert "Kurze SKU-Nummern vergeben" in html
    assert 'id="renumber-skus-btn"' in html and "renumberSkus()" in html
    # Preview first, then the in-page "Sind Sie sicher?" confirmation
    # (askConfirm), only then apply. Cancelling changes nothing.
    assert "/products/renumber-skus" in html
    assert "await askConfirm(" in html.split("async function renumberSkus()")[1].split("const SHOPS")[0]
