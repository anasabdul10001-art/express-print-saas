"""
The Super Admin's customer list: who signed up and when, their data, password, plan, price and
service limits. What the agreed price and limits do is in app/services/customer_deal.py.

One account (tenant) has one user, its owner, created at sign-up. Accounts of a Super Admin are
listed but never changed here.
"""

import uuid
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.deps import get_current_superadmin, get_db, trial_expired
from app.core.security import hash_password
from app.models.invoice import Invoice
from app.models.market_research import TrackedSearch
from app.models.password_reset_token import PasswordResetToken
from app.models.plan import Plan
from app.models.seller_watch import WatchedItem, WatchedSeller
from app.models.tenant import Tenant
from app.models.user import User
from app.routers.auth import issue_password_reset_link
from app.routers.billing import checked_billing_profile
from app.schemas.admin_customer import (
    CustomerActive, CustomerDetailOut, CustomerOut, CustomerPassword, CustomerPermissions, CustomerPlan,
    CustomerUpdate,
)
from app.schemas.tenant import BillingProfile, BillingProfileOut
from app.services import customer_deal, plan_features, plan_limit
from app.services.billing_service import billing_profile_complete, today
from app.services.email_service import send_password_reset_email

router = APIRouter(prefix="/admin/customers", tags=["admin"])
BERLIN = ZoneInfo("Europe/Berlin")


def _last_day(end: datetime | None) -> date | None:
    """Access ending at midnight ends with the day before."""
    return (end - timedelta(microseconds=1)).astimezone(BERLIN).date() if end else None


def _state(tenant: Tenant, owner: User, plan: Plan | None) -> str:
    if owner.is_superadmin:
        return "admin"
    if not owner.is_active:
        return "blocked"
    if trial_expired(tenant):
        return "expired"
    if tenant.subscription_status == "active":
        # PayPal pays one month at a time and nothing reports the end; Stripe reports it itself.
        over = (not tenant.has_stripe_subscription and tenant.current_period_end is not None
                and tenant.current_period_end < datetime.now(timezone.utc))
        return "unpaid" if over else "paid"
    if tenant.subscription_status in ("past_due", "unpaid", "incomplete"):
        return "unpaid"
    if customer_deal.special_price(tenant, plan) == 0:
        return "free"
    return "trial" if tenant.trial_ends_at and tenant.custom_price_monthly is None else "open"


def _summary(tenant: Tenant, owner: User, plan: Plan | None) -> dict:
    return {
        "id": tenant.id, "full_name": owner.full_name, "email": owner.email, "company_name": tenant.company_name,
        "registered_at": owner.created_at, "state": _state(tenant, owner, plan),
        "plan_id": tenant.plan_id, "plan_name": plan.name if plan else None,
        "plan_price": plan.price_monthly if plan else None, "price": customer_deal.price_for(tenant, plan),
        "currency": plan.currency if plan else "EUR",
        "is_special_price": customer_deal.special_price(tenant, plan) is not None,
        "access_until": _last_day(tenant.trial_ends_at),
    }


def _permissions(db: Session, tenant: Tenant, plan: Plan | None) -> dict:
    own = tenant.plan_overrides or {}
    in_force = plan_features.limits(db, tenant.id)
    in_force["order_limit"] = plan_limit.order_limit(db, tenant.id)[0]
    used = {"order_limit": plan_limit.used_this_month(db, tenant.id)}
    for key, model in (("seller_watch_limit", WatchedSeller), ("item_watch_limit", WatchedItem),
                       ("tracked_search_limit", TrackedSearch)):
        used[key] = db.query(model).filter(model.tenant_id == tenant.id).count()
    return {key: {"plan": getattr(plan, key) if plan else None, "own": key in own,
                  "value": in_force[key], "used": used.get(key)}
            for key in (*customer_deal.NUMBER_KEYS, "accounting_enabled")}


def _find(db: Session, tenant_id: uuid.UUID) -> tuple[Tenant, User]:
    tenant = db.get(Tenant, tenant_id)
    owner = (db.query(User).filter(User.tenant_id == tenant_id).order_by(User.created_at.asc()).first()
             if tenant else None)
    if not owner:
        raise HTTPException(status_code=404, detail="Kunde nicht gefunden")
    return tenant, owner


