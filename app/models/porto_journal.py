"""
Rows imported from the Deutsche Post Portokasse "Buchungsjournal" CSV.

Kept apart from expenses on purpose: a top-up (Aufladung) only moves money
into the prepaid account and is no cost; the cost arises when stamps are
bought. Stamps bought through NettoDesk are already counted with their
orders, so nothing here is copied into the expense list.
"""

import uuid

from sqlalchemy import Column, DateTime, DECIMAL, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func

from app.database import Base


class PortoJournalEntry(Base):
    __tablename__ = "porto_journal_entries"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)

    # Auftragsnr. + Buchungsart, so uploading the same journal again adds nothing.
    dedupe_key = Column(String(160), nullable=False)
    order_no = Column(String(60), nullable=True)
    booked_at = Column(DateTime(timezone=False), nullable=False)  # German local time, as in the file
    amount = Column(DECIMAL(10, 2), nullable=False)  # signed as in the file: top-up +, purchase -
    status = Column(String(60), nullable=True)
    booking_type = Column(String(80), nullable=False)
    marketplace = Column(String(120), nullable=True)
    receipt_text = Column(String(255), nullable=True)
    # topup | purchase | refund | payout | other
    kind = Column(String(20), nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("uq_porto_journal_entry", "tenant_id", "dedupe_key", unique=True),
        Index("ix_porto_journal_tenant_booked", "tenant_id", "booked_at"),
    )
