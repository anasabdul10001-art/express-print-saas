"""eBay returns: the list, and the answers the seller can give from NettoDesk (ebay_return_service.py)."""

from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.ebay_account import EbayAccount
from app.models.tenant import Tenant
from app.models.user import User
from app.services import ai_reply_service, buyer_chat_service, ebay_return_service, return_message_service

router = APIRouter(prefix="/ebay/returns", tags=["ebay"])

ReturnId = Path(pattern=r"^\d{1,30}$")  # goes into eBay's URL


def _account(db: Session, user: User, account_id: UUID) -> EbayAccount:
    account = db.query(EbayAccount).filter(EbayAccount.id == account_id, EbayAccount.tenant_id == user.tenant_id,
                                           EbayAccount.status == "CONNECTED").first()
    if not account:
        raise HTTPException(status_code=404, detail="Kein verbundenes eBay-Konto gefunden.")
    return account


@router.get("")
def list_returns(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    accounts = db.query(EbayAccount).filter(EbayAccount.tenant_id == current_user.tenant_id,
                                            EbayAccount.status == "CONNECTED").order_by(EbayAccount.connected_at).all()
    if not accounts:
        raise HTTPException(status_code=400, detail="Kein verbundenes eBay-Konto gefunden.")
    items, errors = [], []
    for account in accounts:
        name = account.ebay_user_id or "eBay"
        try:
            items += [dict(r, account=name) for r in ebay_return_service.fetch(account, db)]
        except (ebay_return_service.ReturnError, ValueError, httpx.HTTPError) as exc:
            errors.append(f"{name}: {exc}")
    for item in items:
        item["stage"] = return_message_service.stage(item.pop("status_code"), bool(item["refunded"] or item["refund_sent"]))
    tenant = db.get(Tenant, current_user.tenant_id)
    return {"items": items, "errors": errors, "messages": return_message_service.messages_for(tenant),
            "stages": return_message_service.STAGES, "escalate_reasons": ebay_return_service.ESCALATE_REASONS,
            "ai_configured": ai_reply_service.configured()}


class MessageTemplate(BaseModel):
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
    stage: Literal[tuple(return_message_service.STAGES)]
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=return_message_service.MAX_TEXT)]


class MessageTemplatesIn(BaseModel):
    messages: list[MessageTemplate] | None = Field(max_length=return_message_service.MAX_MESSAGES)  # null: the defaults again


@router.put("/messages")
def save_messages(body: MessageTemplatesIn, current_user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    """The seller's fixed messages. Sends nothing."""
    tenant = db.get(Tenant, current_user.tenant_id)
    tenant.return_messages = None if body.messages is None else [m.model_dump() for m in body.messages]
    db.commit()
    return {"messages": return_message_service.messages_for(tenant)}


@router.get("/{account_id}/{return_id}/refund-preview")
def refund_preview(account_id: UUID, return_id: str = ReturnId, current_user: User = Depends(get_current_user),
                   db: Session = Depends(get_db)):
    """The amount eBay calculated, shown to the seller before the money goes back."""
    try:
        return ebay_return_service.refund_preview(_account(db, current_user, account_id), return_id, db)
    except (ebay_return_service.ReturnError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc))


class ActIn(BaseModel):
    action: Literal[tuple(ebay_return_service.ACTIONS)]
    # refund, partial: the amount the seller has confirmed; nothing is paid when eBay's full amount differs
    amount: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2)
    total: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2)  # eBay's full amount as shown
    text: Annotated[str, StringConstraints(strip_whitespace=True, max_length=return_message_service.MAX_TEXT)] = ""
    reason: Literal[tuple(ebay_return_service.ESCALATE_REASONS)] | None = None


# These fixed paths must stay above "/{account_id}/{return_id}", which would otherwise catch them.
class BuyerMessageIn(BaseModel):
    buyer: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


@router.get("/{account_id}/verlauf")
def buyer_verlauf(account_id: UUID, buyer: str, current_user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    """Verlauf: the message thread with this buyer. eBay's Post-Order API has
    no history for the return/inquiry itself, so the thread is shown and
    labelled as the conversation with the buyer."""
    account = _account(db, current_user, account_id)
    try:
        chat = buyer_chat_service.thread(account, db, buyer)
    except (ValueError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"buyer": buyer, "messages": chat["messages"] if chat else [],
            "can_reply": bool(chat and chat.get("reply_to"))}


@router.post("/{account_id}/buyer-message")
def message_buyer(body: BuyerMessageIn, account_id: UUID, current_user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    """Nachricht senden to a buyer (inquiry/return), as a reply to their
    newest answerable message - eBay allows no cold messages."""
    account = _account(db, current_user, account_id)
    try:
        buyer_chat_service.message_buyer(account, db, body.buyer, body.text)
    except (ValueError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"sent": True}


@router.post("/{account_id}/{return_id}")
def answer_return(body: ActIn, account_id: UUID, return_id: str = ReturnId,
                  current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Only called by the buttons, after the seller confirmed."""
    account = _account(db, current_user, account_id)
    try:
        return {"message": ebay_return_service.act(account, return_id, body.action, body.amount, db,
                                                   total_seen=body.total, text=body.text, reason=body.reason)}
    except ebay_return_service.AmountChanged as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except (ebay_return_service.ReturnError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc))


class MessageIn(BaseModel):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=return_message_service.MAX_TEXT)]


@router.post("/{account_id}/{return_id}/message")
def send_message(body: MessageIn, account_id: UUID, return_id: str = ReturnId,
                 current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Only called by the send button, after the seller confirmed."""
    account = _account(db, current_user, account_id)
    try:
        return_message_service.send(account, return_id, body.text, db)
    except (ebay_return_service.ReturnError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"sent": True}
