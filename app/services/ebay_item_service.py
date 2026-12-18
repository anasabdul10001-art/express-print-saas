"""One eBay listing read from its link, through eBay's official Browse API.

eBay's pages must not be read by programs (robots.txt), so a page of eBay is never
opened here: the item number comes out of the link, everything else out of the API.
"""

import re
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import httpx

from app.config import settings
from app.services import ebay_browse_service, page_details

SITES = {"de": "EBAY_DE", "com": "EBAY_US", "co.uk": "EBAY_GB", "fr": "EBAY_FR", "it": "EBAY_IT", "es": "EBAY_ES",
         "at": "EBAY_AT", "ch": "EBAY_CH", "nl": "EBAY_NL", "be": "EBAY_BE", "pl": "EBAY_PL", "ie": "EBAY_IE",
         "ca": "EBAY_CA", "com.au": "EBAY_AU"}
SHORT_HOSTS = ("ebay.us", "ebay.to", "ebay.io")  # links of the app's share button
MAX_VARIANTS = 100


class EbayItemError(ValueError):
    pass


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def is_short_link(url: str) -> bool:
    return _host(url).removeprefix("www.") in SHORT_HOSTS


def is_ebay(url: str) -> bool:
    site = re.search(r"(?:^|\.)ebay\.([a-z.]+)$", _host(url))
    return is_short_link(url) or bool(site and site.group(1) in SITES)


def item_number(url: str) -> tuple[str, str | None] | None:
    """(listing number, chosen variation or None) from a listing's link."""
    parts = urlparse(url)
    m = re.search(r"/itm/(?:[^/]{1,300}/)?(\d{9,15})/?$", parts.path)
    if not m:
        return None
    variation = parse_qs(parts.query).get("var", [""])[0]
    return m.group(1), variation if re.fullmatch(r"[1-9]\d{0,18}", variation) else None


def _ask(path: str, params: dict, market: str) -> httpx.Response:
    token = ebay_browse_service._get_app_token()
    base = ebay_browse_service.EBAY_BROWSE_BASE[settings.ebay_environment]
    return ebay_browse_service.ebay_get(f"{base}/buy/browse/v1/item/{path}", params=params, timeout=20.0,
                                        headers={"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": market})


def _fetch(number: str, market: str) -> tuple[list[dict], str]:
    """(the listing's variations, or the listing itself; the description they share)."""
    try:
        resp = _ask("get_item_by_legacy_id", {"legacy_item_id": number}, market)
        if resp.status_code == 200:
            return [resp.json()], ""
        if any(e.get("errorId") == 11006 for e in resp.json().get("errors") or []):
            # a listing with variations is read as a group
            resp = _ask("get_items_by_item_group", {"item_group_id": number}, market)
            if resp.status_code == 200:
                data = resp.json()
                shared = page_details.rows(data.get("commonDescriptions")) or [{}]
                return page_details.rows(data.get("items")), shared[0].get("description") or ""
    except (httpx.HTTPError, ValueError, KeyError, AttributeError) as exc:
        raise EbayItemError("eBay ist gerade nicht erreichbar. Bitte später noch einmal versuchen.") from exc
    if resp.status_code == 404:
        raise EbayItemError("Dieses eBay-Angebot ist beendet oder auf diesem eBay-Marktplatz nicht sichtbar.")
    raise EbayItemError(f"eBay hat mit HTTP {resp.status_code} geantwortet. Bitte später noch einmal versuchen.")


def _text(description: str) -> str:
    """Plain text of the listing's HTML description, line by line."""
    description = re.sub(r"<(script|style)\b[^<>]{0,500}>.{0,50000}?</\1>", " ", description[:200_000], flags=re.S | re.I)
    description = re.sub(r"</?(?:br|p|div|li|tr|h\d)\b[^<>]{0,500}>", "\n", description, flags=re.I)
    lines = (page_details.clean(line) for line in description.split("\n"))
    return "\n".join(line for line in lines if line)[:page_details.MAX_DESCRIPTION]


