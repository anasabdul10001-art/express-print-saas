"""One eBay listing with variations is ONE listing in NettoDesk, not several.

Publishing a variation listing creates one product per variation SKU (order
lines carry that SKU, so a sale takes stock from the colour actually bought),
all sharing the listing's ``ebay_item_id``. The listing import used to add a
further "parent" product on top of them: a variation listing has no listing
SKU, so the import fell back to the item number as SKU and created a product
whose stock is the listing total -- the same pieces counted a second time,
next to the variation rows.

This module names that duplicate parent so every surface can leave it out,
and merges an existing one away when the listings are imported again. The
parent row itself is never deleted: orders that were booked on it (order
lines without a SKU are stored under the item number) keep their product,
only its stock is zeroed and it is marked merged, like stock goods joined
with their listing (see routers/products.link_stock_to_listing).
"""

from sqlalchemy.orm import Session

from app.models.product import Product

COST_FIELDS = ("purchase_price", "supplier_shipping_cost", "packaging_cost")


def _state(product: Product) -> tuple:
    return (bool(product.active), bool(product.unlisted), product.ebay_ended_at is None)


def duplicate_parent_ids(products: list[Product]) -> set:
    """Ids of parent rows that only repeat a variation listing's total.

    A parent is a product whose SKU is the item number of a listing that
    other products (the variations, each with its own SKU) already belong
    to, in the same state (offered / in stock / ended / deactivated). If
    the variations are deactivated and only the parent is offered, the
    parent is the listing and stays.
    """
    variation_states: dict[str, set] = {}
    active_variations: set[str] = set()
    for product in products:
        if product.ebay_item_id and product.sku != product.ebay_item_id \
                and product.merged_into is None:
            variation_states.setdefault(product.ebay_item_id, set()).add(_state(product))
            if product.active:
                active_variations.add(product.ebay_item_id)
    return {
        product.id for product in products
        if product.merged_into is None
        and product.ebay_item_id in (None, product.sku)
        and (_state(product) in variation_states.get(product.sku, set())
             # A row titled like one variation ("… – Farbe: Weiß") whose
             # SKU is the item number is a duplicate of that variation
             # product even when the two are in different states (the
             # variation still marked as stock goods, say): it carries
             # neither the variation's SKU nor its shelf place, so no
             # surface may read it as the variation.
             or (" – " in (product.title or "")
                 and product.sku in active_variations))
    }


def without_duplicate_parents(products: list[Product]) -> list[Product]:
    parents = duplicate_parent_ids(products)
    return [p for p in products if p.id not in parents]


def merge_duplicate_parents(db: Session, tenant_id) -> int:
    """Merge existing duplicate parents into their variation listing.

    Cost data the seller typed on the parent row is copied to variations
    that have none, so nothing he entered is lost; the parent keeps its
    orders and history, only stock/active go away. Returns how many
    parents were merged. The caller commits.
    """
    products = db.query(Product).filter(
        Product.tenant_id == tenant_id, Product.merged_into.is_(None)).all()
    parents = duplicate_parent_ids(products)
    if not parents:
        return 0
    variations: dict[str, list[Product]] = {}
    for product in products:
        if product.ebay_item_id and product.sku != product.ebay_item_id:
            variations.setdefault(product.ebay_item_id, []).append(product)
    merged = 0
    for parent in products:
        if parent.id not in parents:
            continue
        siblings = variations.get(parent.sku) or []
        if not siblings:
            continue
        for sibling in siblings:
            if sibling.purchase_price is None and parent.purchase_price is not None:
                for field in COST_FIELDS:
                    setattr(sibling, field, getattr(parent, field))
            if not sibling.image_url and parent.image_url:
                sibling.image_url = parent.image_url
            if not sibling.shelf_location and parent.shelf_location:
                sibling.shelf_location = parent.shelf_location
        parent.merged_into = siblings[0].id
        parent.active = False
        parent.unlisted = False
        parent.stock_quantity = 0
        merged += 1
    return merged
