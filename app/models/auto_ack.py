"""
One buyer message that the automatic acknowledgement (auto_ack_service.py) has handled.

The row is written BEFORE the reply goes to eBay: the unique key makes sure that two
server processes, or a run that overlaps the next one, never answer a message twice.
"""

import uuid

from sqlalchemy import Column, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Session
from sqlalchemy.sql import func

from app.database import Base


class EbayAutoAck(Base):
    __tablename__ = "ebay_auto_acks"
    __table_args__ = (
        UniqueConstraint("ebay_account_id", "message_id", name="uq_ebay_auto_acks_message"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    ebay_account_id = Column(UUID(as_uuid=True), ForeignKey("ebay_accounts.id", ondelete="CASCADE"), nullable=False)

    message_id = Column(String(50), nullable=False)    # GetMyMessages MessageID
    buyer = Column(String(100), nullable=False)
    item_id = Column(String(30), nullable=True)
    subject = Column(String(300), nullable=True)
    status = Column(String(20), nullable=False)        # sending | sent | failed | skipped
    detail = Column(String(500), nullable=True)        # eBay's error, or why it was skipped

    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


def blank_buyer(db: Session, *conditions) -> None:
    """Takes the buyer out of the matching rows. The rows themselves stay, so a message that was
    already answered is not answered again; the daily cleanup deletes them later."""
    db.query(EbayAutoAck).filter(*conditions).update(
        {EbayAutoAck.buyer: "", EbayAutoAck.subject: None, EbayAutoAck.detail: None}, synchronize_session=False)
