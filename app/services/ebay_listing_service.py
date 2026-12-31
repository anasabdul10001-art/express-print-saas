"""Imports the seller's active eBay listings as products (no CSV needed).

Uses the Trading API call GetMyeBaySelling, which - unlike the Inventory
API - also returns listings that were created in the eBay web UI / Seller
Hub. Existing products (matched by SKU, else by item number) are never
overwritten (only a missing picture is filled in): only missing ones are
created, with the listing price and the quantity eBay still has available.
"""

import xml.etree.ElementTree as ET
from datetime import datetime
from xml.sax.saxutils import escape
from decimal import Decimal, InvalidOperation
from uuid import UUID

import httpx
from sqlalchemy.orm import Session

from app.models.ebay_account import EbayAccount
from app.models.product import Product
from app.services import listing_group_service, stock_listing_service
from app.services import ebay_oauth_service

TRADING_URL = {
    "SANDBOX": "https://api.sandbox.ebay.com/ws/api.dll",
    "PRODUCTION": "https://api.ebay.com/ws/api.dll",
}
NS = {"e": "urn:ebay:apis:eBLBaseComponents"}
PAGE_SIZE = 200
MAX_PAGES = 25  # safety cap: 5000 listings


def _request_xml(page: int) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<GetMyeBaySellingRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
        "<ActiveList><Include>true</Include>"
        f"<Pagination><EntriesPerPage>{PAGE_SIZE}</EntriesPerPage><PageNumber>{page}</PageNumber></Pagination>"
        "</ActiveList></GetMyeBaySellingRequest>"
    )


def _text(node, path):
    found = node.find(path, NS)
    return found.text.strip() if found is not None and found.text else None


def _time(value):
    try:
        return datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def _int(value, default=0):
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return default


def parse_active_list(xml_text: str) -> tuple[list[dict], int]:
    """Returns (listings, total_pages). Raises ValueError on an eBay error response."""
    root = ET.fromstring(xml_text)
    if _text(root, "e:Ack") in ("Failure",):
        message = _text(root, "e:Errors/e:LongMessage") or _text(root, "e:Errors/e:ShortMessage") or "unknown"
        raise ValueError(f"ebay_get_listings_failed: {message}")

    total_pages = _int(_text(root, "e:ActiveList/e:PaginationResult/e:TotalNumberOfPages"), 1)
    listings = []
    for item in root.findall("e:ActiveList/e:ItemArray/e:Item", NS):
        item_id = _text(item, "e:ItemID")
        if not item_id:
            continue
        try:
            price = Decimal(_text(item, "e:SellingStatus/e:CurrentPrice") or _text(item, "e:BuyItNowPrice") or "")
        except InvalidOperation:
            price = None
        quantity = _int(_text(item, "e:Quantity"))
        sold = _int(_text(item, "e:SellingStatus/e:QuantitySold"))
        listings.append(
            {
                "item_id": item_id,
                "sku": _text(item, "e:SKU"),
                "title": _text(item, "e:Title") or item_id,
                "price": price,
                "available": _int(_text(item, "e:QuantityAvailable"), max(quantity - sold, 0)),
                "image_url": _text(item, "e:PictureDetails/e:GalleryURL"),
                "sold": sold,
                "start_time": _time(_text(item, "e:ListingDetails/e:StartTime")),
                "end_time": _time(_text(item, "e:ListingDetails/e:EndTime")),
                "variations": len(item.findall("e:Variations/e:Variation", NS)),
                "variation_skus": [_text(v, "e:SKU") for v in item.findall("e:Variations/e:Variation", NS)
                                   if _text(v, "e:SKU")],
            }
        )
    return listings, total_pages


def _headers(token: str, call: str) -> dict:
    return {
        "X-EBAY-API-IAF-TOKEN": token,
        "X-EBAY-API-SITEID": "77",  # eBay Germany
        "X-EBAY-API-COMPATIBILITY-LEVEL": "1193",
        "X-EBAY-API-CALL-NAME": call,
        "Content-Type": "text/xml",
    }


