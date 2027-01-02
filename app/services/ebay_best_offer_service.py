"""Incoming buyer price offers (Preisvorschläge / Best Offer) via the Trading API.

The same options eBay itself gives the seller for an incoming offer:
accept it, decline it, or send a counter offer with a price, a quantity and
an optional message (SellerResponse) - or simply let it expire (eBay gives
the seller 24 hours; the exact ExpirationTime comes back with every offer).
Declining several offers in one call is the one bulk action eBay supports.

Nothing here answers an offer on its own: respond() runs only from the
router after the seller confirmed in the page, and eBay's real answer
(success or its refusal reason) is what comes back - never a fake success.
"""

from decimal import Decimal, InvalidOperation
from xml.sax.saxutils import escape

import httpx
from sqlalchemy.orm import Session

from app.models.ebay_account import EbayAccount
from app.services import ebay_extras_service, ebay_oauth_service

NS = ebay_extras_service.NS
_t = ebay_extras_service._t

ACTIONS = {"accept": "Accept", "decline": "Decline", "counter": "Counter"}
# BestOfferCodeType -> what the seller sees. SellerCounterOffer is the
# seller's own counter waiting on the buyer: shown, but not answerable here.
TYPES = {
    "BuyerBestOffer": "Preisvorschlag",
    "BuyerCounterOffer": "Gegenvorschlag des Käufers",
    "SellerCounterOffer": "Dein Gegenvorschlag",
}
STATUSES = {
    "Active": "Offen",
    "Accepted": "Angenommen",
    "Declined": "Abgelehnt",
    "Expired": "Abgelaufen",
    "Retracted": "Zurückgezogen",
    # eBay: "Pending" = the buyer's offer awaits the seller's response
    # (accept / decline / counter). It is THE answerable state of a fresh
    # buyer offer, even though GetBestOffers is filtered with "Active".
    "Pending": "Ausstehend",
    "Countered": "Gegenvorschlag gesendet",
    "AdminEnded": "Von eBay beendet",
    "PendingBuyerConfirmation": "Wartet auf Käufer-Bestätigung",
    "PendingBuyerPayment": "Wartet auf Zahlung des Käufers",
    "SellerAccept": "Angenommen, Zahlung ausstehend",
}
# Statuses in which the seller can still answer a buyer's offer/counter.
ANSWERABLE_STATUSES = {"Active", "Pending"}


def _money(node, path):
    found = node.find(path, NS)
    if found is None or not (found.text or "").strip():
        return None, None
    return found.text.strip(), found.get("currencyID")


def parse_offers(root) -> list[dict]:
    """Every offer in a GetBestOffers answer, grouped per listing or flat.

    Only offers received as the seller are kept (Role), never offers the
    account itself made as a buyer somewhere else."""
    groups = []
    for group in root.findall("e:ItemBestOffersArray/e:ItemBestOffers", NS):
        if _t(group, "e:Role") not in (None, "Seller"):
            continue
        groups.append((group.find("e:Item", NS),
                       group.findall("e:BestOfferArray/e:BestOffer", NS)))
    if not groups:  # flat answer (single ItemID / BestOfferID request)
        groups = [(root.find("e:Item", NS), root.findall("e:BestOfferArray/e:BestOffer", NS))]
    offers = []
    for item, nodes in groups:
        listing_price, listing_currency = (None, None)
        item_id = None
        if item is not None:
            item_id = _t(item, "e:ItemID")
            listing_price, listing_currency = _money(item, "e:BuyItNowPrice")
        for node in nodes:
            price, currency = _money(node, "e:Price")
            code = _t(node, "e:BestOfferCodeType")
            status = _t(node, "e:Status")
            offers.append({
                "best_offer_id": _t(node, "e:BestOfferID"),
                "item_id": item_id,
                "type": code,
                "type_label": TYPES.get(code, code),
                "buyer": _t(node, "e:Buyer/e:UserID"),
                "buyer_feedback": _t(node, "e:Buyer/e:FeedbackScore"),
                "buyer_message": _t(node, "e:BuyerMessage"),
                "seller_message": _t(node, "e:SellerMessage"),
                "price": price,
                "currency": currency or listing_currency,
                "quantity": _t(node, "e:Quantity"),
                "status": status,
                "status_label": STATUSES.get(status, status),
                "expires_at": _t(node, "e:ExpirationTime"),
                "listing_price": listing_price,
                # Only a buyer's offer/counter that is still open can be answered.
                "answerable": status in ANSWERABLE_STATUSES and code in ("BuyerBestOffer", "BuyerCounterOffer"),
            })
    offers.sort(key=lambda o: o["expires_at"] or "9999")
    return offers


