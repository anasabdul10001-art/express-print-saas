"""Automatic acknowledgement of buyer messages (auto_ack_service.py): what went out lately."""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.auto_ack import EbayAutoAck
from app.models.ebay_account import EbayAccount
from app.models.user import User
from app.services import auto_ack_service

router = APIRouter(prefix="/ebay/auto-ack", tags=["ebay"])


@router.get("/log")
def recent(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The last handled buyer messages of this tenant, newest first."""
    rows = (db.query(EbayAutoAck, EbayAccount.ebay_user_id)
            .join(EbayAccount, EbayAccount.id == EbayAutoAck.ebay_account_id)
            .filter(EbayAutoAck.tenant_id == current_user.tenant_id)
            .order_by(EbayAutoAck.created_at.desc()).limit(30).all())
    return {"default_text": auto_ack_service.DEFAULT_TEXT,
            "items": [{"buyer": r.buyer, "account": account, "subject": r.subject, "status": r.status,
                       "detail": r.detail, "date": r.created_at.isoformat() if r.created_at else None}
                      for r, account in rows]}
