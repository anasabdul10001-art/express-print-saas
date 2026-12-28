"""
Creates a new fixed-price listing on one of the eBay sites in ebay_markets with the Trading API.

verify() uses VerifyAddFixedPriceItem: eBay checks the listing and reports errors
and fees, but nothing is listed. publish() uses AddFixedPriceItem and really lists
(or schedules) the item; it is only called after the seller confirmed it, and is
never retried. Item.UUID makes eBay reject a second submission of the same draft.

Shipping, return and payment terms come from the seller's eBay business policies.
Sellers eBay does not allow to use those send shipping and returns with the listing
itself (payment is handled by eBay, so nothing is sent for it).
Variations: one attribute (e.g. Farbe) with several values, each with its own SKU,
price, quantity and picture (Trading API Variations + VariationSpecificPictureSet,
so picking a value on eBay shows that value's picture and price). Whether a
category allows variations is eBay's call; Verify reports it before anything is listed.
Not handled here: GPSR / WEEE fields, UPC / ISBN (only EAN), auctions, picture upload (the
pictures must already be reachable by https).
"""

import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

import httpx
from sqlalchemy.orm import Session

from app.models.ebay_account import EbayAccount
from app.services import ebay_oauth_service
from app.services import ebay_markets
from app.services.ebay_extras_service import API
from app.services.ebay_listing_service import NS, TRADING_URL, _text

POLICY_KINDS = {
    "shipping": ("fulfillment_policy", "fulfillmentPolicies", "fulfillmentPolicyId"),
    "return": ("return_policy", "returnPolicies", "returnPolicyId"),
    "payment": ("payment_policy", "paymentPolicies", "paymentPolicyId"),
}


class PublishUncertain(Exception):
    """No usable answer from eBay: the listing may or may not exist."""


def _headers(token: str, call: str, market: str) -> dict:
    return {"X-EBAY-API-IAF-TOKEN": token, "X-EBAY-API-SITEID": ebay_markets.get(market)["site_id"],
            "X-EBAY-API-COMPATIBILITY-LEVEL": "1193", "X-EBAY-API-CALL-NAME": call, "Content-Type": "text/xml"}


def business_policies(account: EbayAccount, db: Session, market: str = "DE") -> dict:
    """The seller's business policies for that eBay site (each site has its own)."""
    token = ebay_oauth_service.get_valid_access_token(account, db)
    out = {}
    for kind, (path, list_key, id_key) in POLICY_KINDS.items():
        response = httpx.get(f"{API[account.environment]}/sell/account/v1/{path}",
                             headers={"Authorization": f"Bearer {token}"},
                             params={"marketplace_id": ebay_markets.get(market)["marketplace"]}, timeout=20.0)
        if response.status_code != 200:
            raise ValueError(f"eBay-Rahmenbedingungen: HTTP {response.status_code} {response.text[:200]}")
        out[kind] = [{"id": p.get(id_key), "name": p.get("name")} for p in response.json().get(list_key, [])]
    return out


# The shipping services of an eBay site hardly ever change: asked once a day per site.
_SERVICES_CACHE: dict[tuple[str, str], tuple[float, list[dict]]] = {}
SERVICES_TTL = 24 * 3600


def shipping_services(account: EbayAccount, db: Session, market: str) -> list[dict]:
    """Shipping services a seller can pick on that eBay site (GeteBayDetails), for
    listings without business policies. Only reads from eBay."""
    key = (account.environment, market)
    cached = _SERVICES_CACHE.get(key)
    if cached and time.time() - cached[0] < SERVICES_TTL:
        return cached[1]
    token = ebay_oauth_service.get_valid_access_token(account, db)
    body = ('<?xml version="1.0" encoding="utf-8"?><GeteBayDetailsRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
            "<DetailName>ShippingServiceDetails</DetailName></GeteBayDetailsRequest>")
    response = httpx.post(TRADING_URL[account.environment], headers=_headers(token, "GeteBayDetails", market),
                          content=body.encode(), timeout=30.0)
    if response.status_code != 200:
        raise ValueError(f"eBay antwortet {response.status_code}: {response.text[:200]}")
    root = ET.fromstring(response.text)
    out = []
    for d in root.findall("e:ShippingServiceDetails", NS):
        code = _text(d, "e:ShippingService")
        if (not code or _text(d, "e:ValidForSellingFlow") != "true" or _text(d, "e:InternationalService") == "true"
                or "pickup" in code.lower() or (_text(d, "e:ShippingCategory") or "").upper() in ("PICKUP", "NONE")):
            continue
        out.append({"code": code, "name": _text(d, "e:Description") or code})
    if not out:
        raise ValueError("eBay hat für diesen Marktplatz keine Versandarten genannt.")
    out.sort(key=lambda s: s["name"].lower())
    _SERVICES_CACHE[key] = (time.time(), out)
    return out


