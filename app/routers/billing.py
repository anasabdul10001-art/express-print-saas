"""
Stripe subscription billing: Checkout for a tenant to start paying for a
plan, the Customer Portal for them to manage or cancel it, and a webhook
that turns real Stripe payment events into the exact same invoice +
affiliate-commission path a manually confirmed payment already produces
(see app/services/billing_service.py and app/routers/admin.py::confirm_payment).

UNVERIFIED AGAINST REAL STRIPE: built without a live Stripe test-mode key
(none was available at the time - see app/config.py's stripe_secret_key/
stripe_webhook_secret, both empty by default so this whole router is
inert until configured). Checkout Session creation, portal sessions, and
the webhook's signature verification/amount handling have only been
exercised against a mocked `stripe` module in tests/test_billing.py - not
against Stripe's real API. Test end-to-end against a Stripe test account
before relying on this in production, same caveat as
app/services/dhl_service.py carries for DHL.

Payment methods are the same as Dalilacom's (same Stripe and PayPal accounts):
- Stripe Checkout without payment_method_types, so Stripe offers every method
  switched on in its dashboard that fits a monthly payment (card, Apple/Google
  Pay, SEPA, ...). Without a Stripe Price on the plan the price is sent inline
  (price_data) from the plan's monthly price.
- PayPal: one payment for one month (Orders v2), see app/models/paypal_payment.py.
- Bank transfer: shown from the admin's payment methods, confirmed by hand.
Both projects share one Stripe account, so this webhook also receives
Dalilacom's events: a checkout session counts only with metadata app=nettodesk.

Amount handling note: `invoice.paid`'s amount_paid is treated as the GROSS
amount actually charged. The invoice splits it with billing_service.invoice_vat_rate():
no VAT for a small business (§ 19 UStG, the default), otherwise 19 %. The Stripe
price must be set up as the final amount the customer pays.
"""

import logging
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import stripe
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.config import settings
from app.core.deps import get_current_user_ignoring_trial, get_db
from app.models.invoice import Invoice
from app.models.paypal_payment import PaypalPayment
from app.models.plan import Plan
from app.models.tenant import Tenant
from app.models.user import User
from app.routers.admin import _get_or_create_settings
from app.schemas.admin import InvoiceOut, PlanOut
from app.schemas.billing import CheckoutSessionOut, CheckoutSessionRequest, MyOfferOut, PortalSessionOut
from app.schemas.tenant import BillingProfile, BillingProfileOut
from app.services.billing_service import (
    BILLING_COUNTRIES, BILLING_REQUIRED, billing_profile_complete, deliver_invoice, invoice_vat_rate,
    issue_invoice, month_period, require_invoice_data, stored_pdf, subscription_description, today, welcome_once,
)
from app.services import paypal_service
from app.services.customer_deal import price_for, special_price, start_plan, stripe_running
from app.services.paypal_service import PaypalError
from app.services.sales_invoice_service import InvoiceError, pdf_text

router = APIRouter(prefix="/billing", tags=["billing"])
log = logging.getLogger("billing")
APP_TAG = "nettodesk"
BERLIN = ZoneInfo("Europe/Berlin")


@router.get("/methods")
def payment_methods_ready():
    """Which online payments are switched on right now (the pages show only those buttons)."""
    return {"stripe": bool(settings.stripe_secret_key), "paypal": paypal_service.paypal_ready()}


