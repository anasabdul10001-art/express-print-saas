"""
Amazon: offer a NettoDesk product and send prices / stock.

Two ways to offer, as in Amazon's listings workflow guide:
  - "offer": the same product is already in Amazon's catalogue (ASIN). Only price,
    stock and condition are sent (requirements LISTING_OFFER_ONLY, product type PRODUCT).
  - "new": the product does not exist there yet. Which details Amazon wants depends on
    the product type; they come from Amazon's own JSON schema, never from a list here.

Endpoints (Amazon's published OpenAPI models):
    GET   /catalog/2022-04-01/items                          find the product
    GET   /listings/2021-08-01/restrictions                  may this seller offer it?
    GET   /definitions/2020-09-01/productTypes[/{type}]      product types and their schema
    GET   /listings/2021-08-01/items/{seller}[/{sku}]        own listings
    PUT   /listings/2021-08-01/items/{seller}/{sku}          mode=VALIDATION_PREVIEW only checks
    PATCH /listings/2021-08-01/items/{seller}/{sku}          price / stock

Not tried against a real Amazon account yet (17.12.2026): built from the models and the
guide. Conditional rules of a schema ("if battery, then ...") are not worked out here;
Amazon's check names the missing attributes and the page then asks for them.
"""

import re
import time
from decimal import Decimal
from urllib.parse import quote, urlparse

import httpx
from sqlalchemy.orm import Session

from app.models.amazon_account import AmazonAccount
from app.models.product import Product
from app.services.amazon_service import AmazonRateLimited, call

LOCALE = "de_DE"
LISTINGS = "/listings/2021-08-01/items"
OWN_STOCK = "DEFAULT"  # fulfilment channel "shipped by the seller"; everything else is Amazon's warehouse


class PublishUncertain(Exception):
    """Amazon may or may not have taken the listing (no readable answer)."""


def _item_path(account: AmazonAccount, sku: str) -> str:
    return f"{LISTINGS}/{account.seller_id}/{quote(sku, safe='')}"


# --------------------------------------------------------------- finding it

def search_catalog(account: AmazonAccount, db: Session, text: str) -> list[dict]:
    """By barcode when the text is one, by ASIN, otherwise by keywords."""
    text = text.strip()
    params = {"marketplaceIds": account.marketplace_id, "includedData": "summaries,images,productTypes", "pageSize": 10}
    code = re.sub(r"[\s-]", "", text)
    if re.fullmatch(r"\d{8}|\d{12,14}", code):
        params |= {"identifiers": code, "identifiersType": {8: "EAN", 12: "UPC", 13: "EAN", 14: "GTIN"}[len(code)]}
    elif re.fullmatch(r"B0[0-9A-Z]{8}", code.upper()):
        params |= {"identifiers": code.upper(), "identifiersType": "ASIN"}
    else:
        params["keywords"] = text.replace(",", " ")
    rows = []
    for item in call(account, db, "GET", "/catalog/2022-04-01/items", params=params).get("items") or []:
        def here(name):
            return next((x for x in item.get(name) or [] if x.get("marketplaceId") == account.marketplace_id), {})
        summary = here("summaries")
        if summary.get("itemClassification") == "VARIATION_PARENT":
            continue  # only its colours/sizes can be offered
        pictures = here("images").get("images") or []
        main = [p for p in pictures if p.get("variant") == "MAIN"] or pictures
        rows.append({
            "asin": item.get("asin"), "title": summary.get("itemName"), "brand": summary.get("brand"),
            "color": summary.get("color"), "size": summary.get("size"), "package_quantity": summary.get("packageQuantity"),
            "product_type": here("productTypes").get("productType"),
            "image_url": min(main, key=lambda p: p.get("width") or 0).get("link") if main else None,
        })
    return rows


def restrictions(account: AmazonAccount, db: Session, asin: str) -> list[dict]:
    """Why this seller may not offer the product as new. Empty = allowed."""
    data = call(account, db, "GET", "/listings/2021-08-01/restrictions", params={
        "asin": asin, "conditionType": "new_new", "sellerId": account.seller_id,
        "marketplaceIds": account.marketplace_id, "reasonLocale": LOCALE})
    reasons = []
    for restriction in data.get("restrictions") or []:
        if restriction.get("conditionType") not in (None, "new_new"):
            continue
        for reason in restriction.get("reasons") or [{"message": "Amazon erlaubt dieses Angebot nicht."}]:
            link = next((x.get("resource") for x in reason.get("links") or [] if _is_amazon(x.get("resource"))), None)
            reasons.append({"message": reason.get("message"), "link": link})
    return reasons


