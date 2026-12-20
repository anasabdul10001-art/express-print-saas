"""
The plan's monthly order limit (Plan.order_limit), counted where the service is used: printing.

An order counts once, the first time it is printed or gets a stamp. Reprints of an order that was
already printed (or got a stamp) never count again and are never blocked. Test prints without an order
do not count. The month is the calendar month in Germany.

No plan or a plan without a limit = unlimited (the operator's own account has no plan).
The check runs before anything is paid (DHL label, Deutsche Post stamp), so a blocked order costs nothing.
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import union
from sqlalchemy.orm import Session

from app.models.internetmarke import InternetmarkePurchase
from app.models.plan import Plan
from app.models.print_job import PrintJob
from app.models.tenant import Tenant
from app.services import customer_deal

BERLIN = ZoneInfo("Europe/Berlin")
LIMIT_STATUS = 403  # not 402: that one sends the browser to the plans page (trial-guard.js)


def month_start(now: datetime | None = None) -> datetime:
    now = (now or datetime.now(BERLIN)).astimezone(BERLIN)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def order_limit(db: Session, tenant_id) -> tuple[int | None, str | None]:
    """(limit, plan name). limit None = unlimited."""
    plan = (db.query(Plan).join(Tenant, Tenant.plan_id == Plan.id)
            .filter(Tenant.id == tenant_id).first())
    return customer_deal.limit(db.get(Tenant, tenant_id), plan, "order_limit"), plan.name if plan else None


def _counted_orders(tenant_id, since=None):
    jobs = PrintJob.__table__.c
    stamps = InternetmarkePurchase.__table__.c
    printed = (PrintJob.__table__.select().with_only_columns(jobs.order_id)
               .where(jobs.tenant_id == tenant_id, jobs.order_id.isnot(None)))
    bought = (InternetmarkePurchase.__table__.select().with_only_columns(stamps.order_id)
              .where(stamps.tenant_id == tenant_id, stamps.order_id.isnot(None), stamps.status == "BOUGHT"))
    if since is not None:
        printed = printed.where(jobs.created_at >= since)
        bought = bought.where(stamps.created_at >= since)
    return union(printed, bought).subquery()


def used_this_month(db: Session, tenant_id) -> int:
    """Orders printed for the first time this month (an order printed last month and again now counts once, last month)."""
    start = month_start()
    month_ids = {row[0] for row in db.execute(_counted_orders(tenant_id, start).select())}
    if not month_ids:
        return 0
    jobs = PrintJob.__table__.c
    stamps = InternetmarkePurchase.__table__.c
    earlier = set()
    earlier |= {row[0] for row in db.execute(
        PrintJob.__table__.select().with_only_columns(jobs.order_id)
        .where(jobs.tenant_id == tenant_id, jobs.order_id.in_(month_ids), jobs.created_at < start))}
    earlier |= {row[0] for row in db.execute(
        InternetmarkePurchase.__table__.select().with_only_columns(stamps.order_id)
        .where(stamps.tenant_id == tenant_id, stamps.order_id.in_(month_ids), stamps.status == "BOUGHT",
               stamps.created_at < start))}
    return len(month_ids - earlier)


def already_counted(db: Session, tenant_id, order_id) -> bool:
    """True if this order was printed or got a stamp before - a reprint, never blocked."""
    if db.query(PrintJob.id).filter(PrintJob.tenant_id == tenant_id, PrintJob.order_id == order_id).first():
        return True
    return db.query(InternetmarkePurchase.id).filter(
        InternetmarkePurchase.tenant_id == tenant_id, InternetmarkePurchase.order_id == order_id,
        InternetmarkePurchase.status == "BOUGHT").first() is not None


def limit_reached_message(limit: int, plan_name: str | None) -> str:
    plan = f" (Plan „{plan_name}“)" if plan_name else ""
    return (f"Dein Monatslimit von {limit} Bestellungen{plan} ist erreicht. Diese Bestellung wurde nicht gedruckt "
            f"und es wurde nichts gekauft. Wechsle unter „Preise“ zu einem größeren Plan - "
            f"oder warte bis zum 1. des nächsten Monats.")


def ensure_can_print(db: Session, tenant_id, order_id) -> None:
    """Raises 403 if printing this order would go over the plan's monthly limit. Reprints always pass."""
    limit, plan_name = order_limit(db, tenant_id)
    if limit is None or already_counted(db, tenant_id, order_id):
        return
    if used_this_month(db, tenant_id) >= limit:
        raise HTTPException(status_code=LIMIT_STATUS, detail=limit_reached_message(limit, plan_name))


def usage(db: Session, tenant_id) -> dict:
    limit, plan_name = order_limit(db, tenant_id)
    return {"plan_name": plan_name, "order_limit": limit, "orders_used": used_this_month(db, tenant_id),
            "month_start": month_start().date().isoformat()}