def _plan_and_tenant_for_payment(db: Session, plan_id, current_user: User) -> tuple[Plan, Tenant]:
    tenant = db.query(Tenant).filter(Tenant.id == current_user.tenant_id).first()
    plan = db.query(Plan).filter(Plan.id == plan_id).first()
    # A plan hidden from the pricing page can still be paid for by a customer who was put on it.
    if not plan or not (plan.is_active or plan.id == tenant.plan_id):
        raise HTTPException(status_code=404, detail="Plan nicht gefunden")
    if special_price(tenant, plan) == 0:
        raise HTTPException(status_code=400, detail="Dieser Plan ist für dich kostenlos freigeschaltet.")
    if not plan.stripe_price_id_monthly and not (price_for(tenant, plan) or 0) > 0:
        raise HTTPException(status_code=400, detail="Für diesen Plan ist noch kein Preis hinterlegt.")
    # Without both sides' details no valid invoice could be issued after the payment.
    try:
        require_invoice_data(tenant, _get_or_create_settings(db))
    except ValueError:
        if not billing_profile_complete(tenant):
            raise HTTPException(status_code=400, detail="Bitte zuerst unter Einstellungen die Rechnungsadresse "
                                                        "ausfüllen (derzeit nur Anschriften in Deutschland).")
        raise HTTPException(status_code=503, detail="Die Buchung ist gerade noch nicht möglich.")
    return plan, tenant


@router.get("/my-offer", response_model=MyOfferOut)
def my_offer(
    current_user: User = Depends(get_current_user_ignoring_trial),
    db: Session = Depends(get_db),
):
    """The account's plan at the price this customer pays, for the plans page. Also answers after the access ended."""
    tenant = db.query(Tenant).filter(Tenant.id == current_user.tenant_id).first()
    plan = db.query(Plan).filter(Plan.id == tenant.plan_id).first() if tenant.plan_id else None
    return MyOfferOut(plan=PlanOut.model_validate(plan) if plan else None, price_monthly=price_for(tenant, plan),
                      is_special=special_price(tenant, plan) is not None, access_until=tenant.trial_ends_at)


@router.post("/free-plan")
def choose_free_plan(
    payload: CheckoutSessionRequest,
    current_user: User = Depends(get_current_user_ignoring_trial),
    db: Session = Depends(get_db),
):
    """Moves the account to a plan that costs nothing (price 0). No trial clock and no payment: the plan's
    monthly order limit (plan_limit.py) is what keeps it free. Also the way back in after a trial ended."""
    plan = db.query(Plan).filter(Plan.id == payload.plan_id, Plan.is_active == True).first()  # noqa: E712
    if not plan:
        raise HTTPException(status_code=404, detail="Plan nicht gefunden")
    if plan.price_monthly is None or plan.price_monthly != 0 or plan.stripe_price_id_monthly:
        raise HTTPException(status_code=400, detail="Dieser Plan ist nicht kostenlos.")
    tenant = db.query(Tenant).filter(Tenant.id == current_user.tenant_id).first()
    if tenant.subscription_status == "active" and tenant.stripe_subscription_id:
        raise HTTPException(status_code=409, detail="Du hast ein laufendes Abo. Bitte kündige es zuerst unter "
                                                    "Einstellungen → Abo verwalten.")
    start_plan(tenant, plan.id)
    tenant.trial_ends_at = None
    db.commit()
    return {"plan_name": plan.name}


def _require_stripe_configured() -> None:
    if not settings.stripe_secret_key:
        raise HTTPException(status_code=503, detail="Stripe ist nicht konfiguriert.")
    stripe.api_key = settings.stripe_secret_key


