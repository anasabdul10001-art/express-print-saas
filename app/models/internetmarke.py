"""
Deutsche Post INTERNETMARKE: one tenant's own Portokasse, and every stamp bought with it.

Each seller pays from their own Portokasse - NettoDesk never handles the money.
"""

import uuid

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, Integer, LargeBinary, String, Text, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import deferred
from sqlalchemy.sql import func

from app.database import Base

# A purchase in one of these states has cost money, or might have.
BLOCKING_STATES = ("PENDING", "UNKNOWN", "BOUGHT")
# Below this known balance the seller is warned before the Portokasse runs dry.
LOW_BALANCE_CENTS = 500
# Everything about a purchase that leads to the buyer: the label shows name and
# address, the link opens it, the numbers identify the shipment. What was paid stays.
BUYER_DATA = ("label_pdf", "label_link", "voucher_id", "track_id", "error")


class InternetmarkeAccount(Base):
    __tablename__ = "internetmarke_accounts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, unique=True)

    username_encrypted = Column(Text, nullable=False)
    password_encrypted = Column(Text, nullable=False)

    sender_name = Column(String(50), nullable=False)
    sender_street = Column(String(50), nullable=False)
    sender_zip = Column(String(10), nullable=False)
    sender_city = Column(String(35), nullable=False)

    page_format_id = Column(Integer, nullable=True)
    # The seller's label paper. Empty: the file from Deutsche Post is printed as it is.
    print_width_mm = Column(Integer, nullable=True)
    print_height_mm = Column(Integer, nullable=True)
    print_zoom_percent = Column(Integer, nullable=True)
    print_turn = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    # "manual": the seller presses one button per order. "auto": a new order is bought and printed at once.
    print_mode = Column(String(10), nullable=False, default="manual", server_default=text("'manual'"))
    # Whether eBay gets the stamp number as the shipment number when the order is reported shipped.
    send_stamp_number = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    # The seller's usual stamp, offered for products without own tiers or weight.
    default_product_code = Column(Integer, nullable=True)
    default_intl_product_code = Column(Integer, nullable=True)
    # Buy stamps without the address in them and print the address next to the stamp, so a stamp
    # whose letter was never sent can go on the next one. Off until the seller turns it on.
    own_address = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    # Last balance Deutsche Post told us (login or checkout), and when. Only ever
    # refreshed when we talk to Deutsche Post anyway, or while stamps wait for a top-up.
    wallet_cents = Column(Integer, nullable=True)
    wallet_checked_at = Column(DateTime(timezone=True), nullable=True)
    # After a failed balance check (login refused, Deutsche Post down, plan limit):
    # the background check waits until then instead of asking every few minutes.
    balance_retry_after = Column(DateTime(timezone=True), nullable=True)
    terms_accepted_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class ProductPostageTier(Base):
    """
    Which stamp an order of this product gets, by the number of pieces: the tier with the highest
    min_quantity that is not above the ordered quantity. The price is not stored - it is read from the
    current price list when buying.
    """

    __tablename__ = "product_postage_tiers"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    min_quantity = Column(Integer, nullable=False)
    product_code = Column(Integer, nullable=False)  # domestic stamp
    intl_product_code = Column(Integer, nullable=True)  # stamp for orders to other countries


class InternetmarkePurchase(Base):
    """
    Written BEFORE the money is spent, so an interrupted purchase stays visible.
    Holds no buyer address as text (the label PDF shows it, like every print job).

    PENDING  checkout sent, no answer stored yet
    UNKNOWN  Deutsche Post may or may not have charged - the seller must check
    BOUGHT   paid
    FAILED   rejected, nothing charged
    """

    __tablename__ = "internetmarke_purchases"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    order_id = Column(UUID(as_uuid=True), ForeignKey("orders.id", ondelete="SET NULL"), nullable=True)
    # Set when this stamp was bought to send a replacement piece for the order
    # (Ersatzteil aus dem Nachrichten-Menü): the order then holds its original
    # stamp plus one stamp per replacement shipment, each counted in its label
    # costs. Empty for the order's own first stamp.
    replacement_id = Column(UUID(as_uuid=True),
                            ForeignKey("replacement_shipments.id", ondelete="SET NULL"), nullable=True)

    shop_order_id = Column(String(40), nullable=False)
    product_code = Column(Integer, nullable=False)
    price_cents = Column(Integer, nullable=False)
    status = Column(String(10), nullable=False, default="PENDING")

    voucher_id = Column(String(60), nullable=True)
    track_id = Column(String(60), nullable=True)
    label_link = Column(Text, nullable=True)
    label_pdf = deferred(Column(LargeBinary, nullable=True))  # only loaded when the label is served/printed
    error = Column(Text, nullable=True)
    terms_accepted_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # Bought unattended while the print program was not running: printed as soon as it asks for work again.
    awaiting_print_since = Column(DateTime(timezone=True), nullable=True)

    # "FRANKING_ZONE": bought without an address, NettoDesk prints it next to the stamp. Empty means the
    # address is inside Deutsche Post's file (ADDRESS_ZONE), as for every stamp bought before.
    layout = Column(String(15), nullable=True)
    # Kept for the next order: the seller confirmed its letter was never sent (order_id is then empty).
    spare_since = Column(DateTime(timezone=True), nullable=True)
    # The order it was first bought for, once it has been kept or moved on.
    previous_order_id = Column(UUID(as_uuid=True), ForeignKey("orders.id", ondelete="SET NULL"), nullable=True)
    # When a kept stamp was given to a new order (its print file is kept from then on, as for a new stamp).
    reassigned_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # The database itself refuses a second first stamp for the same order.
        # A replacement stamp (replacement_id set) is the one allowed extra,
        # and each replacement shipment gets at most one stamp.
        Index("uq_internetmarke_one_per_order", "order_id", unique=True,
              postgresql_where=text(
                  "status IN ('PENDING','UNKNOWN','BOUGHT') AND replacement_id IS NULL")),
        Index("uq_internetmarke_one_per_replacement", "replacement_id", unique=True,
              postgresql_where=text(
                  "status IN ('PENDING','UNKNOWN','BOUGHT') AND replacement_id IS NOT NULL")),
    )


def remove_buyer_data(db, *conditions) -> None:
    db.query(InternetmarkePurchase).filter(*conditions).update(
        {getattr(InternetmarkePurchase, name): None for name in BUYER_DATA}, synchronize_session=False)
