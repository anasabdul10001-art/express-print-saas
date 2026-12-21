"""E-mail printing (Beta): queue + sender for labels mailed to a printer.

Why e-mail is the no-computer path we can stand behind without owning such
a printer: our whole chain is testable here (the right PDF, at the right
paper size, to the address the seller entered, with retries), and printing
the attachment is the printer maker's documented job (HP, Epson Connect,
Brother and others give the printer an address and print PDF attachments).

One merged PDF per mail, a page per label: several attachments are the
risky variant (some printers print only the first attachment), one PDF
with several pages is what every mail-printing printer handles.

Nothing here buys postage or changes an order; it reads the label that
already exists (browser_print_service) and mails it.
"""

import hashlib
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

from fpdf import FPDF
from sqlalchemy.orm import Session

from app.models.email_print import EmailPrintJob, EmailPrintSettings
from app.models.internetmarke import InternetmarkePurchase
from app.models.order import Order
from app.models.print_job import PrintJob
from app.services import browser_print_service, email_service

log = logging.getLogger("email_print")

MAX_ATTEMPTS = 5
# 1, 5, 15, 60 minutes between tries - a printer/cloud hiccup is usually
# over in minutes; after that the seller sees "failed" and can resend.
BACKOFF_MINUTES = (1, 5, 15, 60)
RATE_LIMIT_PER_HOUR = 60  # mails per tenant; a batch counts once
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class EmailPrintError(Exception):
    """Seller-facing refusal (German), HTTP status attached by the router."""


def valid_email(value: str) -> bool:
    return bool(_EMAIL_RE.match(value or "")) and len(value) <= 320


def get_settings(db: Session, tenant_id) -> EmailPrintSettings | None:
    return db.query(EmailPrintSettings).filter(
        EmailPrintSettings.tenant_id == tenant_id).first()


def _require_ready(db: Session, tenant_id) -> EmailPrintSettings:
    cfg = get_settings(db, tenant_id)
    if cfg is None or not cfg.printer_email:
        raise EmailPrintError(
            "Erst unter Print-Agents die E-Mail-Adresse deines Druckers eintragen.")
    if not cfg.enabled:
        raise EmailPrintError(
            "E-Mail-Druck ist ausgeschaltet. Unter Print-Agents einschalten.")
    return cfg


def _check_rate_limit(db: Session, tenant_id) -> None:
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    count = db.query(EmailPrintJob).filter(
        EmailPrintJob.tenant_id == tenant_id,
        EmailPrintJob.created_at >= since).count()
    if count >= RATE_LIMIT_PER_HOUR:
        raise EmailPrintError(
            "Zu viele Druck-E-Mails in der letzten Stunde. Bitte kurz warten.")


def _enqueue(db: Session, tenant_id, cfg: EmailPrintSettings, *, kind: str,
             pdf: bytes, order_id=None, order_refs: str | None = None,
             label_count: int = 1, idempotency_key: str) -> tuple[EmailPrintJob, bool]:
    """Queue one mail. Same tenant + idempotency key = same job returned,
    never a second mail (double click, retried request, auto re-scan)."""
    existing = db.query(EmailPrintJob).filter(
        EmailPrintJob.tenant_id == tenant_id,
        EmailPrintJob.idempotency_key == idempotency_key).first()
    if existing is not None:
        return existing, False
    _check_rate_limit(db, tenant_id)
    job = EmailPrintJob(
        tenant_id=tenant_id, order_id=order_id, kind=kind,
        recipient=cfg.printer_email, order_refs=order_refs,
        label_count=label_count, pdf_data=pdf,
        idempotency_key=idempotency_key, status="pending",
        next_attempt_at=datetime.now(timezone.utc))
    db.add(job)
    db.commit()
    db.refresh(job)
    return job, True


def _order_ref(order: Order) -> str:
    return order.external_order_ref or str(order.id)[:8]


def enqueue_order(db: Session, tenant_id, order: Order,
                  idempotency_key: str | None = None) -> tuple[EmailPrintJob, bool]:
    cfg = _require_ready(db, tenant_id)
    pdf = browser_print_service.fit(
        browser_print_service.label_for_order(db, tenant_id, order), cfg.paper)
    key = idempotency_key or f"manual:{order.id}:{uuid.uuid4()}"
    return _enqueue(db, tenant_id, cfg, kind="label", pdf=pdf,
                    order_id=order.id, order_refs=_order_ref(order),
                    idempotency_key=key)


def enqueue_batch(db: Session, tenant_id, orders: list[Order],
                  idempotency_key: str | None = None) -> tuple[EmailPrintJob, bool, int]:
    """Selected orders as ONE mail with ONE merged PDF. Orders without a
    label are skipped and counted. Returns (job, created, skipped)."""
    cfg = _require_ready(db, tenant_id)
    pdfs, refs, skipped = [], [], 0
    for order in orders:
        try:
            pdfs.append(browser_print_service.fit(
                browser_print_service.label_for_order(db, tenant_id, order), cfg.paper))
            refs.append(_order_ref(order))
        except (browser_print_service.NoLabel, ValueError):
            skipped += 1
    if not pdfs:
        raise EmailPrintError("Keine der ausgewählten Bestellungen hat ein Etikett zum Drucken.")
    key = idempotency_key or f"batch:{uuid.uuid4()}"
    job, created = _enqueue(
        db, tenant_id, cfg, kind="batch",
        pdf=browser_print_service.merge(pdfs),
        order_refs=", ".join(refs)[:500], label_count=len(pdfs),
        idempotency_key=key)
    return job, created, skipped