def _is_amazon(url: str | None) -> bool:
    parts = urlparse(url or "")
    return parts.scheme == "https" and bool(re.search(r"(^|\.)amazon\.(com|de|co\.uk)$", parts.hostname or ""))


def suggest_product_types(account: AmazonAccount, db: Session, title: str) -> list[dict]:
    data = call(account, db, "GET", "/definitions/2020-09-01/productTypes", params={
        "marketplaceIds": account.marketplace_id, "itemName": title[:200], "locale": LOCALE, "searchLocale": LOCALE})
    return [{"name": t["name"], "label": t.get("displayName") or t["name"]} for t in data.get("productTypes") or []][:20]


# ------------------------------------------------------- Amazon's questions

# Filled from the normal fields of the form, so never asked a second time.
OWN_ATTRIBUTES = {
    "item_name", "brand", "product_description", "bullet_point", "condition_type", "purchasable_offer",
    "fulfillment_availability", "externally_assigned_product_identifier", "merchant_suggested_asin",
    "supplier_declared_has_product_identifier_exemption", "main_product_image_locator",
}
_FILLED_IN = {"marketplace_id", "language_tag"}  # set by us on every entry
_CACHE: dict = {}  # (marketplace, type, kind) -> (until, fields); a schema is large, so only a few are kept
_CACHE_SIZE, _CACHE_SECONDS = 4, 3600


def _options(node: dict) -> list[dict] | None:
    for part in [node, *(node.get("anyOf") or []), *(node.get("oneOf") or [])]:
        if part.get("enum"):
            names = part.get("enumNames") or []
            return [{"value": v, "label": str(names[i]) if i < len(names) else str(v)} for i, v in enumerate(part["enum"])]
    return None


def _leaves(node: dict, path: tuple = (), required: bool = True, title: str = "") -> list[dict]:
    """The single values behind one attribute, e.g. item_weight -> value + unit.
    "name[]" in a path is a list inside the attribute; only its first entry is asked for."""
    if "$ref" in node:
        return []
    title = node.get("title") or title
    if node.get("type") == "array" or "items" in node:
        inside = (*path[:-1], path[-1] + "[]") if path else path
        return _leaves(node.get("items") or {}, inside, required, title)
    if node.get("type") == "object" or "properties" in node:
        found = []
        for name, child in (node.get("properties") or {}).items():
            if name not in _FILLED_IN:
                found += _leaves(child, (*path, name), required and name in (node.get("required") or []), title)
        return found
    kinds = [node.get("type"), *(p.get("type") for p in node.get("anyOf") or node.get("oneOf") or [])]
    kind = next((k for k in kinds if k in ("string", "number", "integer", "boolean")), "string")
    return [{"path": "/".join(path), "title": title, "type": kind, "required": required,
             "options": _options(node), "max_length": node.get("maxLength")}]


def _download_schema(definition: dict) -> dict:
    link = ((definition.get("schema") or {}).get("link") or {}).get("resource") or ""
    if not link.startswith("https://"):
        raise ValueError("Amazon hat keine Produktvorlage geliefert.")
    response = httpx.get(link, timeout=30.0)  # signed link, must not get our access token
    if response.status_code != 200:
        raise ValueError(f"Die Produktvorlage von Amazon konnte nicht geladen werden ({response.status_code}).")
    return response.json()


def attributes_of(account: AmazonAccount, db: Session, product_type: str, kind: str) -> dict:
    """name -> {title, description, required, leaves, language} of one product type."""
    key = (account.marketplace_id, product_type, kind)
    cached = _CACHE.get(key)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    schema = _download_schema(call(account, db, "GET", f"/definitions/2020-09-01/productTypes/{quote(product_type, safe='')}", params={
        "marketplaceIds": account.marketplace_id, "locale": LOCALE,
        "requirements": "LISTING_OFFER_ONLY" if kind == "offer" else "LISTING", "requirementsEnforced": "ENFORCED"}))
    required = set(schema.get("required") or [])
    fields = {}
    for name, node in (schema.get("properties") or {}).items():
        entry = node.get("items") or {}
        fields[name] = {
            "name": name, "title": node.get("title") or name.replace("_", " "),
            "description": (node.get("description") or "")[:400], "required": name in required,
            "leaves": _leaves(node), "language": "language_tag" in (entry.get("properties") or {}),
            "marketplace": "marketplace_id" in (entry.get("properties") or {}),
        }
    while len(_CACHE) >= _CACHE_SIZE:
        _CACHE.pop(min(_CACHE, key=lambda k: _CACHE[k][0]))
    _CACHE[key] = (time.monotonic() + _CACHE_SECONDS, fields)
    return fields


