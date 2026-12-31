"""Relists one ended fixed-price eBay listing (Trading API RelistFixedPriceItem).

Used by POST /ebay/relist-listing/{product_id} (the "Bei eBay wieder
einstellen" button). Mirrors ebay_listing_service.end_listing: same token
source, same headers, same error style (ValueError with eBay's message).
eBay copies the ended item (title, description, pictures, price, quantity,
variations, SKU) and gives it a NEW item number, which is returned here
together with the new listing's end time when eBay reports one. The
product's SKU deliberately stays unchanged: for listings whose SKU is the
old item number, the relisted item still carries that SKU at eBay, and
orders keep matching by it.
"""

import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

import httpx
from sqlalchemy.orm import Session

from app.models.ebay_account import EbayAccount
from app.services import ebay_listing_service, ebay_oauth_service

TRADING_URL = ebay_listing_service.TRADING_URL
_headers = ebay_listing_service._headers
_text = ebay_listing_service._text
_time = ebay_listing_service._time


def build_relist_xml(item_id: str) -> str:
    """RelistFixedPriceItem for the ended item; eBay copies everything else."""
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<RelistFixedPriceItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
        f"<Item><ItemID>{escape(item_id)}</ItemID></Item>"
        "</RelistFixedPriceItemRequest>"
    )


def parse_relist_response(xml_text: str) -> dict:
    """{"item_id": new number, "end_time": datetime|None}. Raises ValueError
    with eBay's message when eBay refuses (still active, too old, ...)."""
    root = ET.fromstring(xml_text)
    if _text(root, "e:Ack") not in ("Success", "Warning"):
        errors = [(_text(e, "e:LongMessage") or _text(e, "e:ShortMessage"))
                  for e in root.findall("e:Errors", {"e": "urn:ebay:apis:eBLBaseComponents"})]
        raise ValueError(" ".join(e for e in errors if e) or "unknown")
    item_id = _text(root, "e:ItemID")
    if not item_id:
        raise ValueError("eBay hat keine neue Artikelnummer zurückgegeben.")
    return {"item_id": item_id, "end_time": _time(_text(root, "e:EndTime"))}


def relist_listing(account: EbayAccount, db: Session, item_id: str) -> dict:
    """Relists the ended listing `item_id` on this account.

    Returns {"item_id": <new>, "end_time": <datetime|None>}.
    Raises ValueError (eBay's message) or httpx.HTTPError.
    """
    token = ebay_oauth_service.get_valid_access_token(account, db)
    resp = httpx.post(
        TRADING_URL[account.environment],
        headers=_headers(token, "RelistFixedPriceItem"),
        content=build_relist_xml(item_id).encode("utf-8"), timeout=30.0,
    )
    if resp.status_code != 200:
        raise ValueError(f"HTTP {resp.status_code}")
    return parse_relist_response(resp.text)
