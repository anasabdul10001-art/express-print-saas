"""E-mail printing (Beta): labels sent as a PDF attachment to the printer's
own e-mail address (HP/Epson Connect/Brother style cloud printers), so no
computer and no installed program is needed next to the printer.

The queue row keeps a snapshot of the exact PDF that goes out, so a retry
sends the same label again instead of rebuilding (or worse, re-buying)
anything. No customer data is stored beyond the label PDF itself, which
NettoDesk already holds for the order.
"""

import uuid

from sqlalchemy import (Boolean, CheckConstraint, Column, DateTime, ForeignKey,
                        Integer, LargeBinary, String, Text, UniqueConstraint)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import deferred
from sqlalchemy.sql import func

from app.database import Base


class EmailPrintSettings(Base):
    __tablename__ = "email_print_settings"
    __table_args__ = (UniqueConstraint("tenant_id", name="uq_email_print_settings_tenant"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"),
                       nullable=False, index=True)
    printer_email = Column(String(320), nullable=True)
    paper = Column(String(20), nullable=False, default="100x150")
    enabled = Column(Boolean, nullable=False, default=False)
    # Send automatically as soon as a label exists. Off by default; only
    # labels created after auto_since are sent, so switching it on never
    # reprints the backlog.
    auto_enabled = Column(Boolean, nullable=False, default=False)
    auto_since = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class EmailPrintJob(Base):
    __tablename__ = "email_print_jobs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_email_print_job_idempotency"),
        CheckConstraint("status IN ('pending','sent','failed')", name="ck_email_print_jobs_status"),
        CheckConstraint("kind IN ('label','batch','test','auto')", name="ck_email_print_jobs_kind"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"),
                       nullable=False, index=True)
    # Null for test mails and batches (a batch covers several orders; their
    # refs are kept in order_refs for the seller's send log).
    order_id = Column(UUID(as_uuid=True), ForeignKey("orders.id", ondelete="SET NULL"), nullable=True)
    kind = Column(String(20), nullable=False, default="label")
    recipient = Column(String(320), nullable=False)
    order_refs = Column(Text, nullable=True)  # comma-separated order numbers, no buyer data
    label_count = Column(Integer, nullable=False, default=1)
    pdf_data = deferred(Column(LargeBinary, nullable=False))  # only loaded when the mail is sent
    status = Column(String(20), nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)
    idempotency_key = Column(String(200), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    sent_at = Column(DateTime(timezone=True), nullable=True)
