"""
Accounting overview: income from orders, eBay fees, cost of goods and the
manually entered expenses, for any period, grouped by day/week/month/year.

Definitions (management view, not a tax return):
- revenue      = sum(unit_price * quantity) of non-canceled orders, by sale date
- refunds      = money paid back to buyers (eBay payment summary / manual)
- return_shipping = what the seller paid to get returned items back
- ebay_fees    = fees eBay charged for those orders (Finances API)
- goods_cost   = per order item the cost snapshot (purchase + supplier
                 shipping + packaging) * quantity; 0 for a refunded order
                 whose item came back to stock (nothing was lost). Pieces
                 sent again as a replacement count here too, on the sale
                 day like every other cost of that order.
- expenses     = manually entered costs (electricity, internet, ...) by date
- shipping_labels = labels of the own DHL contract or uploaded PDFs, label costs bought through eBay (Finances API) plus the Deutsche
                 Post stamps bought through NettoDesk: with their order; a stamp kept
                 for a later order (or whose order is gone) on the day it was bought.
                 Replacement postage paid outside NettoDesk counts here as well.
- net_profit   = revenue - refunds - ebay_fees - goods_cost - return_shipping - shipping_labels - expenses
Do NOT also enter goods purchases as expenses: they are already counted
through the product costs.
"""

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.core.deps import get_current_user, get_db
from app.models.expense import Expense
from app.models.internetmarke import InternetmarkePurchase
from app.models.order import Order
from app.models.replacement import ReplacementShipment
from app.models.tenant import Tenant
from app.models.user import User
from app.services import plan_features
from app.services import order_money

router = APIRouter(prefix="/accounting", tags=["accounting"])

BERLIN = ZoneInfo("Europe/Berlin")
ZERO = Decimal("0")
MAX_DAYS = 3660


VAT_RATE = Decimal("19")


class VatSettingsIn(BaseModel):
    vat_mode: Literal["kleinunternehmer", "regular"]


def _tenant(db: Session, user: User) -> Tenant:
    return db.query(Tenant).filter(Tenant.id == user.tenant_id).one()