def _item_details(account: EbayAccount, token: str, item_id: str) -> dict:
    """Title, picture and shipping of the listing, like eBay's own offer page.
    Best effort: an offer stays listed even when this read fails."""
    try:
        root = ebay_extras_service._trading(
            account, token, "GetItem",
            f"<ItemID>{escape(item_id)}</ItemID><DetailLevel>ReturnAll</DetailLevel>")
    except (ValueError, httpx.HTTPError):
        return {}
    item = root.find("e:Item", NS)
    if item is None:
        return {}
    shipping, _ = _money(item, "e:ShippingDetails/e:ShippingServiceOptions/e:ShippingServiceCost")
    current, _ = _money(item, "e:SellingStatus/e:CurrentPrice")
    return {
        "title": _t(item, "e:Title"),
        "image_url": _t(item, "e:PictureDetails/e:GalleryURL"),
        "shipping_cost": shipping,
        "current_price": current,
        "quantity_available": _t(item, "e:Quantity"),
    }


def list_offers(account: EbayAccount, db: Session) -> list[dict]:
    token = ebay_oauth_service.get_valid_access_token(account, db)
    root = ebay_extras_service._trading(
        account, token, "GetBestOffers",
        "<BestOfferStatus>Active</BestOfferStatus><DetailLevel>ReturnAll</DetailLevel>"
        "<Pagination><EntriesPerPage>200</EntriesPerPage><PageNumber>1</PageNumber></Pagination>")
    offers = parse_offers(root)
    details = {}
    for offer in offers:
        item_id = offer["item_id"]
        if item_id and item_id not in details:
            details[item_id] = _item_details(account, token, item_id)
        offer.update({k: v for k, v in details.get(item_id, {}).items() if v is not None})
        if not offer.get("listing_price"):
            offer["listing_price"] = offer.get("current_price")
    return offers


def _check_counter(counter_price, counter_quantity):
    try:
        price = Decimal(str(counter_price))
    except (InvalidOperation, TypeError):
        raise ValueError("Bitte einen gültigen Gegenvorschlag-Preis eingeben.")
    if price <= 0:
        raise ValueError("Der Gegenvorschlag-Preis muss über 0 € liegen.")
    if not counter_quantity or int(counter_quantity) < 1:
        raise ValueError("Bitte eine Menge von mindestens 1 für den Gegenvorschlag eingeben.")
    return price.quantize(Decimal("0.01")), int(counter_quantity)


def respond(account: EbayAccount, db: Session, *, item_id: str, best_offer_ids: list[str],
            action: str, counter_price=None, counter_quantity=None, message: str = "") -> dict:
    """Accept / decline / counter through RespondToBestOffer.

    Accept and counter take exactly one offer (eBay's rule); decline may
    carry several. eBay's refusal reason is raised, never swallowed."""
    if action not in ACTIONS:
        raise ValueError("Unbekannte Aktion für den Preisvorschlag.")
    ids = [i for i in dict.fromkeys(best_offer_ids or []) if i]
    if not ids:
        raise ValueError("Kein Preisvorschlag ausgewählt.")
    if action != "decline" and len(ids) > 1:
        raise ValueError("Annehmen und Gegenvorschlag gehen bei eBay nur für einen Preisvorschlag auf einmal.")
    body = f"<ItemID>{escape(item_id)}</ItemID>"
    body += "".join(f"<BestOfferID>{escape(i)}</BestOfferID>" for i in ids)
    body += f"<Action>{ACTIONS[action]}</Action>"
    if action == "counter":
        price, quantity = _check_counter(counter_price, counter_quantity)
        body += (f'<CounterOfferPrice currencyID="EUR">{price}</CounterOfferPrice>'
                 f"<CounterOfferQuantity>{quantity}</CounterOfferQuantity>")
    if message.strip():
        body += f"<SellerResponse>{escape(message.strip())}</SellerResponse>"
    token = ebay_oauth_service.get_valid_access_token(account, db)
    root = ebay_extras_service._trading(account, token, "RespondToBestOffer", body)
    # PartialFailure does not raise in _trading: a failed offer inside a
    # "successful" answer must surface eBay's reason, not read as done.
    results = []
    for node in root.findall("e:BestOfferArray/e:BestOffer", NS):
        results.append({"best_offer_id": _t(node, "e:BestOfferID"), "status": _t(node, "e:Status")})
    failed = [r for r in results if (r["status"] or "").lower() == "failure"]
    if failed or _t(root, "e:Ack") == "PartialFailure":
        msg = root.find("e:Errors/e:LongMessage", NS)
        raise ValueError(msg.text if msg is not None and msg.text
                         else "eBay hat die Antwort auf den Preisvorschlag abgelehnt.")
    return {"action": action, "results": results}
