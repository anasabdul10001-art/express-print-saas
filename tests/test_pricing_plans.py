"""The one pricing model (app/services/pricing_plans.py), agreed 22.12.2026."""

from decimal import Decimal

from app.database import SessionLocal
from app.models.plan import Plan, SiteSettings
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


def test_admin_changes_survive_the_next_start(client):
    with SessionLocal() as db:
        _seed_old_plans(db)
        pricing_plans.apply(db)
        paid = db.query(Plan).filter(Plan.name == "NettoDesk").one()
        paid.name, paid.price_monthly, paid.order_limit, paid.description = "Profi", Decimal("14.99"), 500, "Neu"
        db.query(Plan).filter(Plan.name == "Gratis").one().order_limit = 40
        db.add(Plan(name="Team", price_monthly=Decimal("29"), currency="EUR", features=[], is_active=True))
        db.commit()

        pricing_plans.apply(db)
        db.expire_all()
        active = {p.name: (str(p.price_monthly), p.order_limit)
                  for p in db.query(Plan).filter(Plan.is_active == True)}  # noqa: E712
        assert active == {"Gratis": ("0.00", 40), "Profi": ("14.99", 500), "Team": ("29.00", None)}


def test_a_database_set_up_before_the_mark_is_left_alone(client):
    with SessionLocal() as db:
        db.add(Plan(name="NettoDesk", price_monthly=Decimal("12.50"), currency="EUR", features=[], is_active=True))
        db.add(Plan(name="Team", price_monthly=Decimal("29"), currency="EUR", features=[], is_active=True))
        db.commit()
        pricing_plans.apply(db)
        db.expire_all()
        assert {(p.name, str(p.price_monthly), p.is_active) for p in db.query(Plan)} == {
            ("NettoDesk", "12.50", True), ("Team", "29.00", True)}
        assert db.query(SiteSettings).one().pricing_model_applied is True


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
