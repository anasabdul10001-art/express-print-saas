"""
An "item not received" inquiry that waits for the seller (ebay_inquiry_service.py). Only what the bell
needs; the buyer is read live from eBay for the page and never stored. The row goes as soon as eBay no
longer waits for the seller.
"""

import uuid

from sqlalchemy import Column, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func

from app.database import Base


class EbayInquiry(Base):
    __tablename__ = "ebay_inquiries"
    __table_args__ = (
        UniqueConstraint("ebay_account_id", "inquiry_id", name="uq_ebay_inquiries_inquiry"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    ebay_account_id = Column(UUID(as_uuid=True), ForeignKey("ebay_accounts.id", ondelete="CASCADE"), nullable=False)
    order_id = Column(UUID(as_uuid=True), ForeignKey("orders.id", ondelete="SET NULL"), nullable=True)

    inquiry_id = Column(String(30), nullable=False)
    respond_by = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now())
