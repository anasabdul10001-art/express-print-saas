"""
Seller watch ("Händler beobachten"): a tenant names an eBay seller, and once a
day (shortly after midnight, Berlin time) we read ALL active listings of that
seller together with eBay's cumulative estimatedSoldQuantity per listing.
Today's total minus the previous total = what that listing sold that day.

eBay gives no sales history, so the history only starts on the day a seller
is first watched. Listing data is public and the same for everybody, so it is
stored once per seller (not per tenant): two tenants watching the same seller
share one daily read.
"""

import uuid

from sqlalchemy import Boolean, Column, Date, DateTime, DECIMAL, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func

from app.database import Base


class WatchedSeller(Base):
    __tablename__ = "watched_sellers"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    # Always stored lower-case: eBay usernames are case-insensitive.
    seller = Column(String(64), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (UniqueConstraint("tenant_id", "seller", name="uq_watched_seller_tenant_seller"),)


class SellerListing(Base):
    """Every listing ever seen for a seller, with its latest known values."""

    __tablename__ = "seller_listings"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    seller = Column(String(64), nullable=False, index=True)
    item_id = Column(String(64), nullable=False)  # Browse API itemId, e.g. v1|123456|0
    title = Column(String(500))
    image_url = Column(String(1000))
    item_web_url = Column(String(1000))
    price = Column(DECIMAL(10, 2))
    currency = Column(String(8))
    is_variation_group = Column(Boolean, nullable=False, default=False)
    first_seen = Column(Date, nullable=False)
    last_seen = Column(Date, nullable=False)
    last_sold_total = Column(Integer)
    last_available = Column(Integer)
    item_creation_date = Column(DateTime(timezone=True))

    __table_args__ = (UniqueConstraint("seller", "item_id", name="uq_seller_listing_item"),)


class SellerListingDay(Base):
    """One listing on one day: cumulative sold total and the difference to the previous read."""

    __tablename__ = "seller_listing_days"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    seller = Column(String(64), nullable=False, index=True)
    item_id = Column(String(64), nullable=False)
    day = Column(Date, nullable=False)
    sold_total = Column(Integer)
    # None = no earlier number to compare with (first read of this listing).
    sold_delta = Column(Integer)
    price = Column(DECIMAL(10, 2))
    available = Column(Integer)

    __table_args__ = (UniqueConstraint("seller", "item_id", "day", name="uq_seller_listing_day"),)


class SellerDay(Base):
    """One seller on one day: the sum over all listings."""

    __tablename__ = "seller_days"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    seller = Column(String(64), nullable=False, index=True)
    day = Column(Date, nullable=False)
    taken_at = Column(DateTime(timezone=True), server_default=func.now())
    # True for the very first read of a seller: no sales can be computed yet.
    is_baseline = Column(Boolean, nullable=False, default=False)
    # True when the previous read was a baseline taken during the day, so this
    # day's sales only cover part of the day.
    is_partial = Column(Boolean, nullable=False, default=False)
    # Number of days since the previous read (2+ when a night was missed).
    days_covered = Column(Integer)
    listings_count = Column(Integer, nullable=False, default=0)
    sold = Column(Integer)
    revenue = Column(DECIMAL(12, 2))
    new_listings = Column(Integer, nullable=False, default=0)
    ended_listings = Column(Integer, nullable=False, default=0)
    # Listings whose sold number eBay did not return this time.
    missing_numbers = Column(Integer, nullable=False, default=0)

    __table_args__ = (UniqueConstraint("seller", "day", name="uq_seller_day"),)


class WatchedItem(Base):
    """One eBay listing a tenant watches on its own (not through a seller)."""

    __tablename__ = "watched_items"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    legacy_item_id = Column(String(32), nullable=False)  # the number in ebay.de/itm/<number>
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (UniqueConstraint("tenant_id", "legacy_item_id", name="uq_watched_item_tenant_item"),)


class TrackedItem(Base):
    """Latest known values of a watched listing, shared by every tenant watching it."""

    __tablename__ = "tracked_items"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    legacy_item_id = Column(String(32), nullable=False, unique=True)
    title = Column(String(500))
    image_url = Column(String(1000))
    item_web_url = Column(String(1000))
    seller = Column(String(64))
    price = Column(DECIMAL(10, 2))
    currency = Column(String(8))
    is_variation_group = Column(Boolean, nullable=False, default=False)
    last_sold_total = Column(Integer)
    last_available = Column(Integer)
    # True once eBay no longer returns the listing (ended or removed).
    ended = Column(Boolean, nullable=False, default=False)
    last_read_at = Column(DateTime(timezone=True))


class TrackedItemDay(Base):
    """One watched listing on one day (same rules as SellerListingDay)."""

    __tablename__ = "tracked_item_days"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    legacy_item_id = Column(String(32), nullable=False, index=True)
    day = Column(Date, nullable=False)
    taken_at = Column(DateTime(timezone=True))
    sold_total = Column(Integer)
    sold_delta = Column(Integer)
    price = Column(DECIMAL(10, 2))
    available = Column(Integer)
    days_covered = Column(Integer)
    is_baseline = Column(Boolean, nullable=False, default=False)

    __table_args__ = (UniqueConstraint("legacy_item_id", "day", name="uq_tracked_item_day"),)
