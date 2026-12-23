"""
eBay returns (Post-Order API v2): what is open, until when the seller has to answer, and the answers
NettoDesk can give itself - accept the return (also with a return number), decline it, offer a part of
the money, confirm that the goods arrived, pay the money back, ask eBay to step in. Only return labels
are left to eBay's own page.

Only options that eBay offers for the return right now are shown, and they are read again from eBay
right before anything is sent. A refund starts from the amount eBay itself calculated; the seller has
seen and confirmed it, and can only pay less where eBay names a lower minimum. Answering the request
and refunding need a digital signature for EU/UK sellers.
"""

import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import httpx
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models.ebay_account import EbayAccount
from app.models.ebay_return import EbayReturn
from app.models.order import Order
from app.models.replacement import ReplacementShipment
from app.services import ebay_oauth_service, ebay_signing_service

log = logging.getLogger("ebay_returns")

API = {"SANDBOX": "https://api.sandbox.ebay.com", "PRODUCTION": "https://api.ebay.com"}
MARKETPLACE = "EBAY_DE"
DAYS = 90                  # eBay's search window
CHECK_EVERY_SECONDS = 1800  # background check per account, for the bell
CLOSED = "CLOSED"

# what the seller can do here -> eBay's option that has to be on offer
ACTIONS = {"approve": "SELLER_APPROVE_REQUEST", "rma": "SELLER_PROVIDE_RMA", "received": "SELLER_MARK_AS_RECEIVED",
           "refund": "SELLER_ISSUE_REFUND", "partial": "SELLER_OFFER_PARTIAL_REFUND",
           "decline": "SELLER_DECLINE_REQUEST", "escalate": "SELLER_ESCALATE"}
# why the seller asks eBay to step in (EscalateReasonEnum, the values meant for sellers)
ESCALATE_REASONS = {
    "BUYER_RETURNED_WRONG_ITEM": "Falscher Artikel zurückgekommen", "RECEIVED_EMPTY_BOX": "Leeres Paket zurückgekommen",
    "ITEM_RECEIVED_IN_DIFFERENT_CONDITION": "Artikel in anderem Zustand zurückgekommen",
    "RECEIVED_DAMAGED_ITEM": "Artikel auf dem Rückweg beschädigt", "ITEM_NOT_RECEIVED": "Rücksendung nicht angekommen",
    "RESOLVED_WITH_BUYER": "Mit dem Käufer schon geklärt", "OTHER": "Anderer Grund",
}

