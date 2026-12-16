"""The plan's monthly order limit (app/services/plan_limit.py), enforced where printing happens."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, text

from app.config import settings
from tests.test_internetmarke import Post, _buy, _make_order, _make_product, _ready, _set_recipient_address
from tests.test_print_jobs import _make_agent

PDF = b"%PDF-1.4 fake label"


def _sql(sql, **params):
    with create_engine(settings.database_url).begin() as conn:
        return conn.execute(text(sql), params)


def _give_plan(limit, name="Start"):
    """Puts every account on one plan with this monthly order limit (None = unlimited)."""
    plan_id = _sql("INSERT INTO plans (id, name, price_monthly, currency, order_limit, features, is_active, "
                   "is_recommended, display_order) VALUES (gen_random_uuid(), :name, 9, 'EUR', :limit, '{}', true, "
                   "false, 1) RETURNING id", name=name, limit=limit).scalar()
    _sql("UPDATE tenants SET plan_id = :p", p=plan_id)


def _upload(client, headers, order_id):
    return client.post(f"/print-jobs/order/{order_id}/upload-label", headers=headers,
                       files={"file": ("label.pdf", PDF, "application/pdf")})


def _seller_with_orders(client, register, count):
    headers, _ = register()
    _make_agent(client, headers)
    product = _make_product(client, headers)
    return headers, [_make_order(client, headers, product)["id"] for _ in range(count)]


def test_new_order_over_the_limit_is_refused_but_reprints_still_work(client, register):
    headers, orders = _seller_with_orders(client, register, 3)
    _give_plan(2)
    assert _upload(client, headers, orders[0]).status_code == 201
    assert _upload(client, headers, orders[1]).status_code == 201

    refused = _upload(client, headers, orders[2])
    assert refused.status_code == 403
    assert "Monatslimit von 2 Bestellungen" in refused.json()["detail"] and "Start" in refused.json()["detail"]
    assert _sql("SELECT count(*) FROM print_jobs WHERE order_id = :o", o=orders[2]).scalar() == 0

    # an order already printed is printed again, as often as needed
    assert _upload(client, headers, orders[0]).status_code == 201
    assert client.post(f"/print-jobs/order/{orders[1]}", headers=headers).status_code == 201

    me = client.get("/tenants/me", headers=headers).json()
    assert me["order_limit"] == 2 and me["orders_used"] == 2


def test_no_plan_or_unlimited_plan_never_blocks(client, register):
    headers, orders = _seller_with_orders(client, register, 3)
    for order_id in orders:  # no plan at all: the operator's own account
        assert _upload(client, headers, order_id).status_code == 201
    assert client.get("/tenants/me", headers=headers).json()["order_limit"] is None

    _give_plan(None, name="Unbegrenzt")
    more_headers, more = _seller_with_orders(client, register, 2)
    _give_plan(None, name="Unbegrenzt")
    for order_id in more:
        assert _upload(client, more_headers, order_id).status_code == 201


def test_last_month_does_not_count_and_another_account_does_not_count(client, register):
    headers, orders = _seller_with_orders(client, register, 2)
    other_headers, other_orders = _seller_with_orders(client, register, 1)
    _give_plan(1)
    assert _upload(client, headers, orders[0]).status_code == 201
    assert _upload(client, other_headers, other_orders[0]).status_code == 201  # its own count

    last_month = datetime.now(timezone.utc) - timedelta(days=40)
    _sql("UPDATE print_jobs SET created_at = :t WHERE order_id = :o", t=last_month, o=orders[0])
    assert client.get("/tenants/me", headers=headers).json()["orders_used"] == 0
    assert _upload(client, headers, orders[1]).status_code == 201
    # last month's order printed again now is a reprint: it does not use this month's limit
    assert _upload(client, headers, orders[0]).status_code == 201
    assert client.get("/tenants/me", headers=headers).json()["orders_used"] == 1


def test_no_stamp_is_bought_once_the_limit_is_reached(client, register, monkeypatch):
    post = Post(monkeypatch)
    headers, first = _ready(client, register)
    _give_plan(1)
    assert _buy(client, headers, first).status_code == 201
    assert len(post.checkouts) == 1

    second = _make_order(client, headers, _make_product(client, headers, sku="PL-2"))["id"]
    _set_recipient_address(second)
    refused = _buy(client, headers, second)
    assert refused.status_code == 403 and "Monatslimit" in refused.json()["detail"]
    assert len(post.checkouts) == 1  # nothing paid
    assert _sql("SELECT count(*) FROM internetmarke_purchases WHERE order_id = :o", o=second).scalar() == 0
    assert client.get("/tenants/me", headers=headers).json()["orders_used"] == 1


def test_automatic_mode_skips_orders_over_the_limit_without_paying(client, register, monkeypatch):
    from app.routers import internetmarke

    post = Post(monkeypatch)
    headers, first = _ready(client, register)
    _give_plan(1)
    tenant_id = _sql("SELECT tenant_id FROM orders WHERE id = :o", o=first).scalar()
    assert _buy(client, headers, first).status_code == 201

    second = _make_order(client, headers, _make_product(client, headers, sku="PL-3"))["id"]
    _set_recipient_address(second)
    _sql("UPDATE internetmarke_accounts SET print_mode = 'auto'")
    called = []
    monkeypatch.setattr(internetmarke, "plan_for_order",
                        lambda db, order: called.append(order.id) or {"ok": True, "product": internetmarke_products_first()})
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        internetmarke.auto_print_orders(db, tenant_id, [second])  # never raises
    finally:
        db.close()
    assert called and len(post.checkouts) == 1


def internetmarke_products_first():
    from app.services import internetmarke_products
    return internetmarke_products.PRODUCTS[0]


# ---- the free plan: price 0, no trial, only its monthly limit ----

def _free_plan_id(limit=50):
    return str(_sql("INSERT INTO plans (id, name, price_monthly, currency, order_limit, features, is_active, "
                    "is_recommended, display_order) VALUES (gen_random_uuid(), 'Free', 0, 'EUR', :limit, '{}', true, "
                    "false, 0) RETURNING id", limit=limit).scalar())


def test_registering_on_the_free_plan_has_no_trial_and_its_limit(client, register):
    _free_plan_id(limit=1)
    headers, _ = register(plan_name="Free")
    me = client.get("/tenants/me", headers=headers).json()
    assert me["plan_name"] == "Free" and me["trial_ends_at"] is None and me["order_limit"] == 1

    _make_agent(client, headers)
    product = _make_product(client, headers)
    first, second = (_make_order(client, headers, product)["id"] for _ in range(2))
    assert _upload(client, headers, first).status_code == 201
    assert _upload(client, headers, second).status_code == 403


def test_choosing_the_free_plan_ends_the_trial_and_lets_an_expired_account_back_in(client, register):
    free_id = _free_plan_id()
    headers, _ = register()
    _sql("UPDATE tenants SET trial_ends_at = now() - interval '1 day'")
    assert client.get("/tenants/me", headers=headers).status_code == 402

    chosen = client.post("/billing/free-plan", headers=headers, json={"plan_id": free_id})
    assert chosen.status_code == 200 and chosen.json()["plan_name"] == "Free"
    me = client.get("/tenants/me", headers=headers)
    assert me.status_code == 200 and me.json()["trial_ends_at"] is None and me.json()["order_limit"] == 50


def test_only_a_free_plan_can_be_chosen_without_paying(client, register):
    headers, _ = register()
    paid_id = _sql("INSERT INTO plans (id, name, price_monthly, currency, order_limit, features, is_active, "
                   "is_recommended, display_order) VALUES (gen_random_uuid(), 'Start', 9, 'EUR', 300, '{}', true, "
                   "false, 1) RETURNING id").scalar()
    assert client.post("/billing/free-plan", headers=headers, json={"plan_id": str(paid_id)}).status_code == 400

    free_id = _free_plan_id()
    _sql("UPDATE tenants SET subscription_status = 'active', stripe_subscription_id = 'sub_1'")
    running = client.post("/billing/free-plan", headers=headers, json={"plan_id": free_id})
    assert running.status_code == 409  # a running card subscription is cancelled in Stripe first
    # and a free plan can never be paid for
    assert client.post("/billing/checkout-session", headers=headers, json={"plan_id": free_id}).status_code in (400, 503)


def _paid_plan(name="Plus", trial_days=None):
    _sql("INSERT INTO plans (id, name, price_monthly, currency, order_limit, features, is_active, is_recommended, "
         "display_order, trial_days) VALUES (gen_random_uuid(), :name, 19, 'EUR', 1000, '{}', true, true, 2, :days)",
         name=name, days=trial_days)


def _plan_after_signup(client, register, **signup):
    headers, _ = register(**signup)
    me = client.get("/tenants/me", headers=headers).json()
    return me["plan_name"], me["trial_ends_at"] is not None


def test_a_new_account_starts_on_the_free_plan_not_on_the_recommended_one(client, register):
    _paid_plan()
    _free_plan_id()
    assert _plan_after_signup(client, register) == ("Free", False)
    assert _plan_after_signup(client, register, plan_name="unknown") == ("Free", False)


def test_a_paid_plan_without_trial_days_is_not_given_away_at_signup(client, register):
    _paid_plan()
    _free_plan_id()
    assert _plan_after_signup(client, register, plan_name="Plus") == ("Free", False)


def test_a_paid_plan_with_trial_days_still_starts_its_trial(client, register):
    _paid_plan(trial_days=14)
    _free_plan_id()
    assert _plan_after_signup(client, register, plan_name="Plus") == ("Plus", True)


def test_without_a_free_plan_the_recommended_plan_is_used(client, register):
    _paid_plan()
    assert _plan_after_signup(client, register) == ("Plus", False)
