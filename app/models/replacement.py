"""A replacement shipment (Ersatzlieferung) for an existing order.

The buyer already paid once, so a replacement is deliberately NOT a new
order: no revenue, no invoice, no refund. It only records what sending the
goods a second time cost - the pieces that left the shelf again (their cost
snapshot lives on ReplacementShipmentItem) and any postage paid outside
NettoDesk. A Deutsche Post stamp bought through NettoDesk and linked to the
same order is already counted in the order's label costs, so it must not be
typed in here a second time (the orders page says so next to the field).

The reason codes are eBay's own refund reasons (ReasonForRefundEnum of the
Fulfillment API), because the seller asked for exactly the list eBay shows
when refunding - an empty envelope is ITEM_NOT_RECEIVED plus a free-text
note ("Umschlag leer angekommen").
"""

import uuid

from sqlalchemy import DECIMAL, CheckConstraint, Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.database import Base

# eBay's ReasonForRefundEnum, in eBay's order. Labels live in the frontend
# translations (orders.replacementReason.<code>).
REPLACEMENT_REASONS = (
    "ADJUST_REFUND",
    "BUYER_CANCEL",
    "DEFECTIVE_ITEM",
    "FOUND_CHEAPER_PRICE",
    "ITEM_NOT_AS_DESCRIBED",
    "ITEM_NOT_RECEIVED",
    "ORDER_MISTAKE",
    "OUT_OF_STOCK",
    "SELLER_CANCEL",
    "SHIPPING_ADDRESS_UNCONFIRMED",
    "TRANSACTION_ERROR",
    "OTHER",
)


class ReplacementShipment(Base):
    __tablename__ = "replacement_shipments"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    order_id = Column(UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)

    reason = Column(String(40), nullable=False)
    note = Column(Text, nullable=True)
    # Postage paid OUTSIDE NettoDesk/eBay (own stamp, own label). A stamp
    # bought through NettoDesk for this order already counts via
    # order_money.labels(), so entering it here would count it twice.
    postage_cost = Column(DECIMAL(10, 2), nullable=False, default=0, server_default="0")
    # One key per opened dialog: a double click / retried request with the
    # same key returns the shipment that already exists instead of sending
    # (and stocking out) a second one.
    idempotency_key = Column(String(64), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "reason IN (" + ",".join(f"'{r}'" for r in REPLACEMENT_REASONS) + ")",
            name="ck_replacement_shipments_reason",
        ),
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_replacement_shipments_idempotency"),
    )

    order = relationship("Order", back_populates="replacements")
    items = relationship(
        "ReplacementShipmentItem", back_populates="replacement", cascade="all, delete-orphan"
    )

    @property
    def goods_cost(self):
        """Cost of the pieces sent again; unknown unit costs count as 0 here
        and are flagged through cost_missing so nobody trusts the total."""
        from decimal import Decimal

        return sum(
            ((item.unit_cost or Decimal("0")) * item.quantity for item in self.items), Decimal("0")
        )

    @property
    def cost_missing(self) -> bool:
        return any(item.unit_cost is None for item in self.items)

    @property
    def total_cost(self):
        return self.goods_cost + (self.postage_cost or 0)


class ReplacementShipmentItem(Base):
    __tablename__ = "replacement_shipment_items"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    replacement_id = Column(
        UUID(as_uuid=True), ForeignKey("replacement_shipments.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    # The original order line this piece replaces; kept for the record even
    # if that line later disappears.
    order_item_id = Column(UUID(as_uuid=True), ForeignKey("order_items.id", ondelete="SET NULL"), nullable=True)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id", ondelete="SET NULL"), nullable=True, index=True)

    product_title = Column(String(500), nullable=False)
    quantity = Column(Integer, nullable=False, default=1)
    # Cost snapshot of one piece: the original order line's purchase_price,
    # or the product's current unit cost when the line has none. None means
    # nobody knows the cost - never silently treated as a real zero in the UI.
    unit_cost = Column(DECIMAL(10, 2), nullable=True)

    replacement = relationship("ReplacementShipment", back_populates="items")
    product = relationship("Product")
