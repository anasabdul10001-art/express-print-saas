"""The Super Admin's customer list (app/routers/admin_customers.py) and what an agreed price and own
limits change for the customer (app/services/customer_deal.py)."""

import types
from datetime import datetime, timedelta, timezone

import pytest
import stripe
from sqlalchemy import create_engine, text

from app.config import settings
from app.routers import billing
from app.services import billing_service
from conftest import complete_billing_profiles, set_seller_details
from tests.test_paypal_billing import paypal  # noqa: F401 - fixture
from tests.test_site_pages import _make_superadmin

PASSWORD = "testpass123"


def _sql(sql, **params):
    with create_engine(settings.database_url).begin() as conn:
        return conn.execute(text(sql), params)


@pytest.fixture
def admin(client, register):
    headers, _ = register(email="chef@example.com")
    _make_superadmin(headers, client)
    return headers


@pytest.fixture
def plans(client, admin):
    def create(**values):
        response = client.post("/admin/plans", headers=admin, json=values)
        assert response.status_code == 201, response.text
        return response.json()["id"]
    return {"plus": create(name="Plus", price_monthly=19, order_limit=100, accounting_enabled=False),
            "pro": create(name="Pro", price_monthly=39, order_limit=3000)}


@pytest.fixture
def customer(client, register):
    headers, payload = register(email="kunde@example.com", full_name="Kim Kunde")
    tenant_id = client.get("/auth/me", headers=headers).json()["tenant_id"]
    return types.SimpleNamespace(headers=headers, id=tenant_id, email=payload["email"],
                                 url=f"/admin/customers/{tenant_id}")


def _give(client, admin, customer, plan_id, mode="plan", **values):
    return client.put(f"{customer.url}/plan", headers=admin, json={"plan_id": plan_id, "price_mode": mode, **values})


def _login(client, email, password=PASSWORD):
    return client.post("/auth/login", json={"email": email, "password": password})


def _in_days(days):
    return (billing_service.today() + timedelta(days=days)).isoformat()


# ---- who may use it ----

def test_only_a_superadmin_gets_in(client, customer, plans):
    body = {"plan_id": plans["pro"], "price_mode": "free"}
    for method, path, json in (("GET", "/admin/customers", None), ("GET", customer.url, None),
                               ("PATCH", customer.url, {"full_name": "x"}), ("PUT", f"{customer.url}/plan", body),
                               ("PUT", f"{customer.url}/permissions", {}),
                               ("POST", f"{customer.url}/password", {"new_password": "neuespasswort"}),
                               ("POST", f"{customer.url}/password-link", None),
                               ("PUT", f"{customer.url}/active", {"active": False}),
                               ("DELETE", customer.url, None)):
        assert client.request(method, path, headers=customer.headers, json=json).status_code == 403, path
        assert client.request(method, path, json=json).status_code == 401, path


def test_admin_accounts_are_listed_but_never_changed(client, admin):
    own_id = client.get("/auth/me", headers=admin).json()["tenant_id"]
    url = f"/admin/customers/{own_id}"
    assert client.get(url, headers=admin).json()["state"] == "admin"
    assert client.put(f"{url}/active", headers=admin, json={"active": False}).status_code == 403
    assert client.post(f"{url}/password", headers=admin, json={"new_password": "neuespasswort"}).status_code == 403
    assert client.patch(url, headers=admin, json={"email": "x@example.com"}).status_code == 403
    assert client.delete(url, headers=admin).status_code == 403  # oneself / a Super Admin
    assert client.get("/auth/me", headers=admin).status_code == 200


# ---- list and data ----

def test_list_shows_the_newest_customer_first_with_the_sign_up_date(client, admin, customer):
    rows = client.get("/admin/customers", headers=admin).json()
    assert [r["email"] for r in rows] == ["kunde@example.com", "chef@example.com"]
    assert rows[0]["full_name"] == "Kim Kunde" and rows[0]["state"] == "open"
    assert datetime.fromisoformat(rows[0]["registered_at"]) > datetime.now(timezone.utc) - timedelta(minutes=5)
    assert "password" not in str(rows)


