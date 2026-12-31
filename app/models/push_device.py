"""FCM device tokens for the native NettoDesk app (Android/iOS).

One row per app installation a signed-in user enabled notifications on.
The token is issued by Firebase Cloud Messaging and identifies that
installation; it is not customer data, but rows die with the user.
Web-push (browser/PWA) subscriptions live in app/models/push.py and are
a separate channel.
"""

import uuid

from sqlalchemy import Column, DateTime, ForeignKey, String, Text, UniqueConstraint, Uuid
from sqlalchemy.sql import func

from app.database import Base


class PushDeviceToken(Base):
    __tablename__ = "push_device_tokens"
    __table_args__ = (UniqueConstraint("token", name="uq_push_device_token"),)

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    tenant_id = Column(Uuid, ForeignKey("tenants.id", ondelete="CASCADE"),
                       nullable=False, index=True)
    user_id = Column(Uuid, ForeignKey("users.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    token = Column(Text, nullable=False)
    # "fid" (Firebase Installation ID, current) or "token" (legacy
    # registration token from older app versions). The FCM HTTP v1 send
    # target field differs: message.fid vs message.token.
    token_kind = Column(String(10), nullable=False, default="fid")
    platform = Column(String(10), nullable=False)  # android | ios
    app_version = Column(String(20), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_seen_at = Column(DateTime(timezone=True), server_default=func.now())
