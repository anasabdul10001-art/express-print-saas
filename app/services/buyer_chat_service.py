"""eBay messages as conversations, one per eBay account and member (Trading API).

Reads the inbox and the sent folder (GetMyMessages) and answers a member's message with
AddMemberMessageRTQ - only when the seller presses send. Notices from eBay itself are listed
separately: they carry no question.
"""

import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

import httpx
from sqlalchemy.orm import Session

from app.models.auto_ack import EbayAutoAck
from app.models.ebay_account import EbayAccount
from app.services import auto_ack_service, ebay_extras_service, ebay_markets, ebay_oauth_service

log = logging.getLogger(__name__)

NS = ebay_extras_service.NS
_t = ebay_extras_service._t

INBOX, SENT = 0, 1
LOOK_BACK_DAYS = 60
HEADERS = 200
MAX_MESSAGES = 30   # per folder, with text (10 per eBay call)
MAX_NOTICES = 15
MAX_REPLY = 2000
_ABOUT = re.compile(r"gesendet zu (?P<title>.+?)\s*#(?P<item>\d+)\s*$")


def _headers(account: EbayAccount, token: str, folder: int, now: datetime) -> list[dict]:
    root = ebay_extras_service._trading(
        account, token, "GetMyMessages",
        f"<DetailLevel>ReturnHeaders</DetailLevel><FolderID>{folder}</FolderID>"
        f"<StartTime>{auto_ack_service._ebay_time(now - timedelta(days=LOOK_BACK_DAYS))}</StartTime>"
        f"<EndTime>{auto_ack_service._ebay_time(now)}</EndTime>"
        f"<Pagination><EntriesPerPage>{HEADERS}</EntriesPerPage><PageNumber>1</PageNumber></Pagination>")
    return ebay_extras_service.newest_first([
        {"id": _t(h, "e:MessageID"), "sender": _t(h, "e:Sender") or "", "subject": _t(h, "e:Subject") or "",
         "date": _t(h, "e:ReceiveDate"), "read": _t(h, "e:Read") == "true"}
        for h in root.findall("e:Messages/e:Message", NS) if _t(h, "e:MessageID")])


def _from_ebay(sender: str) -> bool:
    """eBay itself, also under one of its mail addresses (a member's name never contains "@")."""
    return sender.lower() in ("", "ebay") or "@" in sender


def _recipient(account: EbayAccount, message, subject: str, known: dict[str, str]) -> str:
    """The member a sent message went to. eBay names them in SendToName; RecipientUserID can be
    the seller's own name there."""
    own = (account.ebay_user_id or "").lower()
    for path in ("e:SendToName", "e:RecipientUserID"):
        name = _t(message, path) or ""
        if name and name.lower() != own:
            return name
    words = {w.strip(".,:;()").lower() for w in subject.split()}
    return next((known[k] for k in known if k in words), "")


def _full(account: EbayAccount, token: str, ids: list[str], known: dict[str, str] | None = None) -> list[dict]:
    out = []
    for start in range(0, len(ids), ebay_extras_service.MESSAGE_BATCH):
        id_xml = "".join(f"<MessageID>{escape(i)}</MessageID>"
                         for i in ids[start:start + ebay_extras_service.MESSAGE_BATCH])
        root = ebay_extras_service._trading(
            account, token, "GetMyMessages",
            f"<DetailLevel>ReturnMessages</DetailLevel><MessageIDs>{id_xml}</MessageIDs>")
        for m in root.findall("e:Messages/e:Message", NS):
            out.append({
                "id": _t(m, "e:MessageID"), "sender": _t(m, "e:Sender") or "",
                "recipient": _recipient(account, m, _t(m, "e:Subject") or "", known or {}),
                "subject": _t(m, "e:Subject") or "", "date": _t(m, "e:ReceiveDate"),
                "text": ebay_extras_service.typed_text(_t(m, "e:Text")), "item_id": _t(m, "e:ItemID"),
                "replied": _t(m, "e:Replied") == "true", "read": _t(m, "e:Read") == "true",
                "external_id": _t(m, "e:ExternalMessageID"),
                "can_reply": bool(_t(m, "e:ExternalMessageID"))
                and _t(m, "e:ResponseDetails/e:ResponseEnabled") != "false"})
    return out