@router.post("/checkout-session", response_model=CheckoutSessionOut)
def create_checkout_session(
    payload: CheckoutSessionRequest,
    current_user: User = Depends(get_current_user_ignoring_trial),
    db: Session = Depends(get_db),
):
    _require_stripe_configured()
    plan, tenant = _plan_and_tenant_for_payment(db, payload.plan_id, current_user)

    if not tenant.stripe_customer_id:
        customer = stripe.Customer.create(
            email=current_user.email,
            name=tenant.company_name,
            metadata={"tenant_id": str(tenant.id)},
        )
        tenant.stripe_customer_id = customer.id
        db.commit()

    if plan.stripe_price_id_monthly and special_price(tenant, plan) is None:
        line_item = {"price": plan.stripe_price_id_monthly, "quantity": 1}
    else:  # like Dalilacom: no Stripe Price has to be made for each plan
        line_item = {"quantity": 1, "price_data": {
            "currency": (plan.currency or "EUR").lower(),
            "unit_amount": int((price_for(tenant, plan) * 100).to_integral_value()),
            "recurring": {"interval": "month"},
            "product_data": {"name": f"NettoDesk - {plan.name}"},
        }}
    metadata = {"app": APP_TAG, "tenant_id": str(tenant.id), "plan_id": str(plan.id)}
    # No payment_method_types: Stripe offers every method switched on in its dashboard
    # that fits this currency, the customer's country and a monthly payment.
    session = stripe.checkout.Session.create(
        mode="subscription",
        customer=tenant.stripe_customer_id,
        line_items=[line_item],
        success_url=f"{settings.frontend_url}/app/settings.html?billing=success",
        cancel_url=f"{settings.frontend_url}/app/settings.html?billing=cancelled",
        client_reference_id=str(tenant.id),
        metadata=metadata,
        subscription_data={"metadata": metadata},
    )
    return CheckoutSessionOut(url=session.url)


@router.post("/portal-session", response_model=PortalSessionOut)
def create_portal_session(
    current_user: User = Depends(get_current_user_ignoring_trial),
    db: Session = Depends(get_db),
):
    _require_stripe_configured()

    tenant = db.query(Tenant).filter(Tenant.id == current_user.tenant_id).first()
    if not tenant.stripe_customer_id:
        raise HTTPException(
            status_code=400,
            detail="Noch kein Stripe-Kunde für dieses Konto - bitte zuerst ein Abo abschließen.",
        )

    session = stripe.billing_portal.Session.create(
        customer=tenant.stripe_customer_id,
        return_url=f"{settings.frontend_url}/app/settings.html",
    )
    return PortalSessionOut(url=session.url)


def _latest(timestamps) -> datetime | None:
    """The latest of Stripe's Unix timestamps, or None if there is none."""
    values = [value for value in timestamps if value]
    return datetime.fromtimestamp(max(values), tz=timezone.utc) if values else None


def _subscription_period_end(subscription: dict) -> datetime | None:
    # older API versions report the period on the subscription, newer ones on each item
    items = (subscription.get("items") or {}).get("data") or []
    return _latest([subscription.get("current_period_end")] + [item.get("current_period_end") for item in items])


def _invoice_period_end(stripe_invoice: dict) -> datetime | None:
    lines = (stripe_invoice.get("lines") or {}).get("data") or []
    return _latest([(line.get("period") or {}).get("end") for line in lines])


@router.get("/profile", response_model=BillingProfileOut)
def get_billing_profile(
    current_user: User = Depends(get_current_user_ignoring_trial),
    db: Session = Depends(get_db),
):
    tenant = db.query(Tenant).filter(Tenant.id == current_user.tenant_id).first()
    return _profile_out(tenant)


def checked_billing_profile(payload: BillingProfile) -> dict:
    """The invoice address, cleaned; 400 if an invoice could not be issued with it."""
    values = {key: (value or "").strip() for key, value in payload.model_dump().items()}
    values["billing_country"] = values["billing_country"].upper()
    if not all(values[key] for key in BILLING_REQUIRED):
        raise HTTPException(status_code=400, detail="Bitte Name, Straße, Postleitzahl, Ort und Land ausfüllen.")
    if values["billing_country"] not in BILLING_COUNTRIES:
        raise HTTPException(status_code=400, detail="Derzeit sind nur Rechnungsadressen in Deutschland möglich.")
    if not re.fullmatch(r"\d{5}", values["billing_zip"]):
        raise HTTPException(status_code=400, detail="Die Postleitzahl muss aus 5 Ziffern bestehen.")
    try:  # refuse now what the invoice PDF could not print after the payment
        for value in values.values():
            pdf_text(value)
    except InvoiceError as err:
        raise HTTPException(status_code=400, detail=f"{err} Bitte in lateinischen Buchstaben schreiben.")
    return values