def _find_to_change(db: Session, tenant_id: uuid.UUID) -> tuple[Tenant, User]:
    tenant, owner = _find(db, tenant_id)
    if db.query(User.id).filter(User.tenant_id == tenant_id, User.is_superadmin.is_(True)).first():
        raise HTTPException(status_code=403, detail="Admin-Konten werden hier nicht geändert.")
    return tenant, owner


def _detail(db: Session, tenant: Tenant, owner: User) -> CustomerDetailOut:
    plan = db.get(Plan, tenant.plan_id) if tenant.plan_id else None
    return CustomerDetailOut(
        **_summary(tenant, owner, plan), country_code=tenant.country_code,
        billing=BillingProfileOut(**{key: getattr(tenant, key) for key in BillingProfile.model_fields},
                                  complete=billing_profile_complete(tenant)),
        admin_note=tenant.admin_note, subscription_status=tenant.subscription_status,
        stripe_running=customer_deal.stripe_running(tenant), paid_until=_last_day(tenant.current_period_end),
        permissions=_permissions(db, tenant, plan))


@router.get("", response_model=list[CustomerOut])
def list_customers(
    current_user: User = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    rows = (db.query(Tenant, User, Plan).join(User, User.tenant_id == Tenant.id)
            .outerjoin(Plan, Plan.id == Tenant.plan_id).order_by(User.created_at.asc()).all())
    owners = {}
    for tenant, user, plan in rows:
        owners.setdefault(tenant.id, _summary(tenant, user, plan))
    return list(reversed(owners.values()))


@router.get("/{tenant_id}", response_model=CustomerDetailOut)
def get_customer(
    tenant_id: uuid.UUID,
    current_user: User = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    return _detail(db, *_find(db, tenant_id))


@router.patch("/{tenant_id}", response_model=CustomerDetailOut)
def update_customer(
    tenant_id: uuid.UUID,
    payload: CustomerUpdate,
    current_user: User = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    tenant, owner = _find_to_change(db, tenant_id)
    sent = payload.model_fields_set
    if "email" in sent and payload.email and payload.email != owner.email:
        if db.query(User.id).filter(func.lower(User.email) == payload.email.lower(), User.id != owner.id).first():
            raise HTTPException(status_code=409, detail="Diese E-Mail-Adresse wird bereits verwendet.")
        owner.email = payload.email
        _drop_reset_links(db, owner)  # a link sent to the old address must not open the account any more
    if "full_name" in sent:
        owner.full_name = (payload.full_name or "").strip() or None
    if payload.company_name is not None:
        if not payload.company_name.strip():
            raise HTTPException(status_code=400, detail="Bitte einen Firmennamen angeben.")
        tenant.company_name = payload.company_name.strip()
    if payload.country_code:
        tenant.country_code = payload.country_code
    if "admin_note" in sent:
        tenant.admin_note = (payload.admin_note or "").strip() or None
    if payload.billing is not None:
        # All empty = no invoice address yet; a started one has to be complete.
        empty = not any((value or "").strip() for key, value in payload.billing.model_dump().items()
                        if key != "billing_country")
        values = dict.fromkeys(BillingProfile.model_fields) if empty else checked_billing_profile(payload.billing)
        for key, value in values.items():
            setattr(tenant, key, value or None)
    db.commit()
    return _detail(db, tenant, owner)


@router.put("/{tenant_id}/plan", response_model=CustomerDetailOut)
def set_customer_plan(
    tenant_id: uuid.UUID,
    payload: CustomerPlan,
    current_user: User = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    """Takes effect at once. Nothing is charged and no invoice is issued here."""
    tenant, owner = _find_to_change(db, tenant_id)
    if customer_deal.stripe_running(tenant):
        raise HTTPException(status_code=409, detail="Für dieses Konto läuft ein Abo über Stripe, das weiter abbucht. "
                                                    "Bitte zuerst das Abo in Stripe beenden.")
    plan = db.get(Plan, payload.plan_id) if payload.plan_id else None
    if payload.plan_id and not plan:
        raise HTTPException(status_code=404, detail="Plan nicht gefunden")
    if payload.price_mode != "plan" and not plan:
        raise HTTPException(status_code=400, detail="Bitte zuerst einen Plan auswählen.")
    if payload.price_mode == "custom" and payload.custom_price is None:
        raise HTTPException(status_code=400, detail="Bitte den Preis für diesen Kunden angeben.")
    if payload.access_until and payload.access_until < today():
        raise HTTPException(status_code=400, detail="Das Datum liegt in der Vergangenheit. Zum Aussperren bitte "
                                                    "das Konto sperren.")

    tenant.plan_id = plan.id if plan else None
    tenant.custom_price_monthly = {"plan": None, "free": 0, "custom": payload.custom_price}[payload.price_mode]
    tenant.trial_ends_at = (datetime.combine(payload.access_until + timedelta(days=1), time.min, BERLIN)
                            if payload.access_until else None)
    if payload.price_mode == "free":
        tenant.subscription_status = None  # no longer a paying account
    db.commit()
    return _detail(db, tenant, owner)


@router.put("/{tenant_id}/permissions", response_model=CustomerDetailOut)
def set_customer_permissions(
    tenant_id: uuid.UUID,
    payload: CustomerPermissions,
    current_user: User = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    """Replaces all of this customer's own values; whatever is not sent follows the plan."""
    tenant, owner = _find_to_change(db, tenant_id)
    tenant.plan_overrides = payload.model_dump(exclude_unset=True) or None
    db.commit()
    return _detail(db, tenant, owner)


def _drop_reset_links(db: Session, owner: User) -> None:
    db.query(PasswordResetToken).filter(PasswordResetToken.user_id == owner.id).delete()


@router.post("/{tenant_id}/password", status_code=204)
def set_customer_password(
    tenant_id: uuid.UUID,
    payload: CustomerPassword,
    current_user: User = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    """The customer gets no e-mail about it: the admin passes the new password on."""
    _, owner = _find_to_change(db, tenant_id)
    owner.password_hash = hash_password(payload.new_password)
    _drop_reset_links(db, owner)
    db.commit()


@router.post("/{tenant_id}/password-link", status_code=204)
def send_customer_password_link(
    tenant_id: uuid.UUID,
    current_user: User = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    """E-mails the customer the usual link to choose a new password."""
    _, owner = _find_to_change(db, tenant_id)
    link = issue_password_reset_link(db, owner)
    try:
        send_password_reset_email(owner.email, link)
    except RuntimeError as err:
        raise HTTPException(status_code=502, detail=f"E-Mail-Versand fehlgeschlagen: {err}")


@router.put("/{tenant_id}/active", response_model=CustomerDetailOut)
def set_customer_active(
    tenant_id: uuid.UUID,
    payload: CustomerActive,
    current_user: User = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    """Blocked: no sign-in, and an open session ends with its next request. Nothing is deleted."""
    tenant, owner = _find_to_change(db, tenant_id)
    owner.is_active = payload.active
    db.commit()
    return _detail(db, tenant, owner)


@router.delete("/{tenant_id}", status_code=204)
def delete_customer(
    tenant_id: uuid.UUID,
    current_user: User = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    """Deletes the customer account with all its data (tenant cascade). Admin accounts are
    never deleted here, so neither oneself nor another Super Admin. Accounts with invoices
    that have to be kept, or a running Stripe subscription, are refused: block them instead."""
    if tenant_id == current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Das eigene Konto kann hier nicht gelöscht werden.")
    tenant, _owner = _find_to_change(db, tenant_id)
    if customer_deal.stripe_running(tenant):
        raise HTTPException(status_code=409, detail="Für dieses Konto läuft ein Abo über Stripe, das weiter abbucht. "
                                                    "Bitte zuerst das Abo in Stripe beenden.")
    if db.query(Invoice.id).filter(Invoice.tenant_id == tenant_id).first():
        raise HTTPException(status_code=409, detail="Für dieses Konto gibt es Rechnungen, die aufbewahrt werden "
                                                    "müssen. Es kann nicht gelöscht werden; bitte stattdessen sperren.")
    db.delete(tenant)
    db.commit()
