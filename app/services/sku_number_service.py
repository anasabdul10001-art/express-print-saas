"""Short product numbers (SKU) instead of the long eBay item number.

A listing without its own SKU used to be imported with the 12-digit eBay
item number as SKU. Nobody can read that number off a shipping label and
know which product to pack. This module gives every offered product a
short number instead:

* where a numeric shelf place (Regalplatz) is entered, the number IS the
  shelf place, so the number on the label is where the piece lies;
* products without a numeric shelf place get the next numbers after the
  highest one in use, in shelf/creation order -- with no shelf places at
  all that is simply 1, 2, 3, ...;
* every variation is a product of its own and gets its own number;
* products that are not offered (ended, deactivated, in stock only, a
  duplicate variation parent) keep their SKU, and their numbers stay
  reserved, so a short number is never handed out twice.

Renumbering sends each new number to the live eBay listing in the same
operation (the existing SKU sync). A product whose number eBay refuses
keeps its old SKU on both sides and is reported by name; the others are
still renumbered, each one committed only after eBay confirmed it, so
NettoDesk and eBay never silently disagree about a number.
"""

import re
import uuid

from sqlalchemy.orm import Session

from app.models.ebay_account import EbayAccount
from app.models.product import Product
from app.services import ebay_listing_service, listing_group_service

_NUMERIC = re.compile(r"^\d+$")


def shelf_number(product: Product) -> int | None:
    """The shelf place as a number, when it is a plain number ("3", not "A3-14")."""
    raw = (product.shelf_location or "").strip()
    if _NUMERIC.match(raw):
        number = int(raw)
        if 1 <= number <= 9999:
            return number
    return None


def _numeric(sku: str | None) -> int | None:
    """A short number already in use. Long numeric SKUs (the 12-digit eBay
    item number) are not short numbers and must not push the next one up."""
    raw = (sku or "").strip()
    if _NUMERIC.match(raw) and int(raw) <= 99999:
        return int(raw)
    return None


def next_number(db: Session, tenant_id, taken: set[str] | None = None) -> str:
    """The next short number for a new product: after the highest numeric
    SKU this tenant already uses, so a number is never reused."""
    used = {p.sku for p in db.query(Product.sku).filter(Product.tenant_id == tenant_id)}
    used |= taken or set()
    highest = max((_numeric(sku) or 0) for sku in used) if used else 0
    return str(highest + 1)


def _offered(products: list[Product]) -> list[Product]:
    parents = listing_group_service.duplicate_parent_ids(products)
    return [p for p in products
            if p.merged_into is None and p.active and not p.unlisted
            and p.ebay_ended_at is None and p.id not in parents]


def plan(db: Session, tenant_id) -> dict:
    """The renumbering preview: old SKU -> new short number per offered
    product, in the order the numbers are handed out. Writes nothing."""
    products = db.query(Product).filter(
        Product.tenant_id == tenant_id, Product.merged_into.is_(None)).all()
    offered = _offered(products)
    offered_ids = {p.id for p in offered}
    # Numbers of products that keep their SKU stay reserved.
    reserved = {p.sku for p in products if p.id not in offered_ids}

    def order_key(p: Product):
        shelf = shelf_number(p)
        return (shelf is None, shelf or 0, p.created_at is None,
                p.created_at, (p.title or "").lower())

    offered.sort(key=order_key)
    assigned: dict = {}
    taken = set(reserved)
    deferred = []
    for product in offered:
        shelf = shelf_number(product)
        if shelf is not None and str(shelf) not in taken:
            assigned[product.id] = str(shelf)
            taken.add(str(shelf))
        else:
            deferred.append(product)
    # Products without a (free) shelf place continue after the highest
    # shelf number handed out -- gaps below it are shelf places of their
    # own and stay free; reserved numbers are skipped.
    highest = max((_numeric(sku) or 0) for sku in assigned.values()) if assigned else 0
    for product in deferred:
        highest += 1
        while str(highest) in taken:
            highest += 1
        assigned[product.id] = str(highest)
        taken.add(str(highest))

    items = [{
        "id": str(p.id),
        "title": p.title,
        "old_sku": p.sku,
        "new_sku": assigned[p.id],
        "shelf_location": p.shelf_location,
        "ebay_item_id": p.ebay_item_id,
        "changed": assigned[p.id] != p.sku,
    } for p in offered]
    return {
        "items": items,
        "changed": sum(1 for i in items if i["changed"]),
        "unchanged": sum(1 for i in items if not i["changed"]),
        # Ended/scheduled/inactive/stock products are not renumbered; their
        # numbers stay reserved so nothing is handed out twice.
        "reserved_products": len(products) - len(offered),
    }


