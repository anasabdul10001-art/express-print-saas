"""
Stripe events exactly as they arrive: a JSON body with a real signature, read by the
installed stripe library. The other billing tests replace construct_event with plain
dicts, so they cannot notice when the library changes what it returns.
"""

import hashlib
import hmac
import json
import time
import uuid

import pytest

from app.config import settings
from app.database import SessionLocal
from app.models.invoice import Invoice
from app.models.plan import Plan
from app.models.tenant import Tenant
from app.services import billing_service
from conftest import complete_billing_profiles, set_seller_details

SECRET = "whsec_signed_test"
DAY = 86400


@pytest.fixture(autouse=True)
def _stripe(monkeypatch):
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_fake")
    monkeypatch.setattr(settings, "stripe_webhook_secret", SECRET)


@pytest.fixture
def mails(monkeypatch):
    sent = []
    monkeypatch.setattr(billing_service, "send_welcome_email", lambda *a, **k: sent.append("welcome"))
    monkeypatch.setattr(billing_service, "send_invoice_email", lambda *a, **k: sent.append("invoice"))
    return sent


@pytest.fixture
def customer(client, register):
    """A trial account that has opened the checkout page for the plan "Plus"."""
    headers, _ = register()
    set_seller_details()
    complete_billing_profiles()
    tenant_id = client.get("/auth/me", headers=headers).json()["tenant_id"]
    with SessionLocal() as db:
        plan = Plan(name="Plus", price_monthly=19, currency="EUR")
        db.add(plan)
        db.flush()
        _tenant(db, tenant_id).stripe_customer_id = "cus_signed"
        db.commit()
        return tenant_id, str(plan.id)


def _tenant(db, tenant_id):
    return db.query(Tenant).filter(Tenant.id == uuid.UUID(tenant_id)).one()


def _send(client, event_type, obj, secret=SECRET):
    body = json.dumps({"id": "evt_1", "object": "event", "type": event_type, "data": {"object": obj}})
    stamp = int(time.time())
    signature = hmac.new(secret.encode(), f"{stamp}.{body}".encode(), hashlib.sha256).hexdigest()
    return client.post("/billing/webhooks/stripe", content=body,
                       headers={"stripe-signature": f"t={stamp},v1={signature}"})


def _checkout(tenant_id, plan_id, app="nettodesk"):
    return {"id": "cs_1", "object": "checkout.session", "client_reference_id": tenant_id,
            "customer": "cus_signed", "subscription": "sub_signed", "payment_status": "paid",
            "metadata": {"app": app, "tenant_id": tenant_id, "plan_id": plan_id}}


def _paid_invoice(start, end):
    return {"id": "in_signed", "object": "invoice", "customer": "cus_signed", "amount_paid": 1900, "currency": "eur",
            "lines": {"object": "list", "data": [
                {"id": "il_1", "object": "line_item", "period": {"start": start, "end": end},
                 "pricing": {"type": "price_details", "price_details": {"price": "price_inline"}}}]}}


def test_a_payment_starts_the_plan_and_issues_the_invoice(client, customer, mails):
    tenant_id, plan_id = customer
    start = int(time.time())
    end = start + 30 * DAY

    assert _send(client, "checkout.session.completed", _checkout(tenant_id, plan_id)).status_code == 200
    with SessionLocal() as db:
        tenant = _tenant(db, tenant_id)
        assert (tenant.subscription_status, tenant.stripe_subscription_id) == ("active", "sub_signed")
        assert str(tenant.plan_id) == plan_id and tenant.trial_ends_at is None

    for _ in range(2):  # Stripe may deliver twice
        assert _send(client, "invoice.paid", _paid_invoice(start, end)).status_code == 200
    with SessionLocal() as db:
        assert int(_tenant(db, tenant_id).current_period_end.timestamp()) == end
        invoice = db.query(Invoice).filter(Invoice.tenant_id == uuid.UUID(tenant_id)).one()
        assert float(invoice.gross_amount) == 19.00 and invoice.stripe_invoice_id == "in_signed"
    assert mails == ["welcome", "invoice"]


