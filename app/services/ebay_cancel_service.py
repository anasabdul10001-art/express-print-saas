"""
Cancelling an eBay order from NettoDesk.

Two ways, chosen by what eBay allows for the order:
- "cancel": eBay's own order cancellation (Post-Order API, POST /post-order/v2/cancellation).
  eBay refunds the buyer in full by itself. Only possible while the order is not marked as shipped.
- "refund": the order is already marked as shipped at eBay (NettoDesk reports a printed stamp to eBay
  at once), so eBay refuses a cancellation (failure reason SHIPPED_ORDER). The buyer then gets the
  whole amount back instead (Fulfillment API issueRefund).

A shipped order can also get a part of the money back without a return (refund_state, pay_back).

All these calls move money, so eBay wants a digital signature for EU/UK sellers. eBay's own check
(check_eligibility) is read-only and comes first: nothing is changed when eBay says no.
"""

import json
from datetime import timezone
from decimal import Decimal

import httpx
from sqlalchemy.orm import Session

from app.models.ebay_account import EbayAccount
from app.models.order import Order
from app.services import ebay_oauth_service, ebay_signing_service

API = {"SANDBOX": "https://api.sandbox.ebay.com", "PRODUCTION": "https://api.ebay.com"}
MARKETPLACE = "EBAY_DE"

# The seller's choice -> (cancellation reason, refund reason). Cancelling because the item is out of
# stock (or cannot be sent) is the seller's fault: eBay records a transaction defect for it.
REASONS = {
    "buyer_asked": ("BUYER_ASKED_CANCEL", "BUYER_CANCEL"),
    "address": ("ADDRESS_ISSUES", "OTHER"),
    "out_of_stock": ("OUT_OF_STOCK_OR_CANNOT_FULFILL", "SELLER_OUT_OF_STOCK"),
}
REFUND_COMMENT = {
    "buyer_asked": "Stornierung auf Wunsch des Käufers",
    "address": "Stornierung wegen Problem mit der Lieferadresse",
    "out_of_stock": "Stornierung: Artikel nicht lieferbar",
}

# eBay's failure reasons (EligibilityFailureReasonEnum) in words the seller understands.
FAILURES = {
    "CANCEL_WINDOW_ELAPSED": "Die Frist für eine Stornierung ist abgelaufen.",
    "CANCELLATION_EXIST": "Für diese Bestellung läuft schon eine Stornierung.",
    "CASE_EXIST": "Zu dieser Bestellung gibt es einen offenen Fall oder eine Anfrage.",
    "RETURN_EXIST": "Zu dieser Bestellung gibt es eine Rückgabe.",
    "CHARGEBACK_OPENED": "Der Käufer hat die Zahlung zurückgebucht.",
    "FULL_REFUNDED_ORDER": "Die Bestellung ist schon voll erstattet.",
    "FULL_REFUNDED_LINEITEM": "Ein Artikel der Bestellung ist schon voll erstattet.",
    "PARTIAL_REFUNDED_ORDER": "Die Bestellung ist schon teilweise erstattet.",
    "PAYMENT_PENDING": "Die Zahlung des Käufers ist noch nicht abgeschlossen.",
    "CROSS_SITE_ORDER": "Diese Bestellung kam über eine andere eBay-Seite und lässt sich hier nicht stornieren.",
    "INTERNAL_SYSTEM_ERROR": "eBay hat gerade ein internes Problem. Bitte später erneut versuchen.",
}
SHIPPED = "SHIPPED_ORDER"


class CancelError(Exception):
    """eBay refused or could not be reached; the text is for the seller."""


def account_for(db: Session, order: Order) -> EbayAccount | None:
    """The connected eBay account of the order (or a new connection of the same eBay user)."""
    account = db.get(EbayAccount, order.ebay_account_id) if order.ebay_account_id else None
    if account is not None and account.status != "CONNECTED":
        account = (db.query(EbayAccount)
                   .filter(EbayAccount.tenant_id == order.tenant_id, EbayAccount.status == "CONNECTED",
                           EbayAccount.ebay_user_id == account.ebay_user_id)
                   .first())
    return account if account is not None and account.status == "CONNECTED" else None


def _post_order_headers(token: str) -> dict:
    return {"Authorization": f"IAF {token}", "Content-Type": "application/json", "Accept": "application/json",
            "X-EBAY-C-MARKETPLACE-ID": MARKETPLACE}


