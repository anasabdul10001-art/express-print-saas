"""
A return that is still open at eBay (ebay_return_service.py). Only what the bell needs, and a lock
for the buttons: the buyer's name and comment are read live from eBay for the page and never stored.
The row goes as soon as eBay no longer lists the return as open.
"""

import uuid

from sqlalchemy import Column, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func

from app.database import Base


class EbayReturn(Base):
    __tablename__ = "ebay_returns"
    __table_args__ = (
        UniqueConstraint("ebay_account_id", "return_id", name="uq_ebay_returns_return"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    ebay_account_id = Column(UUID(as_uuid=True), ForeignKey("ebay_accounts.id", ondelete="CASCADE"), nullable=False)
    order_id = Column(UUID(as_uuid=True), ForeignKey("orders.id", ondelete="SET NULL"), nullable=True)

    return_id = Column(String(30), nullable=False)
    activity_due = Column(String(60), nullable=True)                # what eBay waits for from the seller
    respond_by = Column(DateTime(timezone=True), nullable=True)     # and until when
    refund_sent_at = Column(DateTime(timezone=True), nullable=True)  # never send the money twice
    updated_at = Column(DateTime(timezone=True), server_default=func.now())