def fetch_active_listings(account: EbayAccount, db: Session) -> list[dict]:
    token = ebay_oauth_service.get_valid_access_token(account, db)
    headers = _headers(token, "GetMyeBaySelling")

    listings, page, total_pages = [], 1, 1
    while page <= min(total_pages, MAX_PAGES):
        resp = httpx.post(
            TRADING_URL[account.environment], headers=headers, content=_request_xml(page), timeout=30.0
        )
        if resp.status_code != 200:
            raise ValueError(f"ebay_get_listings_failed: HTTP {resp.status_code} {resp.text[:200]}")
        page_items, total_pages = parse_active_list(resp.text)
        listings += page_items
        page += 1
    return listings


def get_item_picture(account: EbayAccount, token: str, item_id: str) -> str | None:
    """Read-only GetItem: the picture of one listing. Also answers for ended or sold-out
    listings (for a while), which are no longer part of the active list."""
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<GetItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
        f"<ItemID>{escape(item_id)}</ItemID><DetailLevel>ReturnAll</DetailLevel></GetItemRequest>"
    )
    resp = httpx.post(TRADING_URL[account.environment], headers=_headers(token, "GetItem"), content=xml, timeout=15.0)
    if resp.status_code != 200:
        return None
    root = ET.fromstring(resp.text)
    return (_text(root, "e:Item/e:PictureDetails/e:GalleryURL")
            or _text(root, "e:Item/e:PictureDetails/e:PictureURL"))


def _urls(node, path) -> list[str]:
    return [n.text.strip() for n in node.findall(path, NS) if n.text]


def get_item_variations(account: EbayAccount, db: Session, item_id: str) -> dict:
    """Read-only GetItem: the variations (SKU, price, available quantity, specifics) of one listing."""
    token = ebay_oauth_service.get_valid_access_token(account, db)
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<GetItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
        f"<ItemID>{item_id}</ItemID><DetailLevel>ReturnAll</DetailLevel></GetItemRequest>"
    )
    resp = httpx.post(TRADING_URL[account.environment], headers=_headers(token, "GetItem"), content=xml, timeout=30.0)
    if resp.status_code != 200:
        raise ValueError(f"HTTP {resp.status_code}")
    root = ET.fromstring(resp.text)
    if _text(root, "e:Ack") == "Failure":
        raise ValueError(_text(root, "e:Errors/e:LongMessage") or "unknown")
    item = root.find("e:Item", NS)
    out = {
        "item_id": item_id,
        "item_sku": _text(item, "e:SKU"),
        "price": _text(item, "e:SellingStatus/e:CurrentPrice"),
        "quantity": _text(item, "e:Quantity"),
        "sold": _text(item, "e:SellingStatus/e:QuantitySold"),
        "listing_type": _text(item, "e:ListingType"),
        "title": _text(item, "e:Title"),
        "description": _text(item, "e:Description"),
        "pictures": _urls(item, "e:PictureDetails/e:PictureURL"),
        "picture_name": _text(item, "e:Variations/e:Pictures/e:VariationSpecificName"),
        "picture_sets": {
            _text(ps, "e:VariationSpecificValue"): _urls(ps, "e:PictureURL")
            for ps in item.findall("e:Variations/e:Pictures/e:VariationSpecificPictureSet", NS)
        },
        "specifics": {
            _text(n, "e:Name"): _text(n, "e:Value")
            for n in item.findall("e:ItemSpecifics/e:NameValueList", NS)
        },
        "category_id": _text(item, "e:PrimaryCategory/e:CategoryID"),
        "category_name": _text(item, "e:PrimaryCategory/e:CategoryName"),
        "condition": _text(item, "e:ConditionDisplayName"),
        "shipping": {
            "service": _text(item, "e:ShippingDetails/e:ShippingServiceOptions/e:ShippingService"),
            "cost": _text(item, "e:ShippingDetails/e:ShippingServiceOptions/e:ShippingServiceCost"),
            "free": _text(item, "e:ShippingDetails/e:ShippingServiceOptions/e:FreeShipping"),
        },
        # Artikelmerkmale: one name can carry several values (e.g. Anschluss).
        "item_specifics": [
            {"name": _text(n, "e:Name"), "values": _urls(n, "e:Value")}
            for n in item.findall("e:ItemSpecifics/e:NameValueList", NS)
            if _text(n, "e:Name")
        ],
        "variations": [],
    }
    for v in item.findall("e:Variations/e:Variation", NS):
        out["variations"].append({
            "sku": _text(v, "e:SKU"),
            "price": _text(v, "e:StartPrice"),
            "quantity": _text(v, "e:Quantity"),
            "sold": _text(v, "e:SellingStatus/e:QuantitySold"),
            "specifics": {
                _text(n, "e:Name"): _text(n, "e:Value")
                for n in v.findall("e:VariationSpecifics/e:NameValueList", NS)
            },
        })
    return out


