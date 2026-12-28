"""Short product numbers (SKU) instead of the long eBay item number.

A listing without its own SKU used to be imported with the 12-digit eBay
item number as SKU. Nobody can read that number off a shipping label and
know which product to pack. This module gives every offered product a
short number instead:

* where a numeric shelf place (Regalplatz) is entered, the number IS the
  shelf place, so the number on the label is where the piece lies;
* products without a numeric shelf place fill the lowest free numbers
  first, starting at 1 -- the numbers start at 1 and go up, nobody is
  sent to 15/16 while 1 and 2 stand empty (live preview 2026-12-29:
  the aux variations have no shelf place at all, Regalplatz "—").
  Applying writes the number back as their shelf place, so from then
  on number and shelf place are the same for them too;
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
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.ebay_account import EbayAccount
from app.models.product import Product
from app.services import ebay_listing_service, listing_group_service

_NUMERIC = re.compile(r"^\d+$")
# A shelf place is the number the seller put on the shelf, however he wrote
# it down next to the product: "1", "Regal 1", "Regalplatz: 2",
# "Regal 2 / Fach C", "1 - Weiß", "1 (Weiß)", "Weiß 1", "#1", "Platz 1".
# The Produkte list shows that text verbatim in the REGALPLATZ column, so
# every form a seller can read there as "shelf 1" must number as 1 here --
# the live preview of 2026-12-28 handed the variations 15/16 although the
# list showed Regalplatz 1/2, because their shelf text was not a plain
# number or a shelf word at the start. A code like "A3-14" or "3A" is
# still not a shelf number: its digits belong to a code, and numbering it
# 3 would collide with the real shelf 3.
_SHELF_WORD = re.compile(
    r"(?:regal(?:platz)?|fach|platz|shelf)\s*[:#-]?\s*(\d{1,4})(?!\d)",
    re.IGNORECASE)
# The number at the start, followed by a separator and anything ("1 - Weiß",
# "1 / Weiß", "1 (Weiß)", "1. Weiß"), or a lone trailing number after a
# word ("Weiß 1"). A letter directly on the digits ("3A", "A3") is a code.
_SHELF_LEADING = re.compile(
    r"^#?\s*(\d{1,4})(?:\s*(?:[-–—/():]|[.,](?!\d)|\s).*)?$")
_SHELF_TRAILING = re.compile(r"^[^\d]*\s(\d{1,4})$")


def shelf_number(product: Product) -> int | None:
    """The shelf place as a number, in every form the seller may have
    written it (see above); None for a code like "A3-14"."""
    raw = (product.shelf_location or "").strip()
    if not raw or re.match(r"^[A-Za-z]\d", raw) or re.match(r"^\d+[A-Za-z]", raw):
        return None
    for pattern in (_NUMERIC, _SHELF_WORD, _SHELF_LEADING, _SHELF_TRAILING):
        match = pattern.search(raw) if pattern is _SHELF_WORD else pattern.match(raw)
        if match:
            number = int(match.group(1) if match.groups() else raw)
            if 1 <= number <= 9999:
                return number
            return None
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


def _is_offered(product: Product) -> bool:
    return (product.merged_into is None and product.active
            and not product.unlisted and product.ebay_ended_at is None)


def _variation_siblings(products: list[Product]) -> dict[str, list[Product]]:
    """The real variation products of a listing, by item number: each
    carries its own SKU (and its own shelf place), unlike a parent row
    whose SKU is the item number itself."""
    siblings: dict[str, list[Product]] = {}
    for product in products:
        if product.ebay_item_id and product.sku != product.ebay_item_id \
                and product.merged_into is None and product.active:
            siblings.setdefault(product.ebay_item_id, []).append(product)
    return siblings


def _offered(products: list[Product]) -> list[Product]:
    """The products to renumber: every offered product, with a variation
    listing represented by its variation products themselves.

    A parent-like row (SKU = the item number, no shelf place of its own)
    must never stand in for a variation: when the variation products are
    in a different state than the parent-like row (still marked as stock
    goods, or with a stale ended stamp, while the listing itself is live
    and offered), the state-matched duplicate-parent check does not see
    the parent-like row as a duplicate, and renumbering used to read the
    item number as the variation's old SKU and miss its shelf place.
    Where a listing is offered and its variation products exist, those
    products -- with their own SKU and shelf place -- are renumbered,
    and the parent-like row is left out.
    """
    parents = listing_group_service.duplicate_parent_ids(products)
    offered = [p for p in products if _is_offered(p) and p.id not in parents]
    siblings = _variation_siblings(products)
    # A listing counts as live when any row of it is offered -- including
    # a parent-like duplicate row, which is exactly the row being replaced
    # by its variation products here.
    live_listings = {p.ebay_item_id for p in products
                     if p.ebay_item_id and _is_offered(p)}
    rescued = [sibling for item_id in live_listings
               for sibling in siblings.get(item_id, [])
               if len(siblings[item_id]) > 1 or " – " in (sibling.title or "")]
    # The same variation can exist twice (offered row + stock/duplicate
    # row with the same SKU): it is one variation and gets one number.
    # Keep the offered row, else the row carrying the shelf place; the
    # other row still donates its shelf place in _shelf_by_product().
    by_variation: dict[tuple, Product] = {}
    for sibling in rescued:
        key = (sibling.ebay_item_id, sibling.sku)
        current = by_variation.get(key)
        rank = (_is_offered(sibling), shelf_number(sibling) is not None)
        if current is None or rank > (_is_offered(current),
                                      shelf_number(current) is not None):
            by_variation[key] = sibling
    rescued = list(by_variation.values())
    if not rescued:
        return offered
    rescued_ids = {p.id for p in rescued}
    rescued_listings = {p.ebay_item_id for p in rescued}
    kept = [p for p in offered
            if p.id not in rescued_ids
            and not (p.ebay_item_id in rescued_listings
                     and p.sku == p.ebay_item_id)]
    return kept + rescued


def _shelf_by_product(products: list[Product],
                      offered: list[Product]) -> dict:
    """Shelf number per offered product, reading the shelf place from the
    same row the Produkte list shows -- and, where that row's shelf text
    is empty, from a duplicate row of the same variation (same listing
    and SKU, or same listing and title) that carries it. A variation's
    shelf place must never be lost because it was typed on the stock or
    duplicate row instead of the offered one."""
    donors: dict[tuple, int] = {}
    for product in products:
        shelf = shelf_number(product)
        if shelf is None or not product.ebay_item_id:
            continue
        donors.setdefault((product.ebay_item_id, product.sku), shelf)
        donors.setdefault((product.ebay_item_id, product.title), shelf)
    shelves = {}
    for product in offered:
        shelf = shelf_number(product)
        if shelf is None and product.ebay_item_id:
            shelf = (donors.get((product.ebay_item_id, product.sku))
                     or donors.get((product.ebay_item_id, product.title)))
        shelves[product.id] = shelf
    return shelves


def _hard_reserved(product: Product) -> bool:
    """A number that must never be handed to another product: its listing
    is still to come (scheduled, end time in the future), so the number
    is already set at eBay and will go live with it."""
    end = product.ebay_listing_end_at
    if end is None:
        return False
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return end > datetime.now(timezone.utc)


def plan(db: Session, tenant_id) -> dict:
    """The renumbering preview: old SKU -> new short number per offered
    product, in the order the numbers are handed out. Writes nothing."""
    products = db.query(Product).filter(
        Product.tenant_id == tenant_id, Product.merged_into.is_(None)).all()
    offered = _offered(products)
    offered_ids = {p.id for p in offered}
    shelves = _shelf_by_product(products, offered)
    # Numbers of products that keep their SKU stay reserved -- except that
    # an entered shelf place wins over a number only an ended, deactivated
    # or stock product still holds: that listing is over, its number is
    # not live at eBay, and the shelf the piece lies on is the number the
    # seller packs by. Such a blocker is freed on apply (renamed locally,
    # see apply()); a scheduled product's number stays hard-reserved.
    blockers: dict[str, list[Product]] = {}
    for product in products:
        if product.id not in offered_ids:
            blockers.setdefault(product.sku, []).append(product)
    reserved = set(blockers)
    freed: list[dict] = []

    def order_key(p: Product):
        shelf = shelves[p.id]
        return (shelf is None, shelf or 0, p.created_at is None,
                p.created_at, (p.title or "").lower(), p.sku or "",
                str(p.id))

    offered.sort(key=order_key)
    assigned: dict = {}
    taken = set(reserved)
    deferred = []
    for product in offered:
        shelf = shelves[product.id]
        held_by = blockers.get(str(shelf), []) if shelf is not None else []
        if shelf is not None and str(shelf) not in taken:
            assigned[product.id] = str(shelf)
            taken.add(str(shelf))
        elif shelf is not None and held_by and all(
                not _hard_reserved(b) for b in held_by) \
                and str(shelf) not in assigned.values():
            assigned[product.id] = str(shelf)
            taken.add(str(shelf))
            freed.extend({"id": str(b.id), "title": b.title, "sku": b.sku}
                         for b in held_by)
        else:
            deferred.append(product)
    # Products without a (free) shelf place fill the lowest free numbers
    # first, starting at 1: the numbers start at 1 and go up, so nobody
    # gets 15/16 while 1 and 2 stand empty. Reserved numbers (a scheduled
    # product's, and every SKU a non-offered product still holds) are
    # skipped, never handed out. Variation products of a listing are
    # numbered together, Weiß before Schwarz; the other products follow
    # in creation/title order.
    listing_counts: dict[str, int] = {}
    for product in offered:
        if product.ebay_item_id:
            listing_counts[product.ebay_item_id] = \
                listing_counts.get(product.ebay_item_id, 0) + 1

    def deferred_key(p: Product):
        title = p.title or ""
        specifics = title.rsplit(" – ", 1)[-1].lower() if " – " in title else ""
        is_variation = bool(specifics) or listing_counts.get(p.ebay_item_id, 0) > 1
        if any(word in specifics for word in ("weiß", "weiss", "white")):
            colour = 0
        elif any(word in specifics for word in ("schwarz", "black")):
            colour = 1
        else:
            colour = 2
        return (not is_variation, p.ebay_item_id or "", colour, specifics,
                p.created_at is None, p.created_at, title.lower(),
                p.sku or "", str(p.id))

    candidate = 1
    for product in sorted(deferred, key=deferred_key):
        while str(candidate) in taken:
            candidate += 1
        assigned[product.id] = str(candidate)
        taken.add(str(candidate))
        candidate += 1

    items = [{
        "id": str(p.id),
        "title": p.title,
        "old_sku": p.sku,
        "new_sku": assigned[p.id],
        "shelf_location": p.shelf_location,
        "shelf_number": shelves[p.id],
        "ebay_item_id": p.ebay_item_id,
        "changed": assigned[p.id] != p.sku,
    } for p in offered]
    # The preview reads in number order: 1, 2, 3, ... as handed out.
    items.sort(key=lambda item: int(item["new_sku"]))
    return {
        "items": items,
        # Ended/deactivated/stock products whose number a shelf place
        # takes over; apply() renames them locally so no SKU is doubled.
        "reserved_freed": freed,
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
    all_products = db.query(Product).filter(
        Product.tenant_id == tenant_id, Product.merged_into.is_(None)).all()
    by_id = {str(p.id): p for p in all_products}
    # Variation products the plan rescued from a parent-like duplicate row
    # (see _offered): their listing is live, so once eBay confirms the new
    # number their stale stock/ended state is cleared with it.
    rescued_ids = {item["id"] for item in preview["items"]
                   if not _is_offered(by_id[item["id"]])}

    # Free numbers a shelf place takes over from an ended/deactivated/
    # stock product: rename that product locally ("1" -> "1-alt") so the
    # number is never doubled. Its listing is over, so nothing is sent
    # to eBay for it; if eBay then refuses the offered product's move,
    # that product keeps its old number and the freed number stays free.
    freed = []
    used_skus = {p.sku for p in all_products}
    for entry in preview.get("reserved_freed", []):
        blocker = by_id.get(entry["id"])
        if blocker is None or blocker.sku != entry["sku"]:
            continue
        renamed = f"{blocker.sku}-alt"
        suffix = 2
        while renamed in used_skus:
            renamed = f"{blocker.sku}-alt-{suffix}"
            suffix += 1
        used_skus.discard(blocker.sku)
        used_skus.add(renamed)
        blocker.sku = renamed
        freed.append({**entry, "new_sku": renamed})
    if freed:
        db.commit()

    # Work entries in plan order; "current" is the SKU both sides hold now.
    work = [{**item, "product": by_id[item["id"]], "current": item["old_sku"],
             "state": "pending", "error": None} for item in preview["items"]]

    def move(entry, target: str) -> bool:
        error = _send_to_ebay(db, accounts, entry["product"], entry["current"], target)
        if error is not None:
            entry["error"] = error
            return False
        entry["product"].sku = target
        if target == entry["new_sku"] and not (
                entry["product"].shelf_location or "").strip():
            # No shelf place entered: the number becomes the shelf place,
            # in the same commit eBay just confirmed, so number and shelf
            # are the same from then on. An entered shelf place (even a
            # code like "A3-14") is never overwritten.
            entry["product"].shelf_location = target
        if entry["id"] in rescued_ids and target == entry["new_sku"]:
            entry["product"].unlisted = False
            entry["product"].ebay_ended_at = None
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
        "reserved_freed": freed,
        "reserved_products": preview["reserved_products"],
    }
