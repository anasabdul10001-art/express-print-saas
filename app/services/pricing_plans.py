"""The one pricing model, enforced at startup (agreed 22.12.2026).

Two plans only: a free plan with 30 orders a month that renews monthly,
and one paid plan with everything open at the 9.99 EUR launch price
(regular price 19.99 EUR, stated in the description; the first 100
subscribers keep 9.99 EUR while their subscription runs). No per-order
fee anywhere.

Old paid plans (Start/Plus/Pro/Unbegrenzt) are deactivated, not deleted:
tenants already on them keep their plan and limits untouched, they just
stop being offered. Stripe price ids are left as they are - a plan
without one simply cannot be checked out via Stripe until the operator
creates the 9.99 EUR price in Stripe and links it in the admin panel.
"""

import logging
from decimal import Decimal

from sqlalchemy.orm import Session

from app.models.plan import Plan

logger = logging.getLogger(__name__)

FREE_ORDER_LIMIT = 30
LAUNCH_PRICE = Decimal("9.99")
PAID_PLAN_NAME = "NettoDesk"
PAID_DESCRIPTION = (
    "Einführungspreis 9,99 € / Monat inkl. MwSt. – danach gilt der reguläre "
    "Preis von 19,99 € / Monat. Die ersten 100 Abonnenten behalten 9,99 €, "
    "solange ihr Abo läuft. Keine Gebühr pro Bestellung."
)
FREE_DESCRIPTION = "30 Bestellungen pro Monat, jeden Monat neu. Keine Kreditkarte nötig."


def apply(db: Session) -> None:
    plans = db.query(Plan).all()

    free = next((p for p in plans if p.price_monthly == 0), None)
    if free is None:
        free = Plan(name="Gratis", price_monthly=Decimal("0"), currency="EUR")
        db.add(free)
    free.name = "Gratis"
    free.description = FREE_DESCRIPTION
    free.order_limit = FREE_ORDER_LIMIT
    free.trial_days = None
    free.is_active = True
    free.is_recommended = False
    free.display_order = 0

    paid = next((p for p in plans if p.name == PAID_PLAN_NAME), None)
    if paid is None:
        paid = Plan(name=PAID_PLAN_NAME, currency="EUR")
        db.add(paid)
    paid.description = PAID_DESCRIPTION
    paid.price_monthly = LAUNCH_PRICE
    paid.order_limit = None
    paid.printer_limit = None
    paid.user_limit = None
    paid.seller_watch_limit = None
    paid.item_watch_limit = None
    paid.tracked_search_limit = None
    paid.accounting_enabled = True
    paid.trial_days = None
    paid.is_active = True
    paid.is_recommended = True
    paid.display_order = 1

    for plan in plans:
        if plan is not free and plan is not paid and plan.is_active:
            plan.is_active = False
            plan.is_recommended = False
            logger.info("pricing: deactivated old plan %r", plan.name)

    db.commit()
