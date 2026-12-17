"""What each sales channel showed for a product when it was last looked at (one row per
listing). The basis for the shared stock, see services/channel_stock_service.py."""

import uuid

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

from app.database import Base


class ChannelStock(Base):
    __tablename__ = "channel_stocks"
    __table_args__ = (UniqueConstraint("tenant_id", "channel", "listing_ref", name="uq_channel_stocks_listing"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id", ondelete="CASCADE"), nullable=False)
    channel = Column(String(10), nullable=False)        # ebay / shopify / amazon
    listing_ref = Column(String(150), nullable=False)   # account + item number, inventory item or SKU
    quantity = Column(Integer, nullable=False)          # there now: as read, or as we last set it
    quantity_before = Column(Integer, nullable=True)    # what it was before we last set it
    pushed_at = Column(DateTime(timezone=True), nullable=True)
    # Pieces that went missing on this channel without an order here yet (unpaid, or the order
    # list lags behind). The same number on every row of the product and channel.
    pending = Column(Integer, nullable=False, default=0)
    pending_since = Column(DateTime(timezone=True), nullable=True)
    status = Column(String(15), nullable=False)         # ok / failed / unsupported
    message = Column(String(300), nullable=True)
    tried_quantity = Column(Integer, nullable=True)     # a refused number is not sent again every run
    tried_at = Column(DateTime(timezone=True), nullable=True)
    stock_seen = Column(Integer, nullable=False)        # NettoDesk's stock at that moment
    checked_at = Column(DateTime(timezone=True), nullable=False)
