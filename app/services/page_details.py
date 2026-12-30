"""What a shop page says about one product, beyond its title: price, quantity prices,
item specifics, the choices (colour, length ...), description and pictures.

Pure text work, nothing is fetched here. Whatever a page does not clearly say stays
empty: a wrong price in the profit calculation is worse than none.

The pages come from strangers and may be built to be slow to read, so every pattern
looks at a limited stretch of text only.
"""

import html
import json
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, urlparse

MAX_SPECIFICS = 30
MAX_OPTIONS = 5
MAX_VALUES = 40
MAX_DESCRIPTION = 8000
# "$" and "kr" mean another currency in each country, so Amazon's site decides.
AMAZON_CURRENCY = {"com": "USD", "co.uk": "GBP", "pl": "PLN", "se": "SEK", "ca": "CAD", "com.au": "AUD", "co.jp": "JPY",
                   **dict.fromkeys(("de", "fr", "it", "es", "nl", "ie", "com.be"), "EUR")}


def clean(text) -> str:
    text = html.unescape(re.sub(r"<[^<>]+>", " ", str(text or "")))
    return re.sub(r"\s+", " ", text).strip()


def amount(value) -> str | None:
    """"1.299,00", "1,299.00", "12,99" and 0.9973 as a plain decimal number; None if it is none."""
    text = re.sub(r"[^\d.,]", "", str(value if value is not None else "")[:60])
    if "," in text and "." in text:
        thousands = "," if text.rfind(".") > text.rfind(",") else "."
        text = text.replace(thousands, "").replace(",", ".")
    elif "," in text:
        text = text.replace(",", ".") if re.fullmatch(r"\d+,\d{1,2}", text) else text.replace(",", "")
    elif text.count(".") > 1:
        text = text.replace(".", "")
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    if not Decimal("0.0001") <= number < 1_000_000:
        return None
    cents = number.quantize(Decimal("0.01"))
    return str(cents if cents == number else number.quantize(Decimal("0.0001")))


def price_of(value, currency) -> dict | None:
    number, currency = amount(value), clean(currency).upper()
    return {"value": number, "currency": currency} if number and re.fullmatch(r"[A-Z]{3}", currency) else None


def json_after(page: str, key: str):
    """The JSON value that follows "key": in the page's scripts."""
    for count, m in enumerate(re.finditer(rf'"{re.escape(key)}"\s{{0,9}}:\s{{0,9}}', page)):
        if count == 5:
            break
        try:
            return json.JSONDecoder().raw_decode(page, m.end())[0]
        except (ValueError, RecursionError):
            continue
    return None


def rows(value) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


# What the pages of the app show next to the form, with the value for "unknown".
SOURCE = {"source_url": "", "price": None, "price_tiers": [], "options": [], "variants": [], "chosen": {}, "notes": []}


def empty() -> dict:
    return {"price": None, "price_tiers": [], "specifics": [], "options": [], "description": "", "pictures": [],
            "picture_alternatives": [], "notes": []}


def tidy(found: dict) -> dict:
    """Specifics and options arrive as (name, value) pairs and leave cleaned, without repeats, in their final form."""
    options = []
    for name, values in found["options"]:
        name, values = clean(name)[:65] or "Variante", list(dict.fromkeys(v for v in (clean(v)[:100] for v in values) if v))
        if len(values) > 1:
            options.append({"name": name, "values": values[:MAX_VALUES]})
        else:  # nothing to choose from
            found["specifics"] += [(name, v) for v in values]
    found["options"] = options[:MAX_OPTIONS]
    specifics = {}
    for name, value in found["specifics"]:
        name, value = clean(name)[:65], clean(value)[:200]
        if name and value:
            specifics.setdefault(name, value)
    found["specifics"] = [{"name": n, "value": v} for n, v in list(specifics.items())[:MAX_SPECIFICS]]
    found["description"] = found["description"].strip()[:MAX_DESCRIPTION]
    return found


# ---------------------------------------------------------------- any shop: schema.org data

def _first_offer(product: dict) -> dict:
    offers = product.get("offers")
    offers = rows(offers if isinstance(offers, list) else [offers])
    return offers[0] if offers else {}


def _offer_price(offer: dict) -> dict | None:
    spec = offer.get("priceSpecification")
    spec = (rows(spec if isinstance(spec, list) else [spec]) or [{}])[0]
    return price_of(offer.get("price") or offer.get("lowPrice") or spec.get("price"),
                    offer.get("priceCurrency") or spec.get("priceCurrency"))


