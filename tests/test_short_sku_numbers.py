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
        "Ladekabel": ("920145964090", "4"),  # lowest free number, 14 stays reserved
    }
    assert data["changed"] == 5 and data["unchanged"] == 1
    # Preview writes nothing.
    skus = {p["sku"] for p in client.get("/products", headers=headers).json()}
    assert "920218558787" in skus and "3" not in skus


def _petar_live_shape(client, register):
    """The exact live shape behind the wrong preview of 2026-12-28: the
    variation products (Weiß SKU 12 shelf 1, Schwarz SKU 13 shelf 2) are
    still marked as stock goods, while parent-like duplicate rows titled
    like the variations (SKU = the item number, no shelf place) are the
    offered rows. The preview read those duplicates, so it showed the
    long item number as old SKU and handed the variations 13/14 and the
    shelf-less Ladekabel the free-looking 1."""
    headers, _ = register()
    tenant_id = _tenant(client, headers)
    item = "920300611237"
    title = "USB-C auf 3,5 mm Adapter Nylon Kopfhörer Buchse"
    with SessionLocal() as db:
        _account(db, tenant_id)
        # Real variation products, in stock state.
        _product(db, tenant_id, "12", f"{title} – Farbe: Weiß",
                 shelf_location="1", ebay_item_id=item, unlisted=True)
        _product(db, tenant_id, "13", f"{title} – Farbe: Schwarz",
                 shelf_location="2", ebay_item_id=item, unlisted=True)
        # Parent-like duplicates of the variations, offered, no shelf.
        _product(db, tenant_id, item, f"{title} – Farbe: Weiß", ebay_item_id=item)
        _product(db, tenant_id, item, f"{title} – Farbe: Schwarz", ebay_item_id=item)
        _product(db, tenant_id, "920218558787", "Aux 8-Pin", shelf_location="3", ebay_item_id="920218558787")
        _product(db, tenant_id, "920131593506", "8-Pin Buchse", shelf_location="4", ebay_item_id="920131593506")
        _product(db, tenant_id, "920131669100", "USB-C Stecker", shelf_location="5", ebay_item_id="920131669100")
        _product(db, tenant_id, "920131841385", "USB-C Buchse", shelf_location="8", ebay_item_id="920131841385")
        _product(db, tenant_id, "920154196490", "SD Kartenleser", shelf_location="9", ebay_item_id="920154196490")
        _product(db, tenant_id, "920154224545", "3in1 Kartenleser", shelf_location="10", ebay_item_id="920154224545")
        _product(db, tenant_id, "11", "Hub", shelf_location="11", ebay_item_id="920259331290")
        _product(db, tenant_id, "920262564198", "2 in 1", shelf_location="12", ebay_item_id="920262564198")
        _product(db, tenant_id, "920145964090", "Ladekabel", ebay_item_id="920145964090")
        _product(db, tenant_id, "14", "OTG geplant", ebay_item_id="920302291835",
                 ebay_ended_at=datetime.now(timezone.utc))
    return headers, tenant_id


def test_preview_reads_variation_sku_and_shelf_not_parent_duplicate(client, register):
    headers, _ = _petar_live_shape(client, register)
    data = client.post("/products/renumber-skus", headers=headers,
                       json={"dry_run": True}).json()
    mapping = {i["title"]: (i["old_sku"], i["new_sku"]) for i in data["items"]}
    assert len(data["items"]) == 11
    # Each variation's own old SKU and shelf place, never the item number.
    assert mapping["USB-C auf 3,5 mm Adapter Nylon Kopfhörer Buchse – Farbe: Weiß"] == ("12", "1")
    assert mapping["USB-C auf 3,5 mm Adapter Nylon Kopfhörer Buchse – Farbe: Schwarz"] == ("13", "2")
    assert all(old != "920300611237" for old, _ in mapping.values())
    assert mapping["Hub"] == ("11", "11")
    # No shelf: the lowest free number (6; 1-5 and 8-12 are shelf places),
    # and 14 stays reserved for the scheduled one.
    assert mapping["Ladekabel"] == ("920145964090", "6")
    assert "OTG geplant" not in mapping