REASONS = {
    "ARRIVED_DAMAGED": "Beschädigt angekommen", "ARRIVED_LATE": "Zu spät angekommen", "DEFECTIVE_ITEM": "Defekt",
    "DIFFERENT_FROM_LISTING": "Anders als beschrieben", "NOT_AS_DESCRIBED": "Anders als beschrieben",
    "DOES_NOT_FIT": "Passt nicht", "WRONG_SIZE": "Falsche Größe", "EXPIRED_ITEM": "Abgelaufen",
    "FAKE_OR_COUNTERFEIT": "Fälschung", "FOUND_BETTER_PRICE": "Günstiger gefunden", "MISSING_PARTS": "Teile fehlen",
    "NO_LONGER_NEED_ITEM": "Wird nicht mehr gebraucht", "NO_REASON": "Ohne Grund",
    "ORDERED_ACCIDENTALLY": "Aus Versehen bestellt", "ORDERED_DIFFERENT_ITEM": "Anderen Artikel bestellt",
    "ORDERED_WRONG_ITEM": "Falschen Artikel bestellt", "RETURNING_GIFT": "Geschenk zurückgegeben",
    "WITHDRAW_FROM_PURCHASE_CONTRACT": "Widerruf",
}
STATUSES = {
    "RETURN_REQUESTED": "Rückgabe angefragt", "RETURN_REQUESTED_TIMEOUT": "Rückgabe angefragt, Frist abgelaufen",
    "READY_FOR_SHIPPING": "Angenommen, Käufer muss noch abschicken", "WAITING_FOR_RMA": "Wartet auf deine Rücksendenummer",
    "RETURN_LABEL_REQUESTED": "Rücksendeetikett angefragt", "WAITING_FOR_RETURN_LABEL": "Wartet auf das Rücksendeetikett",
    "ITEM_SHIPPED": "Ware ist auf dem Rückweg", "ITEM_DELIVERED": "Ware ist zurück", "ESCALATED": "eBay ist eingeschaltet",
    "RETURN_REJECTED": "Abgelehnt", "PARTIAL_REFUND_REQUESTED": "Teilerstattung angeboten",
    "PARTIAL_REFUND_DECLINED": "Teilerstattung abgelehnt", "PARTIAL_REFUND_INITIATED": "Teilerstattung läuft",
    "PARTIAL_REFUND_FAILED": "Teilerstattung fehlgeschlagen",
    "LESS_THAN_A_FULL_REFUND_ISSUED": "Teilweise erstattet", CLOSED: "Abgeschlossen",
}
DUE = {
    "SELLER_APPROVE_REQUEST": "Anfrage beantworten", "SELLER_ISSUE_REFUND": "Geld erstatten",
    "SELLER_MARK_AS_RECEIVED": "Ankunft bestätigen", "SELLER_PROVIDE_RMA": "Rücksendenummer angeben",
    "SELLER_PROVIDE_LABEL": "Rücksendeetikett schicken", "SELLER_RETRY_REFUND": "Erstattung wiederholen",
}
UNSIGNED = ("received", "escalate")  # eBay asks for a digital signature on everything else
FEES = {"PURCHASE_PRICE": "Kaufpreis", "ORIGINAL_SHIPPING": "Versandkosten", "RETURN_SHIPPING": "Rücksendekosten"}


class ReturnError(Exception):
    """eBay refused or could not be reached; the text is for the seller."""


class AmountChanged(ReturnError):
    """eBay now wants another amount than the one the seller confirmed."""


# ---- reading ----

def _headers(token: str) -> dict:
    return {"Authorization": f"IAF {token}", "Content-Type": "application/json", "Accept": "application/json",
            "X-EBAY-C-MARKETPLACE-ID": MARKETPLACE}


def _json(resp) -> dict:
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _message(data: dict) -> str:
    for key in ("errors", "error", "warnings"):
        for item in data.get(key) or []:
            if isinstance(item, dict) and (item.get("longMessage") or item.get("message")):
                return str(item.get("longMessage") or item.get("message"))[:300]
    return ""


def _get(account: EbayAccount, token: str, path: str, params: dict) -> dict:
    try:
        resp = httpx.get(f"{API[account.environment]}/post-order/v2/return/{path}", headers=_headers(token),
                         params=params, timeout=20.0)
    except httpx.HTTPError:
        raise ReturnError("eBay ist gerade nicht erreichbar. Bitte später erneut versuchen.")
    data = _json(resp)
    if resp.status_code != 200:
        raise ReturnError(f"eBay zeigt die Rückgaben gerade nicht ({resp.status_code}). {_message(data)}".strip())
    return data


def _when(value) -> datetime | None:
    text = (value or {}).get("value") if isinstance(value, dict) else None
    try:
        found = datetime.fromisoformat(str(text).replace("Z", "+00:00")) if text else None
    except ValueError:
        return None
    return found.replace(tzinfo=timezone.utc) if found and found.tzinfo is None else found


def _amount(value) -> tuple[Decimal, str] | None:
    """eBay sends amounts as JSON numbers."""
    try:
        return (Decimal(str(value["value"])).quantize(Decimal("0.01")), str(value.get("currency") or "EUR"))
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return None


def _money(value) -> str | None:
    found = _amount(value)
    return str(found[0]) if found else None


def _options(member: dict) -> set[str]:
    return {str(o.get("actionType")) for o in member.get("sellerAvailableOptions") or [] if isinstance(o, dict)}


def _is_open(member: dict) -> bool:
    return CLOSED not in (member.get("state"), member.get("status"))


