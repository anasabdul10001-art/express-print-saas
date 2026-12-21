"""E-mail printing (Beta): labels mailed as PDF to the printer's address.

The mail sender is faked - what is verified is our whole chain: the right
PDF at the right paper size to the address the seller entered, queue
retries with backoff, no duplicates, strict tenant isolation. Printing
the attachment is the printer maker's part.
"""

import io
from datetime import datetime, timedelta, timezone

import pytest
from fpdf import FPDF
from pypdf import PdfReader

from app.database import SessionLocal
from app.models.email_print import EmailPrintJob
from app.services import email_print_service, email_service


def _label_pdf(text="Etikett"):
    pdf = FPDF(unit="mm", format=(100, 150))
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 20)
    pdf.cell(0, 20, text)
    return bytes(pdf.output())


def _order_with_label(client, headers, sku):
    product = client.post("/products", headers=headers, json={
        "sku": sku, "title": "Mail Print Product", "selling_price": 20,
        "purchase_price": 10, "stock_quantity": 10}).json()
    client.post("/print-agents", headers=headers, json={"name": "Agent"})
    order = client.post("/orders", headers=headers,
                        json={"items": [{"product_id": product["id"], "quantity": 1}]}).json()
    ok = client.post(f"/print-jobs/order/{order['id']}/upload-label", headers=headers,
                     files={"file": ("label.pdf", _label_pdf(), "application/pdf")})
    assert ok.status_code == 201, ok.text
    return order


def _order_without_label(client, headers, sku):
    product = client.post("/products", headers=headers, json={
        "sku": sku, "title": "No Label Product", "selling_price": 20,
        "purchase_price": 10, "stock_quantity": 10}).json()
    return client.post("/orders", headers=headers,
                       json={"items": [{"product_id": product["id"], "quantity": 1}]}).json()


def _configure(client, headers, paper="a6", enabled=True, auto=False):
    response = client.put("/email-print/settings", headers=headers, json={
        "printer_email": "drucker@beispiel.de", "paper": paper,
        "enabled": enabled, "auto_enabled": auto})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def sent_mails(monkeypatch):
    mails = []

    def fake_send(to_email, subject, pdf_bytes, filename="etikett.pdf"):
        mails.append({"to": to_email, "subject": subject,
                      "pdf": pdf_bytes, "filename": filename})

    monkeypatch.setattr(email_service, "send_label_email", fake_send)
    return mails


def _page_mm(pdf_bytes):
    page = PdfReader(io.BytesIO(pdf_bytes)).pages[0]
    return float(page.mediabox.width) * 25.4 / 72, float(page.mediabox.height) * 25.4 / 72