def _tag(name: str, value) -> str:
    return f"<{name}>{escape(str(value))}</{name}>"


def _terms_xml(draft: dict) -> str:
    if draft.get("shipping_policy_id"):
        return ("<SellerProfiles>"
                f"<SellerShippingProfile>{_tag('ShippingProfileID', draft['shipping_policy_id'])}</SellerShippingProfile>"
                f"<SellerReturnProfile>{_tag('ReturnProfileID', draft['return_policy_id'])}</SellerReturnProfile>"
                f"<SellerPaymentProfile>{_tag('PaymentProfileID', draft['payment_policy_id'])}</SellerPaymentProfile>"
                "</SellerProfiles>")
    cost = f"{draft['shipping_cost']:.2f}"
    option = _tag("ShippingServicePriority", 1) + _tag("ShippingService", draft["shipping_service"])
    option += _tag("ShippingServiceCost", cost)
    if draft["quantity"] > 1:
        option += _tag("ShippingServiceAdditionalCost", "0.00")
    if not draft["shipping_cost"]:
        option += _tag("FreeShipping", "true")
    return (_tag("DispatchTimeMax", draft["dispatch_days"])
            + "<ShippingDetails><ShippingType>Flat</ShippingType>"
            + f"<ShippingServiceOptions>{option}</ShippingServiceOptions></ShippingDetails>"
            + "<ReturnPolicy><ReturnsAcceptedOption>ReturnsAccepted</ReturnsAcceptedOption>"
            + _tag("ReturnsWithinOption", f"Days_{draft['return_days']}")
            + _tag("ShippingCostPaidByOption", draft["return_paid_by"])
            + "</ReturnPolicy>")


def _variations_xml(draft: dict) -> str:
    """One attribute, several values; each value carries SKU, price, quantity and picture."""
    name = draft["variation_name"]
    values = draft["variations"]
    specifics_set = (f"<VariationSpecificsSet><NameValueList>{_tag('Name', name)}"
                     + "".join(_tag("Value", v["value"]) for v in values) + "</NameValueList></VariationSpecificsSet>")
    pictures = ""
    sets = "".join(
        f"<VariationSpecificPictureSet>{_tag('VariationSpecificValue', v['value'])}"
        f"{_tag('PictureURL', v['picture_url'])}</VariationSpecificPictureSet>"
        for v in values if v.get("picture_url"))
    if sets:
        pictures = f"<Pictures>{_tag('VariationSpecificName', name)}{sets}</Pictures>"
    rows = "".join(
        "<Variation>" + _tag("SKU", v["sku"]) + _tag("StartPrice", f"{v['price']:.2f}")
        + _tag("Quantity", v["quantity"])
        + f"<VariationSpecifics><NameValueList>{_tag('Name', name)}{_tag('Value', v['value'])}</NameValueList></VariationSpecifics>"
        + "</Variation>"
        for v in values)
    return f"<Variations>{specifics_set}{pictures}{rows}</Variations>"