def test_apply_renumbers_variation_products_not_parent_duplicates(client, register, monkeypatch):
    headers, tenant_id = _petar_live_shape(client, register)
    calls = []
    monkeypatch.setattr(ebay_listing_service, "revise_sku",
                        lambda a, db, item, old, new: calls.append((item, old, new)) or None)
    data = client.post("/products/renumber-skus", headers=headers,
                       json={"dry_run": False}).json()
    assert data["failed"] == [] and data["skipped"] == []
    assert ("920300611237", "12", "1") in calls
    assert ("920300611237", "13", "2") in calls
    assert all(old != "920300611237" for _, old, _ in calls)
    with SessionLocal() as db:
        rows = db.query(Product).filter_by(tenant_id=tenant_id).all()
    by_title = {}
    for row in rows:
        by_title.setdefault(row.title, []).append(row)
    white = [r for r in by_title["USB-C auf 3,5 mm Adapter Nylon Kopfhörer Buchse – Farbe: Weiß"]
             if r.sku != "920300611237"]
    assert [(r.sku, r.unlisted) for r in white] == [("1", False)]
    # The parent-like duplicates and the scheduled product are untouched.
    assert sum(1 for r in rows if r.sku == "920300611237") == 2
    assert [r.sku for r in rows if r.title == "OTG geplant"] == ["14"]
    assert [r.sku for r in rows if r.title == "Ladekabel"] == ["6"]


def test_preview_variation_shelf_text_and_ended_blockers(client, register):
    """The live preview after PR #290 (2026-12-28 23:52): shelf products
    3,4,5,8,9,10,11,12 and Ladekabel 13 were right, but the variations
    got Schwarz 13->15 and Weiß 12->16 although the Produkte list shows
    Regalplatz 1 (Weiß) and 2 (Schwarz). Their shelf text is not a plain
    number, and ended products still hold SKUs 1/2 -- neither may push a
    variation past its shelf place. The scheduled 14 stays reserved."""
    headers, _ = register()
    tenant_id = _tenant(client, headers)
    item = "920300611237"
    title = "USB-C auf 3,5 mm Adapter Nylon Kopfhörer Buchse"
    with SessionLocal() as db:
        _account(db, tenant_id)
        _product(db, tenant_id, "12", f"{title} – Farbe: Weiß",
                 shelf_location="1 - Weiß", ebay_item_id=item)
        _product(db, tenant_id, "13", f"{title} – Farbe: Schwarz",
                 shelf_location="Schwarz 2", ebay_item_id=item)
        # Ended products still holding the shelf numbers as SKU.
        _product(db, tenant_id, "1", "Alt Weiß", ebay_item_id="920000000101",
                 ebay_ended_at=datetime.now(timezone.utc))
        _product(db, tenant_id, "2", "Alt Schwarz", ebay_item_id="920000000102",
                 ebay_ended_at=datetime.now(timezone.utc))
        _product(db, tenant_id, "920218558787", "Aux 8-Pin", shelf_location="3", ebay_item_id="920218558787")
        _product(db, tenant_id, "920131593506", "8-Pin Buchse", shelf_location="4", ebay_item_id="920131593506")
        _product(db, tenant_id, "920131669100", "USB-C Stecker", shelf_location="5", ebay_item_id="920131669100")
        _product(db, tenant_id, "920131841385", "USB-C Buchse", shelf_location="8", ebay_item_id="920131841385")
        _product(db, tenant_id, "920154196490", "SD Kartenleser", shelf_location="9", ebay_item_id="920154196490")
        _product(db, tenant_id, "920154224545", "3in1 Kartenleser", shelf_location="10", ebay_item_id="920154224545")
        _product(db, tenant_id, "11", "Hub", shelf_location="11", ebay_item_id="920259331290")
        _product(db, tenant_id, "920262564198", "2 in 1", shelf_location="12", ebay_item_id="920262564198")
        _product(db, tenant_id, "920145964090", "Ladekabel", ebay_item_id="920145964090")
        _product(db, tenant_id, "14", "OTG geplant", ebay_item_id="920302291835",
                 ebay_ended_at=datetime.now(timezone.utc),
                 ebay_listing_end_at=datetime(2027, 1, 5, tzinfo=timezone.utc))
    data = client.post("/products/renumber-skus", headers=headers,
                       json={"dry_run": True}).json()
    # Weiß (shelf 1) before Schwarz (shelf 2), exact expected preview.
    assert [(i["old_sku"], i["new_sku"]) for i in data["items"]] == [
        ("12", "1"), ("13", "2"), ("920218558787", "3"),
        ("920131593506", "4"), ("920131669100", "5"),
        ("920145964090", "6"),
        ("920131841385", "8"), ("920154196490", "9"),
        ("920154224545", "10"), ("11", "11"), ("920262564198", "12"),
    ]
    assert {f["sku"] for f in data["reserved_freed"]} == {"1", "2"}