@router.put("/profile", response_model=BillingProfileOut)
def save_billing_profile(
    payload: BillingProfile,
    current_user: User = Depends(get_current_user_ignoring_trial),
    db: Session = Depends(get_db),
):
    """Used on invoices issued from now on; issued invoices stay unchanged."""
    values = checked_billing_profile(payload)
    tenant = db.query(Tenant).filter(Tenant.id == current_user.tenant_id).first()
    for key, value in values.items():
        setattr(tenant, key, value or None)
    db.commit()
    return _profile_out(tenant)


def _profile_out(tenant: Tenant) -> BillingProfileOut:
    fields = {key: getattr(tenant, key) for key in BillingProfile.model_fields}
    return BillingProfileOut(**fields, complete=billing_profile_complete(tenant))


@router.get("/invoices", response_model=list[InvoiceOut])
def list_my_invoices(
    current_user: User = Depends(get_current_user_ignoring_trial),
    db: Session = Depends(get_db),
):
    return (db.query(Invoice).filter(Invoice.tenant_id == current_user.tenant_id)
            .order_by(Invoice.invoice_number.desc()).all())


@router.get("/invoices/{invoice_id}/pdf")
def download_my_invoice(
    invoice_id: uuid.UUID,
    current_user: User = Depends(get_current_user_ignoring_trial),
    db: Session = Depends(get_db),
):
    invoice = db.query(Invoice).filter(
        Invoice.id == invoice_id, Invoice.tenant_id == current_user.tenant_id).first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Rechnung nicht gefunden")
    return Response(
        content=stored_pdf(db, invoice, _get_or_create_settings(db)),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="Rechnung-{invoice.invoice_number}.pdf"',
                 "Cache-Control": "no-store"},
    )


def _uuid(value) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _handle_checkout_completed(db: Session, session: dict) -> None:
    metadata = session.get("metadata") or {}
    if metadata.get("app") != APP_TAG:  # e.g. Dalilacom's checkout on the shared Stripe account
        return
    tenant_id = _uuid(session.get("client_reference_id") or metadata.get("tenant_id"))
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first() if tenant_id else None
    if not tenant:
        return

    tenant.stripe_customer_id = session.get("customer") or tenant.stripe_customer_id
    tenant.stripe_subscription_id = session.get("subscription")
    plan_id = _uuid(metadata.get("plan_id"))
    plan = db.query(Plan).filter(Plan.id == plan_id).first() if plan_id else None
    if plan:
        start_plan(tenant, plan.id)
    # SEPA and other delayed methods finish checkout before the money arrives:
    # then invoice.paid starts the subscription.
    if session.get("payment_status") in ("paid", "no_payment_required"):
        tenant.subscription_status = "active"
        tenant.trial_ends_at = None  # a real subscription supersedes the trial clock
    else:
        tenant.subscription_status = "incomplete"
    db.commit()


def _handle_subscription_updated(db: Session, subscription: dict) -> None:
    tenant = db.query(Tenant).filter(Tenant.stripe_subscription_id == subscription.get("id")).first()
    if not tenant:
        return
    tenant.subscription_status = subscription.get("status")
    tenant.current_period_end = _subscription_period_end(subscription) or tenant.current_period_end
    db.commit()


def _stripe_line(stripe_invoice: dict) -> dict:
    lines = (stripe_invoice.get("lines") or {}).get("data") or []
    return lines[0] if lines else {}


def _service_period(stripe_invoice: dict) -> tuple[date, date] | None:
    """The period paid for, from the subscription line. (The invoice's own
    period_start/period_end describe the previous period, so they aren't used.)"""
    period = _stripe_line(stripe_invoice).get("period") or {}
    if not period.get("start") or not period.get("end"):
        return None
    berlin = ZoneInfo("Europe/Berlin")
    start = datetime.fromtimestamp(period["start"], berlin).date()
    # Stripe's end is the moment the next period begins.
    end = datetime.fromtimestamp(period["end"], berlin).date() - timedelta(days=1)
    return (start, end) if end >= start else None