def _revise_xml(items: list[tuple]) -> str:
    """items: (item_id, price or None, quantity or None); only given fields are sent."""
    body = ""
    for item_id, price, quantity in items:
        fields = ""
        if price is not None:
            fields += f"<StartPrice>{price}</StartPrice>"
        if quantity is not None:
            fields += f"<Quantity>{int(quantity)}</Quantity>"
        body += f"<InventoryStatus><ItemID>{item_id}</ItemID>{fields}</InventoryStatus>"
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<ReviseInventoryStatusRequest xmlns="urn:ebay:apis:eBLBaseComponents">{body}</ReviseInventoryStatusRequest>'
    )


def _revise_call(account: EbayAccount, token: str, items: list[tuple]) -> tuple[bool, str]:
    resp = httpx.post(
        TRADING_URL[account.environment], headers=_headers(token, "ReviseInventoryStatus"),
        content=_revise_xml(items), timeout=30.0,
    )
    if resp.status_code != 200:
        return False, f"HTTP {resp.status_code}"
    root = ET.fromstring(resp.text)
    if _text(root, "e:Ack") in ("Success", "Warning"):
        return True, ""
    return False, _text(root, "e:Errors/e:LongMessage") or _text(root, "e:Errors/e:ShortMessage") or "unknown"


def _variation_price_xml(item_id: str, price: Decimal, variations: list[dict]) -> str:
    """ReviseFixedPriceItem body that sets one price on every variation (identified by SKU or specifics)."""
    from xml.sax.saxutils import escape

    parts = ""
    for v in variations:
        if v.get("sku"):
            ident = f"<SKU>{escape(v['sku'])}</SKU>"
        else:
            ident = "<VariationSpecifics>" + "".join(
                f"<NameValueList><Name>{escape(n)}</Name><Value>{escape(val)}</Value></NameValueList>"
                for n, val in v["specifics"].items()
            ) + "</VariationSpecifics>"
        parts += f"<Variation>{ident}<StartPrice>{price}</StartPrice></Variation>"
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<ReviseFixedPriceItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
        f"<Item><ItemID>{item_id}</ItemID><Variations>{parts}</Variations></Item></ReviseFixedPriceItemRequest>"
    )


def _sku_revise_xml(item_id: str, new_sku: str, specifics: dict | None) -> str:
    """ReviseFixedPriceItem body that only renames a SKU: the item SKU, or one
    variation's SKU (identified by its specifics, since its old SKU is what changes)."""
    if specifics:
        ident = "<VariationSpecifics>" + "".join(
            f"<NameValueList><Name>{escape(n)}</Name><Value>{escape(v)}</Value></NameValueList>"
            for n, v in specifics.items()) + "</VariationSpecifics>"
        body = f"<Variations><Variation>{ident}<SKU>{escape(new_sku)}</SKU></Variation></Variations>"
    else:
        body = f"<SKU>{escape(new_sku)}</SKU>"
    return ('<?xml version="1.0" encoding="utf-8"?>'
            '<ReviseFixedPriceItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
            f"<Item><ItemID>{escape(item_id)}</ItemID>{body}</Item></ReviseFixedPriceItemRequest>")


def revise_sku(account: EbayAccount, db: Session, item_id: str, old_sku: str, new_sku: str) -> str | None:
    """Rename the SKU on a live listing: the variation carrying old_sku, else the
    item SKU. Only the SKU is sent - no price, quantity or shipping. Returns None
    on success (or already renamed), else a German error text for the seller."""
    info = get_item_variations(account, db, item_id)
    variations = info["variations"]
    if variations:
        target = next((v for v in variations if v.get("sku") == old_sku), None)
        if target is None:
            if any(v.get("sku") == new_sku for v in variations):
                return None  # already renamed at eBay
            return ("Die Variante mit der bisherigen SKU wurde im eBay-Angebot nicht gefunden; "
                    "SKU wurde nicht geändert.")
        if any(v is not target and v.get("sku") == new_sku for v in variations):
            return f"SKU '{new_sku}' wird im selben eBay-Angebot schon von einer anderen Variante genutzt."
        specifics = target.get("specifics") or {}
        if not specifics:
            return "Die Variante lässt sich im eBay-Angebot nicht eindeutig bestimmen; SKU wurde nicht geändert."
    else:
        if info.get("item_sku") == new_sku:
            return None
        specifics = None
    token = ebay_oauth_service.get_valid_access_token(account, db)
    resp = httpx.post(TRADING_URL[account.environment], headers=_headers(token, "ReviseFixedPriceItem"),
                      content=_sku_revise_xml(item_id, new_sku, specifics), timeout=30.0)
    if resp.status_code != 200:
        return f"HTTP {resp.status_code}"
    root = ET.fromstring(resp.text)
    if _text(root, "e:Ack") not in ("Success", "Warning"):
        return _text(root, "e:Errors/e:LongMessage") or _text(root, "e:Errors/e:ShortMessage") or "unknown"
    return None