def _chosen_variant(variants: list[dict], url: str) -> dict | None:
    """The variant the link itself names (Shopify: ?variant=123)."""
    wanted = parse_qs(urlparse(url).query).get("variant", [""])[0]
    return next((v for v in variants if re.search(rf"variant={re.escape(wanted)}\b", json.dumps(v))), None) if wanted else None


def from_shop(product: dict, meta, url: str) -> dict:
    """product: the page's schema.org product ({} if it has none); meta(name) reads one of its meta tags."""
    found = empty()
    variants = rows(product.get("hasVariant"))
    chosen, offer = _chosen_variant(variants, url), _first_offer(product)
    prices = [p for p in (_offer_price(_first_offer(v)) for v in variants) if p]
    found["price"] = _offer_price(_first_offer(chosen) if chosen else offer)
    if not found["price"] and prices and not chosen:
        found["price"] = min(prices, key=lambda p: Decimal(p["value"]))
    differ = len({p["value"] for p in prices}) > 1 or (
        amount(offer.get("highPrice")) and amount(offer.get("highPrice")) != amount(offer.get("lowPrice")))
    if found["price"] and differ and not chosen:
        found["notes"].append("Der Preis hängt von der Variante ab. Bitte prüfen, ob er zu deiner Variante passt.")
    for kind in ("product:price", "og:price"):
        found["price"] = found["price"] or price_of(meta(f"{kind}:amount"), meta(f"{kind}:currency"))

    brand = product.get("brand")
    brand = brand.get("name") if isinstance(brand, dict) else brand
    found["specifics"] = [("Marke", brand if isinstance(brand, str) else "")]
    found["specifics"] += [(p.get("name"), p.get("value")) for p in rows(product.get("additionalProperty"))
                           if not isinstance(p.get("value"), (dict, list))]
    for key, name in (("color", "Farbe"), ("size", "Größe"), ("material", "Material")):
        values = [v[key] for v in variants if isinstance(v.get(key), str)]
        if len(set(values)) > 1:
            found["options"].append((name, values))
        elif isinstance(product.get(key), str):
            found["specifics"].append((name, product[key]))
    if not found["options"] and len(variants) > 1:
        title = clean(product.get("name"))
        found["options"].append(("Variante", [clean(v.get("name")).removeprefix(title).strip(" -–|/") for v in variants]))
    found["description"] = clean(product.get("description"))
    return tidy(found)


# ---------------------------------------------------------------- the big shops' own data

def from_alibaba(page: str) -> dict:
    found = empty()
    for tier in rows(json_after(page, "productLadderPrices")):
        price, top = price_of(tier.get("dollarPrice"), "USD"), tier.get("max")
        if price and isinstance(tier.get("min"), int):
            found["price_tiers"].append({"min": tier["min"], "max": top if isinstance(top, int) and top > 0 else None, **price})
    if found["price_tiers"]:
        found["price_tiers"].sort(key=lambda t: t["min"])
        # The smallest order costs most per piece: never suggest a price that needs thousands of pieces.
        found["price"] = {k: found["price_tiers"][0][k] for k in ("value", "currency")}
        found["notes"].append("Alibaba-Preise sind ohne Versand, Zoll und Einfuhrumsatzsteuer.")
    found["specifics"] = [(p.get("attrName"), p.get("attrValue")) for p in rows(json_after(page, "productBasicProperties"))]
    # The detail attributes (supported capacities and the like) often stand
    # outside productBasicProperties, in further attrName/attrValue pairs
    # anywhere in the page data. Take them all; tidy() drops repeats, and
    # the basic ones stay first.
    pair = r'"attrName"\s{0,9}:\s{0,9}("(?:[^"\\]|\\.){1,200}")\s{0,9},\s{0,9}"attrValue"\s{0,9}:\s{0,9}("(?:[^"\\]|\\.){0,500}")'
    for name, value in re.findall(pair, page)[:200]:
        try:
            found["specifics"].append((json.loads(name), json.loads(value)))
        except ValueError:
            continue
    # The long detail description, under whichever key this page carries it:
    # the longest string wins, cleaned of its HTML. A short one only repeats
    # the title and is filtered out later as generic.
    for key in ("productDetailDescription", "detailDescription", "productDescription",
                "detailDesc", "richTextDescription", "description"):
        value = json_after(page, key)
        if isinstance(value, str) and len(clean(value)) > len(found["description"]):
            found["description"] = clean(value)
    for option in rows(json_after(page, "skuAttrs")):
        found["options"].append((option.get("name"), [v.get("name") for v in rows(option.get("values"))]))
    for item in rows(json_after(page, "mediaItems")):
        image = item.get("imageUrl")
        if isinstance(image, dict) and isinstance(image.get("big"), str):
            found["pictures"].append(image["big"])
            # The same picture in other sizes: a fallback when the big one cannot be fetched.
            found["picture_alternatives"].append(
                [image[size] for size in ("normal", "small", "thumb")
                 if isinstance(image.get(size), str) and image[size] != image["big"]])
    return tidy(found)


