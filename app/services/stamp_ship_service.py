"""
After a stamp has been printed, tells eBay that the order has shipped.

The stamp's own number (the "voucher id", e.g. A0064CF4DB0000000441 - the same kind of number eBay
shows as "Sendungsnr." for its Deutsche Post labels) is handed to eBay with the carrier Deutsche Post.
A real tracking number is used instead when the stamp has one. eBay is asked again afterwards: only an
order that eBay reports as fulfilled counts as shipped here. Anything else stays "printed" for the seller.

eBay accepts each number only once. A kept stamp given to a new order has the number that was already
reported for the order it was first bought for, so it is reported without a number; and whenever eBay
refuses a number as already used, the report is sent again without it (the letter has no real tracking).
"""

import logging

import httpx
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.models.internetmarke import InternetmarkeAccount, InternetmarkePurchase
from app.models.order import Order
from app.services import ebay_oauth_service, ebay_order_service

log = logging.getLogger("stamp_ship")

CARRIER = "DEUTSCHE_POST"
NUMBER_ALREADY_USED = 32320  # eBay: "Tracking number already used"


def _number_already_used(exc: Exception) -> bool:
    text = str(exc)
    return f'"errorId":{NUMBER_ALREADY_USED}' in text.replace(" ", "") or "Tracking number already used" in text


def _ebay_says_fulfilled(account: EbayAccount, order: Order, db: Session) -> bool:
    token = ebay_oauth_service.get_valid_access_token(account, db)
    url = f"{ebay_order_service.EBAY_API_BASE[account.environment]}/sell/fulfillment/v1/order/{order.external_order_ref}"
    got = httpx.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=20.0)
    return got.status_code == 200 and got.json().get("orderFulfillmentStatus") == "FULFILLED"


RECONNECT = "Die Verbindung zu eBay ist abgelaufen. Bitte eBay neu verbinden (Startseite > eBay-Konto) und dann erneut melden."
NOT_FULFILLED = "eBay hat die Meldung angenommen, zeigt die Bestellung aber nicht als versendet."


def seller_reason(exc: Exception) -> str:
    """What the seller can do about a failed shipping report, in words they understand."""
    text = str(exc)
    if "ebay_token_refresh_failed" in text or "reconnect_required" in text or "invalid_grant" in text:
        return RECONNECT
    return f"eBay hat die Versandmeldung abgelehnt: {text}"[:500]


def _remember(db: Session, order_id, reason: str | None) -> None:
    order = db.get(Order, order_id)
    if order is not None and order.status != "shipped":
        order.ebay_report_error = reason
        db.commit()


def ship_printed_order(order_id, db: Session | None = None) -> str:
    """Returns what happened: shipped, skipped:<why> or failed:<why>. Never raises."""
    own = db is None
    db = db or SessionLocal()
    try:
        order = db.get(Order, order_id)
        if not order or order.status in ("shipped", "canceled"):
            return "skipped:order not open"
        if not order.ebay_account_id or not order.external_order_ref:
            return "skipped:not an eBay order"
        purchase = (db.query(InternetmarkePurchase)
                    .filter(InternetmarkePurchase.order_id == order.id, InternetmarkePurchase.status == "BOUGHT",
                            InternetmarkePurchase.replacement_id.is_(None))
                    .order_by(InternetmarkePurchase.created_at.desc()).first())
        if not purchase:
            return "skipped:no stamp"
        account = db.get(EbayAccount, order.ebay_account_id)
        if account is not None and account.status != "CONNECTED":
            # The seller connected the same eBay user again: use that connection.
            account = (db.query(EbayAccount)
                       .filter(EbayAccount.tenant_id == order.tenant_id, EbayAccount.status == "CONNECTED",
                               EbayAccount.ebay_user_id == account.ebay_user_id)
                       .first()) or account
        if not account:
            _remember(db, order_id, RECONNECT)
            return "skipped:no eBay account"
        im = db.query(InternetmarkeAccount).filter(InternetmarkeAccount.tenant_id == order.tenant_id).first()
        # A real tracking number is always sent; the stamp number only if the seller wants it.
        number = purchase.track_id or (purchase.voucher_id if im is None or im.send_stamp_number else None)
        if purchase.reassigned_at is not None or purchase.previous_order_id is not None:
            number = None  # a kept stamp: its number belongs to the order it was first bought for
        try:
            try:
                ebay_order_service.mark_order_shipped(account, order, number or "", CARRIER if number else "", db)
            except Exception as exc:  # noqa: BLE001
                if not (number and _number_already_used(exc)):
                    raise
                db.rollback()
                log.info("eBay already knows the number of order %s's stamp - reported without it", order_id)
                ebay_order_service.mark_order_shipped(account, order, "", "", db)
        except Exception as exc:  # noqa: BLE001 - the print is done; the seller can still report manually
            db.rollback()
            log.warning("eBay shipping report for order %s failed: %s", order_id, exc)
            _remember(db, order_id, seller_reason(exc))
            return f"failed:{exc}"
        try:
            fulfilled = _ebay_says_fulfilled(account, order, db)
        except Exception:  # noqa: BLE001
            log.warning("could not re-check order %s at eBay", order_id, exc_info=True)
            fulfilled = False
        if not fulfilled:
            order.status = "printed"
            order.ebay_report_error = NOT_FULFILLED
            db.commit()
            log.warning("eBay accepted the report for order %s but does not show it as fulfilled", order_id)
            return "failed:eBay shows the order as not shipped"
        return "shipped"
    finally:
        if own:
            db.close()
