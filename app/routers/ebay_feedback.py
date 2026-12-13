"""Automatic positive feedback for eBay buyers (feedback_service.py): a preview and a "run now"."""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.core.rate_limit import limiter
from app.models.ebay_account import EbayAccount
from app.models.tenant import Tenant
from app.models.user import User
from app.services import feedback_service

router = APIRouter(prefix="/ebay/feedback", tags=["ebay"])


def _accounts(db: Session, tenant_id) -> list[EbayAccount]:
    return db.query(EbayAccount).filter(EbayAccount.tenant_id == tenant_id, EbayAccount.status == "CONNECTED").all()


@router.get("/preview")
@limiter.limit("6/minute")
def preview(request: Request, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Which buyers would get feedback now. Only reads from eBay."""
    out = []
    for account in _accounts(db, current_user.tenant_id):
        try:
            sales = feedback_service.due(account, db)
            out.append({"account": account.ebay_user_id, "due": [{"buyer": s["buyer"], "title": s["title"]}
                                                                 for s in sales]})
        except Exception as exc:  # noqa: BLE001 - shown next to the account
            out.append({"account": account.ebay_user_id, "due": [], "error": str(exc)[:300]})
    return out


@router.post("/run")
@limiter.limit("2/minute")
def run_now(request: Request, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    tenant = db.get(Tenant, current_user.tenant_id)
    if not tenant.auto_feedback_enabled:
        raise HTTPException(status_code=400, detail="Die automatische Bewertung ist ausgeschaltet.")
    left = failed = 0
    for account in _accounts(db, current_user.tenant_id):
        try:
            result = feedback_service.leave(account, db, tenant.auto_feedback_text)
        except Exception:  # noqa: BLE001 - eBay not reachable for this account
            failed += 1
            continue
        left += result["left"]
        failed += result["failed"]
    return {"left": left, "failed": failed}