def questions(account: AmazonAccount, db: Session, product_type: str, kind: str, extra: list[str] = ()) -> list[dict]:
    """What the seller must still fill in: Amazon's required attributes, the ones its check
    named (extra) and - not required by the schema but by EU law - product safety."""
    return [
        {k: v for k, v in field.items() if k not in ("language", "marketplace")}
        for name, field in attributes_of(account, db, product_type, kind).items()
        if name not in OWN_ATTRIBUTES and field["leaves"]
        and (field["required"] or name in extra or (kind == "new" and name.startswith(("gpsr_", "dsa_"))))
    ]


def _typed(value, leaf: dict, title: str):
    text = str(value).strip()
    try:
        if leaf["options"]:
            return next(o["value"] for o in leaf["options"] if str(o["value"]).lower() == text.lower())
        if leaf["type"] == "boolean":
            return {"true": True, "false": False}[text.lower()]
        if leaf["type"] == "integer":
            return int(text)
        if leaf["type"] == "number":
            number = Decimal(text.replace(",", "."))
            if not number.is_finite():
                raise ValueError
            return int(number) if number == number.to_integral_value() else float(number)
    except (KeyError, StopIteration, ValueError, ArithmeticError):
        raise ValueError(f"{title}: Wert prüfen.")
    if leaf["max_length"] and len(text) > leaf["max_length"]:
        raise ValueError(f"{title}: höchstens {leaf['max_length']} Zeichen.")
    return text


def _answers(fields: dict, values: dict, marketplace_id: str) -> dict:
    """The seller's answers {attribute: {path: value}} in Amazon's structure."""
    attributes = {}
    for name, answers in (values or {}).items():
        field = fields.get(name)
        if not field or name in OWN_ATTRIBUTES:
            continue
        entry: dict = {}
        for leaf in field["leaves"]:
            value = (answers or {}).get(leaf["path"])
            if value is None or str(value).strip() == "":
                continue
            *parents, last = leaf["path"].split("/")
            target, typed = entry, _typed(value, leaf, field["title"])
            for step in parents:
                name_, is_list = step.removesuffix("[]"), step.endswith("[]")
                target = target.setdefault(name_, [{}])[0] if is_list else target.setdefault(name_, {})
            target[last.removesuffix("[]")] = [typed] if last.endswith("[]") else typed
        if not entry:
            continue
        if field["marketplace"]:
            entry["marketplace_id"] = marketplace_id
        if field["language"]:
            entry["language_tag"] = LOCALE
        attributes[name] = [entry]
    return attributes


# --------------------------------------------------------------- offering it

def _offer(price: Decimal, marketplace_id: str) -> dict:
    return {"currency": "EUR", "marketplace_id": marketplace_id,
            "our_price": [{"schedule": [{"value_with_tax": float(price)}]}]}


def build_listing(account: AmazonAccount, db: Session, product: Product, draft: dict) -> dict:
    """The body of putListingsItem. Nothing is sent here."""
    here = {"marketplace_id": account.marketplace_id}
    words = here | {"language_tag": LOCALE}
    is_offer = draft["kind"] == "offer"
    product_type = "PRODUCT" if is_offer else draft["product_type"]
    attributes = _answers(attributes_of(account, db, product_type, draft["kind"]), draft.get("values"), account.marketplace_id) \
        if draft.get("values") or not is_offer else {}
    attributes |= {
        "condition_type": [here | {"value": "new_new"}],
        "purchasable_offer": [_offer(draft["price"], account.marketplace_id)],
        "fulfillment_availability": [{"fulfillment_channel_code": OWN_STOCK, "quantity": draft["quantity"]}],
    }
    if is_offer:
        attributes["merchant_suggested_asin"] = [here | {"value": draft["asin"]}]
    else:
        attributes["item_name"] = [words | {"value": draft["title"]}]
        attributes["brand"] = [words | {"value": draft["brand"]}]
        attributes["product_description"] = [words | {"value": draft["description"]}]
        attributes["bullet_point"] = [words | {"value": b} for b in draft["bullets"]]
        if draft["ean"]:
            attributes["externally_assigned_product_identifier"] = [here | {"type": "ean", "value": draft["ean"]}]
        else:
            attributes["supplier_declared_has_product_identifier_exemption"] = [here | {"value": True}]
        if product.image_url and product.image_url.startswith("https://"):
            attributes["main_product_image_locator"] = [here | {"media_location": product.image_url}]
    return {"productType": product_type, "requirements": "LISTING_OFFER_ONLY" if is_offer else "LISTING",
            "attributes": attributes}


