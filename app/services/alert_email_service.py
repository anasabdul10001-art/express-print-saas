"""
The morning e-mail: once a day, from 7:00 Berlin time, every account that has it switched on
(Tenant.alert_email_enabled, on by default) gets the alerts that are open right now - the same
list as on the dashboard (alerts_service.py). No alerts = no e-mail.

Tenant.alert_email_sent_on is set before sending, in one UPDATE that only succeeds for the first
caller, so two app instances never send the same morning twice. A failed send is not repeated
that day (it is logged); the next morning tries again.
"""

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from app.config import settings
from app.core.deps import trial_expired
from app.models.tenant import Tenant
from app.models.user import User
from app.services import alerts_service, email_service

log = logging.getLogger("alert_email")
BERLIN = ZoneInfo("Europe/Berlin")
SEND_FROM_HOUR = 7
# Shown on the dashboard, but nothing to e-mail about every single morning.
NOT_EMAILED = {"missing_cost"}


def _owner_email(db: Session, tenant_id) -> str | None:
    owner = (db.query(User).filter(User.tenant_id == tenant_id, User.is_active.is_(True))
             .order_by((User.role != "owner"), User.created_at).first())
    return owner.email if owner else None


def run_due(db: Session, now: datetime | None = None) -> list[dict]:
    now = (now or datetime.now(BERLIN)).astimezone(BERLIN)
    if now.hour < SEND_FROM_HOUR:
        return []
    today = now.date()
    results = []
    candidates = [t for (t,) in db.query(Tenant.id).filter(
        Tenant.alert_email_enabled.is_(True),
        or_(Tenant.alert_email_sent_on.is_(None), Tenant.alert_email_sent_on < today)).all()]
    for tenant_id in candidates:
        claimed = db.execute(
            update(Tenant).where(Tenant.id == tenant_id, or_(Tenant.alert_email_sent_on.is_(None),
                                                             Tenant.alert_email_sent_on < today))
            .values(alert_email_sent_on=today)).rowcount
        db.commit()
        if not claimed:
            continue  # another instance took it
        tenant = db.get(Tenant, tenant_id)
        if trial_expired(tenant):
            continue
        alerts = [a for a in alerts_service.build_alerts(db, tenant_id) if a["type"] not in NOT_EMAILED]
        email = _owner_email(db, tenant_id)
        if not alerts or not email:
            continue
        try:
            email_service.send_alert_email(email, alerts, settings.frontend_url)
            results.append({"tenant": str(tenant_id), "alerts": len(alerts), "status": "sent"})
        except Exception as exc:  # noqa: BLE001 - one account must not stop the others
            log.warning("alert e-mail for %s failed: %s", tenant_id, exc)
            results.append({"tenant": str(tenant_id), "status": "failed"})
    return results