def test_email_print_single_label_sent_at_chosen_paper(client, register, sent_mails):
    headers, _ = register()
    order = _order_with_label(client, headers, "EP-1")
    status_before = client.get("/orders", headers=headers).json()[0]["status"]
    _configure(client, headers, paper="a6")

    response = client.post(f"/email-print/order/{order['id']}", headers=headers,
                           json={"idempotency_key": "click-1"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "sent" and body["created"] is True
    assert body["recipient"] == "drucker@beispiel.de"

    assert len(sent_mails) == 1
    assert sent_mails[0]["to"] == "drucker@beispiel.de"
    width, height = _page_mm(sent_mails[0]["pdf"])
    assert abs(width - 105) < 1 and abs(height - 148) < 1  # A6 as configured

    # Same click retried: same job, no second mail.
    again = client.post(f"/email-print/order/{order['id']}", headers=headers,
                        json={"idempotency_key": "click-1"})
    assert again.json()["created"] is False
    assert again.json()["id"] == body["id"]
    assert len(sent_mails) == 1

    # Mailing the label changed nothing about the order.
    assert client.get("/orders", headers=headers).json()[0]["status"] == status_before
    log = client.get("/email-print/jobs", headers=headers).json()
    assert len(log) == 1 and log[0]["status"] == "sent"


def test_email_print_batch_one_mail_one_merged_pdf(client, register, sent_mails):
    headers, _ = register()
    first = _order_with_label(client, headers, "EP-2")
    second = _order_with_label(client, headers, "EP-3")
    without = _order_without_label(client, headers, "EP-4")
    _configure(client, headers, paper="100x150")

    response = client.post("/email-print/batch", headers=headers, json={
        "order_ids": [first["id"], second["id"], without["id"]],
        "idempotency_key": "batch-1"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "sent" and body["label_count"] == 2
    assert body["skipped"] == 1
    assert len(sent_mails) == 1  # one mail, not one per label
    assert len(PdfReader(io.BytesIO(sent_mails[0]["pdf"])).pages) == 2


def test_email_print_test_mail_and_settings_validation(client, register, sent_mails):
    headers, _ = register()
    # No printer address yet: test mail refused with a clear message.
    refused = client.post("/email-print/test", headers=headers, json={})
    assert refused.status_code == 400
    # Bad address and bad paper are refused.
    assert client.put("/email-print/settings", headers=headers, json={
        "printer_email": "kein-email", "paper": "a6", "enabled": True}).status_code == 422
    assert client.put("/email-print/settings", headers=headers, json={
        "printer_email": "drucker@beispiel.de", "paper": "letter",
        "enabled": True}).status_code == 422
    # Enabling without an address is refused.
    assert client.put("/email-print/settings", headers=headers, json={
        "printer_email": None, "paper": "a6", "enabled": True}).status_code == 422

    # Test mail works while e-mail printing itself is still off.
    _configure(client, headers, paper="100x150", enabled=False)
    response = client.post("/email-print/test", headers=headers,
                           json={"idempotency_key": "test-1"})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "sent"
    assert len(sent_mails) == 1
    width, height = _page_mm(sent_mails[0]["pdf"])
    assert abs(width - 100) < 1 and abs(height - 150) < 1
    assert "Testdruck" in sent_mails[0]["subject"]

    # But real labels are refused while switched off.
    order = _order_with_label(client, headers, "EP-5")
    assert client.post(f"/email-print/order/{order['id']}",
                       headers=headers, json={}).status_code == 400


def test_email_print_retry_backoff_then_failed(client, register, monkeypatch):
    headers, _ = register()
    order = _order_with_label(client, headers, "EP-6")
    _configure(client, headers)

    calls = {"n": 0}

    def failing_send(*args, **kwargs):
        calls["n"] += 1
        raise RuntimeError("resend_send_failed: boom")

    monkeypatch.setattr(email_service, "send_label_email", failing_send)
    response = client.post(f"/email-print/order/{order['id']}", headers=headers,
                           json={"idempotency_key": "retry-1"})
    assert response.json()["status"] == "pending"  # queued for retry, not lost
    assert response.json()["attempts"] == 1
    assert calls["n"] == 1

    with SessionLocal() as db:
        job = db.query(EmailPrintJob).one()
        assert job.next_attempt_at is not None
        assert job.next_attempt_at > datetime.now(timezone.utc)
        # Not due yet: the background tick leaves it alone.
        assert email_print_service.process_due(db) == 0
        # Make it due repeatedly until it gives up for good.
        for _ in range(email_print_service.MAX_ATTEMPTS - 1):
            job.next_attempt_at = datetime.now(timezone.utc) - timedelta(minutes=1)
            db.commit()
            email_print_service.process_due(db)
            db.refresh(job)
        assert job.status == "failed"
        assert job.attempts == email_print_service.MAX_ATTEMPTS
        assert job.next_attempt_at is None
    assert calls["n"] == email_print_service.MAX_ATTEMPTS
    log = client.get("/email-print/jobs", headers=headers).json()
    assert log[0]["status"] == "failed"


def test_email_print_retry_eventually_sends(client, register, monkeypatch):
    headers, _ = register()
    order = _order_with_label(client, headers, "EP-7")
    _configure(client, headers)

    state = {"fail": True, "sent": 0}

    def flaky_send(*args, **kwargs):
        if state["fail"]:
            raise RuntimeError("resend_send_failed: temporary")
        state["sent"] += 1

    monkeypatch.setattr(email_service, "send_label_email", flaky_send)
    response = client.post(f"/email-print/order/{order['id']}", headers=headers,
                           json={"idempotency_key": "flaky-1"})
    assert response.json()["status"] == "pending"

    state["fail"] = False
    with SessionLocal() as db:
        job = db.query(EmailPrintJob).one()
        job.next_attempt_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()
        assert email_print_service.process_due(db) == 1
        db.refresh(job)
        assert job.status == "sent" and job.sent_at is not None
    assert state["sent"] == 1


def test_email_print_auto_queues_new_labels_once(client, register, sent_mails):
    headers, _ = register()
    old_order = _order_with_label(client, headers, "EP-8")  # label before auto on
    _configure(client, headers, auto=True)
    new_order = _order_with_label(client, headers, "EP-9")  # label after auto on

    with SessionLocal() as db:
        assert email_print_service.run_auto(db) == 1  # only the new label
        assert email_print_service.run_auto(db) == 0  # re-scan mails nothing twice
        assert email_print_service.process_due(db) == 1
    assert len(sent_mails) == 1
    log = client.get("/email-print/jobs", headers=headers).json()
    assert len(log) == 1 and log[0]["kind"] == "auto"
    assert old_order["id"] != new_order["id"]


def test_email_print_tenant_isolation_and_auth(client, register, sent_mails):
    headers, _ = register()
    order = _order_with_label(client, headers, "EP-10")
    _configure(client, headers)
    other_headers, _ = register()
    _configure(client, other_headers)

    # Another tenant cannot mail this order's label, nor see the log.
    assert client.post(f"/email-print/order/{order['id']}",
                       headers=other_headers, json={}).status_code == 404
    batch = client.post("/email-print/batch", headers=other_headers,
                        json={"order_ids": [order["id"]]})
    assert batch.status_code == 400
    assert client.get("/email-print/jobs", headers=other_headers).json() == []
    assert sent_mails == []

    assert client.get("/email-print/settings").status_code == 401
    assert client.post(f"/email-print/order/{order['id']}", json={}).status_code == 401
    assert client.post("/email-print/test", json={}).status_code == 401
