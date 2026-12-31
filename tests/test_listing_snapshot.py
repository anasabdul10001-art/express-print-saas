from decimal import Decimal
from types import SimpleNamespace

from app.services import listing_snapshot_service as snap


def product(**kw):
    base = dict(title="Mein Titel", image_url="a.jpg", selling_price=Decimal("4.19"),
                purchase_price=Decimal("0.78"), listing_snapshot=None, listing_snapshot_at=None)
    return SimpleNamespace(**{**base, **kw})


FULL = {"item_id": "111", "title": "Hub Titel", "description": "Beschreibung",
        "pictures": ["1.jpg", "2.jpg", "3.jpg"], "specifics": {"Marke": "Markenlos"},
        "price": "4.19", "category_id": "123", "condition": "Neu",
        "shipping": {"service": "DE_Brief", "cost": "0.00"}}


def test_end_and_relist_keeps_everything():
    p = product()
    snap.store(p, FULL)
    # partial sync after ending: one picture, no description/title
    snap.store(p, {"item_id": "111", "pictures": ["1.jpg"]})
    kept = snap.load(p)
    assert kept["description"] == "Beschreibung"
    assert kept["pictures"] == ["1.jpg", "2.jpg", "3.jpg"]
    assert kept["title"] == "Hub Titel" and kept["specifics"] == {"Marke": "Markenlos"}
    # relist only changes the item number
    snap.store(p, {"item_id": "222"})
    kept = snap.load(p)
    assert kept["item_id"] == "222" and len(kept["pictures"]) == 3
    assert p.purchase_price == Decimal("0.78")  # EK untouched


def test_partial_import_never_erases_local():
    p = product()
    snap.store(p, {"title": "", "description": None, "pictures": [], "price": None})
    assert p.title == "Mein Titel" and p.image_url == "a.jpg"
    assert p.selling_price == Decimal("4.19")


def test_snapshot_fills_empty_fields_only():
    p = product(title="", image_url=None, selling_price=None)
    snap.store(p, FULL)
    assert p.title == "Hub Titel" and p.image_url == "1.jpg"
    assert p.selling_price == Decimal("4.19")


def test_from_draft_before_delete():
    data = snap.from_draft({"title": "T", "description": "D", "picture_urls": ["x.jpg", "y.jpg"],
                            "specifics": {"Marke": "M"}, "price": Decimal("3.49"), "quantity": 40,
                            "category_id": "9", "condition_id": 1000,
                            "shipping_service": "DE_Brief", "shipping_cost": Decimal("0")}, "999")
    assert data["pictures"] == ["x.jpg", "y.jpg"] and data["description"] == "D"
