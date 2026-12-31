"""Local snapshot of a product's eBay listing, so ending a listing loses nothing.

The products table alone keeps one picture and no description/specifics, and
the creation draft is deleted on publish -- so an ended listing used to come
back with one picture, no description and a foreign title. The snapshot (JSON
on the product) is filled on publish, whenever the editor reads the listing
(GetItem, also for ended items), before ending and before relisting.

Merge rule: a non-empty local value is never replaced by an empty/partial one,
and the picture list only ever grows (union, new order first). Prices/EK on
the product itself are never touched here; the snapshot only fills fields
that are empty locally (title/image/selling price).
"""

import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

FIELDS = ("item_id", "title", "description", "specifics", "item_specifics", "price", "quantity",
          "category_id", "category_name", "condition", "shipping", "variations",
          "picture_name", "picture_sets")


def _clean(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, (list, dict)):
        return value or None
    return value


def merge(old: dict | None, new: dict) -> dict:
    """New data wins where it actually has something; pictures never shrink."""
    out = dict(old or {})
    for key in FIELDS:
        value = _clean(new.get(key))
        if value is not None:
            out[key] = value
    pictures = []
    for url in list(new.get("pictures") or []) + list((old or {}).get("pictures") or []):
        if url and url not in pictures:
            pictures.append(url)
    if pictures:
        out["pictures"] = pictures
    return out


def load(product) -> dict:
    try:
        return json.loads(product.listing_snapshot) if product.listing_snapshot else {}
    except (ValueError, TypeError):
        return {}


def store(product, data: dict) -> dict:
    """Merge `data` into the product's snapshot and fill empty local fields."""
    snap = merge(load(product), data)
    product.listing_snapshot = json.dumps(snap, ensure_ascii=False, default=str)
    product.listing_snapshot_at = datetime.now(timezone.utc)
    if snap.get("title") and not (product.title or "").strip():
        product.title = snap["title"][:500]
    if snap.get("pictures") and not product.image_url:
        product.image_url = snap["pictures"][0][:1000]
    if snap.get("price") and product.selling_price is None:
        try:
            product.selling_price = Decimal(str(snap["price"]))
        except InvalidOperation:
            pass
    return snap


def from_item_info(info: dict) -> dict:
    """Snapshot dict from ebay_listing_service.get_item_variations()."""
    return {key: info.get(key) for key in FIELDS} | {"pictures": info.get("pictures") or []}


def from_draft(draft: dict, item_id: str) -> dict:
    """Snapshot dict from a publish draft, before the draft row is deleted."""
    return {
        "item_id": item_id,
        "title": draft.get("title"),
        "description": draft.get("description"),
        "pictures": draft.get("picture_urls") or [],
        "specifics": draft.get("specifics") or {},
        "price": str(draft["price"]) if draft.get("price") is not None else None,
        "quantity": draft.get("quantity"),
        "category_id": draft.get("category_id"),
        "condition": draft.get("condition_id"),
        "shipping": {"service": draft.get("shipping_service"),
                     "cost": str(draft["shipping_cost"]) if draft.get("shipping_cost") is not None else None,
                     "policy_id": draft.get("shipping_policy_id")},
        "variations": draft.get("variations") or [],
    }
