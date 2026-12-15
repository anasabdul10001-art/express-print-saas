"""
Automatic positive feedback for eBay buyers (Tenant.auto_feedback_enabled, off by default).

eBay lists every sale where feedback is still missing on either side (Trading API GetItemsAwaitingFeedback);
a sale the seller already rated carries a FeedbackLeft element and is skipped. A buyer
gets the seller's positive feedback once one of the buyer's orders from that eBay account has been
shipped here and was not refunded in full - an order that is still open, cancelled or refunded never
gets one. Sellers can only leave positive feedback for buyers on eBay, so there is nothing else to pick.

Nothing is stored: a rated sale simply disappears from eBay's list. A sale whose feedback eBay
refused is not tried again for a day.
"""

import logging
import time
from xml.sax.saxutils import escape

from sqlalchemy.orm import Session

from app.models.ebay_account import EbayAccount
from app.models.order import Order
from app.models.tenant import Tenant
from app.services import ebay_extras_service, ebay_oauth_service, order_money

log = logging.getLogger("auto_feedback")
DEFAULT_TEXT = "Vielen Dank für Ihren Einkauf! Gerne wieder."
MAX_PAGES = 10            # 200 sales per page
ACCOUNT_EVERY_SECONDS = 3600
RETRY_AFTER_FAIL_SECONDS = 24 * 3600
NS = ebay_extras_service.NS
_t = ebay_extras_service._t

_last_run: dict[str, float] = {}
_failed: dict[str, float] = {}


def awaiting(account: EbayAccount, db: Session) -> list[dict]:
    """Sales of this eBay account that the seller has not rated yet (read only)."""
    token = ebay_oauth_service.get_valid_access_token(account, db)
    own = (account.ebay_user_id or "").lower()
    found, page = [], 1
    while page <= MAX_PAGES:
        root = ebay_extras_service._trading(
            account, token, "GetItemsAwaitingFeedback",
            f"<Pagination><EntriesPerPage>200</EntriesPerPage><PageNumber>{page}</PageNumber></Pagination>")
        for tx in root.findall(".//e:TransactionArray/e:Transaction", NS):
            buyer = _t(tx, "e:Buyer/e:UserID")
            seller = _t(tx, "e:Item/e:Seller/e:UserID")
            if not buyer or buyer.lower() == own or (seller and seller.lower() != own):
                continue  # a purchase of the seller's own, not a sale
            if tx.find("e:FeedbackLeft", NS) is not None:
                continue  # already rated by the seller; eBay keeps listing it until the buyer rates back
            found.append({"buyer": buyer, "item_id": _t(tx, "e:Item/e:ItemID"),
                          "transaction_id": _t(tx, "e:TransactionID"), "title": _t(tx, "e:Item/e:Title")})
        pages = _t(root, ".//e:PaginationResult/e:TotalNumberOfPages")
        if not pages or page >= int(pages):
            break
        page += 1
    return found


def _shipped_buyers(db: Session, account: EbayAccount) -> set[str]:
    orders = db.query(Order).filter(Order.tenant_id == account.tenant_id, Order.ebay_account_id == account.id,
                                    Order.status == "shipped", Order.buyer_username.isnot(None)).all()
    return {o.buyer_username.lower() for o in orders if not order_money.fully_refunded(o)}


def due(account: EbayAccount, db: Session) -> list[dict]:
    """The sales that would get feedback now."""
    buyers = _shipped_buyers(db, account)
    return [s for s in awaiting(account, db) if s["buyer"].lower() in buyers and s["item_id"] and s["transaction_id"]]


def leave(account: EbayAccount, db: Session, comment: str | None) -> dict:
    text = (comment or "").strip()[:80] or DEFAULT_TEXT
    token = ebay_oauth_service.get_valid_access_token(account, db)
    left, failed = 0, 0
    for sale in due(account, db):
        key = f"{account.id}:{sale['item_id']}:{sale['transaction_id']}"
        if time.time() - _failed.get(key, 0) < RETRY_AFTER_FAIL_SECONDS:
            continue
        try:
            ebay_extras_service._trading(
                account, token, "LeaveFeedback",
                f"<ItemID>{escape(sale['item_id'])}</ItemID><TransactionID>{escape(sale['transaction_id'])}"
                f"</TransactionID><TargetUser>{escape(sale['buyer'])}</TargetUser>"
                f"<CommentType>Positive</CommentType><CommentText>{escape(text)}</CommentText>")
            left += 1
        except Exception as exc:  # noqa: BLE001 - one refused sale must not stop the others
            _failed[key] = time.time()
            failed += 1
            log.warning("feedback for %s failed: %s", key, exc)
    return {"left": left, "failed": failed}


def run_due(db: Session) -> list[dict]:
    """Every account that switched it on, at most once an hour per eBay account."""
    results = []
    rows = (db.query(EbayAccount, Tenant.auto_feedback_text).join(Tenant, Tenant.id == EbayAccount.tenant_id)
            .filter(Tenant.auto_feedback_enabled.is_(True), EbayAccount.status == "CONNECTED").all())
    for account, comment in rows:
        key = str(account.id)
        if time.time() - _last_run.get(key, 0) < ACCOUNT_EVERY_SECONDS:
            continue
        _last_run[key] = time.time()
        try:
            results.append({"account": key, **leave(account, db, comment)})
        except Exception as exc:  # noqa: BLE001 - one account must not stop the others
            db.rollback()
            log.warning("auto feedback for account %s failed: %s", key, exc)
    return results