def _revise_variation_listing(account: EbayAccount, db: Session, token: str, item: tuple) -> str | None:
    """Fallback for listings with variations (e.g. colours): price goes to every variation.
    Quantity cannot be set from one total, so it is refused with a clear message.
    Returns None if the listing has no variations (caller keeps the original error) via
    the sentinel "NO_VARIATIONS"."""
    item_id, price, quantity = item
    info = get_item_variations(account, db, item_id)
    variations = info["variations"]
    if not variations:
        return "NO_VARIATIONS"
    if price is None:
        return "Mehrere Varianten (z. B. Farben): Menge bitte pro Variante im Angebots-Editor ändern."
    if len({v.get("price") for v in variations}) > 1:
        # one price for all would silently wipe e.g. the different prices per size
        return "Die Varianten haben unterschiedliche Preise: bitte im Angebots-Editor ändern."
    resp = httpx.post(
        TRADING_URL[account.environment], headers=_headers(token, "ReviseFixedPriceItem"),
        content=_variation_price_xml(item_id, price, variations), timeout=30.0,
    )
    if resp.status_code != 200:
        return f"HTTP {resp.status_code}"
    root = ET.fromstring(resp.text)
    if _text(root, "e:Ack") not in ("Success", "Warning"):
        return _text(root, "e:Errors/e:LongMessage") or _text(root, "e:Errors/e:ShortMessage") or "unknown"
    if quantity is not None:
        return "Preis bei allen Varianten geändert; Menge nicht (Varianten: bitte pro Variante im Angebots-Editor ändern)."
    return None


def revise_listings(account: EbayAccount, db: Session, items: list[tuple]) -> dict[str, str | None]:
    """Sets price and/or available quantity for (item_id, price|None, quantity|None) tuples.
    Returns {item_id: None if ok else error text}. eBay's request Quantity is the AVAILABLE
    quantity (eBay adds the sold units itself). Sends up to 4 items per call (eBay's limit);
    if a call fails, retries one by one so each failure is attributed to the right listing."""
    token = ebay_oauth_service.get_valid_access_token(account, db)
    results: dict[str, str | None] = {}
    for i in range(0, len(items), 4):
        chunk = items[i:i + 4]
        ok, err = _revise_call(account, token, chunk)
        if ok:
            results.update({item[0]: None for item in chunk})
            continue
        for single in chunk:
            ok, err = _revise_call(account, token, [single])
            if not ok:
                try:
                    variant_err = _revise_variation_listing(account, db, token, single)
                except (ValueError, httpx.HTTPError, ET.ParseError):
                    variant_err = "NO_VARIATIONS"
                if variant_err != "NO_VARIATIONS":
                    results[single[0]] = variant_err
                    continue
            results[single[0]] = None if ok else err
    return results


def revise_prices(account: EbayAccount, db: Session, items: list[tuple[str, Decimal]]) -> dict[str, str | None]:
    return revise_listings(account, db, [(item_id, price, None) for item_id, price in items])


