"""Notices offered products whose eBay listing is gone (ended, deleted, sold out without
out-of-stock control) and moves them to their own list.

Nothing is deleted: the product row, its orders, stock and costs stay as they are, so
profit and accounting do not change. Only `ebay_ended_at` is set. When the listing shows
up among the active ones again (relisted under the same SKU or item number), the mark is
taken away and the product is offered again.

Only products that were on eBay are marked: the listing was seen here before, the SKU is
an eBay item number, or eBay orders were imported for it. Goods the seller only keeps in
the shop are never touched.
"""

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.order import Order, OrderItem
from app.models.product import Product
from app.services import listing_snapshot_service


def _keys(listing: dict) -> set[str]:
    keys = {listing.get("item_id"), listing.get("sku")}
    keys.update(listing.get("variation_skus") or [])
    return {k for k in keys if k}


def _looks_like_item_number(sku: str) -> bool:
    return sku.isdigit() and len(sku) == 12


def update(db: Session, tenant_id, listings: list[dict]) -> dict:
    """listings: ALL active listings of ALL the tenant's eBay accounts. Call it only after a
    complete read; with one account missing, its products would look ended."""
    result = {"ended": 0, "back": 0}
    if not listings:
        # An empty answer is far more likely a hiccup than a seller who ended everything.
        return result

    by_key: dict[str, dict] = {}
    for listing in listings:
        for key in _keys(listing):
            by_key.setdefault(key, listing)

    products = db.query(Product).filter(
        Product.tenant_id == tenant_id, Product.active.is_(True),
        Product.unlisted.is_(False), Product.merged_into.is_(None)).all()
    sold_on_ebay = {
        product_id for (product_id,) in db.query(OrderItem.product_id)
        .join(Order, Order.id == OrderItem.order_id)
        .filter(Order.tenant_id == tenant_id, Order.ebay_account_id.isnot(None),
                OrderItem.product_id.isnot(None))
        .distinct()
    }

    for product in products:
        listing = by_key.get(product.sku) or (by_key.get(product.ebay_item_id) if product.ebay_item_id else None)
        if listing:
            if product.ebay_item_id != listing["item_id"]:
                product.ebay_item_id = listing["item_id"]
            if product.ebay_ended_at is not None:
                product.ebay_ended_at = None
                result["back"] += 1
            if listing.get("end_time") and product.ebay_listing_end_at != listing["end_time"]:
                product.ebay_listing_end_at = listing["end_time"]
            # Partial sync data only ever ADDS to the snapshot (merge rule:
            # nothing non-empty is replaced by less, pictures never shrink).
            listing_snapshot_service.store(product, {
                "item_id": listing["item_id"], "title": listing.get("title"),
                "price": str(listing["price"]) if listing.get("price") is not None else None,
                "pictures": [listing["image_url"]] if listing.get("image_url") else []})
            continue
        if product.ebay_ended_at is not None:
            continue
        was_on_ebay = (product.ebay_item_id is not None or _looks_like_item_number(product.sku)
                       or product.id in sold_on_ebay)
        if was_on_ebay:
            product.ebay_ended_at = func.now()
            result["ended"] += 1

    if result["ended"] or result["back"] or db.dirty:
        db.commit()
    return result