def _ordered_plan_id(stripe_invoice: dict) -> uuid.UUID | None:
    """The plan chosen at checkout, which the subscription carries in its metadata and Stripe
    copies to its invoices: under "parent" since API 2025-03-31, before that at the top level,
    and on the subscription's invoice line."""
    parent = stripe_invoice.get("parent") or {}
    for source in (parent.get("subscription_details"), stripe_invoice.get("subscription_details"),
                   _stripe_line(stripe_invoice)):
        plan_id = _uuid(((source or {}).get("metadata") or {}).get("plan_id"))
        if plan_id:
            return plan_id
    return None


def _plan_for(db: Session, tenant: Tenant, stripe_invoice: dict) -> Plan | None:
    """The plan actually charged: by its Stripe price, else the one ordered at checkout, else the
    account's plan. That one can still be the old plan, as Stripe may report the payment before
    the finished checkout."""
    line = _stripe_line(stripe_invoice)
    price_id = (line.get("price") or {}).get("id") \
        or ((line.get("pricing") or {}).get("price_details") or {}).get("price")
    if price_id:
        plan = db.query(Plan).filter(Plan.stripe_price_id_monthly == price_id).first()
        if plan:
            return plan
    ordered_id = _ordered_plan_id(stripe_invoice)
    plan = db.query(Plan).filter(Plan.id == ordered_id).first() if ordered_id else None
    if plan:
        return plan
    return db.query(Plan).filter(Plan.id == tenant.plan_id).first() if tenant.plan_id else None


def _handle_invoice_paid(db: Session, stripe_invoice: dict) -> None:
    """
    Fires on every successful subscription charge (first and every
    renewal) - each becomes an invoice via the same path
    app/routers/admin.py::confirm_payment uses for a manual payment. See
    this module's docstring for the amount-handling assumption.

    If the invoice or its email fails, the webhook answers 500 so that
    Stripe delivers the event again; a payment already invoiced is never
    invoiced twice, only an unsent email is sent.
    """
    customer_id = stripe_invoice.get("customer")
    tenant = db.query(Tenant).filter(Tenant.stripe_customer_id == customer_id).first() if customer_id else None
    if not tenant:
        return

    # a paid invoice only ever moves the end forward (events can arrive out of order)
    period_end = _invoice_period_end(stripe_invoice)
    if period_end and (tenant.current_period_end is None or period_end > tenant.current_period_end):
        tenant.current_period_end = period_end
        db.commit()

    amount_paid = stripe_invoice.get("amount_paid") or 0
    if amount_paid <= 0:  # e.g. the start of a trial: nothing was charged
        return
    if tenant.subscription_status != "active" or tenant.trial_ends_at is not None:
        tenant.subscription_status = "active"  # e.g. a SEPA payment that has now arrived
        tenant.trial_ends_at = None
        db.commit()

    owner = (
        db.query(User)
        .filter(User.tenant_id == tenant.id)
        .order_by(User.created_at.asc())
        .first()
    )
    if not owner:
        return

    settings_row = _get_or_create_settings(db)
    plan = _plan_for(db, tenant, stripe_invoice)
    plan_name = plan.name if plan else None
    stripe_id = stripe_invoice.get("id")

    try:
        existing = db.query(Invoice).filter(Invoice.stripe_invoice_id == stripe_id).first() if stripe_id else None
        if existing:
            welcome_once(db, tenant, owner, plan_name, settings_row.company_legal_name)
            if existing.email_sent_at is None:
                deliver_invoice(db, existing, settings_row)
            return

        gross_amount = Decimal(amount_paid) / 100
        net_amount = (gross_amount / (1 + invoice_vat_rate() / 100)).quantize(Decimal("0.01"))
        currency = (stripe_invoice.get("currency") or "eur").upper()
        issue_invoice(db, tenant, owner, settings_row, net_amount, subscription_description(plan_name), currency,
                      service_period=_service_period(stripe_invoice), payment_method="stripe",
                      stripe_invoice_id=stripe_id, plan_name=plan_name)
    except (ValueError, RuntimeError) as err:
        log.error("invoice.paid handling failed for tenant %s: %s", tenant.id, err)
        raise HTTPException(status_code=500, detail="Rechnung noch nicht zugestellt - bitte erneut senden.")


