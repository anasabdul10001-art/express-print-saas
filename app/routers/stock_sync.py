"""The shared stock of all sales channels (panel and channel numbers on the products page)."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.channel_stock import ChannelStock
from app.models.tenant import Tenant
from app.models.user import User
from app.services import channel_stock_service as service

router = APIRouter(prefix="/stock-sync", tags=["stock-sync"])


@router.get("")
def state(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    tenant = db.get(Tenant, current_user.tenant_id)
    accounts = service.connected(db, tenant.id)
    rows = db.query(ChannelStock).filter(ChannelStock.tenant_id == tenant.id).order_by(ChannelStock.channel).all() \
        if tenant.stock_sync_enabled else []
    return {
        "enabled": tenant.stock_sync_enabled, "accounts": len(accounts),
        "channels": list(dict.fromkeys(service.NAMES[channel] for channel, _ in accounts)),
        "last_run": tenant.stock_sync_at, "error": tenant.stock_sync_error,
        "rows": [{"product_id": str(r.product_id), "channel": r.channel, "quantity": r.quantity, "pending": r.pending,
                  "status": r.status, "message": r.message} for r in rows],
    }


@router.post("/preview")
def preview(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Compares only; nothing is changed on any channel."""
    _two_accounts(db, current_user)
    return service.preview(db, current_user.tenant_id)


def _two_accounts(db: Session, user: User) -> None:
    if len(service.connected(db, user.tenant_id)) < 2:
        raise HTTPException(status_code=400, detail="Dafür müssen mindestens zwei Verkaufskonten verbunden sein.")


class SwitchIn(BaseModel):
    enabled: bool
    confirm: bool = False


@router.put("")
def switch(body: SwitchIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    tenant = db.get(Tenant, current_user.tenant_id)
    if body.enabled:
        _two_accounts(db, current_user)
        if not body.confirm:
            raise HTTPException(status_code=400, detail="Das Einschalten muss ausdrücklich bestätigt werden.")
    if body.enabled != tenant.stock_sync_enabled:
        # old notes would be compared with numbers from a time nobody looked
        db.query(ChannelStock).filter(ChannelStock.tenant_id == tenant.id).delete()
    tenant.stock_sync_enabled = body.enabled
    db.commit()
    return service.run(db, tenant.id) if body.enabled else {"ran": False, "changed": 0, "failed": 0, "errors": []}


class RunIn(BaseModel):
    release_pending: bool = False


@router.post("/run")
def run(body: RunIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    result = service.run(db, current_user.tenant_id, body.release_pending)
    if not result["ran"]:
        raise HTTPException(status_code=400, detail="Der gemeinsame Bestand ist nicht eingeschaltet.")
    return result
