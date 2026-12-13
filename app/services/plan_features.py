"""
The plan's services besides printing (printing itself: plan_limit.py): how many eBay sellers and
products an account may watch, how many searches it may track every day, and whether the
accounting pages are included. Every number is set per plan in the admin panel.

No plan = no limits beyond the general maximum (the operator's own account has no plan).
A plan without a watch number falls back to that general maximum from the settings; a plan
without a search number allows any number of searches.
"""

from fastapi import Depends, HTTPException
from sqlalchemy.orm import Session

from app.config import settings
from app.core.deps import get_current_user, get_db
from app.models.plan import Plan
from app.models.tenant import Tenant
from app.models.user import User

LIMIT_STATUS = 403  # not 402: that one sends the browser to the plans page (trial-guard.js)
FULL_STATUS = 409  # a watch list is full: same answer as before plans had their own numbers
UPGRADE = "Wechsle unter „Preise“ in einen größeren Plan."


def plan_of(db: Session, tenant_id) -> Plan | None:
    return db.query(Plan).join(Tenant, Tenant.plan_id == Plan.id).filter(Tenant.id == tenant_id).first()


def limits(db: Session, tenant_id) -> dict:
    """Every service limit of the account's plan; None = unlimited."""
    plan = plan_of(db, tenant_id)
    sellers = plan.seller_watch_limit if plan and plan.seller_watch_limit is not None else None
    items = plan.item_watch_limit if plan and plan.item_watch_limit is not None else None
    return {
        "plan_name": plan.name if plan else None,
        "seller_watch_limit": settings.seller_watch_max_per_tenant if sellers is None else sellers,
        "item_watch_limit": settings.item_watch_max_per_tenant if items is None else items,
        "tracked_search_limit": plan.tracked_search_limit if plan else None,
        "accounting_enabled": plan.accounting_enabled if plan else True,
    }


def check_room(db: Session, tenant_id, key: str, used: int, what: str) -> None:
    """Refuses a new watched seller / product / tracked search once the plan's number is reached."""
    found = limits(db, tenant_id)
    limit = found[key]
    if limit is not None and used >= limit:
        plan = f" (Plan „{found['plan_name']}“)" if found["plan_name"] else ""
        if limit == 0:
            detail = f"{what} sind in deinem Plan{plan} nicht enthalten. {UPGRADE}"
        else:
            detail = (f"Höchstens {limit} {what} gleichzeitig{plan}. Bitte zuerst einen Eintrag entfernen "
                      f"oder {UPGRADE[0].lower()}{UPGRADE[1:]}")
        raise HTTPException(status_code=FULL_STATUS, detail=detail)


def require_accounting(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> User:
    """Route dependency for the accounting pages (EÜR, UStVA, EKS, expenses, profit summary)."""
    found = limits(db, current_user.tenant_id)
    if not found["accounting_enabled"]:
        raise HTTPException(status_code=LIMIT_STATUS,
                            detail=f"Die Buchhaltung ist in deinem Plan „{found['plan_name']}“ nicht enthalten. {UPGRADE}")
    return current_user