def _plain(stripe_object) -> dict:
    """The event's object as nested plain dicts. In current stripe versions the library's objects
    are no dicts any more: .get() on them raises, and the payment would be lost."""
    return stripe_object if isinstance(stripe_object, dict) else stripe_object.to_dict()


@router.post("/webhooks/stripe")
async def stripe_webhook(request: Request, db: Session = Depends(get_db)):
    if not settings.stripe_secret_key or not settings.stripe_webhook_secret:
        raise HTTPException(status_code=503, detail="Stripe ist nicht konfiguriert.")
    stripe.api_key = settings.stripe_secret_key

    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")
    try:
        event = stripe.Webhook.construct_event(payload, sig_header, settings.stripe_webhook_secret)
    except (ValueError, stripe.error.SignatureVerificationError):
        raise HTTPException(status_code=400, detail="Invalid webhook signature")

    event_type = event["type"]
    data = _plain(event["data"]["object"])

    if event_type == "checkout.session.completed":
        _handle_checkout_completed(db, data)
    elif event_type == "invoice.paid":
        _handle_invoice_paid(db, data)
    elif event_type in ("customer.subscription.updated", "customer.subscription.deleted"):
        _handle_subscription_updated(db, data)

    return {"received": True}


# --- PayPal: one month paid once (Orders v2), like Dalilacom ---

def _require_paypal_configured() -> None:
    if not paypal_service.paypal_ready():
        raise HTTPException(status_code=503, detail="PayPal ist nicht konfiguriert.")


@router.post("/paypal/order", response_model=CheckoutSessionOut)
def create_paypal_order(
    payload: CheckoutSessionRequest,
    current_user: User = Depends(get_current_user_ignoring_trial),
    db: Session = Depends(get_db),
):
    _require_paypal_configured()
    plan, tenant = _plan_and_tenant_for_payment(db, payload.plan_id, current_user)
    price = price_for(tenant, plan)
    if not (price and price > 0):
        raise HTTPException(status_code=400, detail="Für diesen Plan ist noch kein Preis hinterlegt.")
    if stripe_running(tenant):
        raise HTTPException(status_code=409, detail="Für dieses Konto läuft bereits ein Abo über Stripe. "
                                                    "Bitte dort verwalten oder zuerst kündigen.")

    payment = PaypalPayment(tenant_id=tenant.id, plan_id=plan.id, amount=price,
                            currency=(plan.currency or "EUR").upper())
    db.add(payment)
    db.commit()
    back = f"{settings.frontend_url.rstrip('/')}/billing/paypal/return"
    try:
        order_id, approve_url = paypal_service.create_order(
            reference=str(payment.id), amount=payment.amount, currency=payment.currency,
            description=f"NettoDesk - {plan.name} (1 Monat)", return_url=back, cancel_url=f"{back}?cancel=1")
    except (PaypalError, httpx.HTTPError, ValueError) as err:
        payment.status = "failed"
        db.commit()
        log.warning("PayPal order for tenant %s failed: %s", tenant.id, err)
        raise HTTPException(status_code=502, detail=str(err) if isinstance(err, PaypalError)
                            else "PayPal ist gerade nicht erreichbar.")
    payment.order_id = order_id
    db.commit()
    return CheckoutSessionOut(url=approve_url)


def _next_paid_month(tenant: Tenant) -> tuple[date, date]:
    """The month this payment pays for: from today, or right after a month already paid for."""
    start = today()
    if tenant.current_period_end:
        paid_until = tenant.current_period_end.astimezone(BERLIN).date()
        start = max(start, paid_until)
    return month_period(start)