def test_apply_frees_ended_blocker_and_keeps_scheduled(client, register, monkeypatch):
    headers, _ = register()
    tenant_id = _tenant(client, headers)
    with SessionLocal() as db:
        _account(db, tenant_id)
        _product(db, tenant_id, "12", "Aux Weiß", shelf_location="1 (Weiß)",
                 ebay_item_id="920300611237")
        _product(db, tenant_id, "1", "Alt", ebay_item_id="920000000101",
                 ebay_ended_at=datetime.now(timezone.utc))
        _product(db, tenant_id, "14", "OTG geplant", ebay_item_id="920302291835",
                 ebay_ended_at=datetime.now(timezone.utc),
                 ebay_listing_end_at=datetime(2027, 1, 5, tzinfo=timezone.utc))
    calls = []
    monkeypatch.setattr(ebay_listing_service, "revise_sku",
                        lambda a, db, item, old, new: calls.append((item, old, new)) or None)
    data = client.post("/products/renumber-skus", headers=headers,
                       json={"dry_run": False}).json()
    assert data["failed"] == [] and data["skipped"] == []
    assert calls == [("920300611237", "12", "1")]
    with SessionLocal() as db:
        rows = {r.title: r.sku for r in db.query(Product).filter_by(tenant_id=tenant_id)}
    # No doubled SKU: the ended blocker was renamed locally, the
    # scheduled product keeps 14 untouched.
    assert rows == {"Aux Weiß": "1", "Alt": "1-alt", "OTG geplant": "14"}


def test_shelf_inherited_from_duplicate_row(client, register):
    """Shelf typed on the stock/duplicate row of a variation, empty on
    the offered row: the preview still numbers by that shelf place."""
    headers, _ = register()
    tenant_id = _tenant(client, headers)
    item = "920300611237"
    title = "Aux – Farbe: Weiß"
    with SessionLocal() as db:
        _account(db, tenant_id)
        _product(db, tenant_id, "12", title, ebay_item_id=item)
        _product(db, tenant_id, "12", title, shelf_location="Regalplatz 1",
                 ebay_item_id=item, unlisted=True)
        _product(db, tenant_id, "13", "Aux – Farbe: Schwarz",
                 shelf_location="2", ebay_item_id=item)
    data = client.post("/products/renumber-skus", headers=headers,
                       json={"dry_run": True}).json()
    mapping = {i["title"]: i["new_sku"] for i in data["items"]}
    assert mapping == {title: "1", "Aux – Farbe: Schwarz": "2"}


def test_shelf_word_counts_but_shelf_code_does_not(client, register):
    headers, _ = register()
    tenant_id = _tenant(client, headers)
    with SessionLocal() as db:
        _product(db, tenant_id, "920000000007", "Regalprodukt",
                 shelf_location="Regalplatz 7", ebay_item_id="920000000007")
        _product(db, tenant_id, "920000000008", "Codeprodukt",
                 shelf_location="A3-14", ebay_item_id="920000000008")
    data = client.post("/products/renumber-skus", headers=headers,
                       json={"dry_run": True}).json()
    mapping = {i["title"]: i["new_sku"] for i in data["items"]}
    # A code is no shelf number, so the product fills the lowest free one.
    assert mapping == {"Regalprodukt": "7", "Codeprodukt": "1"}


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
                    "2 in 1": "12", "Ladekabel": "4", "OTG geplant": "14"}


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
    assert skus["Aux Weiß"] == "1" and skus["Ladekabel"] == "4"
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


def test_reserved_number_of_scheduled_product_not_handed_out(client, register):
    """A scheduled listing's number is already set at eBay and goes live
    with it, so a shelf place may not take it over. (An ended product's
    number is freed instead -- see the blocker tests above.)"""
    headers, _ = register()
    tenant_id = _tenant(client, headers)
    with SessionLocal() as db:
        _product(db, tenant_id, "1", "Geplant", ebay_item_id="920000000009",
                 ebay_ended_at=datetime.now(timezone.utc),
                 ebay_listing_end_at=datetime(2027, 1, 5, tzinfo=timezone.utc))
        _product(db, tenant_id, "920000000001", "Neu", shelf_location="1",
                 ebay_item_id="920000000001")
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


