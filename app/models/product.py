import uuid
from sqlalchemy import Boolean, Column, Date, DateTime, DECIMAL, ForeignKey, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import deferred
from sqlalchemy.sql import func
from app.database import Base
class Product(Base):
    __tablename__ = "products"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    sku = Column(String(100), nullable=False)
    title = Column(String(500), nullable=False)
    image_url = Column(String(1000))
    # Dormant since 2027-01-01: the shelf place (Regalplatz) was abolished
    # in favour of the SKU, which is what prints on the label. The column
    # stays so existing data is not destroyed by a migration; nothing in
    # the UI, API or printing reads or writes it any more.
    shelf_location = Column(String(50))
    stock_quantity = Column(Integer, nullable=False, default=0)  # units currently in stock
    # Phase-1 pricing: two plain numbers, no cost history/valuation method
    # yet (see products roadmap). Enough to show profit-per-unit today;
    # a proper cost-history/COGS engine is a deliberate later phase, not
    # missing-by-accident.
    purchase_price = Column(DECIMAL(10, 2))  # what we pay to get one unit
    selling_price = Column(DECIMAL(10, 2))   # what the customer pays
    # Extra per-unit costs. Total unit cost = purchase + supplier shipping + packaging.
    supplier_shipping_cost = Column(DECIMAL(10, 2))
    packaging_cost = Column(DECIMAL(10, 2))
    # eBay final-value-fee percent for this product's category (e.g. 6.5). None = unknown;
    # the pricing calculator then falls back to the rate observed on past orders, then to its default.
    ebay_fee_percent = Column(DECIMAL(5, 2))
    # Package physical specs for this product, used to pick the right DHL
    # shipping product and weight/dimensions when creating a shipment label.
    # Null when not set - falls back to the tenant's default package size
    # (see Tenant.default_package_*) at shipment-creation time, since most
    # eBay listings don't reliably carry this data themselves.
    weight_kg = Column(DECIMAL(6, 3))
    length_cm = Column(Integer)
    width_cm = Column(Integer)
    height_cm = Column(Integer)
    # Stamp choice by weight: weight_kg is the piece, this is the packaging per parcel (grams), and
    # whether the stamp must carry a real tracking number (Einschreiben).
    postage_packaging_g = Column(Integer)
    postage_tracked = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    active = Column(Boolean, nullable=False, default=True)
    # Goods that are in stock but not offered for sale yet (capital tied up in stock).
    unlisted = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    acquired_on = Column(Date)  # when the goods were bought, if the seller says so
    # Set when stock goods were joined with their listing: this row is only kept for the record.
    merged_into = Column(UUID(as_uuid=True))
    # The eBay listing this product was last seen in, and when that listing stopped being
    # active (ended, deleted, sold out). An ended product keeps its orders and stock, it is
    # only shown apart from the offered ones (see services/ebay_ended_service.py).
    ebay_item_id = Column(String(32))
    ebay_ended_at = Column(DateTime(timezone=True))
    # When the live eBay listing ends / renews (ListingDetails.EndTime, kept fresh
    # by the listing sync). Basis of the weak-listing renewal alert.
    ebay_listing_end_at = Column(DateTime(timezone=True))
    # Full local snapshot of the eBay listing (JSON: title, description, ALL
    # pictures, specifics, price, shipping, category, condition) so an ended
    # listing can be shown/relisted without losing anything. See
    # services/listing_snapshot_service.py.
    listing_snapshot = deferred(Column(Text))  # only loaded when the listing editor/relist reads it
    listing_snapshot_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now())

    @property
    def unit_cost(self):
        """Purchase price + supplier shipping + packaging; None while the purchase price is unknown."""
        if self.purchase_price is None:
            return None
        return self.purchase_price + (self.supplier_shipping_cost or 0) + (self.packaging_cost or 0)