def already_listed(account: AmazonAccount, db: Session, sku: str) -> bool:
    try:
        call(account, db, "GET", _item_path(account, sku), params={"marketplaceIds": account.marketplace_id})
    except AmazonRateLimited:
        raise
    except ValueError as exc:
        if "(404)" in str(exc):
            return False
        raise
    return True


def submit(account: AmazonAccount, db: Session, product: Product, draft: dict, check_only: bool) -> dict:
    """Checks the listing at Amazon, or lists it. PUT replaces an existing listing with the
    same SKU, so one that is already there is never touched from here."""
    if already_listed(account, db, product.sku):
        raise ValueError(f"Unter der SKU {product.sku} gibt es bei Amazon schon ein Angebot. "
                         "Preis und Menge änderst du auf der Produktseite unter „Preise und Mengen an Amazon senden“.")
    if draft["kind"] == "offer":
        blocked = restrictions(account, db, draft["asin"])
        if blocked:
            return {"ok": False, "listed": False, "issues": [
                {"severity": "ERROR", "message": b["message"], "link": b["link"], "attributes": []} for b in blocked]}
    body = build_listing(account, db, product, draft)
    params = {"marketplaceIds": account.marketplace_id, "issueLocale": LOCALE}
    if check_only:
        params["mode"] = "VALIDATION_PREVIEW"
    try:
        data = call(account, db, "PUT", _item_path(account, product.sku), params=params, json=body)
    except httpx.HTTPError as exc:
        if check_only:
            raise
        raise PublishUncertain from exc
    except ValueError as exc:
        if not check_only and re.search(r"amazon_request_failed \(5\d\d\)", str(exc)):
            raise PublishUncertain from exc
        raise
    status = data.get("status")
    if not check_only and status not in ("ACCEPTED", "INVALID"):
        raise PublishUncertain
    return {"ok": status in ("VALID", "ACCEPTED"), "listed": not check_only and status == "ACCEPTED", "issues": _issues(data)}


def _issues(data: dict) -> list[dict]:
    return [{"severity": i.get("severity"), "message": i.get("message"), "link": None,
             "attributes": i.get("attributeNames") or []} for i in data.get("issues") or []]


def listing_state(account: AmazonAccount, db: Session, sku: str) -> dict:
    """Amazon works on a listing after accepting it; this is where it got to."""
    data = call(account, db, "GET", _item_path(account, sku), params={
        "marketplaceIds": account.marketplace_id, "includedData": "summaries,issues", "issueLocale": LOCALE})
    summary = next(iter(data.get("summaries") or []), {})
    asin = summary.get("asin")
    return {"buyable": "BUYABLE" in (summary.get("status") or []), "asin": asin, "issues": _issues(data),
            "url": f"https://www.amazon.de/dp/{asin}" if asin and re.fullmatch(r"[0-9A-Z]{10}", asin) else None}


# ---------------------------------------------------------- prices and stock

def _is_consumer_offer(offer: dict, marketplace_id: str) -> bool:
    return offer.get("marketplace_id") in (None, marketplace_id) and offer.get("audience") in (None, "ALL")


def _price_in(offer: dict) -> Decimal | None:
    try:
        return Decimal(str(offer["our_price"][0]["schedule"][0]["value_with_tax"])).quantize(Decimal("0.01"))
    except (KeyError, IndexError, TypeError, ArithmeticError):
        return None


