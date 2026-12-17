"""
Automatic public replies to positive feedback from eBay buyers
(Tenant.auto_feedback_reply_enabled, off by default).

Only positive feedback gets a reply. Neutral and negative feedback is listed in the preview
instead: a fixed thank-you would be wrong there, the seller answers those personally.

The seller writes one or more texts, one per line. Which one a feedback gets depends on its ID,
so neighbouring replies on the public profile differ, and a preview shows exactly what is sent.

Nothing is stored: eBay returns the seller's reply with the feedback (FeedbackResponse), and a
feedback that has one is skipped. Replies are public and can't be changed through the API, so
feedback that was just answered is also remembered here in case eBay's list lags behind.
"""

import logging
import time
import zlib
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

from sqlalchemy.orm import Session

from app.models.ebay_account import EbayAccount
from app.models.tenant import Tenant
from app.services import ebay_extras_service, ebay_oauth_service

log = logging.getLogger("feedback_reply")
DEFAULT_TEXTS = (
    "Vielen Dank für Ihre positive Bewertung! Wir freuen uns, dass Sie zufrieden sind, und auf Ihren nächsten Einkauf.",
    "Herzlichen Dank für Ihre tolle Bewertung! Es war uns eine Freude, Sie zu beliefern. Bis zum nächsten Mal!",
    "Danke für Ihr Vertrauen und die freundliche Bewertung! Bei Fragen sind wir jederzeit gerne für Sie da.",
)
MAX_TEXT = 500             # eBay's limit for one reply
MAX_AGE_DAYS = 90
MAX_PAGES = 5              # 200 entries per page, newest first
MAX_REPLIES_PER_RUN = 25
ACCOUNT_EVERY_SECONDS = 3600
RETRY_AFTER_FAIL_SECONDS = 24 * 3600
NS = ebay_extras_service.NS
_t = ebay_extras_service._t

_last_run: dict[str, float] = {}
_failed: dict[str, float] = {}
_answered: dict[str, float] = {}


def texts(setting: str | None) -> list[str]:
    own = [line.strip()[:MAX_TEXT] for line in (setting or "").splitlines() if line.strip()]
    return own or list(DEFAULT_TEXTS)


def text_for(feedback_id: str, setting: str | None) -> str:
    choices = texts(setting)
    return choices[zlib.crc32(feedback_id.encode()) % len(choices)]


def _time(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def unanswered(account: EbayAccount, db: Session) -> list[dict]:
    """Feedback of the last MAX_AGE_DAYS from buyers that has no reply yet (read only)."""
    token = ebay_oauth_service.get_valid_access_token(account, db)
    oldest = datetime.now(timezone.utc) - timedelta(days=MAX_AGE_DAYS)
    user = f"<UserID>{escape(account.ebay_user_id)}</UserID>" if account.ebay_user_id else ""
    found = []
    for page in range(1, MAX_PAGES + 1):
        root = ebay_extras_service._trading(
            account, token, "GetFeedback",
            f"<DetailLevel>ReturnAll</DetailLevel>{user}<FeedbackType>FeedbackReceivedAsSeller</FeedbackType>"
            f"<Pagination><EntriesPerPage>200</EntriesPerPage><PageNumber>{page}</PageNumber></Pagination>")
        details = root.findall(".//e:FeedbackDetailArray/e:FeedbackDetail", NS)
        too_old = False
        for d in details:
            written = _time(_t(d, "e:CommentTime"))
            if written is None or written < oldest:
                too_old = too_old or written is not None
                continue
            feedback_id, buyer = _t(d, "e:FeedbackID"), _t(d, "e:CommentingUser")
            if not feedback_id or not buyer or _t(d, "e:FeedbackResponse") or _key(account, feedback_id) in _answered:
                continue
            found.append({"feedback_id": feedback_id, "buyer": buyer, "type": _t(d, "e:CommentType"),
                          "comment": _t(d, "e:CommentText"), "title": _t(d, "e:ItemTitle"),
                          "written_at": written.isoformat()})
        pages = _t(root, ".//e:PaginationResult/e:TotalNumberOfPages")
        if too_old or not details or not pages or page >= int(pages):
            break
    return found


def _key(account: EbayAccount, feedback_id: str) -> str:
    return f"{account.id}:{feedback_id}"


def reply(account: EbayAccount, db: Session, setting: str | None) -> dict:
    sent, failed = 0, 0
    waiting = [f for f in unanswered(account, db) if f["type"] == "Positive"]
    token = ebay_oauth_service.get_valid_access_token(account, db)
    for feedback in waiting:
        if sent + failed >= MAX_REPLIES_PER_RUN:
            break
        key = _key(account, feedback["feedback_id"])
        if time.time() - _failed.get(key, 0) < RETRY_AFTER_FAIL_SECONDS:
            continue
        try:
            ebay_extras_service._trading(
                account, token, "RespondToFeedback",
                f"<FeedbackID>{escape(feedback['feedback_id'])}</FeedbackID>"
                f"<TargetUserID>{escape(feedback['buyer'])}</TargetUserID><ResponseType>Reply</ResponseType>"
                f"<ResponseText>{escape(text_for(feedback['feedback_id'], setting))}</ResponseText>")
            _answered[key] = time.time()
            sent += 1
        except Exception as exc:  # noqa: BLE001 - one refused reply must not stop the others
            _failed[key] = time.time()
            failed += 1
            log.warning("reply to feedback %s failed: %s", key, exc)
    return {"sent": sent, "failed": failed}


def run_due(db: Session) -> list[dict]:
    """Every account that switched it on, at most once an hour per eBay account."""
    results = []
    rows = (db.query(EbayAccount, Tenant.auto_feedback_reply_text).join(Tenant, Tenant.id == EbayAccount.tenant_id)
            .filter(Tenant.auto_feedback_reply_enabled.is_(True), EbayAccount.status == "CONNECTED").all())
    for account, setting in rows:
        key = str(account.id)
        if time.time() - _last_run.get(key, 0) < ACCOUNT_EVERY_SECONDS:
            continue
        _last_run[key] = time.time()
        try:
            results.append({"account": key, **reply(account, db, setting)})
        except Exception as exc:  # noqa: BLE001 - one account must not stop the others
            db.rollback()
            log.warning("feedback replies for account %s failed: %s", key, exc)
    return results