def _pictures(item: dict) -> list[str]:
    images = page_details.rows([item.get("image"), *(item.get("additionalImages") or [])])
    return [i["imageUrl"] for i in images if str(i.get("imageUrl", "")).startswith("https://")]


def _price(item: dict) -> dict | None:
    """In the currency of the listing; on another country's site eBay converts it."""
    price = item.get("price") or {}
    return page_details.price_of(price.get("convertedFromValue") or price.get("value"),
                                 price.get("convertedFromCurrency") or price.get("currency"))


def _shipping_note(item: dict) -> list[str]:
    costs = [s["shippingCost"] for s in page_details.rows(item.get("shippingOptions")) if s.get("shippingCost")]
    cost = page_details.price_of(costs[0].get("value"), costs[0].get("currency")) if costs else None
    if not cost:
        return []
    shown = f"{Decimal(cost['value']):.2f}".replace(".", ",")
    return [f"Versand laut eBay: {shown} {cost['currency']} je Bestellung, nicht übernommen. Bitte selbst auf ein Stück umrechnen."]


def read(url: str) -> dict:
    found = item_number(url)
    if not found:
        raise EbayItemError("In diesem eBay-Link steht keine Artikelnummer. Bitte das Angebot öffnen und dessen Link "
                            "kopieren (…/itm/123456789012).")
    number, variation = found
    items, shared_description = _fetch(number, SITES.get(_host(url).rsplit("ebay.", 1)[-1], "EBAY_DE"))
    if not items:
        raise EbayItemError("eBay hat zu diesem Angebot keine Daten geliefert.")

    # itemId is "v1|listing|variation"
    at = next((n for n, i in enumerate(items) if variation and str(i.get("itemId", "")).endswith(f"|{variation}")), None)
    main = items[at or 0]
    aspects = [{a["name"]: a["value"] for a in page_details.rows(i.get("localizedAspects")) if a.get("name") and a.get("value")}
               for i in items]
    # What differs between the variations is a choice, the rest describes the product.
    differing = [n for n in aspects[0] if all(n in a for a in aspects) and len({a[n] for a in aspects}) > 1]
    differing = differing[:page_details.MAX_OPTIONS]
    details = page_details.tidy(page_details.empty() | {
        "price": _price(main),
        "specifics": [(n, v) for n, v in aspects[at or 0].items() if n not in differing],
        "options": [(n, [a[n] for a in aspects]) for n in differing],
        "description": _text(main.get("description") or shared_description or main.get("shortDescription") or ""),
        "notes": _shipping_note(main),
    })
    if at is None and len({(_price(i) or {}).get("value") for i in items}) > 1:
        details["notes"].insert(0, "Der Preis hängt von der Variante ab. Bitte deine Variante wählen.")

    group = main.get("primaryItemGroup") or {}
    chosen = {n: aspects[at][n] for n in differing} if at is not None else {}
    facts = [*((s["name"], s["value"]) for s in details["specifics"]), *chosen.items()]
    facts += [(f"Varianten ({o['name']})", ", ".join(o["values"])[:400]) for o in details["options"] if not chosen]
    text = "\n".join([details["description"][:2500], *(f"{n}: {v}" for n, v in facts)])
    return {**details,
            "title": page_details.clean(group.get("itemGroupTitle") or main.get("title"))[:300],
            "pictures": list(dict.fromkeys([*_pictures(main), *(p for i in items[:MAX_VARIANTS] for p in _pictures(i))])),
            "text": text.strip()[:4000],
            "variants": [{"values": {n: a[n] for n in differing}, "price": _price(i), "picture": (_pictures(i) or [None])[0]}
                         for i, a in zip(items, aspects)][:MAX_VARIANTS] if differing else [],
            "chosen": chosen}
