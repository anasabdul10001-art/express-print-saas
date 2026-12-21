"""
"Item not received" inquiries at eBay (Post-Order API v2): their status and until when the seller has
to answer. Only reads; the answer is given at eBay. An inquiry that the buyer escalated becomes a case
and is no longer in eBay's list.

eBay switches this interface off on 30 June 2027 (successor: Order Inquiry API).
"""

import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models.ebay_account import EbayAccount
from app.models.ebay_inquiry import EbayInquiry
from app.models.order import Order
from app.services import ebay_oauth_service
from app.services.ebay_return_service import API, CHECK_EVERY_SECONDS, DAYS, _headers, _json, _message, _money, _when

log = logging.getLogger("ebay_inquiries")

STATUSES = {
    "OPEN": "Offen", "PENDING": "Wird bei eBay bearbeitet", "WAITING_SELLER_RESPONSE": "Wartet auf deine Antwort",
    "WAITING_BUYER_RESPONSE": "Wartet auf den Käufer", "CLOSED": "Abgeschlossen",
    "CLOSED_WITH_ESCALATION": "An eBay übergeben", "CS_CLOSED": "Von eBay abgeschlossen",
}
CLOSED = {"CLOSED", "CS_CLOSED"}                # an escalated one is closed for eBay's list, not for the seller
WAITING = {"OPEN", "WAITING_SELLER_RESPONSE"}  # the seller's turn


def _search(account: EbayAccount, token: str) -> list[dict]:
    since = datetime.now(timezone.utc) - timedelta(days=DAYS)  # eBay looks 90 days ahead from here
    try:
        resp = httpx.get(f"{API[account.environment]}/post-order/v2/inquiry/search", headers=_headers(token), timeout=20.0,
                         params={"limit": 200, "inquiry_creation_date_range_from": since.strftime("%Y-%m-%dT%H:%M:%S.000Z")})
    except httpx.HTTPError:
        raise ValueError("eBay ist gerade nicht erreichbar. Bitte später erneut versuchen.")
    data = _json(resp)
    if resp.status_code != 200:
        raise ValueError(f"eBay zeigt die Anfragen gerade nicht ({resp.status_code}). {_message(data)}".strip())
    me = (account.ebay_user_id or "").lower()
    # the list has no role filter: inquiries about the seller's own purchases are left out here
    return [m for m in data.get("members") or [] if isinstance(m, dict) and m.get("inquiryId")
            and not (me and str(m.get("buyer") or "").lower() == me)]


def _order(db: Session, account: EbayAccount, member: dict) -> Order | None:
    """eBay names buyer and item but no order number, so the order is only linked when there is no doubt."""
    buyer, created = str(member.get("buyer") or "").lower(), _when(member.get("creationDate"))
    if not buyer:
        return None
    query = db.query(Order).filter(Order.tenant_id == account.tenant_id, Order.ebay_account_id == account.id,
                                   func.lower(Order.buyer_username) == buyer)
    if created:
        query = query.filter(func.coalesce(Order.ordered_at, Order.created_at) <= created)
    found, item_id = query.all(), str(member.get("itemId") or "")
    if len(found) > 1:
        found = [o for o in found if any(i.product and item_id and item_id in (i.product.ebay_item_id, i.product.sku)
                                         for i in o.items)]
    return found[0] if len(found) == 1 else None


def _remember(db: Session, account: EbayAccount, found: list[tuple[dict, Order | None]]) -> None:
    """Keeps exactly the inquiries that wait for this seller, for the bell."""
    waiting = []
    for member, order in found:
        if member.get("inquiryStatusEnum") not in WAITING:
            continue
        values = {"order_id": order.id if order else None, "respond_by": _when(member.get("respondByDate")),
                  "updated_at": datetime.now(timezone.utc)}
        waiting.append(str(member["inquiryId"]))
        db.execute(insert(EbayInquiry)
                   .values(id=uuid.uuid4(), tenant_id=account.tenant_id, ebay_account_id=account.id,
                           inquiry_id=str(member["inquiryId"]), **values)
                   .on_conflict_do_update(constraint="uq_ebay_inquiries_inquiry", set_=values))
    db.query(EbayInquiry).filter(EbayInquiry.ebay_account_id == account.id,
                                 EbayInquiry.inquiry_id.notin_(waiting)).delete(synchronize_session=False)
    db.commit()


def _read(account: EbayAccount, token: str, db: Session) -> list[tuple[dict, Order | None]]:
    found = [(m, _order(db, account, m)) for m in _search(account, token)]
    _remember(db, account, found)
    return found


def fetch(account: EbayAccount, token: str, db: Session) -> list[dict]:
    """The account's inquiries of the last 90 days for the page, the most urgent on top."""
    out = []
    for member, order in _read(account, token, db):
        status = member.get("inquiryStatusEnum")
        created, respond_by = _when(member.get("creationDate")), _when(member.get("respondByDate"))
        waiting = status in WAITING
        out.append({
            "type": "inquiry", "id": str(member["inquiryId"]), "buyer": member.get("buyer"),
            "account_id": str(account.id),
            "status": STATUSES.get(status, "Status unbekannt, bitte bei eBay prüfen"),
            "open": status not in CLOSED, "waiting": waiting, "detail": "Artikel nicht erhalten",
            "date": created.isoformat() if created else None,
            "respond_by": respond_by.isoformat() if respond_by and waiting else None,
            "amount": _money(member.get("claimAmount")), "item_id": str(member.get("itemId") or "") or None,
            "order_ref": order.external_order_ref if order else None, "order_id": str(order.id) if order else None,
            "order_items": [{"id": str(i.id), "title": i.product.title if i.product else "Artikel",
                             "quantity": i.quantity} for i in order.items] if order else [],
        })
    out.sort(key=lambda i: i["date"] or "", reverse=True)
    out.sort(key=lambda i: (not i["waiting"], not i["open"], i["respond_by"] or "9999"))
    return out


_checked: dict[str, float] = {}


def run_due(db: Session) -> None:
    """Background check, so that the bell knows without the page being opened."""
    for account in db.query(EbayAccount).filter(EbayAccount.status == "CONNECTED").all():
        key, now = str(account.id), time.monotonic()
        if key in _checked and now - _checked[key] < CHECK_EVERY_SECONDS:
            continue
        _checked[key] = now
        try:
            _read(account, ebay_oauth_service.get_valid_access_token(account, db), db)
        except Exception as exc:  # noqa: BLE001 - one broken account must not stop the others
            db.rollback()
            log.warning("inquiries check failed for %s: %s", key, exc)