def test_all_data_can_be_changed(client, admin, customer):
    response = client.patch(customer.url, headers=admin, json={
        "full_name": "Kim Neu", "email": "neu@example.com", "company_name": "Neu GmbH", "country_code": "AT",
        "admin_note": "Freund von Ali",
        "billing": {"billing_name": "Neu GmbH", "billing_street": "Weg 1", "billing_zip": "04720",
                    "billing_city": "Döbeln", "billing_country": "DE"}})
    assert response.status_code == 200, response.text
    found = client.get(customer.url, headers=admin).json()
    assert (found["full_name"], found["email"], found["company_name"], found["country_code"], found["admin_note"]) \
        == ("Kim Neu", "neu@example.com", "Neu GmbH", "AT", "Freund von Ali")
    assert found["billing"]["billing_city"] == "Döbeln" and found["billing"]["complete"]
    assert _login(client, "neu@example.com").status_code == 200
    assert "admin_note" not in client.get("/tenants/me", headers=customer.headers).json()
    from app.database import SessionLocal
    from app.routers.account_data import collect
    with SessionLocal() as db:
        assert "Freund von Ali" not in str(collect(db, customer.id))


def test_bad_data_is_refused_and_an_empty_address_is_fine(client, admin, customer):
    assert client.patch(customer.url, headers=admin, json={"email": "CHEF@example.com"}).status_code == 409
    empty = {"billing_name": "", "billing_street": "", "billing_zip": "", "billing_city": "", "billing_country": "DE"}
    assert client.patch(customer.url, headers=admin, json={"billing": empty}).status_code == 200
    half = {**empty, "billing_name": "Nur ein Name"}
    assert client.patch(customer.url, headers=admin, json={"billing": half}).status_code == 400
    assert client.get("/admin/customers/00000000-0000-0000-0000-000000000000", headers=admin).status_code == 404


# ---- password and blocking ----

def test_new_password_replaces_the_old_one_and_open_reset_links(client, admin, customer, monkeypatch):
    links = []
    monkeypatch.setattr("app.routers.admin_customers.send_password_reset_email", lambda to, link: links.append((to, link)))
    assert client.post(f"{customer.url}/password-link", headers=admin).status_code == 204
    assert links[0][0] == customer.email
    assert client.post(f"{customer.url}/password", headers=admin, json={"new_password": "kurz"}).status_code == 422
    assert client.post(f"{customer.url}/password", headers=admin, json={"new_password": "neuespasswort"}).status_code == 204
    assert _login(client, customer.email).status_code == 401
    assert _login(client, customer.email, "neuespasswort").status_code == 200
    token = links[0][1].split("token=")[1]
    assert client.post("/auth/reset-password", json={"token": token, "new_password": "ganzanders"}).status_code == 400


def test_the_mailed_link_lets_the_customer_choose_a_password(client, admin, customer, monkeypatch):
    links = []
    monkeypatch.setattr("app.routers.admin_customers.send_password_reset_email", lambda to, link: links.append(link))
    client.post(f"{customer.url}/password-link", headers=admin)
    token = links[0].split("token=")[1]
    assert client.post("/auth/reset-password", json={"token": token, "new_password": "selbstgewaehlt"}).status_code == 200
    assert _login(client, customer.email, "selbstgewaehlt").status_code == 200


def test_blocking_ends_the_open_session_and_the_sign_in(client, admin, customer):
    assert client.put(f"{customer.url}/active", headers=admin, json={"active": False}).json()["state"] == "blocked"
    assert client.get("/tenants/me", headers=customer.headers).status_code == 401
    refused = _login(client, customer.email)
    assert refused.status_code == 403 and "gesperrt" in refused.json()["detail"]
    assert _login(client, customer.email, "falschespasswort").status_code == 401
    client.put(f"{customer.url}/active", headers=admin, json={"active": True})
    assert client.get("/tenants/me", headers=customer.headers).status_code == 200


# ---- plan and price ----

def test_a_plan_for_free_without_an_end(client, admin, customer, plans):
    given = _give(client, admin, customer, plans["pro"], "free").json()
    assert given["state"] == "free" and float(given["price"]) == 0 and float(given["plan_price"]) == 39
    me = client.get("/tenants/me", headers=customer.headers).json()
    assert me["plan_name"] == "Pro" and me["order_limit"] == 3000 and me["trial_ends_at"] is None
    offer = client.get("/billing/my-offer", headers=customer.headers).json()
    assert offer["is_special"] and float(offer["price_monthly"]) == 0 and offer["plan"]["name"] == "Pro"


def test_free_until_a_date_then_the_normal_price(client, admin, customer, plans, monkeypatch):
    given = _give(client, admin, customer, plans["pro"], "free", access_until=_in_days(30)).json()
    assert given["access_until"] == _in_days(30) and given["state"] == "free"
    assert client.get("/tenants/me", headers=customer.headers).status_code == 200

    _sql("UPDATE tenants SET trial_ends_at = now() - interval '1 minute' WHERE id = :id", id=customer.id)
    assert client.get(customer.url, headers=admin).json()["state"] == "expired"
    assert client.get("/tenants/me", headers=customer.headers).status_code == 402
    # signing in still works, otherwise nobody could pay to come back
    token = _login(client, customer.email).json()["access_token"]
    again = {"Authorization": f"Bearer {token}"}
    assert client.get("/orders", headers=again).status_code == 402
    offer = client.get("/billing/my-offer", headers=again).json()
    assert not offer["is_special"] and float(offer["price_monthly"]) == 39


