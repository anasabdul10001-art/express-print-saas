"""E-mail printing (Beta) endpoints: settings, send, test, send log.

Reads existing labels only - no postage is bought and no order changes.
The mail itself goes through the durable queue in email_print_service;
these endpoints queue and then try the first send right away so the
seller sees "sent" (or the retry state) without waiting for the
background tick.
"""

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.email_print import EmailPrintJob, EmailPrintSettings
from app.models.order import Order
from app.models.print_agent import PrintAgent
from app.models.user import User
from app.services import browser_print_service, email_print_service, email_service

router = APIRouter(prefix="/email-print", tags=["email-print"])


class SettingsIn(BaseModel):
    printer_email: str | None = Field(default=None, max_length=320)
    paper: str = "100x150"
    enabled: bool = False
    auto_enabled: bool = False


class BatchIn(BaseModel):
    order_ids: list[uuid.UUID] = Field(min_length=1, max_length=100)
    idempotency_key: str | None = Field(default=None, max_length=200)


class SendIn(BaseModel):
    idempotency_key: str | None = Field(default=None, max_length=200)


def _settings_out(db: Session, cfg: EmailPrintSettings | None, tenant_id) -> dict:
    agent_active = db.query(PrintAgent).filter(
        PrintAgent.tenant_id == tenant_id,
        PrintAgent.status != "disabled").first() is not None
    return {
        "printer_email": cfg.printer_email if cfg else None,
        "paper": cfg.paper if cfg else "100x150",
        "enabled": bool(cfg and cfg.enabled),
        "auto_enabled": bool(cfg and cfg.auto_enabled),
        "sender_address": email_service.sender_address(),
        # The page warns about double printing when both run automatically.
        "print_agent_active": agent_active,
    }


def _job_out(job: EmailPrintJob, created: bool | None = None) -> dict:
    out = {
        "id": str(job.id), "kind": job.kind, "status": job.status,
        "recipient": job.recipient, "order_refs": job.order_refs,
        "label_count": job.label_count, "attempts": job.attempts,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "sent_at": job.sent_at.isoformat() if job.sent_at else None,
        "last_error": job.last_error,
    }
    if created is not None:
        out["created"] = created
    return out


@router.get("/settings")
def get_settings(current_user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    cfg = email_print_service.get_settings(db, current_user.tenant_id)
    return _settings_out(db, cfg, current_user.tenant_id)


@router.put("/settings")
def put_settings(payload: SettingsIn,
                 current_user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    if payload.paper not in browser_print_service.PAPERS:
        raise HTTPException(status_code=422, detail="Unbekannte Papiergröße.")
    printer_email = (payload.printer_email or "").strip() or None
    if printer_email is not None and not email_print_service.valid_email(printer_email):
        raise HTTPException(status_code=422,
                            detail="Das ist keine gültige E-Mail-Adresse.")
    if payload.enabled and not printer_email:
        raise HTTPException(status_code=422,
                            detail="Zum Einschalten erst die E-Mail-Adresse des Druckers eintragen.")
    cfg = email_print_service.get_settings(db, current_user.tenant_id)
    if cfg is None:
        cfg = EmailPrintSettings(tenant_id=current_user.tenant_id)
        db.add(cfg)
    was_auto = bool(cfg.auto_enabled)
    cfg.printer_email = printer_email
    cfg.paper = payload.paper
    cfg.enabled = payload.enabled
    cfg.auto_enabled = payload.auto_enabled and payload.enabled
    if cfg.auto_enabled and not was_auto:
        # Only labels that appear from now on - never the backlog.
        cfg.auto_since = datetime.now(timezone.utc)
    if not cfg.auto_enabled:
        cfg.auto_since = None
    db.commit()
    db.refresh(cfg)
    return _settings_out(db, cfg, current_user.tenant_id)


def _send_now(db: Session, job: EmailPrintJob, created: bool) -> dict:
    if created:
        email_print_service.process_job(db, job)
    return _job_out(job, created=created)


@router.post("/test")
def send_test(payload: SendIn | None = None,
              current_user: User = Depends(get_current_user),
              db: Session = Depends(get_db)):
    try:
        job, created = email_print_service.enqueue_test(
            db, current_user.tenant_id,
            idempotency_key=payload.idempotency_key if payload else None)
    except email_print_service.EmailPrintError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _send_now(db, job, created)


@router.post("/order/{order_id}")
def send_order(order_id: uuid.UUID, payload: SendIn | None = None,
               current_user: User = Depends(get_current_user),
               db: Session = Depends(get_db)):
    order = db.query(Order).filter(
        Order.id == order_id, Order.tenant_id == current_user.tenant_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    try:
        job, created = email_print_service.enqueue_order(
            db, current_user.tenant_id, order,
            idempotency_key=payload.idempotency_key if payload else None)
    except browser_print_service.NoLabel as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except email_print_service.EmailPrintError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _send_now(db, job, created)


@router.post("/batch")
def send_batch(payload: BatchIn,
               current_user: User = Depends(get_current_user),
               db: Session = Depends(get_db)):
    orders_by_id = {o.id: o for o in db.query(Order).filter(
        Order.id.in_(payload.order_ids),
        Order.tenant_id == current_user.tenant_id).all()}
    # Orders that are not this tenant's count as skipped, never leaked.
    orders = [orders_by_id[oid] for oid in payload.order_ids if oid in orders_by_id]
    missing = len(payload.order_ids) - len(orders)
    try:
        job, created, skipped = email_print_service.enqueue_batch(
            db, current_user.tenant_id, orders,
            idempotency_key=payload.idempotency_key)
    except email_print_service.EmailPrintError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    out = _send_now(db, job, created)
    out["skipped"] = skipped + missing
    return out


@router.get("/jobs")
def list_jobs(current_user: User = Depends(get_current_user),
              db: Session = Depends(get_db)):
    """The seller's send log: time, order, status - no buyer data."""
    jobs = (db.query(EmailPrintJob)
            .filter(EmailPrintJob.tenant_id == current_user.tenant_id)
            .order_by(EmailPrintJob.created_at.desc()).limit(30).all())
    return [_job_out(job) for job in jobs]