def test_label_pdf(paper: str) -> bytes:
    """A clearly-marked demo label - no buyer data, nothing shippable."""
    size = browser_print_service.PAPERS.get(paper) or (100, 150)
    pdf = FPDF(unit="mm", format=size)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 22)
    pdf.cell(0, 18, "NettoDesk", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(0, 12, "Testdruck / Test print", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 11)
    pdf.multi_cell(0, 7, "Wenn dieses Blatt aus deinem Drucker kommt, "
                         "funktioniert der E-Mail-Druck. Kein echtes Etikett, "
                         "keine Kundendaten.")
    return bytes(pdf.output())


def enqueue_test(db: Session, tenant_id,
                 idempotency_key: str | None = None) -> tuple[EmailPrintJob, bool]:
    cfg = get_settings(db, tenant_id)
    if cfg is None or not cfg.printer_email:
        raise EmailPrintError("Erst die E-Mail-Adresse deines Druckers eintragen und speichern.")
    # The test mail is how the seller checks setup, so it also works while
    # e-mail printing itself is still switched off.
    key = idempotency_key or f"test:{uuid.uuid4()}"
    return _enqueue(db, tenant_id, cfg, kind="test",
                    pdf=test_label_pdf(cfg.paper), order_refs="Testdruck",
                    idempotency_key=key)


def _subject(job: EmailPrintJob) -> str:
    if job.kind == "test":
        return "NettoDesk Testdruck"
    if job.label_count > 1:
        return f"NettoDesk: {job.label_count} Versandetiketten"
    return "NettoDesk: Versandetikett"


def process_job(db: Session, job: EmailPrintJob) -> EmailPrintJob:
    """One send attempt. Success marks sent; failure schedules the next
    try with backoff, or failed for good after MAX_ATTEMPTS."""
    job.attempts += 1
    try:
        email_service.send_label_email(
            job.recipient, _subject(job), job.pdf_data,
            filename="testdruck.pdf" if job.kind == "test" else "etikett.pdf")
    except Exception as exc:  # noqa: BLE001 - any send failure retries the same way
        job.last_error = str(exc)[:500]
        if job.attempts >= MAX_ATTEMPTS:
            job.status = "failed"
            job.next_attempt_at = None
            log.warning("email print job %s failed for good after %s attempts",
                        job.id, job.attempts)
        else:
            job.status = "pending"
            wait = BACKOFF_MINUTES[min(job.attempts - 1, len(BACKOFF_MINUTES) - 1)]
            job.next_attempt_at = datetime.now(timezone.utc) + timedelta(minutes=wait)
        db.commit()
        return job
    job.status = "sent"
    job.sent_at = datetime.now(timezone.utc)
    job.next_attempt_at = None
    job.last_error = None
    db.commit()
    return job


def process_due(db: Session, limit: int = 50) -> int:
    now = datetime.now(timezone.utc)
    jobs = (db.query(EmailPrintJob)
            .filter(EmailPrintJob.status == "pending",
                    EmailPrintJob.next_attempt_at.isnot(None),
                    EmailPrintJob.next_attempt_at <= now)
            .order_by(EmailPrintJob.created_at).limit(limit).all())
    for job in jobs:
        process_job(db, job)
    return len(jobs)


def _auto_candidates(db: Session, cfg: EmailPrintSettings) -> list[Order]:
    """Orders whose label appeared after auto-print was switched on."""
    order_ids = {row[0] for row in db.query(PrintJob.order_id).filter(
        PrintJob.tenant_id == cfg.tenant_id, PrintJob.order_id.isnot(None),
        PrintJob.label_pdf_data.isnot(None),
        PrintJob.created_at >= cfg.auto_since).all()}
    order_ids |= {row[0] for row in db.query(InternetmarkePurchase.order_id).filter(
        InternetmarkePurchase.tenant_id == cfg.tenant_id,
        InternetmarkePurchase.order_id.isnot(None),
        InternetmarkePurchase.status == "BOUGHT",
        InternetmarkePurchase.label_pdf.isnot(None),
        InternetmarkePurchase.created_at >= cfg.auto_since).all()}
    if not order_ids:
        return []
    return db.query(Order).filter(
        Order.id.in_(order_ids), Order.tenant_id == cfg.tenant_id,
        Order.status.notin_(("shipped", "canceled", "cancelled"))).all()


def run_auto(db: Session) -> int:
    """Queue labels that became ready for tenants who opted in. The
    idempotency key carries the label's hash, so re-scans never re-mail
    the same label, and a genuinely new label for the order still goes."""
    queued = 0
    cfgs = db.query(EmailPrintSettings).filter(
        EmailPrintSettings.enabled.is_(True),
        EmailPrintSettings.auto_enabled.is_(True),
        EmailPrintSettings.printer_email.isnot(None),
        EmailPrintSettings.auto_since.isnot(None)).all()
    for cfg in cfgs:
        for order in _auto_candidates(db, cfg):
            try:
                raw = browser_print_service.label_for_order(db, cfg.tenant_id, order)
                pdf = browser_print_service.fit(raw, cfg.paper)
            except (browser_print_service.NoLabel, ValueError):
                continue
            digest = hashlib.sha256(raw).hexdigest()[:24]
            try:
                _, created = _enqueue(
                    db, cfg.tenant_id, cfg, kind="auto", pdf=pdf,
                    order_id=order.id, order_refs=_order_ref(order),
                    idempotency_key=f"auto:{order.id}:{digest}")
            except EmailPrintError:
                break  # rate limit: the rest waits for the next tick
            queued += 1 if created else 0
    return queued


def run_due(db: Session) -> None:
    """Background tick: queue automatic labels, then send what is due."""
    run_auto(db)
    process_due(db)
