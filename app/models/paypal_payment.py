"""
One month of a plan paid once through PayPal (Orders v2), as Dalilacom does it:
no PayPal plan has to exist for each of our plans. The row is made before the
customer goes to PayPal; only a completed capture of exactly this amount, for
this row, extends the account (see app/routers/billing.py). The invoice of the
payment carries "paypal:<order id>" as its payment id, so it is issued once.
"""

import uuid

from sqlalchemy import Column, DateTime, DECIMAL, ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func

from app.database import Base


class PaypalPayment(Base):
    __tablename__ = "paypal_payments"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    plan_id = Column(UUID(as_uuid=True), ForeignKey("plans.id"), nullable=False)
    order_id = Column(String(64), nullable=True, unique=True)
    amount = Column(DECIMAL(10, 2), nullable=False)  # what the customer pays (gross)
    currency = Column(String(3), nullable=False, default="EUR")
    # pending -> paid | failed | cancelled
    status = Column(String(20), nullable=False, default="pending")
    capture_id = Column(String(64), nullable=True)
    paid_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
