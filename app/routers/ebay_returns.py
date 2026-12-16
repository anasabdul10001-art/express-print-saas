"""eBay returns: the list, and the answers the seller can give from NettoDesk (ebay_return_service.py)."""

from decimal import Decimal
from typing import Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.ebay_account import EbayAccount
from app.models.user import User
from app.services import ebay_return_service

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
    return {"items": items, "errors": errors}


@router.get("/{account_id}/{return_id}/refund-preview")
def refund_preview(account_id: UUID, return_id: str = ReturnId, current_user: User = Depends(get_current_user),
                   db: Session = Depends(get_db)):
    """The amount eBay calculated, shown to the seller before the money goes back."""
    try:
        return ebay_return_service.refund_preview(_account(db, current_user, account_id), return_id, db)
    except (ebay_return_service.ReturnError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc))


class ActIn(BaseModel):
    action: Literal["approve", "received", "refund"]
    # refund: the amount the seller has confirmed; nothing is paid when eBay's amount differs
    amount: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2)


@router.post("/{account_id}/{return_id}")
def answer_return(body: ActIn, account_id: UUID, return_id: str = ReturnId,
                  current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Only called by the buttons, after the seller confirmed."""
    account = _account(db, current_user, account_id)
    try:
        return {"message": ebay_return_service.act(account, return_id, body.action, body.amount, db)}
    except ebay_return_service.AmountChanged as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except (ebay_return_service.ReturnError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc))