def plan_push(account: AmazonAccount, db: Session, products: dict, include_price: bool, include_quantity: bool,
              max_pages: int = 50) -> list[dict]:
    """What differs between NettoDesk (products by SKU) and Amazon. Changes nothing."""
    changes, token = [], None
    for _ in range(max_pages):
        params = {"marketplaceIds": account.marketplace_id, "pageSize": 20,
                  "includedData": "summaries,attributes,fulfillmentAvailability"}
        if token:
            params["pageToken"] = token
        data = call(account, db, "GET", f"{LISTINGS}/{account.seller_id}", params=params)
        for item in data.get("items") or []:
            product = products.get(item.get("sku"))
            summary = next((s for s in item.get("summaries") or [] if s.get("marketplaceId") == account.marketplace_id), None)
            if not product or not summary or not summary.get("productType"):
                continue
            offers = (item.get("attributes") or {}).get("purchasable_offer") or []
            current = next((o for o in offers if _is_consumer_offer(o, account.marketplace_id)), None)
            old_price = _price_in(current or {})
            new_price = new_quantity = None
            if include_price and current is not None and product.selling_price is not None:
                candidate = Decimal(product.selling_price).quantize(Decimal("0.01"))
                if candidate > 0 and candidate != old_price:
                    new_price = candidate
            channels = item.get("fulfillmentAvailability") or []
            own = next((c for c in channels if c.get("fulfillmentChannelCode") == OWN_STOCK), None)
            old_quantity = (own or {}).get("quantity")
            # Goods in Amazon's own warehouse: Amazon counts them, we must not.
            in_amazon_warehouse = any(c.get("fulfillmentChannelCode") != OWN_STOCK for c in channels)
            if include_quantity and own and not in_amazon_warehouse and old_quantity != max(0, int(product.stock_quantity)):
                new_quantity = max(0, int(product.stock_quantity))
            if new_price is None and new_quantity is None:
                continue
            changes.append({
                "sku": item["sku"], "title": product.title, "_type": summary["productType"], "_offers": offers,
                "shop_price": None if old_price is None else str(old_price),
                "new_price": None if new_price is None else str(new_price),
                "shop_quantity": old_quantity, "new_quantity": new_quantity, "errors": [],
            })
        token = (data.get("pagination") or {}).get("nextToken")
        if not token:
            break
    return changes


def read_stock(account: AmazonAccount, db: Session, max_pages: int = 50) -> list[dict]:
    """Every own listing with its quantity, in the form apply_push() wants back."""
    rows, token = [], None
    for _ in range(max_pages):
        params = {"marketplaceIds": account.marketplace_id, "pageSize": 20, "includedData": "summaries,fulfillmentAvailability"}
        if token:
            params["pageToken"] = token
        data = call(account, db, "GET", f"{LISTINGS}/{account.seller_id}", params=params)
        for item in data.get("items") or []:
            summary = next((s for s in item.get("summaries") or [] if s.get("marketplaceId") == account.marketplace_id), {})
            channels = item.get("fulfillmentAvailability") or []
            own = next((c for c in channels if c.get("fulfillmentChannelCode") == OWN_STOCK), None)
            if not item.get("sku") or not summary.get("productType") or not channels:
                continue
            in_amazon_warehouse = own is None or len(channels) > 1
            rows.append({"ref": item["sku"], "sku": item["sku"], "_type": summary["productType"],
                         "quantity": int((own or channels[0]).get("quantity") or 0),
                         "unsupported": "Ware im Amazon-Lager: die Menge zählt Amazon." if in_amazon_warehouse else None})
        token = (data.get("pagination") or {}).get("nextToken")
        if not token:
            return rows
    raise ValueError("Zu viele Amazon-Angebote für den Abgleich (höchstens 1000).")


def apply_push(account: AmazonAccount, db: Session, changes: list[dict]) -> None:
    """Writes the planned changes to Amazon; failures are noted on each change."""
    for number, change in enumerate(changes):
        patches = []
        if change["new_price"] is not None:
            # A patch replaces the whole attribute: sale prices and business offers are sent back unchanged.
            offers = [dict(o, our_price=_offer(Decimal(change["new_price"]), "")["our_price"])
                      if _is_consumer_offer(o, account.marketplace_id) else o for o in change["_offers"]]
            patches.append({"op": "replace", "path": "/attributes/purchasable_offer", "value": offers})
        if change["new_quantity"] is not None:
            patches.append({"op": "replace", "path": "/attributes/fulfillment_availability", "value": [
                {"fulfillment_channel_code": OWN_STOCK, "quantity": change["new_quantity"]}]})
        if number:
            time.sleep(0.2)  # Amazon allows 5 changes per second
        try:
            data = call(account, db, "PATCH", _item_path(account, change["sku"]), params={
                "marketplaceIds": account.marketplace_id, "issueLocale": LOCALE},
                json={"productType": change["_type"], "patches": patches})
        except (ValueError, httpx.HTTPError) as exc:
            change["errors"].append(str(exc)[:300])
            continue
        if data.get("status") != "ACCEPTED":
            change["errors"].append("; ".join(i["message"] or "" for i in _issues(data) if i["severity"] == "ERROR")
                                    or "Amazon hat die Änderung nicht angenommen.")
