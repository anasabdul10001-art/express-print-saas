"""A picture of a listing being prepared, kept in the database.

The finished picture normally lives on eBay Picture Services; what stays here
is the reduced original ("source"), so the look can be changed later, and —
only when eBay would not take the finished picture — the finished picture
itself ("listing"), served by NettoDesk until the listing is published.
Keeping these bytes in the database means preparing a listing no longer
depends on the external file storage.
"""

import uuid

from sqlalchemy import Column, DateTime, ForeignKey, LargeBinary, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import deferred
from sqlalchemy.sql import func

from app.database import Base


class ListingPicture(Base):
    __tablename__ = "listing_pictures"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"),
                       nullable=False, index=True)
    kind = Column(String(10), nullable=False)  # "source" or "listing"
    content_type = Column(String(50), nullable=False, default="image/jpeg")
    data = deferred(Column(LargeBinary, nullable=False))  # only loaded when served or restyled
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