def _json(resp) -> dict:
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _ebay_message(data: dict) -> str:
    for key in ("errors", "warnings", "error"):
        for item in data.get(key) or []:
            if isinstance(item, dict) and (item.get("longMessage") or item.get("message")):
                return item.get("longMessage") or item.get("message")
    return ""


def failure_text(reasons: list[str]) -> str:
    known = [FAILURES[r] for r in reasons if r in FAILURES]
    if known:
        return " ".join(known)
    return "eBay lässt diese Bestellung nicht stornieren" + (f" ({', '.join(reasons)})." if reasons else ".")


def check(account: EbayAccount, order: Order, db: Session) -> dict:
    """Asks eBay (read-only) which way works: {"way": "cancel"|"refund"|None, "reasons": [...], "problem": str|None}."""
    token = ebay_oauth_service.get_valid_access_token(account, db)
    try:
        resp = httpx.post(f"{API[account.environment]}/post-order/v2/cancellation/check_eligibility",
                          headers=_post_order_headers(token), json={"legacyOrderId": order.external_order_ref},
                          timeout=20.0)
    except httpx.HTTPError:
        raise CancelError("eBay ist gerade nicht erreichbar. Bitte später erneut versuchen.")
    data = _json(resp)
    if resp.status_code != 200:
        raise CancelError(f"eBay-Prüfung fehlgeschlagen ({resp.status_code}). {_ebay_message(data)}".strip())
    reasons = [str(r) for r in data.get("failureReason") or []]
    for item in data.get("itemEligibilityResult") or []:
        reasons += [str(r) for r in item.get("failureReason") or [] if str(r) not in reasons]
    if data.get("eligible"):
        return {"way": "cancel", "reasons": [], "problem": None}
    if SHIPPED in reasons and set(reasons) <= {SHIPPED, "ITEM_LEVEL_ELIGIBILITY_FAILURE"}:
        return {"way": "refund", "reasons": reasons, "problem": None}
    return {"way": None, "reasons": reasons, "problem": failure_text(reasons)}


def _signed_post(account: EbayAccount, db: Session, url: str, headers: dict, payload: dict):
    body = json.dumps(payload).encode()
    try:
        signed = ebay_signing_service.signed_headers(account, db, "POST", url, body=body)
    except ebay_signing_service.SigningError as exc:
        raise CancelError(str(exc))
    try:
        return httpx.post(url, headers={**headers, **signed}, content=body, timeout=30.0)
    except httpx.HTTPError:
        raise CancelError("eBay ist gerade nicht erreichbar. Bitte in Seller Hub prüfen, ob es geklappt hat.")


def cancel(account: EbayAccount, order: Order, reason: str, db: Session) -> dict:
    """Cancels (or, if already marked as shipped, fully refunds) the order at eBay.
    Returns {"way": "cancel"|"refund", "ebay_id": ...}. Raises CancelError when eBay says no."""
    if reason not in REASONS:
        raise CancelError("Bitte einen Grund wählen.")
    way = check(account, order, db)
    if way["way"] is None:
        raise CancelError(way["problem"])
    token = ebay_oauth_service.get_valid_access_token(account, db)
    base = API[account.environment]
    if way["way"] == "cancel":
        payload = {"legacyOrderId": order.external_order_ref, "cancelReason": REASONS[reason][0], "buyerPaid": True}
        if order.ordered_at:
            payload["buyerPaidDate"] = {"value": order.ordered_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")}
        resp = _signed_post(account, db, f"{base}/post-order/v2/cancellation", _post_order_headers(token), payload)
        data = _json(resp)
        if resp.status_code not in (200, 201) or not data.get("cancelId"):
            reasons = [str(r) for r in (data.get("orderEligibilityResult") or {}).get("failureReason") or []]
            detail = failure_text(reasons) if reasons else _ebay_message(data)
            raise CancelError(f"eBay hat die Stornierung abgelehnt ({resp.status_code}). {detail}".strip())
        return {"way": "cancel", "ebay_id": str(data["cancelId"])}

    total = order.ebay_buyer_total
    if total is None or Decimal(total) <= 0:
        raise CancelError("Der bezahlte Betrag ist noch nicht bekannt. Bitte zuerst Bestellungen synchronisieren.")
    payload = {
        "reasonForRefund": REASONS[reason][1],
        "comment": REFUND_COMMENT[reason],
        "orderLevelRefundAmount": {"value": f"{Decimal(total):.2f}", "currency": "EUR"},
    }
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
               "X-EBAY-C-MARKETPLACE-ID": MARKETPLACE}
    resp = _signed_post(account, db, f"{base}/sell/fulfillment/v1/order/{order.external_order_ref}/issue_refund",
                        headers, payload)
    data = _json(resp)
    if resp.status_code != 200 or data.get("refundStatus") == "FAILED" or not data.get("refundId"):
        raise CancelError(f"eBay hat die Erstattung abgelehnt ({resp.status_code}). {_ebay_message(data)}".strip())
    return {"way": "refund", "ebay_id": str(data["refundId"])}