def _needs_rma(member: dict) -> bool:
    policy = member.get("returnPolicy") or {}  # eBay's table says rmaRequired, its sample rmarequired
    return bool(policy.get("rmaRequired") or policy.get("rmarequired"))


def _actions(member: dict) -> list[str]:
    if not _is_open(member):
        return []
    offered, needs_rma = _options(member), _needs_rma(member)
    found = [name for name, option in ACTIONS.items()
             if option in offered and not (name == "approve" and needs_rma)]
    if needs_rma and ACTIONS["approve"] in offered and "rma" not in found:
        found.insert(0, "rma")  # accepted together with the return number
    return found


def _search(account: EbayAccount, token: str) -> list[dict]:
    now = datetime.now(timezone.utc)
    stamp = "%Y-%m-%dT%H:%M:%S.000Z"
    # role: the seller's own purchases are returns too, but not these
    data = _get(account, token, "search", {
        "role": "SELLER", "limit": 200, "sort": "-FILING_DATE",
        "creation_date_range_from": (now - timedelta(days=DAYS)).strftime(stamp),
        "creation_date_range_to": now.strftime(stamp)})
    return [m for m in data.get("members") or [] if isinstance(m, dict) and m.get("returnId")]


def _one(account: EbayAccount, token: str, return_id: str) -> dict:
    data = _get(account, token, "search", {"return_id": return_id})
    for member in data.get("members") or []:
        if str(member.get("returnId")) == return_id:
            return member
    raise ReturnError("eBay findet diese Rückgabe nicht mehr.")


def _orders(db: Session, tenant_id, refs: list[str]) -> dict[str, Order]:
    if not refs:
        return {}
    return {o.external_order_ref: o for o in db.query(Order).filter(
        Order.tenant_id == tenant_id, Order.external_order_ref.in_(refs)).all()}


def _remember(db: Session, account: EbayAccount, members: list[dict], orders: dict[str, Order]) -> None:
    """Keeps exactly the open returns of this account, for the bell and for act()."""
    open_ids = []
    for member in members:
        if not _is_open(member):
            continue
        due = member.get("sellerResponseDue") or {}
        order = orders.get(str(member.get("orderId") or ""))
        values = {"order_id": order.id if order else None, "activity_due": (due.get("activityDue") or None),
                  "respond_by": _when(due.get("respondByDate")), "updated_at": datetime.now(timezone.utc)}
        open_ids.append(str(member["returnId"]))
        db.execute(insert(EbayReturn)
                   .values(id=uuid.uuid4(), tenant_id=account.tenant_id, ebay_account_id=account.id,
                           return_id=str(member["returnId"]), **values)
                   .on_conflict_do_update(constraint="uq_ebay_returns_return", set_=values))
    db.query(EbayReturn).filter(EbayReturn.ebay_account_id == account.id,
                                EbayReturn.return_id.notin_(open_ids)).delete(synchronize_session=False)
    db.commit()


