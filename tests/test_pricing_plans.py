"""The one pricing model (app/services/pricing_plans.py), agreed 22.12.2026."""

from decimal import Decimal

from app.database import SessionLocal
from app.models.plan import Plan
from app.services import pricing_plans


def _seed_old_plans(db):
    for name, price, limit in [("Free", 0, 50), ("Start", 9, 300), ("Plus", 19, 1000),
                               ("Pro", 39, 3000), ("Unbegrenzt", 59, None)]:
        db.add(Plan(name=name, price_monthly=Decimal(price), currency="EUR",
                    order_limit=limit, features=[], is_active=True,
                    is_recommended=name == "Plus", display_order=0))
    db.commit()


def test_apply_leaves_exactly_free_and_one_paid_plan(client):
    with SessionLocal() as db:
        _seed_old_plans(db)
        pricing_plans.apply(db)
        active = db.query(Plan).filter(Plan.is_active == True).order_by(Plan.display_order).all()  # noqa: E712
        assert [(p.name, str(p.price_monthly), p.order_limit) for p in active] == [
            ("Gratis", "0.00", 30), ("NettoDesk", "9.99", None)]
        paid = active[1]
        assert paid.trial_days is None and paid.accounting_enabled
        assert "19,99" in paid.description and "ersten 100" in paid.description
        # old plans are kept (tenants on them are untouched), just not offered
        assert db.query(Plan).count() == 6

        pricing_plans.apply(db)  # idempotent
        assert db.query(Plan).filter(Plan.is_active == True).count() == 2  # noqa: E712


def test_public_plans_endpoint_shows_the_new_model(client):
    with SessionLocal() as db:
        _seed_old_plans(db)
        pricing_plans.apply(db)
    plans = client.get("/plans").json()
    assert [p["name"] for p in plans] == ["Gratis", "NettoDesk"]


def test_no_price_claims_to_include_vat():
    """Small business (§ 19 UStG): no VAT is charged, so no price may say it is included."""
    for path in ("frontend/index.html", "frontend/pricing.html", "frontend/translations.js",
                 "app/services/pricing_plans.py"):
        assert "inkl. MwSt" not in open(path, encoding="utf-8").read(), path
