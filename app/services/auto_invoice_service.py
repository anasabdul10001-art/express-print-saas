"""
Automatic buyer invoice by e-mail: when a paid order arrives, the seller's
invoice is issued (same numbering and snapshot as the manual button) and sent
to the buyer's (masked) marketplace e-mail - the seller downloads, copies and
sends nothing. The invoice and the e-mail carry the merchant's name only.

One InvoiceEmailDelivery row per order, claimed before sending, makes sure an
invoice never goes out twice. While no verified sending domain is configured
(email_service.sender_ready) orders wait instead of being issued into the
void; the background loop picks them up once sending works.
"""

import json
import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.order import Order
from app.models.sales_invoice import InvoiceEmailDelivery, SalesInvoice, SellerProfile
from app.models.tenant import Tenant
from app.services import einvoice_service, email_service
from app.services import sales_invoice_service as invoice_service

log = logging.getLogger("auto_invoice")
MAX_ATTEMPTS = 5
WAITING_DETAIL = "Wartet auf den E-Mail-Versand (Absender-Domain noch nicht eingerichtet)."


def locked_profile(db: Session, tenant_id) -> SellerProfile:
    """The tenant's profile row, locked until commit: issuing and cancelling are
    serialised, so two clicks can't take the same number or invoice one order twice."""
    db.execute(insert(SellerProfile).values(tenant_id=tenant_id, number_prefix="RE", last_number=0)
               .on_conflict_do_nothing())
    return db.query(SellerProfile).filter(SellerProfile.tenant_id == tenant_id).with_for_update().one()


def _next_number(profile: SellerProfile, today: date) -> str:
    profile.last_number += 1
    prefix = f"{profile.number_prefix}-" if profile.number_prefix else ""
    return f"{prefix}{today.year}-{profile.last_number:04d}"


def active_invoice(db: Session, tenant_id, order_id) -> SalesInvoice | None:
    existing = db.query(SalesInvoice).filter(SalesInvoice.tenant_id == tenant_id,
                                             SalesInvoice.order_id == order_id).all()
    cancelled = {i.cancels_id for i in existing if i.cancels_id}
    return next((i for i in existing if i.kind == "invoice" and i.id not in cancelled), None)


def issue_invoice(db: Session, tenant: Tenant, order: Order, delivery_date: date) -> SalesInvoice:
    """Issues the order's invoice exactly like the manual button. The caller
    holds the profile lock (locked_profile) and commits. Raises InvoiceError."""
    profile = locked_profile(db, tenant.id)
    snapshot = invoice_service.build_snapshot(order, profile, tenant.vat_mode, delivery_date)
    today = datetime.now(invoice_service.BERLIN).date()
    invoice = SalesInvoice(
        tenant_id=tenant.id, order_id=order.id, number=_next_number(profile, today), kind="invoice",
        issue_date=today, gross_amount=snapshot["gross"], data=json.dumps(snapshot, ensure_ascii=False),
    )
    invoice.pdf = invoice_service.render_pdf(snapshot, invoice.number, today)
    invoice.xml = einvoice_service.build_xml(snapshot, invoice.number, today)
    db.add(invoice)
    db.flush()
    return invoice


def _claim(db: Session, tenant_id, order_id) -> InvoiceEmailDelivery:
    delivery = db.query(InvoiceEmailDelivery).filter(InvoiceEmailDelivery.order_id == order_id).first()
    if delivery:
        return delivery
    delivery = InvoiceEmailDelivery(tenant_id=tenant_id, order_id=order_id, status="waiting")
    db.add(delivery)
    try:
        db.commit()
    except IntegrityError:  # another run claimed it first
        db.rollback()
        delivery = db.query(InvoiceEmailDelivery).filter(InvoiceEmailDelivery.order_id == order_id).one()
    return delivery


def _finish(db: Session, delivery: InvoiceEmailDelivery, status: str, detail: str | None = None) -> dict:
    delivery.status = status
    delivery.detail = detail
    if status == "sent":
        delivery.sent_at = datetime.now(timezone.utc)
        delivery.next_attempt_at = None
    db.commit()
    return {"status": status, "detail": detail, "invoice_id": str(delivery.invoice_id) if delivery.invoice_id else None}


def _skip_reason(order: Order) -> str | None:
    if order.status == "canceled":
        return "Bestellung storniert - keine Rechnung."
    if order.ebay_payment_status != "PAID":
        return "Bestellung noch nicht bezahlt."
    if not order.buyer_email:
        return "Keine Käufer-E-Mail von eBay erhalten."
    if order.recipient_country_code not in (None, "", "DE"):
        return "Lieferung außerhalb Deutschlands - Rechnung bitte von Hand prüfen."
    return None


