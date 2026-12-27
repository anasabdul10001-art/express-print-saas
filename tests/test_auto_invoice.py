"""Automatic buyer invoice by e-mail."""
import io
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pypdf

from app.database import SessionLocal
from app.models.order import Order
from app.models.sales_invoice import InvoiceEmailDelivery, SalesInvoice
from app.models.tenant import Tenant
from app.services import auto_invoice_service, email_service
from tests.test_sales_invoices import PROFILE, _order, _seller

BUYER = dict(buyer_email="abc123@members.ebay.com", buyer_username="kaeufer1",
             ebay_payment_status="PAID", external_order_ref="10-11111-22222",
             recipient_name="Erika Müller", recipient_street1="Weg 2", recipient_zip="01067",
             recipient_city="Dresden", recipient_country_code="DE",
             shipping_service="Deutsche Post Warensendung")


def _tenant_id(client, headers):
    return client.get("/auth/me", headers=headers).json()["tenant_id"]


def _enable(client, headers, since=None):
    assert client.put("/sales-invoices/auto-settings", headers=headers,
                      json={"enabled": True}).status_code == 200
    if since is not None:
        with SessionLocal() as db:
            db.get(Tenant, _tenant_id(client, headers)).auto_invoice_since = since
            db.commit()


def _ready_sender(monkeypatch, sent):
    monkeypatch.setattr(email_service, "sender_ready", lambda: True)
    monkeypatch.setattr(email_service, "send_buyer_invoice_email",
                        lambda *args: sent.append(args))


def test_paid_order_is_invoiced_and_emailed_once(client, register, monkeypatch):
    headers = _seller(client, register, phone="+49 176 123", email="shop@example.de")
    order_id = _order(client, headers, price=3.49, **BUYER)
    _enable(client, headers, since=datetime.now(timezone.utc) - timedelta(days=1))
    sent = []
    _ready_sender(monkeypatch, sent)

    with SessionLocal() as db:
        tenant_id = _tenant_id(client, headers)
        first = auto_invoice_service.process_order(db, tenant_id, order_id)
        second = auto_invoice_service.process_order(db, tenant_id, order_id)
    assert first["status"] == "sent" and second["status"] == "sent"
    assert len(sent) == 1
    to_email, seller_name, seller_email, number, order_ref, pdf = sent[0]
    assert to_email == "abc123@members.ebay.com"
    assert seller_name == PROFILE["legal_name"] and seller_email == "shop@example.de"
    assert order_ref == "10-11111-22222"

    text = "\n".join(p.extract_text() for p in pypdf.PdfReader(io.BytesIO(pdf)).pages)
    for expected in ("RECHNUNG/PACKZETTEL", "Lieferadresse", "Absenderadresse",
                     "Anmeldeadresse des Käufers", "Erika Müller", "Muster Händler",
                     "Steuernummer: 123/456/789", "+49 176 123", "abc123@members.ebay.com",
                     "Nutzername: kaeufer1", "Bestellung: 10-11111-22222", "Stückzahl",
                     "Artikelpreis", "MwSt.-Satz", "insgesamt", "Deutsche Post Warensendung",
                     "Versand (ohne MwSt.)", "Gesamtbetrag", "3,49 €", "§ 19 UStG",
                     "Vielen Dank für Ihren Einkauf"):
        assert expected in text, expected
    assert "NettoDesk" not in text and "eBay" not in text

    deliveries = client.get("/sales-invoices/deliveries", headers=headers).json()
    assert deliveries[0]["status"] == "sent" and deliveries[0]["sent_at"]


def test_waits_for_sender_domain_without_issuing(client, register, monkeypatch):
    headers = _seller(client, register)
    order_id = _order(client, headers, **BUYER)
    _enable(client, headers, since=datetime.now(timezone.utc) - timedelta(days=1))
    monkeypatch.setattr(email_service, "sender_ready", lambda: False)

    with SessionLocal() as db:
        result = auto_invoice_service.process_order(db, _tenant_id(client, headers), order_id)
        assert db.query(SalesInvoice).count() == 0  # no number burned while waiting
    assert result["status"] == "waiting" and "Absender-Domain" in result["detail"]
    settings = client.get("/sales-invoices/auto-settings", headers=headers).json()
    assert settings["enabled"] is True and settings["sender_ready"] is False
    assert settings["profile_complete"] is True


