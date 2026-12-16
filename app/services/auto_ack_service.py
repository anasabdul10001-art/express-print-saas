"""
Automatic acknowledgement of new buyer messages on eBay (Tenant.auto_ack_enabled, off by default).

Every run (background_jobs.py, every few minutes) reads the inbox headers of each connected eBay
account (Trading API GetMyMessages) and answers each NEW buyer question once with the seller's fixed
text (AddMemberMessageRTQ, the official way to reply to a member's question). No AI is involved and
nothing in the text depends on the message: it only tells the buyer that the message arrived.

Never answered:
- messages received before the seller switched it on (Tenant.auto_ack_since),
- messages from eBay itself, and anything eBay does not offer a reply for (no ExternalMessageID,
  ResponseEnabled = false),
- messages the seller has already replied to,
- messages from the seller of the item: there this account is the buyer,
- a second message of the same buyer within AGAIN_AFTER_HOURS: one confirmation is enough.

Every handled message gets a row in ebay_auto_acks, written before the reply is sent (see the model),
so nothing is ever answered twice and the seller can see what went out.
"""

import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.auto_ack import EbayAutoAck
from app.models.ebay_account import EbayAccount
from app.models.tenant import Tenant
from app.services import ebay_extras_service, ebay_oauth_service

log = logging.getLogger("auto_ack")
NS = ebay_extras_service.NS
_t = ebay_extras_service._t

DEFAULT_TEXT = (
    "Guten Tag,\n\n"
    "vielen Dank für Ihre Nachricht! Wir haben sie erhalten und kümmern uns so schnell wie möglich "
    "um Ihr Anliegen.\n\n"
    "Viele Grüße"
)
MAX_TEXT = 1000
LOOK_BACK_DAYS = 3          # never older than this, even right after switching it on
AGAIN_AFTER_HOURS = 24      # one confirmation per buyer and eBay account in this time
HEADERS_PER_RUN = 100


def text_for(tenant: Tenant) -> str:
    return ((tenant.auto_ack_text or "").strip() or DEFAULT_TEXT)[:MAX_TEXT]