def _send_to_ebay(db: Session, accounts: list, product: Product,
                  old_sku: str, new_sku: str) -> str | None:
    """None on success (or no live listing), else the German error text.
    Tries every connected account, like the manual SKU rename does."""
    if not product.ebay_item_id:
        return None
    if not accounts:
        return ("kein verbundenes eBay-Konto, um die neue Nummer ans "
                "laufende Angebot zu senden")
    errors = []
    for account in accounts:
        try:
            error = ebay_listing_service.revise_sku(
                account, db, product.ebay_item_id, old_sku, new_sku)
        except Exception as exc:  # token/network/eBay refusal text
            db.rollback()
            error = str(exc)[:300]
        if error is None:
            return None
        errors.append(error)
    return errors[0]


def apply(db: Session, tenant_id) -> dict:
    """Renumber now. Each product is committed only after eBay confirmed
    its new number; a refusal leaves that product unchanged on both sides
    and is reported, without stopping the others. A product whose target
    number is still held by a product that failed is skipped (reported),
    so two products never end up with the same number."""
    preview = plan(db, tenant_id)
    accounts = db.query(EbayAccount).filter(
        EbayAccount.tenant_id == tenant_id,
        EbayAccount.status == "CONNECTED").all()
    by_id = {str(p.id): p for p in db.query(Product).filter(
        Product.tenant_id == tenant_id, Product.merged_into.is_(None)).all()}

    # Work entries in plan order; "current" is the SKU both sides hold now.
    work = [{**item, "product": by_id[item["id"]], "current": item["old_sku"],
             "state": "pending", "error": None} for item in preview["items"]]

    def move(entry, target: str) -> bool:
        error = _send_to_ebay(db, accounts, entry["product"], entry["current"], target)
        if error is not None:
            entry["error"] = error
            return False
        entry["product"].sku = target
        db.commit()
        entry["current"] = target
        return True

    # Unchanged numbers are sent to eBay once more: that heals a number
    # NettoDesk assigned locally (e.g. CSV import) that eBay never got.
    for entry in work:
        if entry["current"] == entry["new_sku"]:
            entry["state"] = "done" if move(entry, entry["new_sku"]) else "failed"

    while True:
        pending = [e for e in work if e["state"] == "pending"]
        if not pending:
            break
        held = {e["current"]: e for e in work if e["state"] in ("pending", "failed")}
        ready = [e for e in pending
                 if e["new_sku"] not in held or held[e["new_sku"]] is e]
        if ready:
            entry = ready[0]
            if move(entry, entry["new_sku"]):
                entry["state"] = "done"
            else:
                # Parked on a temporary number for a swap and eBay refused
                # the last step: put the old number back on both sides.
                if entry["current"].startswith("ND-NEU-"):
                    error = entry["error"]
                    if move(entry, entry["old_sku"]):
                        entry["error"] = error
                entry["state"] = "failed"
            continue
        blocked = [e for e in pending
                   if held.get(e["new_sku"]) is not None
                   and held[e["new_sku"]]["state"] == "failed"]
        if blocked:
            for entry in blocked:
                entry["state"] = "skipped"
                entry["error"] = (f"Nummer {entry['new_sku']} ist noch von einem "
                                  "Produkt belegt, dessen Änderung eBay abgelehnt hat")
            continue
        # A cycle (two products swapping numbers, e.g. two variations):
        # park the first one on a temporary number, then the rest can move.
        entry = pending[0]
        temporary = f"ND-NEU-{uuid.uuid4().hex[:8]}"
        if move(entry, temporary):
            continue
        entry["state"] = "failed"

    def public(entry):
        return {"id": entry["id"], "title": entry["title"],
                "old_sku": entry["old_sku"], "new_sku": entry["current"],
                "ebay_item_id": entry["ebay_item_id"], "error": entry["error"]}

    done = [e for e in work if e["state"] == "done"]
    return {
        "applied": True,
        "changed": sum(1 for e in done if e["old_sku"] != e["current"]),
        "unchanged": sum(1 for e in done if e["old_sku"] == e["current"]),
        "failed": [public(e) for e in work if e["state"] == "failed"],
        "skipped": [public(e) for e in work if e["state"] == "skipped"],
        "items": [public(e) for e in work],
        "reserved_products": preview["reserved_products"],
    }