def test_skips_unpaid_canceled_abroad_and_missing_email(client, register, monkeypatch):
    headers = _seller(client, register)
    _enable(client, headers, since=datetime.now(timezone.utc) - timedelta(days=1))
    sent = []
    _ready_sender(monkeypatch, sent)
    cases = [
        (dict(BUYER, ebay_payment_status="PENDING"), "waiting", "nicht bezahlt"),
        (dict(BUYER, status="canceled"), "skipped", "storniert"),
        (dict(BUYER, recipient_country_code="AT"), "skipped", "außerhalb Deutschlands"),
        (dict(BUYER, buyer_email=None), "skipped", "Keine Käufer-E-Mail"),
    ]
    with SessionLocal() as db:
        tenant_id = _tenant_id(client, headers)
        for index, (fields, status, detail) in enumerate(cases):
            order_id = _order(client, headers, sku=f"S{index}", **fields)
            result = auto_invoice_service.process_order(db, tenant_id, order_id)
            assert result["status"] == status and detail in result["detail"], result
    assert sent == []


def test_off_and_before_activation_do_nothing(client, register, monkeypatch):
    headers = _seller(client, register)
    order_id = _order(client, headers, **BUYER)
    sent = []
    _ready_sender(monkeypatch, sent)
    with SessionLocal() as db:
        tenant_id = _tenant_id(client, headers)
        assert auto_invoice_service.process_order(db, tenant_id, order_id)["status"] == "off"
    _enable(client, headers)  # since = now, the order is older
    with SessionLocal() as db:
        result = auto_invoice_service.process_order(db, _tenant_id(client, headers), order_id)
        assert result["status"] == "before_activation"
        assert db.query(InvoiceEmailDelivery).count() == 0
    assert sent == []


def test_failed_send_keeps_invoice_and_retries(client, register, monkeypatch):
    headers = _seller(client, register)
    order_id = _order(client, headers, **BUYER)
    _enable(client, headers, since=datetime.now(timezone.utc) - timedelta(days=1))
    monkeypatch.setattr(email_service, "sender_ready", lambda: True)

    def boom(*args):
        raise RuntimeError("resend down")

    monkeypatch.setattr(email_service, "send_buyer_invoice_email", boom)
    with SessionLocal() as db:
        tenant_id = _tenant_id(client, headers)
        result = auto_invoice_service.process_order(db, tenant_id, order_id)
        assert result["status"] == "waiting" and "neuer Versuch" in result["detail"]
        invoice = db.query(SalesInvoice).one()  # issued, number kept
        number = invoice.number

    sent = []
    _ready_sender(monkeypatch, sent)
    with SessionLocal() as db:
        result = auto_invoice_service.process_order(db, tenant_id, order_id)
    assert result["status"] == "sent" and len(sent) == 1 and sent[0][3] == number


def test_manual_send_endpoint(client, register, monkeypatch):
    headers = _seller(client, register)
    order_id = _order(client, headers, **BUYER)
    sent = []
    _ready_sender(monkeypatch, sent)
    r = client.post(f"/sales-invoices/orders/{order_id}/send-email", headers=headers)
    assert r.status_code == 200 and r.json()["status"] == "sent" and len(sent) == 1
    # Again: already sent, no second e-mail.
    r = client.post(f"/sales-invoices/orders/{order_id}/send-email", headers=headers)
    assert r.status_code == 200 and len(sent) == 1


def test_buyer_email_payload_has_no_platform_name(monkeypatch):
    monkeypatch.setattr(email_service.settings, "resend_from_email", "Rechnungen <rechnung@shop.example>")
    payload = email_service.buyer_invoice_payload(
        "abc@members.ebay.com", "Muster Händler", "shop@example.de", "RE-2026-0001", "10-1", b"%PDF")
    assert payload["from"] == "Muster Händler <rechnung@shop.example>"
    assert payload["reply_to"] == "shop@example.de"
    assert "NettoDesk" not in str(payload)
    assert email_service.sender_ready() is False  # no API key in tests


def test_ebay_sync_stores_buyer_email():
    from app.services.ebay_order_service import _extract_ship_to
    ship_to = _extract_ship_to({"fulfillmentStartInstructions": [{"shippingStep": {
        "shippingServiceCode": "DE_DeutschePostWarensendung",
        "shipTo": {"fullName": "Erika", "email": "x@members.ebay.com",
                   "contactAddress": {"addressLine1": "Weg 2", "city": "Dresden",
                                      "postalCode": "01067", "countryCode": "DE"}}}}]})
    assert ship_to["buyer_email"] == "x@members.ebay.com"
    assert ship_to["shipping_service"] == "DE_DeutschePostWarensendung"