def fetch(account: EbayAccount, db: Session) -> list[dict]:
    """The account's returns of the last 90 days for the page: open ones first, the most urgent on top."""
    token = ebay_oauth_service.get_valid_access_token(account, db)
    members = _search(account, token)
    orders = _orders(db, account.tenant_id, [str(m["orderId"]) for m in members if m.get("orderId")])
    _remember(db, account, members, orders)
    sent = {r for (r,) in db.query(EbayReturn.return_id).filter(
        EbayReturn.ebay_account_id == account.id, EbayReturn.refund_sent_at.isnot(None))}
    # Replacement shipments recorded in NettoDesk for these orders, so the page can
    # show "Ersatzartikel geschickt" as its own section (eBay knows nothing of them).
    replacements: dict = {}
    if orders:
        for shipment in db.query(ReplacementShipment).filter(
                ReplacementShipment.tenant_id == account.tenant_id,
                ReplacementShipment.order_id.in_([o.id for o in orders.values()]),
        ).order_by(ReplacementShipment.created_at).all():
            replacements.setdefault(shipment.order_id, []).append(shipment)
    out = []
    for member in members:
        created = member.get("creationInfo") or {}
        item = created.get("item") or {}
        due = member.get("sellerResponseDue") or {}
        refund = member.get("sellerTotalRefund") or {}
        order = orders.get(str(member.get("orderId") or ""))
        return_id, status = str(member["returnId"]), member.get("status") or member.get("state")
        respond_by, filed = _when(due.get("respondByDate")), _when(created.get("creationDate"))
        quantity = item.get("returnQuantity")
        is_open = _is_open(member)
        waiting = is_open and return_id not in sent  # after the refund only eBay has something to do
        refunded = _money(refund.get("actualRefundAmount"))
        out.append({
            "id": return_id, "account_id": str(account.id), "open": is_open,
            "status": STATUSES.get(status, status), "status_code": status, "buyer": member.get("buyerLoginName"),
            "reason": REASONS.get(created.get("reason"), created.get("reason")),
            "comment": (created.get("comments") or {}).get("content"),
            "date": filed.isoformat() if filed else None, "item_id": item.get("itemId"), "quantity": quantity,
            "title": order.items[0].product.title if order and len(order.items) == 1 and order.items[0].product else None,
            # product thumbnail for the eBay-like row, when NettoDesk knows the product
            "image": next((i.product.image_url for i in order.items if i.product and i.product.image_url), None) if order else None,
            "order_ref": member.get("orderId"), "order_id": str(order.id) if order else None,
            "order_items": [{"id": str(i.id), "title": i.product.title if i.product else "Artikel",
                             "quantity": i.quantity} for i in order.items] if order else [],
            "due": DUE.get(due.get("activityDue")) if waiting else None,
            "respond_by": respond_by.isoformat() if respond_by and waiting else None,
            "estimated": _money(refund.get("estimatedRefundAmount")), "refunded": refunded,
            "refund_sent": return_id in sent, "rma": is_open and _needs_rma(member),
            "actions": [a for a in _actions(member) if not (a in ("refund", "partial") and return_id in sent)],
            # the whole order may be back: one click puts its pieces on the shelf again
            "restockable": bool((refunded or status == "ITEM_DELIVERED") and order and not order.item_returned_to_stock and order.status != "canceled"
                                and quantity == sum(i.quantity for i in order.items)),
            "restocked": bool(order and order.item_returned_to_stock),
            "replacement_sent": bool(order and replacements.get(order.id)),
            "replacement_count": len(replacements.get(order.id, [])) if order else 0,
            "replacement_date": (replacements[order.id][-1].created_at.isoformat()
                                 if order and replacements.get(order.id)
                                 and replacements[order.id][-1].created_at else None),
        })
    out.sort(key=lambda r: r["date"] or "", reverse=True)
    out.sort(key=lambda r: (r["respond_by"] or "9998") if r["open"] else "9999")  # stable: closed ones stay by date
    return out


# ---- answering ----

def _refund_detail(account: EbayAccount, token: str, return_id: str) -> tuple[list[dict], Decimal, Decimal, str]:
    """eBay's own calculation: (itemized refund, total, least possible total, currency)."""
    detail = _get(account, token, return_id, {"fieldgroups": "FULL"}).get("detail") or {}
    estimate = (detail.get("refundInfo") or {}).get("estimatedRefundDetail") or {}
    items, currencies, total, saving = [], set(), Decimal("0"), Decimal("0")
    for part in estimate.get("itemizedRefundDetails") or []:
        found = _amount(part.get("estimatedAmount"))
        if not found or not part.get("refundFeeType"):
            raise ReturnError("eBay nennt den Betrag nicht vollständig. Bitte direkt bei eBay erstatten.")
        if found[0] <= 0:
            continue
        items.append({"refundFeeType": part["refundFeeType"], "refundAmount": {"value": float(found[0]), "currency": found[1]}})
        currencies.add(found[1])
        total += found[0]
        least = _amount(part.get("minAmount"))
        if part["refundFeeType"] == "PURCHASE_PRICE" and least and 0 < least[0] < found[0]:
            saving += found[0] - least[0]  # only the price of the goods can be reduced, never the postage
    if not items or len(currencies) != 1:
        raise ReturnError("eBay nennt für diese Rückgabe keinen Betrag. Bitte direkt bei eBay erstatten.")
    return items, total, total - saving, currencies.pop()


