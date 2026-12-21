"""Web-push subscriptions for the installable NettoDesk app (PWA).

One row per browser/device a signed-in user enabled notifications on. The
endpoint is the push service URL the browser handed out; p256dh/auth are the
subscription keys needed to encrypt a notification for that device. They are
not customer data, but they identify a device, so rows die with the user.
"""

import uuid

from sqlalchemy import Column, DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func

from app.database import Base


class PushSubscription(Base):
    __tablename__ = "push_subscriptions"
    __table_args__ = (UniqueConstraint("endpoint", name="uq_push_subscription_endpoint"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"),
                       nullable=False, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    endpoint = Column(Text, nullable=False)
    p256dh = Column(String(255), nullable=False)
    auth = Column(String(255), nullable=False)
    user_agent = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_seen_at = Column(DateTime(timezone=True), server_default=func.now())


class PushVapidKeys(Base):
    """The platform's VAPID key pair (single row), generated on first use when
    no VAPID_* environment variables are set. The private key is stored
    Fernet-encrypted (app/core/crypto.py), never in the repository."""

    __tablename__ = "push_vapid_keys"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    public_key = Column(String(255), nullable=False)  # base64url raw EC point
    private_key_encrypted = Column(Text, nullable=False)  # PEM, Fernet-encrypted
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class PushSeenMessage(Base):
    """eBay buyer-message ids the push watcher has already seen, so a message
    notifies once. The first watch of an account only seeds this table."""

    __tablename__ = "push_seen_messages"
    __table_args__ = (UniqueConstraint("ebay_account_id", "message_id",
                                       name="uq_push_seen_message"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"),
                       nullable=False, index=True)
    ebay_account_id = Column(UUID(as_uuid=True),
                             ForeignKey("ebay_accounts.id", ondelete="CASCADE"),
                             nullable=False, index=True)
    message_id = Column(String(100), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