def refund_state(account: EbayAccount, order: Order, db: Session) -> dict:
    """What eBay says about the order's money right now (read-only): {"paid", "refunded", "refunds"}."""
    token = ebay_oauth_service.get_valid_access_token(account, db)
    try:
        resp = httpx.get(f"{API[account.environment]}/sell/fulfillment/v1/order/{order.external_order_ref}",
                         headers={"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": MARKETPLACE}, timeout=20.0)
    except httpx.HTTPError:
        raise CancelError("eBay ist gerade nicht erreichbar. Bitte später erneut versuchen.")
    data = _json(resp)
    if resp.status_code != 200:
        raise CancelError(f"eBay zeigt die Bestellung gerade nicht ({resp.status_code}). {_ebay_message(data)}".strip())
    total = (data.get("pricingSummary") or {}).get("total") or {}
    if not total.get("value") or total.get("currency", "EUR") != "EUR":
        raise CancelError("eBay nennt für diese Bestellung keinen Betrag in Euro. Bitte direkt bei eBay erstatten.")
    paid, refunds = Decimal(str(total["value"])), (data.get("paymentSummary") or {}).get("refunds") or []
    # eBay's own figure leaves out the fees it gave back, so the larger one counts
    refunded = max(sum((Decimal(str((r.get("amount") or {}).get("value") or 0)) for r in refunds), Decimal("0")),
                   Decimal(order.refund_amount or 0))
    if data.get("orderPaymentStatus") == "FULLY_REFUNDED":
        refunded = paid
    return {"paid": paid, "refunded": refunded, "refunds": len(refunds)}


def prepare(account: EbayAccount, db: Session) -> None:
    """Everything that may commit (a renewed token, a new signing key), before the order row is locked."""
    ebay_oauth_service.get_valid_access_token(account, db)
    try:
        ebay_signing_service.ensure_signing_key(account, db)
    except ebay_signing_service.SigningError as exc:
        raise CancelError(str(exc))


def pay_back(account: EbayAccount, order: Order, amount: Decimal, seen: tuple[Decimal, int], comment: str,
             db: Session) -> Decimal:
    """Pays `amount` back to the buyer and returns what they got back in total. `seen`: the money and the number
    of refunds the seller was shown; another one since then (a second click, a lost answer) stops this one."""
    state = refund_state(account, order, db)
    if (state["refunded"], state["refunds"]) != seen:
        raise CancelError("Inzwischen gibt es bei eBay eine weitere Erstattung. Bitte die Seite neu laden und prüfen.")
    if amount > state["paid"] - state["refunded"]:
        raise CancelError("Der Betrag ist höher als das, was der Käufer noch zurückbekommen kann.")
    token = ebay_oauth_service.get_valid_access_token(account, db)
    payload = {"reasonForRefund": "OTHER", "orderLevelRefundAmount": {"value": f"{amount:.2f}", "currency": "EUR"}}
    if comment:
        payload["comment"] = comment
    resp = _signed_post(account, db, f"{API[account.environment]}/sell/fulfillment/v1/order/{order.external_order_ref}/issue_refund",
                        {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                         "X-EBAY-C-MARKETPLACE-ID": MARKETPLACE}, payload)
    data = _json(resp)
    if resp.status_code >= 500:
        raise CancelError("eBay hat nicht richtig geantwortet. Bitte in Seller Hub prüfen, ob es geklappt hat.")
    if resp.status_code != 200 or data.get("refundStatus") == "FAILED" or not data.get("refundId"):
        raise CancelError(f"eBay hat die Erstattung abgelehnt ({resp.status_code}). {_ebay_message(data)}".strip())
    return state["refunded"] + amount