def _reduced(items: list[dict], less: Decimal) -> list[dict]:
    """The itemized refund with `less` taken off the price of the goods."""
    out = []
    for item in items:
        value = Decimal(str(item["refundAmount"]["value"]))
        if item["refundFeeType"] == "PURCHASE_PRICE" and less > 0:
            cut = min(less, value)
            less, value = less - cut, value - cut
        if value > 0:
            out.append({**item, "refundAmount": {**item["refundAmount"], "value": float(value)}})
    return out


def refund_preview(account: EbayAccount, return_id: str, db: Session) -> dict:
    """What "refund" would pay back. Only reads."""
    items, total, least, currency = _refund_detail(account, ebay_oauth_service.get_valid_access_token(account, db), return_id)
    return {"total": str(total), "min": str(least), "currency": currency,
            "items": [{"label": FEES.get(i["refundFeeType"], i["refundFeeType"]),
                       "amount": f"{Decimal(str(i['refundAmount']['value'])):.2f}"} for i in items]}


def _post(account: EbayAccount, db: Session, token: str, path: str, payload: dict, signed: bool) -> tuple[bool, dict]:
    """(certain, answer): certain is False when nobody knows whether eBay carried it out."""
    url = f"{API[account.environment]}/post-order/v2/return/{path}"
    body, headers = json.dumps(payload).encode(), _headers(token)
    if signed:
        try:
            headers.update(ebay_signing_service.signed_headers(account, db, "POST", url, body=body))
        except ebay_signing_service.SigningError as exc:
            raise ReturnError(str(exc))
    try:
        resp = httpx.post(url, headers=headers, content=body, timeout=30.0)
    except httpx.ConnectError:
        raise ReturnError("eBay ist gerade nicht erreichbar. Bitte später erneut versuchen.")
    except httpx.HTTPError:
        return False, {}
    data = _json(resp)
    if resp.status_code >= 500:
        return False, data
    if resp.status_code not in (200, 201, 204):
        raise ReturnError(f"eBay hat das abgelehnt ({resp.status_code}). {_message(data)}".strip())
    return True, data


