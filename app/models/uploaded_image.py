"""An image a seller uploaded (profile picture, product image) or the site
logo, kept in the database.

These used to live in the external file storage, whose quota running out
refused every upload ("Profilbild-Upload fehlgeschlagen."). Keeping the bytes
here, like the listing pictures already do, removes that dependency. Unlike
listing pictures these are shown for as long as the account or product
exists, so the retention clean-up never touches this table.
"""

import uuid

from sqlalchemy import Column, DateTime, ForeignKey, LargeBinary, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import deferred
from sqlalchemy.sql import func

from app.database import Base


class UploadedImage(Base):
    __tablename__ = "uploaded_images"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # The owning account; only the site logo has none (it belongs to the
    # platform, not to one seller).
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"),
                       nullable=True, index=True)
    kind = Column(String(20), nullable=False)  # "avatar", "logo" or "product"
    content_type = Column(String(50), nullable=False)
    data = deferred(Column(LargeBinary, nullable=False))  # only loaded when served
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