def process_order(db: Session, tenant_id, order_id, manual: bool = False) -> dict:
    """Issues (if needed) and e-mails one order's invoice, once. Manual runs
    ignore the switch, the activation date and an earlier skip/failure."""
    tenant = db.get(Tenant, tenant_id)
    order = db.query(Order).filter(Order.id == order_id, Order.tenant_id == tenant_id).first()
    if not tenant or not order:
        return {"status": "skipped", "detail": "Bestellung nicht gefunden.", "invoice_id": None}
    if not manual and not tenant.auto_invoice_enabled:
        return {"status": "off", "detail": None, "invoice_id": None}
    if not manual and tenant.auto_invoice_since and order.created_at and order.created_at < tenant.auto_invoice_since:
        return {"status": "before_activation", "detail": None, "invoice_id": None}

    delivery = _claim(db, tenant_id, order_id)
    if delivery.status == "sent":
        return {"status": "sent", "detail": delivery.detail,
                "invoice_id": str(delivery.invoice_id) if delivery.invoice_id else None}
    if not manual and delivery.status in ("skipped", "failed"):
        return {"status": delivery.status, "detail": delivery.detail,
                "invoice_id": str(delivery.invoice_id) if delivery.invoice_id else None}

    reason = _skip_reason(order)
    if reason:
        # Not paid yet is not final: the order may still be paid.
        if order.ebay_payment_status != "PAID" and order.status != "canceled":
            delivery.next_attempt_at = datetime.now(timezone.utc) + timedelta(hours=1)
            return _finish(db, delivery, "waiting", reason)
        return _finish(db, delivery, "skipped", reason)

    if not email_service.sender_ready():
        delivery.next_attempt_at = datetime.now(timezone.utc) + timedelta(hours=6)
        return _finish(db, delivery, "waiting", WAITING_DETAIL)

    invoice = active_invoice(db, tenant_id, order_id)
    if invoice is None:
        delivery_date = order.ordered_at.date() if order.ordered_at else datetime.now(invoice_service.BERLIN).date()
        try:
            invoice = issue_invoice(db, tenant, order, delivery_date)
        except invoice_service.InvoiceError as err:
            db.rollback()
            delivery = _claim(db, tenant_id, order_id)
            return _finish(db, delivery, "skipped", str(err))
    delivery.invoice_id = invoice.id
    delivery.status = "sending"
    delivery.attempts += 1
    db.commit()

    profile = db.get(SellerProfile, tenant_id)
    seller_name = (profile.legal_name if profile else None) or tenant.company_name
    order_ref = order.external_order_ref
    if order_ref and order_ref.startswith("deleted:"):
        order_ref = None
    try:
        email_service.send_buyer_invoice_email(
            order.buyer_email, seller_name, profile.email if profile else None,
            invoice.number, order_ref, invoice.pdf)
    except Exception as exc:  # noqa: BLE001 - recorded, retried with backoff
        log.warning("invoice e-mail for order %s failed: %s", order_id, exc)
        if delivery.attempts >= MAX_ATTEMPTS:
            return _finish(db, delivery, "failed", f"E-Mail-Versand fehlgeschlagen: {exc}"[:500])
        delivery.next_attempt_at = datetime.now(timezone.utc) + timedelta(minutes=5 * 2 ** delivery.attempts)
        return _finish(db, delivery, "waiting", f"E-Mail-Versand fehlgeschlagen, neuer Versuch folgt: {exc}"[:500])
    return _finish(db, delivery, "sent", f"Rechnung {invoice.number} an den Käufer gesendet.")


def process_orders(db: Session, tenant_id, order_ids) -> None:
    """Hook for freshly synced orders; never breaks the sync."""
    for order_id in order_ids:
        try:
            process_order(db, tenant_id, order_id)
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            log.warning("auto invoice for order %s failed: %s", order_id, exc)


def run_due(db: Session) -> None:
    """Background loop: retries waiting deliveries and catches orders that were
    paid after they arrived. Bounded per run."""
    now = datetime.now(timezone.utc)
    due = (db.query(InvoiceEmailDelivery)
           .join(Tenant, Tenant.id == InvoiceEmailDelivery.tenant_id)
           .filter(Tenant.auto_invoice_enabled.is_(True), InvoiceEmailDelivery.status == "waiting",
                   (InvoiceEmailDelivery.next_attempt_at.is_(None)) | (InvoiceEmailDelivery.next_attempt_at <= now))
           .limit(50).all())
    for delivery in due:
        process_orders(db, delivery.tenant_id, [delivery.order_id])

    tenants = db.query(Tenant).filter(Tenant.auto_invoice_enabled.is_(True),
                                      Tenant.auto_invoice_since.isnot(None)).all()
    for tenant in tenants:
        fresh = (db.query(Order.id)
                 .outerjoin(InvoiceEmailDelivery, InvoiceEmailDelivery.order_id == Order.id)
                 .filter(Order.tenant_id == tenant.id, Order.created_at >= tenant.auto_invoice_since,
                         Order.ebay_payment_status == "PAID", InvoiceEmailDelivery.id.is_(None))
                 .limit(50).all())
        process_orders(db, tenant.id, [row[0] for row in fresh])
