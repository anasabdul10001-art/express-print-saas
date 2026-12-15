"""
PayPal: one month paid once (Orders v2), like Dalilacom. PayPal's API is
mocked here (no PayPal sandbox keys were available): these tests prove our
own logic - amount/reference checks, one month added once, one invoice -
not PayPal itself.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text

from app.config import settings
from app.services import paypal_service
from conftest import complete_billing_profiles, set_seller_details


def _superadmin(client, headers):
    me = client.get("/auth/me", headers=headers).json()
    with create_engine(settings.database_url).begin() as conn:
        conn.execute(text("UPDATE users SET is_superadmin = true WHERE id = :id"), {"id": me["id"]})


@pytest.fixture
def paypal(monkeypatch):
    monkeypatch.setattr(settings, "paypal_client_id", "client")
    monkeypatch.setattr(settings, "paypal_client_secret", "secret")
    state = {"orders": [], "captures": 0, "capture": None}

    def create_order(**kw):
        state["orders"].append(kw)
        return "ORDER123ABC", "https://www.paypal.com/checkoutnow?token=ORDER123ABC"

    def capture_order(order_id, reference):
        state["captures"] += 1
        capture = state["capture"] or {"id": "CAP1", "status": "COMPLETED", "custom_id": reference,
                                       "amount": {"currency_code": "EUR", "value": "19.00"}}
        return {"id": order_id, "status": "COMPLETED", "purchase_units": [{"custom_id": reference,
                "payments": {"captures": [capture]}}]}

    monkeypatch.setattr(paypal_service, "create_order", create_order)
    monkeypatch.setattr(paypal_service, "capture_order", capture_order)
    return state


def _customer_with_plan(client, register):
    admin, _ = register(email=f"admin-{uuid.uuid4().hex[:6]}@example.com")
    _superadmin(client, admin)
    plan = client.post("/admin/plans", headers=admin, json={"name": "Plus", "price_monthly": 19}).json()
    headers, _ = register(email=f"kunde-{uuid.uuid4().hex[:6]}@example.com")
    set_seller_details()
    complete_billing_profiles()
    tenant_id = client.get("/auth/me", headers=headers).json()["tenant_id"]
    return headers, plan, tenant_id


def _tenant(tenant_id):
    with create_engine(settings.database_url).begin() as conn:
        return conn.execute(text("SELECT plan_id, subscription_status, trial_ends_at, current_period_end "
                                 "FROM tenants WHERE id = :id"), {"id": tenant_id}).first()


def _invoices(tenant_id):
    with create_engine(settings.database_url).begin() as conn:
        return conn.execute(text("SELECT gross_amount, payment_method, stripe_invoice_id FROM invoices "
                                 "WHERE tenant_id = :id"), {"id": tenant_id}).all()


def test_methods_endpoint_reports_what_is_switched_on(client, monkeypatch):
    monkeypatch.setattr(settings, "stripe_secret_key", "")
    monkeypatch.setattr(settings, "paypal_client_id", "")
    assert client.get("/billing/methods").json() == {"stripe": False, "paypal": False}
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test")
    monkeypatch.setattr(settings, "paypal_client_id", "id")
    monkeypatch.setattr(settings, "paypal_client_secret", "secret")
    assert client.get("/billing/methods").json() == {"stripe": True, "paypal": True}


def test_paypal_order_needs_paypal_configured(client, register, monkeypatch):
    monkeypatch.setattr(settings, "paypal_client_id", "")
    headers, _ = register(email="nopp@example.com")
    response = client.post("/billing/paypal/order", headers=headers, json={"plan_id": str(uuid.uuid4())})
    assert response.status_code == 503


def test_paypal_order_needs_invoice_address(client, register, paypal):
    admin, _ = register(email="ppadmin@example.com")
    _superadmin(client, admin)
    plan = client.post("/admin/plans", headers=admin, json={"name": "Plus", "price_monthly": 19}).json()
    headers, _ = register(email="noaddr@example.com")
    set_seller_details()
    response = client.post("/billing/paypal/order", headers=headers, json={"plan_id": plan["id"]})
    assert response.status_code == 400
    assert paypal["orders"] == []


def test_paypal_pays_one_month_once_with_one_invoice(client, register, paypal):
    headers, plan, tenant_id = _customer_with_plan(client, register)
    response = client.post("/billing/paypal/order", headers=headers, json={"plan_id": plan["id"]})
    assert response.status_code == 200, response.text
    assert response.json()["url"].startswith("https://www.paypal.com/")
    order = paypal["orders"][0]
    assert order["amount"] == 19 and order["currency"] == "EUR"
    assert order["return_url"].endswith("/billing/paypal/return")

    back = client.get("/billing/paypal/return?token=ORDER123ABC&PayerID=X", follow_redirects=False)
    assert back.status_code == 303
    assert back.headers["location"].endswith("/app/settings.html?billing=success")

    row = _tenant(tenant_id)
    assert str(row.plan_id) == plan["id"]
    assert row.subscription_status == "active"
    assert row.trial_ends_at is None
    days = (row.current_period_end - datetime.now(timezone.utc)).days
    assert 27 <= days <= 31
    invoices = _invoices(tenant_id)
    assert len(invoices) == 1
    assert invoices[0].gross_amount == 19 and invoices[0].payment_method == "paypal"
    assert invoices[0].stripe_invoice_id == "paypal:ORDER123ABC"

    # coming back again (reload) adds nothing
    again = client.get("/billing/paypal/return?token=ORDER123ABC", follow_redirects=False)
    assert again.headers["location"].endswith("billing=success")
    assert paypal["captures"] == 1
    assert len(_invoices(tenant_id)) == 1
    assert _tenant(tenant_id).current_period_end == row.current_period_end


def test_paypal_second_month_starts_after_the_first(client, register, paypal):
    headers, plan, tenant_id = _customer_with_plan(client, register)
    paid_until = datetime.now(timezone.utc) + timedelta(days=10)
    with create_engine(settings.database_url).begin() as conn:
        conn.execute(text("UPDATE tenants SET current_period_end = :end WHERE id = :id"),
                     {"end": paid_until, "id": tenant_id})
    client.post("/billing/paypal/order", headers=headers, json={"plan_id": plan["id"]})
    client.get("/billing/paypal/return?token=ORDER123ABC", follow_redirects=False)
    days = (_tenant(tenant_id).current_period_end - datetime.now(timezone.utc)).days
    assert 37 <= days <= 42


def test_paypal_wrong_amount_gives_nothing(client, register, paypal):
    headers, plan, tenant_id = _customer_with_plan(client, register)
    client.post("/billing/paypal/order", headers=headers, json={"plan_id": plan["id"]})
    paypal["capture"] = {"id": "CAP2", "status": "COMPLETED", "amount": {"currency_code": "EUR", "value": "1.00"}}
    back = client.get("/billing/paypal/return?token=ORDER123ABC", follow_redirects=False)
    assert back.headers["location"].endswith("billing=failed")
    assert _tenant(tenant_id).subscription_status is None
    assert _invoices(tenant_id) == []


def test_paypal_pending_capture_waits(client, register, paypal):
    headers, plan, tenant_id = _customer_with_plan(client, register)
    client.post("/billing/paypal/order", headers=headers, json={"plan_id": plan["id"]})
    paypal["capture"] = {"id": "CAP3", "status": "PENDING", "amount": {"currency_code": "EUR", "value": "19.00"}}
    back = client.get("/billing/paypal/return?token=ORDER123ABC", follow_redirects=False)
    assert back.headers["location"].endswith("billing=pending")
    assert _tenant(tenant_id).subscription_status is None


def test_paypal_cancel_and_unknown_order(client, register, paypal):
    headers, plan, tenant_id = _customer_with_plan(client, register)
    client.post("/billing/paypal/order", headers=headers, json={"plan_id": plan["id"]})
    back = client.get("/billing/paypal/return?cancel=1&token=ORDER123ABC", follow_redirects=False)
    assert back.headers["location"].endswith("billing=cancelled")
    assert client.get("/billing/paypal/return?token=OTHER99999", follow_redirects=False).headers["location"] \
        .endswith("billing=failed")
    assert client.get("/billing/paypal/return?token=../x", follow_redirects=False).headers["location"] \
        .endswith("billing=cancelled")
    assert paypal["captures"] == 0
    assert _tenant(tenant_id).subscription_status is None


def test_paypal_refused_while_a_stripe_subscription_runs(client, register, paypal):
    headers, plan, tenant_id = _customer_with_plan(client, register)
    with create_engine(settings.database_url).begin() as conn:
        conn.execute(text("UPDATE tenants SET stripe_subscription_id = 'sub_1', subscription_status = 'active' "
                          "WHERE id = :id"), {"id": tenant_id})
    response = client.post("/billing/paypal/order", headers=headers, json={"plan_id": plan["id"]})
    assert response.status_code == 409
    assert paypal["orders"] == []