def import_listings(account: EbayAccount, tenant_id: UUID, db: Session,
                    listings: list[dict] | None = None) -> dict:
    if listings is None:
        listings = fetch_active_listings(account, db)

    stock_linked = stock_listing_service.seen_in_shop(db, tenant_id, [
        (key, listing["image_url"], listing["price"])
        for listing in listings for key in (listing["sku"], listing["item_id"]) if key])
    all_products = db.query(Product).filter(Product.tenant_id == tenant_id).all()
    products = {p.sku: p for p in all_products}
    existing = set(products)
    # Variation products already belonging to a listing, by its item number:
    # that listing is known through them, one product per variation SKU.
    variation_item_ids = {p.ebay_item_id for p in all_products
                          if p.ebay_item_id and p.sku != p.ebay_item_id
                          and p.merged_into is None}
    created = skipped = short_numbers = 0
    sku_not_sent = []
    assigned: set[str] = set()
    for listing in listings:
        sku = listing["sku"] or listing["item_id"]
        # The variations of this listing are already products here (matched
        # by their SKUs, or by the item number they share): never add a
        # parent product with the listing total on top of them, that would
        # count the same pieces twice. Their link to the listing is filled
        # in where it was missing.
        variations = [products[s] for s in (listing.get("variation_skus") or []) if s in products]
        if variations or listing["item_id"] in variation_item_ids:
            for variation in variations:
                if variation.ebay_item_id != listing["item_id"]:
                    variation.ebay_item_id = listing["item_id"]
                if not variation.image_url:
                    variation.image_url = listing["image_url"]
            skipped += 1
            continue
        # An order line without SKU is stored under its item number, so
        # accept either spelling as "already known".
        if sku in existing or listing["item_id"] in existing:
            # A missing picture is the one thing filled in (e.g. a product the order
            # sync created: order lines carry no picture).
            known = products.get(sku) or products.get(listing["item_id"])
            if known and not known.image_url:
                known.image_url = listing["image_url"]
            skipped += 1
            continue
        if not listing["sku"] or listing["sku"] == listing["item_id"]:
            # No own SKU at eBay: a short number (1, 2, 3, ...) instead of
            # the long item number, sent to the listing right away so the
            # order lines and the shipping label carry the short number.
            # A trader's real SKU is never overwritten. If eBay refuses,
            # the product keeps the short number in NettoDesk (orders
            # still match it by item number) and the failure is reported,
            # never silent; "Kurze SKU-Nummern vergeben" re-sends it.
            from app.services import sku_number_service
            sku = sku_number_service.next_number(db, tenant_id, assigned | existing)
            assigned.add(sku)
            short_numbers += 1
        product = Product(
            tenant_id=tenant_id,
            sku=sku,
            title=listing["title"][:255],
            selling_price=listing["price"],
            stock_quantity=listing["available"],
            image_url=listing["image_url"],
            ebay_item_id=listing["item_id"],
        )
        db.add(product)
        products[sku] = product
        existing.add(sku)
        created += 1
        if sku in assigned:
            # Committed first, so a refused send (and its rollback) can
            # never take the products created before it with it.
            db.commit()
            try:
                error = revise_sku(account, db, listing["item_id"],
                                   listing["sku"] or listing["item_id"], sku)
            except Exception as exc:  # token/network/eBay refusal text
                db.rollback()
                error = str(exc)[:300]
            if error is not None:
                sku_not_sent.append({"item_id": listing["item_id"], "sku": sku,
                                     "title": listing["title"], "error": error})
    # A duplicate parent an earlier import created next to the variations
    # is merged away now that the listing is seen again.
    parents_merged = listing_group_service.merge_duplicate_parents(db, tenant_id)
    db.commit()
    return {"listings_found": len(listings), "products_created": created, "already_known": skipped,
            "stock_linked": stock_linked, "parents_merged": parents_merged,
            "short_numbers_assigned": short_numbers, "sku_not_sent": sku_not_sent}


def end_listing(account: EbayAccount, db: Session, item_id: str) -> None:
    """Ends one live fixed-price listing at eBay (EndFixedPriceItem), so it does
    not renew and no further insertion fee is charged. Raises ValueError."""
    token = ebay_oauth_service.get_valid_access_token(account, db)
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<EndFixedPriceItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
        f"<ItemID>{escape(item_id)}</ItemID><EndingReason>NotAvailable</EndingReason>"
        "</EndFixedPriceItemRequest>"
    )
    resp = httpx.post(TRADING_URL[account.environment], headers=_headers(token, "EndFixedPriceItem"),
                      content=xml, timeout=30.0)
    if resp.status_code != 200:
        raise ValueError(f"HTTP {resp.status_code}")
    root = ET.fromstring(resp.text)
    if _text(root, "e:Ack") not in ("Success", "Warning"):
        raise ValueError(_text(root, "e:Errors/e:LongMessage")
                         or _text(root, "e:Errors/e:ShortMessage") or "unknown")