def test_the_last_free_day_counts_in_full(client, admin, customer, plans):
    _give(client, admin, customer, plans["pro"], "free", access_until=_in_days(0))
    assert client.get("/tenants/me", headers=customer.headers).status_code == 200
    assert _give(client, admin, customer, plans["pro"], "free", access_until=_in_days(-1)).status_code == 400


def test_bad_agreements_are_refused(client, admin, customer, plans):
    assert _give(client, admin, customer, plans["pro"], "custom").status_code == 400
    assert _give(client, admin, customer, plans["pro"], "custom", custom_price=-1).status_code == 422
    assert _give(client, admin, customer, None, "free").status_code == 400
    assert _give(client, admin, customer, customer.id).status_code == 404


def _stripe(monkeypatch):
    sessions = []
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_fake")
    monkeypatch.setattr(stripe.Customer, "create", lambda **kw: types.SimpleNamespace(id="cus_deal"))
    monkeypatch.setattr(stripe.checkout.Session, "create",
                        lambda **kw: sessions.append(kw) or types.SimpleNamespace(url="https://checkout.stripe.com/x"))
    set_seller_details()
    complete_billing_profiles()
    return sessions


def _checkout(client, customer, plan_id):
    return client.post("/billing/checkout-session", headers=customer.headers, json={"plan_id": plan_id})


def test_stripe_charges_the_agreed_price_only_for_that_plan(client, admin, customer, plans, monkeypatch):
    sessions = _stripe(monkeypatch)
    client.patch(f"/admin/plans/{plans['plus']}", headers=admin, json={"stripe_price_id_monthly": "price_normal"})
    _give(client, admin, customer, plans["plus"], "custom", custom_price=7.5)
    assert _checkout(client, customer, plans["plus"]).status_code == 200
    assert _checkout(client, customer, plans["pro"]).status_code == 200
    assert [s["line_items"][0]["price_data"]["unit_amount"] for s in sessions] == [750, 3900]
    _give(client, admin, customer, plans["plus"])
    _checkout(client, customer, plans["plus"])
    assert sessions[2]["line_items"][0] == {"price": "price_normal", "quantity": 1}


def test_a_plan_given_for_free_cannot_be_paid_for(client, admin, customer, plans, monkeypatch):
    sessions = _stripe(monkeypatch)
    _give(client, admin, customer, plans["plus"], "free")
    assert _checkout(client, customer, plans["plus"]).status_code == 400 and not sessions


def test_a_hidden_plan_can_be_paid_only_by_the_customer_it_was_given_to(client, admin, customer, plans, monkeypatch):
    _stripe(monkeypatch)
    client.patch(f"/admin/plans/{plans['pro']}", headers=admin, json={"is_active": False})
    assert _checkout(client, customer, plans["pro"]).status_code == 404
    _give(client, admin, customer, plans["pro"], "custom", custom_price=5)
    assert _checkout(client, customer, plans["pro"]).status_code == 200


def test_paypal_and_the_manual_invoice_use_the_agreed_price(client, admin, customer, plans, paypal, monkeypatch):  # noqa: F811
    set_seller_details()
    complete_billing_profiles()
    _give(client, admin, customer, plans["plus"], "custom", custom_price=12)
    assert client.post("/billing/paypal/order", headers=customer.headers, json={"plan_id": plans["plus"]}).status_code == 200
    assert float(paypal["orders"][0]["amount"]) == 12
    monkeypatch.setattr(billing_service, "send_invoice_email", lambda *a, **kw: None)
    monkeypatch.setattr(billing_service, "send_welcome_email", lambda *a, **kw: None)
    invoice = client.post(f"/admin/tenants/{customer.id}/confirm-payment", headers=admin, json={})
    assert invoice.status_code == 201 and float(invoice.json()["net_amount"]) == 12
    _give(client, admin, customer, plans["plus"], "free")
    assert client.post(f"/admin/tenants/{customer.id}/confirm-payment", headers=admin, json={}).status_code == 400


def _paid_at_stripe(customer, plan_id):
    from app.database import SessionLocal
    with SessionLocal() as db:
        billing._handle_checkout_completed(db, {
            "client_reference_id": customer.id, "customer": "cus_deal", "subscription": "sub_deal",
            "payment_status": "paid", "metadata": {"app": "nettodesk", "plan_id": plan_id}})