@router.get("/vat-settings")
def get_vat_settings(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return {"vat_mode": _tenant(db, current_user).vat_mode, "rate": str(VAT_RATE)}


@router.put("/vat-settings")
def set_vat_settings(payload: VatSettingsIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    tenant = _tenant(db, current_user)
    tenant.vat_mode = payload.vat_mode
    db.commit()
    return {"vat_mode": tenant.vat_mode, "rate": str(VAT_RATE)}


def _sale_date(order: Order) -> date:
    moment = order.ordered_at or order.created_at
    return moment.astimezone(BERLIN).date()


def _period_key(day: date, group_by: str) -> tuple[str, str]:
    """(sortable key, label) of the bucket a day belongs to."""
    if group_by == "day":
        return day.isoformat(), day.strftime("%d.%m.%Y")
    if group_by == "week":
        monday = day - timedelta(days=day.weekday())
        return monday.isoformat(), f"KW {monday.isocalendar()[1]} ({monday.strftime('%d.%m.')})"
    if group_by == "month":
        return day.strftime("%Y-%m"), day.strftime("%m/%Y")
    if group_by == "year":
        return str(day.year), str(day.year)
    return "all", "Gesamt"


def _blank():
    return {"revenue": ZERO, "refunds": ZERO, "return_shipping": ZERO, "shipping_labels": ZERO, "ebay_fees": ZERO, "goods_cost": ZERO, "expenses": ZERO, "orders": 0, "replacement_cost": ZERO}


@router.get("/summary", dependencies=[Depends(plan_features.require_accounting)])
def summary(
    start: date,
    end: date,
    group_by: Literal["day", "week", "month", "year", "none"] = Query("none"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tenant_mode = _tenant(db, current_user).vat_mode
    if end < start:
        raise HTTPException(status_code=400, detail="Das Enddatum liegt vor dem Startdatum.")
    if (end - start).days > MAX_DAYS:
        raise HTTPException(status_code=400, detail="Zeitraum zu lang (maximal 10 Jahre).")

    # Pull a day of slack on each side, then filter by the Berlin date.
    lo = datetime.combine(start - timedelta(days=1), datetime.min.time()).replace(tzinfo=BERLIN)
    hi = datetime.combine(end + timedelta(days=2), datetime.min.time()).replace(tzinfo=BERLIN)
    orders = (
        db.query(Order)
        .options(joinedload(Order.items), joinedload(Order.replacements).joinedload(ReplacementShipment.items))
        .filter(
            Order.tenant_id == current_user.tenant_id,
            Order.status != "canceled",
            func.coalesce(Order.ordered_at, Order.created_at) >= lo,
            func.coalesce(Order.ordered_at, Order.created_at) < hi,
        )
        .all()
    )

    buckets: dict[str, dict] = defaultdict(_blank)
    labels: dict[str, str] = {}
    totals = _blank()
    missing_cost = missing_fees = missing_labels = refunded_orders = 0

    def add(day: date, field: str, amount, orders_inc: int = 0):
        key, label = _period_key(day, group_by)
        labels[key] = label
        buckets[key][field] += amount
        buckets[key]["orders"] += orders_inc
        totals[field] += amount
        totals["orders"] += orders_inc

    for order in orders:
        day = _sale_date(order)
        if not (start <= day <= end):
            continue
        revenue = order_money.revenue(order)
        goods = order_money.goods(order)
        if any(i.purchase_price is None for i in order.items) or any(
                r.cost_missing for r in order_money.replacements(order)):
            missing_cost += 1
        if order.ebay_fees is None:
            missing_fees += 1
        if order_money.label_price_missing(order):
            missing_labels += 1
        refund = order_money.refund(order)
        add(day, "revenue", revenue, 1)
        add(day, "refunds", refund)
        add(day, "return_shipping", order.return_shipping_cost or ZERO)
        add(day, "shipping_labels", order_money.labels(order))
        if refund > 0:
            refunded_orders += 1
        add(day, "goods_cost", goods)
        add(day, "ebay_fees", order_money.fees(order))
        # Already inside goods_cost/shipping_labels above; shown apart so the
        # seller sees what replacements ate, never added a second time.
        add(day, "replacement_cost", order_money.replacement_cost(order))

    # Stamps that belong to no order right now (kept for the next order, or the order is gone): paid all
    # the same, so they count on the day they were bought. Once given to an order they count with it.
    for purchase in (
        db.query(InternetmarkePurchase)
        .filter(InternetmarkePurchase.tenant_id == current_user.tenant_id,
                InternetmarkePurchase.status == "BOUGHT", InternetmarkePurchase.order_id.is_(None),
                InternetmarkePurchase.created_at >= lo, InternetmarkePurchase.created_at < hi)
        .with_entities(InternetmarkePurchase.created_at, InternetmarkePurchase.price_cents)
        .all()
    ):
        day = purchase.created_at.astimezone(BERLIN).date()
        if start <= day <= end:
            add(day, "shipping_labels", Decimal(purchase.price_cents) / 100)

    # Replacement shipments recorded in the period, grouped by eBay's refund
    # reason - this is the "how often and what did it cost" view, dated by
    # when the replacement was sent, unlike the order costs above.
    replacements_by_reason: dict[str, dict] = {}
    for replacement in (
        db.query(ReplacementShipment)
        .options(joinedload(ReplacementShipment.items))
        .filter(ReplacementShipment.tenant_id == current_user.tenant_id,
                ReplacementShipment.created_at >= lo, ReplacementShipment.created_at < hi)
        .all()
    ):
        day = replacement.created_at.astimezone(BERLIN).date()
        if not (start <= day <= end):
            continue
        row = replacements_by_reason.setdefault(
            replacement.reason,
            {"reason": replacement.reason, "count": 0, "goods_cost": ZERO,
             "postage_cost": ZERO, "total_cost": ZERO})
        row["count"] += 1
        row["goods_cost"] += replacement.goods_cost
        row["postage_cost"] += replacement.postage_cost or ZERO
        row["total_cost"] += replacement.total_cost

    by_category: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for expense in (
        db.query(Expense)
        .filter(Expense.tenant_id == current_user.tenant_id, Expense.expense_date >= start, Expense.expense_date <= end)
        .all()
    ):
        add(expense.expense_date, "expenses", expense.amount)
        by_category[expense.category or "Sonstiges"] += expense.amount

    def finish(row: dict) -> dict:
        net = (
            row["revenue"] - row["refunds"] - row["ebay_fees"] - row["goods_cost"]
            - row["return_shipping"] - row["shipping_labels"] - row["expenses"]
        )
        out = {k: (str(v) if isinstance(v, Decimal) else v) for k, v in row.items()}
        out["net_profit"] = str(net)
        return out

    series = []
    if group_by != "none":
        for key in sorted(buckets):
            series.append({"period": key, "label": labels[key], **finish(buckets[key])})

    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "group_by": group_by,
        "totals": {
            **finish(totals),
            "orders_missing_cost": missing_cost,
            "orders_missing_fees": missing_fees,
            "orders_missing_label_price": missing_labels,
            "orders_refunded": refunded_orders,
        },
        "vat_mode": tenant_mode,
        "expenses_by_category": [
            {"category": c, "amount": str(a)} for c, a in sorted(by_category.items(), key=lambda x: -x[1])
        ],
        "replacements_by_reason": [
            {**row, "goods_cost": str(row["goods_cost"]), "postage_cost": str(row["postage_cost"]),
             "total_cost": str(row["total_cost"])}
            for row in sorted(replacements_by_reason.values(), key=lambda r: -r["total_cost"])
        ],
        "series": series,
    }
