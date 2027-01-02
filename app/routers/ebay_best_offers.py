"""Incoming buyer price offers (Preisvorschläge): list them, answer one
confirmed offer - accept, decline or counter, exactly eBay's own options."""

import uuid
from decimal import Decimal

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.ebay_account import EbayAccount
from app.models.user import User
from app.routers.ebay_offers import _connected
from app.services import ebay_best_offer_service as best_offers

router = APIRouter(prefix="/ebay/best-offers", tags=["ebay-best-offers"])


class RespondIn(BaseModel):
    account_id: uuid.UUID
    item_id: str = Field(..., pattern=r"^\d{9,15}$")
    best_offer_ids: list[str] = Field(..., min_length=1, max_length=50)
    action: str = Field(..., pattern=r"^(accept|decline|counter)$")
    counter_price: Decimal | None = None
    counter_quantity: int | None = Field(None, ge=1, le=10000)
    message: str = Field("", max_length=2000)
    # Must be set deliberately by the seller after the in-page confirmation.
    confirm: bool = False


@router.get("")
def list_best_offers(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    accounts = _connected(db, current_user.tenant_id).order_by(EbayAccount.connected_at).all()
    if not accounts:
        raise HTTPException(status_code=400, detail="Kein verbundenes eBay-Konto gefunden.")
    items, errors = [], []
    for account in accounts:
        name = account.ebay_user_id or "eBay"
        try:
            for offer in best_offers.list_offers(account, db):
                items.append({**offer, "account_id": str(account.id), "account": name})
        except (ValueError, httpx.HTTPError) as exc:
            errors.append(f"{name}: {exc}")
    if errors and len(errors) == len(accounts):
        raise HTTPException(status_code=502, detail="; ".join(errors))
    items.sort(key=lambda o: o["expires_at"] or "9999")
    return {"items": items, "errors": errors}


@router.post("/respond")
def respond(payload: RespondIn, current_user: User = Depends(get_current_user),
            db: Session = Depends(get_db)):
    if not payload.confirm:
        raise HTTPException(status_code=400,
                            detail="Die Antwort auf den Preisvorschlag muss ausdrücklich bestätigt werden.")
    account = _connected(db, current_user.tenant_id).filter(
        EbayAccount.id == payload.account_id).first()
    if not account:
        raise HTTPException(status_code=404, detail="eBay-Konto nicht gefunden.")
    try:
        return best_offers.respond(
            account, db, item_id=payload.item_id, best_offer_ids=payload.best_offer_ids,
            action=payload.action, counter_price=payload.counter_price,
            counter_quantity=payload.counter_quantity, message=payload.message)
    except (ValueError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail=str(exc))