def act(account: EbayAccount, return_id: str, action: str, amount: Decimal | None, db: Session, *,
        total_seen: Decimal | None = None, text: str = "", reason: str | None = None) -> str:
    """Carries out one of ACTIONS and returns the text for the seller. `total_seen`: eBay's full amount
    as the seller saw it, when `amount` is only a part of it. `text`: the note to the buyer, or the return number."""
    # First what may commit (a renewed token, a new signing key): a commit gives the row lock back.
    token = ebay_oauth_service.get_valid_access_token(account, db)
    if action not in UNSIGNED:
        try:
            ebay_signing_service.ensure_signing_key(account, db)
        except ebay_signing_service.SigningError as exc:
            raise ReturnError(str(exc))
    # The lock makes a second click wait until the first one is through.
    row = (db.query(EbayReturn).filter(EbayReturn.ebay_account_id == account.id, EbayReturn.return_id == return_id)
           .with_for_update().populate_existing().first())
    if row is None:
        raise ReturnError("Diese Rückgabe ist nicht mehr offen. Bitte die Seite neu laden.")
    if action in ("refund", "partial") and row.refund_sent_at is not None:
        raise ReturnError("Die Erstattung wurde schon an eBay geschickt. Bitte bei eBay prüfen.")
    member = _one(account, token, return_id)
    if action not in _actions(member):
        raise ReturnError("eBay bietet das für diese Rückgabe gerade nicht an. Bitte die Seite neu laden.")

    note = {"comments": {"content": text}} if text and action != "rma" else {}
    if action in ("refund", "partial"):
        items, total, least, currency = _refund_detail(account, token, return_id)
        if amount is None or (total_seen or amount) != total:
            raise AmountChanged(f"eBay nennt jetzt einen anderen Betrag: {_text(total, currency)}. "
                                "Bitte noch einmal prüfen.")
    if action == "approve":
        certain, _ = _post(account, db, token, f"{return_id}/decide", {"decision": "APPROVE"}, signed=True)
        done = "Rückgabe angenommen. Der Käufer kann die Ware jetzt zurückschicken."
    elif action == "rma":
        if not text:
            raise ReturnError("Bitte die Rücksendenummer eingeben.")
        asked = ACTIONS["approve"] in _options(member)  # the request itself is still unanswered
        certain, _ = _post(account, db, token, f"{return_id}/decide",
                           {"decision": "APPROVE" if asked else "PROVIDE_RMA", "RMANumber": text}, signed=True)
        done = "Rücksendenummer an eBay geschickt." + (" Die Rückgabe ist angenommen." if asked else "")
    elif action == "decline":
        if not text:
            raise ReturnError("Bitte dem Käufer einen Grund nennen.")
        certain, _ = _post(account, db, token, f"{return_id}/decide", {"decision": "DECLINE", **note}, signed=True)
        done = "Rückgabe abgelehnt."
    elif action == "partial":
        if amount >= total:
            raise ReturnError("Eine Teilerstattung muss kleiner sein als der volle Betrag.")
        certain, _ = _post(account, db, token, f"{return_id}/decide", {
            "decision": "OFFER_PARTIAL_REFUND", "partialRefundAmount": {"value": float(amount), "currency": currency},
            **note}, signed=True)
        done = f"Teilerstattung über {_text(amount, currency)} angeboten. Der Käufer muss noch zustimmen."
    elif action == "escalate":
        certain, _ = _post(account, db, token, f"{return_id}/escalate", {"reason": reason or "OTHER", **note}, signed=False)
        done = "eBay ist eingeschaltet und prüft die Rückgabe."
    elif action == "received":
        certain, _ = _post(account, db, token, f"{return_id}/mark_as_received", {}, signed=False)
        done = "Ankunft bei eBay bestätigt."
    else:
        if not least <= amount <= total:
            raise ReturnError(f"eBay erlaubt hier nur einen Betrag von {_text(least, currency)} bis {_text(total, currency)}.")
        certain, data = _post(account, db, token, f"{return_id}/issue_refund", {"refundDetail": {
            "itemizedRefundDetail": _reduced(items, total - amount),
            "totalAmount": {"value": float(amount), "currency": currency}}, **note}, signed=True)
        if data.get("refundStatus") == "FAILED":
            raise ReturnError("eBay konnte die Erstattung nicht ausführen. Bitte direkt bei eBay prüfen.")
        row.refund_sent_at = datetime.now(timezone.utc)  # also when the answer got lost: rather ask than pay twice
        done = f"Erstattung über {_text(amount, currency)} an eBay geschickt."
    db.commit()
    if not certain:
        raise ReturnError("eBay hat nicht geantwortet. Bitte bei eBay prüfen, ob es geklappt hat.")
    return done


def _text(amount: Decimal, currency: str) -> str:
    return f"{amount:.2f} ".replace(".", ",") + ("€" if currency == "EUR" else currency)


# ---- background: the bell should know about returns without the page being opened ----

_checked: dict[str, float] = {}


def run_due(db: Session) -> None:
    for account in db.query(EbayAccount).filter(EbayAccount.status == "CONNECTED").all():
        key, now = str(account.id), time.monotonic()
        if key in _checked and now - _checked[key] < CHECK_EVERY_SECONDS:
            continue
        _checked[key] = now
        try:
            members = _search(account, ebay_oauth_service.get_valid_access_token(account, db))
            _remember(db, account, members,
                      _orders(db, account.tenant_id, [str(m["orderId"]) for m in members if m.get("orderId")]))
        except Exception as exc:  # noqa: BLE001 - one broken account must not stop the others
            db.rollback()
            log.warning("returns check failed for %s: %s", key, exc)