def settle_paypal_order(db: Session, order_id: str) -> str:
    """
    Captures an approved order and, only for a completed capture of exactly
    this amount for this payment, extends the account by one month and issues
    the invoice. Safe to run twice (row lock + the invoice's payment id).
    Returns success, pending or failed.
    """
    payment = (db.query(PaypalPayment).filter(PaypalPayment.order_id == order_id)
               .with_for_update().populate_existing().first())
    if not payment:
        return "failed"
    if payment.status == "pending":
        try:
            order = paypal_service.capture_order(order_id, str(payment.id))
        except (PaypalError, httpx.HTTPError, ValueError) as err:
            db.rollback()
            log.warning("PayPal capture of %s failed: %s", order_id, err)
            return "pending"
        capture = paypal_service.completed_capture(order)
        if not capture:
            if order.get("status") == "VOIDED":
                payment.status = "failed"
                db.commit()
                return "failed"
            db.rollback()
            return "pending"
        if capture.get("status") == "PENDING":
            db.rollback()
            return "pending"
        amount = capture.get("amount") or {}
        paid_right = (capture.get("status") == "COMPLETED"
                      and amount.get("currency_code") == payment.currency
                      and amount.get("value") == paypal_service.value(payment.amount)
                      and capture.get("custom_id") == str(payment.id))
        if not paid_right:
            payment.status = "failed"
            db.commit()
            log.error("PayPal order %s: capture does not match payment %s", order_id, payment.id)
            return "failed"
        tenant = db.query(Tenant).filter(Tenant.id == payment.tenant_id).with_for_update().first()
        start, end = _next_paid_month(tenant)
        payment.status = "paid"
        payment.capture_id = capture.get("id")
        payment.paid_at = datetime.now(timezone.utc)
        start_plan(tenant, payment.plan_id)
        tenant.subscription_status = "active"
        tenant.trial_ends_at = None
        tenant.current_period_end = datetime.combine(end + timedelta(days=1), datetime.min.time(), BERLIN)
        db.commit()
        _invoice_paypal_payment(db, payment, (start, end))
    elif payment.status != "paid":
        return "failed"
    return "success"


def _invoice_paypal_payment(db: Session, payment: PaypalPayment, period: tuple[date, date]) -> None:
    tenant = db.query(Tenant).filter(Tenant.id == payment.tenant_id).first()
    owner = db.query(User).filter(User.tenant_id == tenant.id).order_by(User.created_at.asc()).first()
    plan = db.query(Plan).filter(Plan.id == payment.plan_id).first()
    if not owner:
        return
    net_amount = (Decimal(payment.amount) / (1 + invoice_vat_rate() / 100)).quantize(Decimal("0.01"))
    try:
        issue_invoice(db, tenant, owner, _get_or_create_settings(db), net_amount,
                      subscription_description(plan.name if plan else None), payment.currency,
                      service_period=period, payment_method="paypal",
                      stripe_invoice_id=f"paypal:{payment.order_id}", plan_name=plan.name if plan else None)
    except (ValueError, RuntimeError) as err:
        # The money is in and the month is given; the admin can still issue or resend the invoice.
        log.error("PayPal payment %s: invoice failed: %s", payment.id, err)


@router.get("/paypal/return")
def paypal_return(token: str = "", cancel: str = "", db: Session = Depends(get_db)):
    """PayPal sends the customer back here (order id in ?token=) after approving or cancelling."""
    target = f"{settings.frontend_url.rstrip('/')}/app/settings.html?billing="
    if not re.fullmatch(r"[A-Z0-9]{5,40}", token or ""):
        return RedirectResponse(target + "cancelled", status_code=303)
    if cancel:
        payment = db.query(PaypalPayment).filter(PaypalPayment.order_id == token,
                                                 PaypalPayment.status == "pending").first()
        if payment:
            payment.status = "cancelled"
            db.commit()
        return RedirectResponse(target + "cancelled", status_code=303)
    if not paypal_service.paypal_ready():
        return RedirectResponse(target + "failed", status_code=303)
    return RedirectResponse(target + settle_paypal_order(db, token), status_code=303)
