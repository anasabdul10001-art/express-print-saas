from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.plan import Plan
from app.models.tenant import Tenant
from app.models.user import User
from app.models.market_research import TrackedSearch
from app.models.seller_watch import WatchedItem, WatchedSeller
from app.services import plan_features, plan_limit
from app.schemas.tenant import LabelPaperUpdate, NotificationSettings, PrintModeUpdate, TenantOut, TenantUpdate

router = APIRouter(prefix="/tenants", tags=["tenants"])


def _with_plan_name(db: Session, tenant: Tenant) -> TenantOut:
    plan = db.query(Plan).filter(Plan.id == tenant.plan_id).first() if tenant.plan_id else None
    out = TenantOut.model_validate(tenant)
    out.plan_name = plan.name if plan else None
    out.order_limit = plan_limit.order_limit(db, tenant.id)[0]
    out.orders_used = plan_limit.used_this_month(db, tenant.id)
    found = plan_features.limits(db, tenant.id)
    out.seller_watch_limit = found["seller_watch_limit"]
    out.item_watch_limit = found["item_watch_limit"]
    out.tracked_search_limit = found["tracked_search_limit"]
    out.accounting_enabled = found["accounting_enabled"]
    out.sellers_watched = db.query(WatchedSeller).filter(WatchedSeller.tenant_id == tenant.id).count()
    out.items_watched = db.query(WatchedItem).filter(WatchedItem.tenant_id == tenant.id).count()
    out.searches_tracked = db.query(TrackedSearch).filter(TrackedSearch.tenant_id == tenant.id).count()
    return out


@router.get("/me", response_model=TenantOut)
def get_my_tenant(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    tenant = db.query(Tenant).filter(Tenant.id == current_user.tenant_id).first()
    return _with_plan_name(db, tenant)


@router.patch("/me", response_model=TenantOut)
def update_my_tenant(
    payload: TenantUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tenant = db.query(Tenant).filter(Tenant.id == current_user.tenant_id).first()
    update_data = payload.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(tenant, field, value)
    db.commit()
    db.refresh(tenant)
    return tenant


@router.patch("/me/print-mode", response_model=TenantOut)
def update_print_mode(
    payload: PrintModeUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tenant = db.query(Tenant).filter(Tenant.id == current_user.tenant_id).first()
    tenant.print_mode = payload.print_mode
    db.commit()
    db.refresh(tenant)
    return tenant


@router.patch("/me/label-paper", response_model=TenantOut)
def update_label_paper(
    payload: LabelPaperUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tenant = db.query(Tenant).filter(Tenant.id == current_user.tenant_id).first()
    tenant.label_paper = payload.label_paper
    db.commit()
    db.refresh(tenant)
    return tenant


@router.patch("/me/notifications", response_model=TenantOut)
def update_notifications(
    payload: NotificationSettings,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Automatic buyer feedback on eBay, replies to their feedback, the automatic acknowledgement of buyer messages
    and the morning e-mail with the open alerts."""
    tenant = db.query(Tenant).filter(Tenant.id == current_user.tenant_id).first()
    for field, value in payload.model_dump(exclude_unset=True).items():
        if field in ("auto_feedback_text", "auto_feedback_reply_text", "auto_ack_text"):
            value = (value or "").strip() or None
        elif value is None:
            continue
        elif field == "auto_ack_enabled" and value and not tenant.auto_ack_enabled:
            # only messages that arrive from now on are answered, never the old inbox
            tenant.auto_ack_since = datetime.now(timezone.utc)
        setattr(tenant, field, value)
    db.commit()
    db.refresh(tenant)
    return _with_plan_name(db, tenant)