def test_renewal_and_cancellation_reach_the_account(client, customer):
    tenant_id, plan_id = customer
    end = int(time.time()) + 60 * DAY
    _send(client, "checkout.session.completed", _checkout(tenant_id, plan_id))
    subscription = {"id": "sub_signed", "object": "subscription", "status": "past_due",
                    "items": {"object": "list", "data": [
                        {"id": "si_1", "object": "subscription_item", "current_period_end": end}]}}

    assert _send(client, "customer.subscription.updated", subscription).status_code == 200
    with SessionLocal() as db:
        tenant = _tenant(db, tenant_id)
        assert tenant.subscription_status == "past_due" and int(tenant.current_period_end.timestamp()) == end

    assert _send(client, "customer.subscription.deleted", {**subscription, "status": "canceled"}).status_code == 200
    with SessionLocal() as db:
        assert _tenant(db, tenant_id).subscription_status == "canceled"


def test_a_wrong_signature_or_another_shops_checkout_changes_nothing(client, customer):
    tenant_id, plan_id = customer
    assert _send(client, "checkout.session.completed", _checkout(tenant_id, plan_id), "whsec_other").status_code == 400
    assert _send(client, "checkout.session.completed", _checkout(tenant_id, plan_id, app="dalilacom")).status_code == 200
    with SessionLocal() as db:
        assert _tenant(db, tenant_id).stripe_subscription_id is None


def _add_plan(tenant_id, name, on_account=False, price_id=None):
    with SessionLocal() as db:
        plan = Plan(name=name, price_monthly=9, currency="EUR", stripe_price_id_monthly=price_id)
        db.add(plan)
        db.flush()
        if on_account:
            _tenant(db, tenant_id).plan_id = plan.id
        db.commit()


def _description(tenant_id):
    with SessionLocal() as db:
        return db.query(Invoice).filter(Invoice.tenant_id == uuid.UUID(tenant_id)).one().description


@pytest.mark.parametrize("place", ["parent", "top level", "line"])
def test_a_payment_reported_before_the_checkout_names_the_ordered_plan(client, customer, mails, place):
    tenant_id, plan_id = customer
    _add_plan(tenant_id, "Oldplan", on_account=True)
    start = int(time.time())
    invoice = _paid_invoice(start, start + 30 * DAY)
    details = {"metadata": {"app": "nettodesk", "tenant_id": tenant_id, "plan_id": plan_id}}
    if place == "parent":
        invoice["parent"] = {"type": "subscription_details", "subscription_details": details}
    elif place == "top level":
        invoice["subscription_details"] = details
    else:
        invoice["lines"]["data"][0].update(details)

    assert _send(client, "invoice.paid", invoice).status_code == 200
    assert "Tarif Plus " in _description(tenant_id)

    assert _send(client, "checkout.session.completed", _checkout(tenant_id, plan_id)).status_code == 200
    with SessionLocal() as db:
        tenant = _tenant(db, tenant_id)
        assert (str(tenant.plan_id), tenant.subscription_status) == (plan_id, "active")
    assert mails == ["welcome", "invoice"]


@pytest.mark.parametrize("metadata", [None, {}, {"plan_id": "no-uuid"}, {"plan_id": str(uuid.uuid4())}])
def test_without_a_known_ordered_plan_the_invoice_names_the_accounts_plan(client, customer, mails, metadata):
    tenant_id, _ = customer
    _add_plan(tenant_id, "Oldplan", on_account=True)
    start = int(time.time())
    invoice = {**_paid_invoice(start, start + 30 * DAY), "subscription_details": None,
               "parent": {"type": "subscription_details", "subscription_details": {"metadata": metadata}}}
    assert _send(client, "invoice.paid", invoice).status_code == 200
    assert "Tarif Oldplan " in _description(tenant_id)


def test_the_stripe_price_charged_comes_before_the_ordered_plan(client, customer, mails):
    tenant_id, plan_id = customer
    _add_plan(tenant_id, "Charged", price_id="price_inline")
    start = int(time.time())
    invoice = _paid_invoice(start, start + 30 * DAY)
    invoice["parent"] = {"type": "subscription_details",
                         "subscription_details": {"metadata": {"plan_id": plan_id}}}
    assert _send(client, "invoice.paid", invoice).status_code == 200
    assert "Tarif Charged " in _description(tenant_id)