def _squash(text: str | None) -> str:
    return " ".join((text or "").split())


def _conversation(account: EbayAccount, partner: str, messages: list[dict], acked: dict[str, str],
                  ack_text: str) -> dict:
    messages.sort(key=lambda m: m["date"] or "")
    own = (account.ebay_user_id or "").lower()
    incoming = [m for m in messages if not m["mine"]]
    last = incoming[-1] if incoming else None
    title = item_id = None
    for m in reversed(messages):
        about = _ABOUT.search(m["subject"])
        if about:
            title, item_id = about["title"], about["item"]
            break
    for m in messages:
        m["auto"] = m["mine"] and _squash(m["text"]) == ack_text
    # eBay marks a message as replied as soon as the automatic confirmation is out, so that
    # one does not count: the buyer is still waiting for the real answer.
    answered = last is None or any(
        m["mine"] and not m["auto"] and (m["date"] or "") >= (last["date"] or "") for m in messages) or (
        last["replied"] and acked.get(last["id"]) != "sent")
    reply_to = next((m["id"] for m in reversed(incoming) if m["can_reply"]), None)
    return {
        "account_id": str(account.id), "account": account.ebay_user_id or "eBay", "partner": partner,
        "title": title, "item_id": item_id or next((m["item_id"] for m in reversed(messages) if m["item_id"]), None),
        # the member is the seller here: the thread began with a question of this account
        "own_purchase": bool(own) and any(m["subject"].lower().removeprefix("betreff: ").startswith(f"{own} hat eine")
                                          for m in incoming),
        "date": messages[-1]["date"], "open": not answered, "reply_to": reply_to,
        # eBay's own read flag on the incoming messages (from the headers, fetched before the texts)
        "unread": any(m.get("read") is False for m in incoming),
        "unread_count": sum(m.get("read") is False for m in incoming),
        "messages": [{"id": m["id"], "mine": m["mine"], "auto": m["auto"], "text": m["text"], "date": m["date"],
                      "ack_failed": acked.get(m["id"]) == "failed"} for m in messages],
    }


def inbox(account: EbayAccount, db: Session, ack_text: str, now: datetime | None = None) -> dict:
    """{"chats": [...], "notices": [...], "errors": [...]}, newest first."""
    now = now or datetime.now(timezone.utc)
    token = ebay_oauth_service.get_valid_access_token(account, db)
    heads = _headers(account, token, INBOX, now)
    notices = [h for h in heads if _from_ebay(h["sender"])][:MAX_NOTICES]
    member_ids = [h["id"] for h in heads if not _from_ebay(h["sender"])][:MAX_MESSAGES]
    header_read = {h["id"]: h["read"] for h in heads}
    received = [dict(m, mine=False, partner=m["sender"], read=header_read.get(m["id"], m["read"]))
                for m in _full(account, token, member_ids)]
    errors, sent = [], []
    try:
        ids = [h["id"] for h in _headers(account, token, SENT, now)][:MAX_MESSAGES]
        known = {m["sender"].lower(): m["sender"] for m in received}
        sent = [dict(m, mine=True, partner=m["recipient"]) for m in _full(account, token, ids, known)]
        unknown = sum(not m["partner"] for m in sent)
        if unknown:
            errors.append(f"{unknown} gesendete Nachrichten ohne Empfängerangabe von eBay werden nicht angezeigt.")
    except (ValueError, httpx.HTTPError) as exc:  # the buyers' messages are still worth showing
        errors.append(f"Gesendete Nachrichten: {exc}")
    acked = {mid: status for mid, status in db.query(EbayAutoAck.message_id, EbayAutoAck.status).filter(
        EbayAutoAck.ebay_account_id == account.id, EbayAutoAck.message_id.in_(member_ids))} if member_ids else {}
    groups: dict[str, list[dict]] = {}
    names: dict[str, str] = {}
    for m in received + sent:
        if m["partner"]:
            groups.setdefault(m["partner"].lower(), []).append(m)
            names.setdefault(m["partner"].lower(), m["partner"])
    chats = [_conversation(account, names[key], messages, acked, _squash(ack_text))
             for key, messages in groups.items()]
    return {"chats": ebay_extras_service.newest_first(chats), "errors": errors,
            "notices": [{"subject": n["subject"], "date": n["date"], "account": account.ebay_user_id or "eBay"}
                        for n in notices]}