def _petar_verified_shape(client, register):
    """Verified live shape, read-only diagnosis 2026-12-29: the aux
    variations have NO shelf place at all (REGALPLATZ "—", Weiß SKU 12,
    Schwarz SKU 13, qty 100 each); shelf products 3,4,5,8,9,10,11,12;
    Ladekabel without shelf; ended products on shelf 6 and 2 with long
    SKUs; scheduled OTG Kartenleser SKU 14 in the ended tab; deactivated
    SKUs 8PIN-35MM-WEISS and 123 (shelf A3-45). No product holds SKU
    "1" or "2". The old plan deferred no-shelf products after the
    highest number, so the preview showed Schwarz 13->15, Weiß 12->16
    and Ladekabel 13 while 1 and 2 stood empty."""
    headers, _ = register()
    tenant_id = _tenant(client, headers)
    item = "920300611237"
    title = "USB-C auf 3,5 mm Adapter Nylon Kopfhörer Buchse"
    with SessionLocal() as db:
        _account(db, tenant_id)
        _product(db, tenant_id, "12", f"{title} – Farbe: Weiß",
                 ebay_item_id=item, stock_quantity=100)
        _product(db, tenant_id, "13", f"{title} – Farbe: Schwarz",
                 ebay_item_id=item, stock_quantity=100)
        _product(db, tenant_id, "920218558787", "Aux 8-Pin", shelf_location="3", ebay_item_id="920218558787")
        _product(db, tenant_id, "920131593506", "8-Pin Buchse", shelf_location="4", ebay_item_id="920131593506")
        _product(db, tenant_id, "920131669100", "USB-C Stecker", shelf_location="5", ebay_item_id="920131669100")
        _product(db, tenant_id, "920131841385", "USB-C Buchse", shelf_location="8", ebay_item_id="920131841385")
        _product(db, tenant_id, "920154196490", "SD Kartenleser", shelf_location="9", ebay_item_id="920154196490")
        _product(db, tenant_id, "920154224545", "3in1 Kartenleser", shelf_location="10", ebay_item_id="920154224545")
        _product(db, tenant_id, "11", "Hub", shelf_location="11", ebay_item_id="920259331290")
        _product(db, tenant_id, "920262564198", "2 in 1", shelf_location="12", ebay_item_id="920262564198")
        _product(db, tenant_id, "920145964090", "Ladekabel", ebay_item_id="920145964090")
        # Ended, shelf 6 and 2, long SKUs: not renumbered, no number held.
        _product(db, tenant_id, "920179866330", "Beendet Regal 6", shelf_location="6",
                 ebay_item_id="920179866330", stock_quantity=0,
                 ebay_ended_at=datetime.now(timezone.utc))
        _product(db, tenant_id, "920123322554", "Beendet Regal 2", shelf_location="2",
                 ebay_item_id="920123322554", stock_quantity=0,
                 ebay_ended_at=datetime.now(timezone.utc))
        _product(db, tenant_id, "14", "OTG geplant", ebay_item_id="920302291835",
                 ebay_ended_at=datetime.now(timezone.utc),
                 ebay_listing_end_at=datetime(2027, 1, 5, tzinfo=timezone.utc))
        _product(db, tenant_id, "8PIN-35MM-WEISS", "Deaktiviert Weiß", active=False)
        _product(db, tenant_id, "123", "Mobil", shelf_location="A3-45", active=False)
    return headers, tenant_id


def test_preview_no_shelf_variants_fill_from_one(client, register):
    headers, _ = _petar_verified_shape(client, register)
    data = client.post("/products/renumber-skus", headers=headers,
                       json={"dry_run": True}).json()
    # Numbers start at 1 and go up, Weiß before Schwarz; 7 stays free
    # (no product for it), the scheduled 14 is not in the preview.
    assert [(i["old_sku"], i["new_sku"]) for i in data["items"]] == [
        ("12", "1"), ("13", "2"), ("920218558787", "3"),
        ("920131593506", "4"), ("920131669100", "5"),
        ("920145964090", "6"), ("920131841385", "8"),
        ("920154196490", "9"), ("920154224545", "10"),
        ("11", "11"), ("920262564198", "12"),
    ]
    assert data["reserved_freed"] == []


def test_apply_no_shelf_number_becomes_shelf_place(client, register, monkeypatch):
    headers, tenant_id = _petar_verified_shape(client, register)
    calls = []
    monkeypatch.setattr(ebay_listing_service, "revise_sku",
                        lambda a, db, item, old, new: calls.append((item, old, new)) or None)
    data = client.post("/products/renumber-skus", headers=headers,
                       json={"dry_run": False}).json()
    assert data["failed"] == [] and data["skipped"] == []
    assert ("920300611237", "12", "1") in calls
    assert ("920300611237", "13", "2") in calls
    assert all(item != "920302291835" for item, _, _ in calls)
    with SessionLocal() as db:
        rows = {r.title: (r.sku, r.shelf_location)
                for r in db.query(Product).filter_by(tenant_id=tenant_id)}
    title = "USB-C auf 3,5 mm Adapter Nylon Kopfhörer Buchse"
    # The number became the shelf place for the three no-shelf products.
    assert rows[f"{title} – Farbe: Weiß"] == ("1", "1")
    assert rows[f"{title} – Farbe: Schwarz"] == ("2", "2")
    assert rows["Ladekabel"] == ("6", "6")
    # Entered shelf places and non-offered products are untouched.
    assert rows["Hub"] == ("11", "11")
    assert rows["Mobil"] == ("123", "A3-45")
    assert rows["OTG geplant"][0] == "14"
    assert rows["Beendet Regal 6"] == ("920179866330", "6")
    assert rows["Beendet Regal 2"] == ("920123322554", "2")
    skus = [sku for sku, _ in rows.values()]
    assert len(set(skus)) == len(skus)
