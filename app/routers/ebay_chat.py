"""eBay messages as conversations, with translation and a drafted reply (buyer_chat_service.py)."""

import re
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.ebay_account import EbayAccount
from app.models.product import Product
from app.models.tenant import Tenant
from app.models.user import User
from app.services import ai_reply_service, auto_ack_service, buyer_chat_service, ebay_extras_service

router = APIRouter(prefix="/ebay/chats", tags=["ebay"])


@router.get("")
def conversations(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    accounts = db.query(EbayAccount).filter(EbayAccount.tenant_id == current_user.tenant_id,
                                            EbayAccount.status == "CONNECTED").all()
    if not accounts:
        raise HTTPException(status_code=400, detail="Kein verbundenes eBay-Konto gefunden.")
    tenant = db.get(Tenant, current_user.tenant_id)
    chats, notices, errors, read = [], [], [], 0
    for account in accounts:
        try:
            result = buyer_chat_service.inbox(account, db, auto_ack_service.text_for(tenant))
        except (ValueError, httpx.HTTPError) as exc:
            errors.append(f"{account.ebay_user_id or 'eBay'}: {exc}")
            continue
        read += 1
        chats += result["chats"]
        notices += result["notices"]
        errors += result["errors"]
    if not read:
        raise HTTPException(status_code=502, detail="; ".join(errors))
    items = {c["item_id"] for c in chats if c["item_id"]}
    images = dict(db.query(Product.ebay_item_id, Product.image_url).filter(
        Product.tenant_id == tenant.id, Product.ebay_item_id.in_(items), Product.image_url.isnot(None))) if items else {}
    for chat in chats:
        chat["image"] = images.get(chat["item_id"])
    return {"chats": ebay_extras_service.newest_first(chats), "notices": ebay_extras_service.newest_first(notices),
            "errors": errors, "ai_configured": ai_reply_service.configured(), "ai_auto": tenant.ai_chat_enabled}


# [BITTE ERGÄNZEN: …], or a mark of masked data such as [SENDUNGSNUMMER]: nothing a buyer should read
_PLACEHOLDER = re.compile(r"\[\s*[^\W\d_][^\]]*\]|\[BITTE", re.I)


class ReplyIn(BaseModel):
    account_id: UUID
    message_id: str = Field(min_length=1, max_length=50)
    text: str = Field(min_length=1, max_length=buyer_chat_service.MAX_REPLY)


@router.post("/reply")
def reply(body: ReplyIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Sends the seller's answer to the member. Only called by the send button."""
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="Bitte einen Text eingeben.")
    left = _PLACEHOLDER.search(text)
    if left:
        raise HTTPException(status_code=422, detail=f"Bitte zuerst {left[0]} ersetzen oder löschen.")
    account = db.query(EbayAccount).filter(EbayAccount.id == body.account_id,
                                           EbayAccount.tenant_id == current_user.tenant_id,
                                           EbayAccount.status == "CONNECTED").first()
    if not account:
        raise HTTPException(status_code=404, detail="Kein verbundenes eBay-Konto gefunden.")
    try:
        buyer_chat_service.reply(account, db, body.message_id, text)
    except httpx.HTTPError as exc:  # it may have arrived all the same
        raise HTTPException(status_code=504, detail="eBay hat nicht geantwortet. Bitte bei eBay prüfen, ob die "
                                                    "Nachricht angekommen ist, bevor du sie noch einmal sendest.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=f"Nicht gesendet. eBay meldet: {exc}")
    return {"sent": True}


class ChatLine(BaseModel):
    mine: bool
    text: str = Field(min_length=1, max_length=4000)


class AssistIn(BaseModel):
    messages: list[ChatLine] = Field(min_length=1, max_length=ai_reply_service.CHAT_LINES)  # oldest first
    target: str | None = None  # the language the seller reads in; null = no translation
    partner: str | None = None  # only used to mask the name, never sent
    own_purchase: bool = False
    draft: bool = True
    account_id: UUID | None = None  # with item_id: which eBay site, so which language the answer needs
    item_id: str | None = Field(None, pattern=r"^\d{1,20}$")


@router.post("/assist")
def assist(body: AssistIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """What the seller asked for: the conversation translated, an answer drafted, or both. The answer is in
    the language of the eBay site. Sends nothing to the buyer; only the masked texts go to the AI service."""
    if not body.target and not body.draft:
        raise HTTPException(status_code=422, detail="Bitte eine Sprache wählen oder einen Vorschlag anfordern.")
    language = buyer_chat_service.HOME_LANGUAGE
    if body.draft and body.account_id and ai_reply_service.configured():
        account = db.query(EbayAccount).filter(EbayAccount.id == body.account_id,
                                               EbayAccount.tenant_id == current_user.tenant_id,
                                               EbayAccount.status == "CONNECTED").first()
        if account:
            language = buyer_chat_service.site_language(account, db, body.item_id)
    try:
        return ai_reply_service.assist([m.model_dump() for m in body.messages], body.target,
                                       [body.partner] if body.partner else None, body.own_purchase, body.draft,
                                       language)
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


class DeleteIn(BaseModel):
    account_id: UUID
    message_ids: list[str] = Field(min_length=1, max_length=100)


@router.post("/delete")
def delete(body: DeleteIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Deletes a conversation's messages from the seller's own eBay mailbox.
    Only called by the delete button after its in-page confirmation. The buyer's
    copy stays - eBay cannot recall messages."""
    ids = [i.strip() for i in body.message_ids if i and i.strip()]
    if not ids or any(len(i) > 50 for i in ids):
        raise HTTPException(status_code=422, detail="Keine gültige Nachricht zum Löschen angegeben.")
    account = db.query(EbayAccount).filter(EbayAccount.id == body.account_id,
                                           EbayAccount.tenant_id == current_user.tenant_id,
                                           EbayAccount.status == "CONNECTED").first()
    if not account:
        raise HTTPException(status_code=404, detail="Kein verbundenes eBay-Konto gefunden.")
    try:
        deleted = buyer_chat_service.delete_messages(account, db, ids)
    except httpx.HTTPError as exc:  # unknown outcome: say so, delete nothing locally
        raise HTTPException(status_code=504, detail="eBay hat nicht geantwortet. Bitte bei eBay prüfen, ob die "
                                                    "Nachrichten gelöscht sind.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=f"Nicht gelöscht. eBay meldet: {exc}")
    return {"deleted": deleted}