HOME_LANGUAGE = "de"
_SITE_LANGUAGES = {m["site"]: m["language"] for m in ebay_markets.MARKETS.values()}
_item_language: dict[str, str] = {}  # item number -> language; a listing never moves to another site


def site_language(account: EbayAccount, db: Session, item_id: str | None) -> str:
    """The language of the eBay site the item is listed on, so the answer is written in it. German when
    the conversation has no item or eBay does not say."""
    if not item_id:
        return HOME_LANGUAGE
    if item_id not in _item_language:
        try:
            token = ebay_oauth_service.get_valid_access_token(account, db)
            root = ebay_extras_service._trading(account, token, "GetItem", f"<ItemID>{escape(item_id)}</ItemID>")
        except (ValueError, httpx.HTTPError, ET.ParseError) as exc:
            log.info("chat: site of item %s unknown: %s", item_id, exc)
            return HOME_LANGUAGE
        if len(_item_language) >= 5000:
            _item_language.clear()
        _item_language[item_id] = _SITE_LANGUAGES.get(_t(root, "e:Item/e:Site"), HOME_LANGUAGE)
    return _item_language[item_id]


def reply(account: EbayAccount, db: Session, message_id: str, text: str) -> None:
    """Answers this message of a member. Recipient and item come from eBay, not from the browser."""
    token = ebay_oauth_service.get_valid_access_token(account, db)
    found = next((m for m in _full(account, token, [message_id]) if m["id"] == message_id), None)
    if found is None:
        raise ValueError("Die Nachricht wurde bei eBay nicht gefunden.")
    if not found["can_reply"] or _from_ebay(found["sender"]) or (
            found["sender"].lower() == (account.ebay_user_id or "").lower()):
        raise ValueError("eBay bietet für diese Nachricht keine Antwort an.")
    auto_ack_service.send_answer(account, token, found["external_id"], found["item_id"], found["sender"], text)


def thread(account: EbayAccount, db: Session, buyer: str) -> dict | None:
    """The conversation with one member, for the Verlauf on returns/inquiries.
    eBay's Post-Order API gives no message history for a return or inquiry
    itself, so this is the buyer's message thread with this account."""
    wanted = (buyer or "").strip().lower()
    if not wanted:
        return None
    for chat in inbox(account, db, "")["chats"]:
        if chat["partner"].lower() == wanted:
            return chat
    return None


def message_buyer(account: EbayAccount, db: Session, buyer: str, text: str) -> None:
    """Sends a message by answering the buyer's newest answerable message.
    eBay only allows replies, no cold messages to a member."""
    chat = thread(account, db, buyer)
    if not chat or not chat.get("reply_to"):
        raise ValueError("eBay bietet für diesen Käufer hier keine Nachricht an. "
                         "Bitte direkt bei eBay schreiben.")
    reply(account, db, chat["reply_to"], text)


def delete_messages(account: EbayAccount, db: Session, message_ids: list[str]) -> int:
    """Deletes these messages from the seller's own eBay mailbox (DeleteMyMessages,
    at most 10 IDs per call). The buyer's copy is untouched - eBay offers no way
    to recall a message. Returns how many IDs eBay accepted."""
    ids = list(dict.fromkeys(i.strip() for i in message_ids if i and i.strip()))
    if not ids:
        raise ValueError("Keine Nachricht zum Löschen angegeben.")
    token = ebay_oauth_service.get_valid_access_token(account, db)
    for start in range(0, len(ids), ebay_extras_service.MESSAGE_BATCH):
        batch = ids[start:start + ebay_extras_service.MESSAGE_BATCH]
        id_xml = "".join(f"<MessageID>{escape(i)}</MessageID>" for i in batch)
        root = ebay_extras_service._trading(
            account, token, "DeleteMyMessages", f"<MessageIDs>{id_xml}</MessageIDs>")
        # PartialFailure does not raise in _trading: surface eBay's reason instead
        # of pretending everything was deleted.
        if _t(root, "e:Ack") not in ("Success", "Warning"):
            raise ValueError(_t(root, "e:Errors/e:LongMessage") or "eBay hat das Löschen abgelehnt.")
    return len(ids)
