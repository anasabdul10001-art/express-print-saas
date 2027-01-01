"""Regalplatz (shelf place) was abolished 2027-01-01: the SKU is the one
number, printed on the label and shown on orders/pick list. No UI page or
visible API schema may offer a shelf field again."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_no_regalplatz_in_the_ui():
    for page in ("frontend/app/products.html", "frontend/app/orders.html",
                 "frontend/app/new-listing.html", "frontend/translations.js"):
        text = (ROOT / page).read_text(encoding="utf-8")
        assert "Regalplatz" not in text, page
        assert "shelf_location" not in text, page
        assert "field-shelf" not in text, page


def test_orders_and_products_api_carry_sku_not_shelf():
    from app.schemas.order import OrderItemOut
    from app.schemas.product import ProductCreate, ProductOut, ProductUpdate

    assert "sku" in OrderItemOut.model_fields
    assert "shelf_location" not in OrderItemOut.model_fields
    for schema in (ProductCreate, ProductUpdate, ProductOut):
        assert "shelf_location" not in schema.model_fields, schema.__name__