def test_paying_keeps_the_agreed_price_but_another_plan_drops_the_agreement(client, admin, customer, plans):
    _give(client, admin, customer, plans["plus"], "custom", custom_price=12, access_until=_in_days(5))
    client.put(f"{customer.url}/permissions", headers=admin, json={"order_limit": 7})
    _paid_at_stripe(customer, plans["plus"])
    found = client.get(customer.url, headers=admin).json()
    assert found["state"] == "paid" and float(found["price"]) == 12 and found["access_until"] is None
    _paid_at_stripe(customer, plans["pro"])
    found = client.get(customer.url, headers=admin).json()
    assert float(found["price"]) == 39 and found["permissions"]["order_limit"]["value"] == 3000


def test_paying_after_the_free_time_does_not_make_it_free_again(client, admin, customer, plans):
    _give(client, admin, customer, plans["plus"], "free", access_until=_in_days(5))
    _sql("UPDATE tenants SET trial_ends_at = now() - interval '1 minute' WHERE id = :id", id=customer.id)
    _paid_at_stripe(customer, plans["plus"])
    found = client.get(customer.url, headers=admin).json()
    assert found["state"] == "paid" and float(found["price"]) == 19 and not found["is_special_price"]


def test_a_running_stripe_subscription_is_not_changed_behind_its_back(client, admin, customer, plans):
    _paid_at_stripe(customer, plans["plus"])
    refused = _give(client, admin, customer, plans["plus"], "free")
    assert refused.status_code == 409 and "Stripe" in refused.json()["detail"]
    _sql("UPDATE tenants SET subscription_status = 'canceled' WHERE id = :id", id=customer.id)
    assert _give(client, admin, customer, plans["plus"], "free").status_code == 200


def test_a_paypal_month_that_is_over_is_shown_as_unpaid(client, admin, customer, plans):
    _give(client, admin, customer, plans["plus"])
    _sql("UPDATE tenants SET subscription_status = 'active', current_period_end = now() + interval '2 days' "
         "WHERE id = :id", id=customer.id)
    assert client.get(customer.url, headers=admin).json()["state"] == "paid"
    _sql("UPDATE tenants SET current_period_end = now() - interval '2 days' WHERE id = :id", id=customer.id)
    assert client.get(customer.url, headers=admin).json()["state"] == "unpaid"


# ---- own limits ----

def test_own_limits_come_before_the_plan_and_the_rest_follows_it(client, admin, customer, plans):
    _give(client, admin, customer, plans["plus"])
    assert client.get("/accounting/summary", headers=customer.headers).status_code == 403
    found = client.put(f"{customer.url}/permissions", headers=admin, json={
        "order_limit": None, "seller_watch_limit": 0, "accounting_enabled": True}).json()["permissions"]
    assert found["order_limit"] == {"plan": 100, "own": True, "value": None, "used": 0}
    assert found["tracked_search_limit"]["own"] is False
    me = client.get("/tenants/me", headers=customer.headers).json()
    assert me["order_limit"] is None and me["seller_watch_limit"] == 0 and me["accounting_enabled"] is True
    assert client.get("/accounting/summary", headers=customer.headers).status_code != 403
    client.put(f"{customer.url}/permissions", headers=admin, json={})
    me = client.get("/tenants/me", headers=customer.headers).json()
    assert me["order_limit"] == 100 and me["accounting_enabled"] is False


def test_an_order_limit_works_without_any_plan(client, admin, customer):
    client.put(f"{customer.url}/permissions", headers=admin, json={"order_limit": 3})
    assert client.get("/tenants/me", headers=customer.headers).json()["order_limit"] == 3


def test_a_customer_can_be_deleted_with_all_data(client, admin, customer):
    assert client.delete(customer.url, headers=admin).status_code == 204
    assert client.get(customer.url, headers=admin).status_code == 404
    assert [r["email"] for r in client.get("/admin/customers", headers=admin).json()] == ["chef@example.com"]
    assert _login(client, customer.email).status_code == 401


def test_a_customer_with_invoices_cannot_be_deleted(client, admin, customer):
    from datetime import date
    from app.database import SessionLocal
    from app.models.invoice import Invoice
    with SessionLocal() as db:
        db.add(Invoice(tenant_id=customer.id, invoice_number="2026-9999", issue_date=date(2026, 12, 21),
                       description="Plan", net_amount=10, vat_rate=19, vat_amount="1.90", gross_amount="11.90",
                       customer_name="Kunde", customer_email=customer.email))
        db.commit()
    assert client.delete(customer.url, headers=admin).status_code == 409
    assert client.get(customer.url, headers=admin).status_code == 200