def build_item_xml(call: str, draft: dict) -> str:
    """draft: already validated by the router."""
    market = ebay_markets.get(draft.get("market") or "DE")
    item = [
        _tag("UUID", draft["draft_id"].replace("-", "").upper()),
        _tag("Title", draft["title"]),
        # The description is HTML for eBay; plain text is turned into safe HTML first.
        _tag("Description", escape(draft["description"]).replace("\n", "<br>")),
        f"<PrimaryCategory>{_tag('CategoryID', draft['category_id'])}</PrimaryCategory>",
        _tag("StartPrice", f"{draft['price']:.2f}"),
        _tag("Quantity", draft["quantity"]),
        _tag("ConditionID", draft["condition_id"]),
        _tag("Site", market["site"]),
        _tag("Country", draft.get("country") or market["country"]),
        _tag("Currency", market["currency"]),
        _tag("Location", draft["location"]),
        _tag("PostalCode", draft["postal_code"]),
        "<ListingType>FixedPriceItem</ListingType><ListingDuration>GTC</ListingDuration>",
        "<PictureDetails>" + "".join(_tag("PictureURL", u) for u in draft["picture_urls"]) + "</PictureDetails>",
        _terms_xml(draft),
    ]
    if draft.get("sku"):
        item.append(_tag("SKU", draft["sku"]))
    # EAN: the code, or the site's own "does not apply" for products without one.
    ean = draft["ean"] if draft.get("ean_mode") == "code" else market["no_id"] if draft.get("ean_mode") == "none" else ""
    if ean:
        item.append(f"<ProductListingDetails>{_tag('EAN', ean)}</ProductListingDetails>")
    if draft.get("specifics"):
        item.append("<ItemSpecifics>" + "".join(
            f"<NameValueList>{_tag('Name', n)}{_tag('Value', v)}</NameValueList>"
            for n, v in draft["specifics"].items()) + "</ItemSpecifics>")
    if draft.get("variations"):
        item.append(_variations_xml(draft))
    if draft.get("schedule_at"):
        when = draft["schedule_at"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        item.append(_tag("ScheduleTime", when))
    return ('<?xml version="1.0" encoding="utf-8"?>'
            f'<{call}Request xmlns="urn:ebay:apis:eBLBaseComponents">'
            f"<ErrorLanguage>de_DE</ErrorLanguage><Item>{''.join(item)}</Item></{call}Request>")


def parse_response(xml_text: str) -> dict:
    root = ET.fromstring(xml_text)
    ack = _text(root, "e:Ack")
    messages = []
    for error in root.findall("e:Errors", NS):
        text = _text(error, "e:LongMessage") or _text(error, "e:ShortMessage")
        if text:
            messages.append({"severity": (_text(error, "e:SeverityCode") or "Error").lower(), "text": text})
    fees = []
    for fee in root.findall("e:Fees/e:Fee", NS):
        amount = _text(fee, "e:Fee")
        try:
            if amount and float(amount) > 0:
                node = fee.find("e:Fee", NS)
                fees.append({"name": _text(fee, "e:Name"), "amount": amount,
                             "currency": node.get("currencyID", "") if node is not None else ""})
        except ValueError:
            pass
    return {"ok": ack in ("Success", "Warning"), "item_id": _text(root, "e:ItemID"),
            "messages": messages, "fees": fees}


def _call(account: EbayAccount, db: Session, call: str, draft: dict) -> dict:
    token = ebay_oauth_service.get_valid_access_token(account, db)
    response = httpx.post(TRADING_URL[account.environment], headers=_headers(token, call, draft.get("market") or "DE"),
                          content=build_item_xml(call, draft).encode(), timeout=45.0)
    if response.status_code != 200:
        raise ValueError(f"eBay antwortet {response.status_code}: {response.text[:200]}")
    return parse_response(response.text)


def verify(account: EbayAccount, db: Session, draft: dict) -> dict:
    return _call(account, db, "VerifyAddFixedPriceItem", draft)


def publish(account: EbayAccount, db: Session, draft: dict) -> dict:
    # Get the token first: a failure there certainly happened before anything was sent.
    ebay_oauth_service.get_valid_access_token(account, db)
    try:
        return _call(account, db, "AddFixedPriceItem", draft)
    except (httpx.HTTPError, ET.ParseError, ValueError) as exc:
        raise PublishUncertain(str(exc)) from exc


def is_future(when: datetime) -> bool:
    return when.astimezone(timezone.utc) > datetime.now(timezone.utc)


# eBay lets a listing be scheduled at most three weeks ahead.
MAX_SCHEDULE_DAYS = 21


def is_within_schedule_limit(when: datetime) -> bool:
    return when.astimezone(timezone.utc) <= datetime.now(timezone.utc) + timedelta(days=MAX_SCHEDULE_DAYS)