def from_aliexpress(page: str) -> dict:
    """The page itself holds no price (its scripts load it later), so that stays empty."""
    found = empty()
    for option in rows(json_after(page, "productSKUPropertyList")):
        found["options"].append((option.get("skuPropertyName"),
                                 [v.get("propertyValueDisplayName") for v in rows(option.get("skuPropertyValues"))]))
    return tidy(found)


def _part(page: str, start: str, length: int) -> str:
    at = page.find(start)
    return page[at:at + length] if at >= 0 else ""


def from_amazon(page: str, host: str, url: str) -> dict:
    found = empty()
    currency = AMAZON_CURRENCY.get(host.rsplit("amazon.", 1)[-1], "")
    for box in ('id="corePrice_feature_div"', 'id="corePriceDisplay_desktop_feature_div"'):
        shown = re.search(r'class="a-offscreen">([^<]{1,40})<', _part(page, box, 6000))
        found["price"] = found["price"] or (price_of(shown.group(1), currency) if shown else None)

    gallery = _part(page, "'colorImages'", 60000)
    found["pictures"] = list(dict.fromkeys(re.findall(r'"hiRes":"(https://[^"]{10,300})"', gallery))) \
        or re.findall(r'data-old-hires="(https://[^"]{10,300})"', page)[:1]

    table = _part(page, 'id="productOverview_feature_div"', 20000).split("</table>")[0]
    for row in table.split("<tr")[1:]:
        cells = [clean(cell.partition(">")[2]) for cell in row.split("<td")[1:]]
        if len(cells) == 2:
            found["specifics"].append(tuple(cells))

    bullets = _part(page, 'id="feature-bullets"', 20000).split("</ul>")[0]
    lines = [clean(part.partition("</li>")[0]) for part in bullets.split('class="a-list-item">')[1:]]
    found["description"] = "\n".join(f"- {line}" for line in lines if line)

    labels, choices = json_after(page, "variationDisplayLabels"), json_after(page, "variationValues")
    labels = labels if isinstance(labels, dict) else {}
    # Every colour or size has a page of its own: this page describes exactly one, the others are only named.
    names, asin = list(choices) if isinstance(choices, dict) else [], re.search(r"/([A-Z0-9]{10})(?:[/?]|$)", url)
    by_asin = json_after(page, "dimensionValuesDisplayData")
    mine = by_asin.get(asin.group(1)) if asin and isinstance(by_asin, dict) else None
    if isinstance(mine, list) and len(mine) == len(names):
        found["specifics"] += [(labels.get(key, key), value) for key, value in zip(names, mine)]
    others = [f"{labels.get(key, key)}: {', '.join(map(str, choices[key][:MAX_VALUES]))}" for key in names
              if isinstance(choices[key], list) and len(choices[key]) > 1]
    if others:
        found["notes"].append("Preis und Bilder gelten für die Variante aus deinem Link, jede andere hat einen eigenen Link. "
                              "Es gibt: " + "; ".join(others)[:600])
    if found["price"]:
        found["notes"].append("Amazon-Preise enthalten die Umsatzsteuer.")
    return tidy(found)


def read(page: str, host: str, product: dict, meta, url: str) -> dict:
    """The details of this page; schema.org data fills what the shop's own reader did not find."""
    host, general = host.lower(), from_shop(product, meta, url)
    if re.search(r"(^|\.)alibaba\.", host):
        special = from_alibaba(page)
        # Alibaba names the supplier as the brand, and the description only repeats the title.
        general["specifics"], general["description"] = [], ""
        if not special["price"] and general["price"]:
            special["notes"].append("Alibaba nennt hier nur den niedrigsten Preis für große Mengen, ohne Versand und Zoll.")
    elif re.search(r"(^|\.)aliexpress\.", host):
        special = from_aliexpress(page)
    elif re.search(r"(^|\.)amazon\.", host):
        special = from_amazon(page, host, url)
    else:
        return general
    return {key: special[key] or general[key] for key in special}