def _ebay_time(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _new_headers(account: EbayAccount, token: str, since: datetime, now: datetime) -> list[dict]:
    """Inbox headers received since `since`, newest eBay sends first."""
    start = max(since, now - timedelta(days=LOOK_BACK_DAYS))
    root = ebay_extras_service._trading(
        account, token, "GetMyMessages",
        "<DetailLevel>ReturnHeaders</DetailLevel><FolderID>0</FolderID>"
        f"<StartTime>{_ebay_time(start)}</StartTime><EndTime>{_ebay_time(now)}</EndTime>"
        f"<Pagination><EntriesPerPage>{HEADERS_PER_RUN}</EntriesPerPage><PageNumber>1</PageNumber></Pagination>")
    out = []
    for h in root.findall("e:Messages/e:Message", NS):
        received = _parse_time(_t(h, "e:ReceiveDate"))
        out.append({"id": _t(h, "e:MessageID"), "sender": _t(h, "e:Sender") or "",
                    "received": received, "subject": _t(h, "e:Subject")})
    return [m for m in out if m["id"] and m["received"] and m["received"] >= since]


def _details(account: EbayAccount, token: str, ids: list[str]) -> dict[str, dict]:
    """The reply details of these messages (GetMyMessages takes 10 IDs per call)."""
    found = {}
    for start in range(0, len(ids), ebay_extras_service.MESSAGE_BATCH):
        id_xml = "".join(f"<MessageID>{escape(i)}</MessageID>"
                         for i in ids[start:start + ebay_extras_service.MESSAGE_BATCH])
        root = ebay_extras_service._trading(
            account, token, "GetMyMessages", f"<DetailLevel>ReturnMessages</DetailLevel><MessageIDs>{id_xml}</MessageIDs>")
        for m in root.findall("e:Messages/e:Message", NS):
            found[_t(m, "e:MessageID")] = {
                "external_id": _t(m, "e:ExternalMessageID"),
                "item_id": _t(m, "e:ItemID"),
                "replied": _t(m, "e:Replied") == "true",
                "response_enabled": _t(m, "e:ResponseDetails/e:ResponseEnabled") != "false",
            }
    return found


def _sender_sells_the_item(account: EbayAccount, token: str, msg: dict, item_id: str | None) -> bool:
    """False also when eBay does not say (e.g. a listing that is long gone): a buyer must not miss the confirmation."""
    in_subject = re.search(r"#(\d{9,})\s*$", msg["subject"] or "")
    item_id = item_id or (in_subject[1] if in_subject else None)
    if not item_id:
        return False
    try:
        root = ebay_extras_service._trading(account, token, "GetItem", f"<ItemID>{escape(item_id)}</ItemID>")
    except (ValueError, httpx.HTTPError, ET.ParseError) as exc:
        log.info("auto ack: seller of item %s unknown: %s", item_id, exc)
        return False
    return (_t(root, "e:Item/e:Seller/e:UserID") or "").lower() == msg["sender"].lower()


def _skip_reason(account: EbayAccount, token: str, msg: dict, detail: dict | None, db: Session,
                 now: datetime) -> str | None:
    if detail is None:
        return "Nachricht bei eBay nicht gefunden"
    if not detail["external_id"] or not detail["response_enabled"]:
        return "eBay bietet für diese Nachricht keine Antwort an"
    if detail["replied"]:
        return "bereits beantwortet"
    recent = (db.query(EbayAutoAck.id)
              .filter(EbayAutoAck.ebay_account_id == account.id, EbayAutoAck.status == "sent",
                      EbayAutoAck.buyer == msg["sender"],
                      EbayAutoAck.created_at >= now - timedelta(hours=AGAIN_AFTER_HOURS))
              .first())
    if recent:
        return f"Käufer hat in den letzten {AGAIN_AFTER_HOURS} Stunden schon eine Bestätigung bekommen"
    if _sender_sells_the_item(account, token, msg, detail["item_id"]):
        return "dein eigener Einkauf: die Nachricht kommt vom Verkäufer"
    return None


def send_answer(account: EbayAccount, token: str, external_id: str, item_id: str | None, recipient: str,
                text: str) -> None:
    """Answers a member's message on eBay, visible only to that member."""
    item_xml = f"<ItemID>{escape(item_id)}</ItemID>" if item_id else ""
    ebay_extras_service._trading(
        account, token, "AddMemberMessageRTQ",
        f"{item_xml}<MemberMessage><Body>{escape(text)}</Body><DisplayToPublic>false</DisplayToPublic>"
        f"<ParentMessageID>{escape(external_id)}</ParentMessageID>"
        f"<RecipientID>{escape(recipient)}</RecipientID></MemberMessage>")


def _claim(db: Session, account: EbayAccount, msg: dict, item_id: str | None, status: str,
           detail: str | None = None) -> EbayAutoAck | None:
    row = EbayAutoAck(tenant_id=account.tenant_id, ebay_account_id=account.id, message_id=msg["id"],
                      buyer=msg["sender"][:100], item_id=item_id, subject=(msg["subject"] or "")[:300] or None,
                      status=status, detail=detail)
    db.add(row)
    try:
        db.commit()
    except IntegrityError:  # another run got there first
        db.rollback()
        return None
    return row


def acknowledge(account: EbayAccount, tenant: Tenant, db: Session, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    since = tenant.auto_ack_since
    if since is None:
        return {"sent": 0, "failed": 0, "skipped": 0}
    token = ebay_oauth_service.get_valid_access_token(account, db)
    own = (account.ebay_user_id or "").lower()
    done = {mid for (mid,) in db.query(EbayAutoAck.message_id).filter(EbayAutoAck.ebay_account_id == account.id)}
    new = [m for m in _new_headers(account, token, since, now)
           if m["id"] not in done and m["sender"].lower() not in ("ebay", own, "")]
    counts = {"sent": 0, "failed": 0, "skipped": 0}
    if not new:
        return counts
    details = _details(account, token, [m["id"] for m in new])
    body = text_for(tenant)
    # oldest first, so a buyer's first message is the one that gets the confirmation
    for msg in sorted(new, key=lambda m: m["received"]):
        detail = details.get(msg["id"])
        reason = _skip_reason(account, token, msg, detail, db, now)
        item_id = detail["item_id"] if detail else None
        if reason:
            if _claim(db, account, msg, item_id, "skipped", reason):
                counts["skipped"] += 1
            continue
        row = _claim(db, account, msg, item_id, "sending")
        if row is None:
            continue
        try:
            send_answer(account, token, detail["external_id"], item_id, msg["sender"], body)
            row.status = "sent"
            counts["sent"] += 1
        except Exception as exc:  # noqa: BLE001 - one refused message must not stop the others
            row.status, row.detail = "failed", str(exc)[:500]
            counts["failed"] += 1
            log.warning("auto ack for message %s failed: %s", msg["id"], exc)
        db.commit()
    return counts


def run_due(db: Session) -> list[dict]:
    """Every eBay account of every tenant that switched it on."""
    results = []
    rows = (db.query(EbayAccount, Tenant).join(Tenant, Tenant.id == EbayAccount.tenant_id)
            .filter(Tenant.auto_ack_enabled.is_(True), EbayAccount.status == "CONNECTED").all())
    for account, tenant in rows:
        try:
            results.append({"account": str(account.id), **acknowledge(account, tenant, db)})
        except Exception as exc:  # noqa: BLE001 - one account must not stop the others
            db.rollback()
            log.warning("auto ack for account %s failed: %s", account.id, exc)
    return results
