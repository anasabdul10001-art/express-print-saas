import uuid

from sqlalchemy import Column, Date, String, DateTime, Integer, DECIMAL, ForeignKey, CheckConstraint, Boolean, select, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func
from sqlalchemy.orm import column_property, relationship

from app.database import Base
from app.models.internetmarke import InternetmarkePurchase


class Order(Base):
    __tablename__ = "orders"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)

    external_order_ref = Column(String(100))  # e.g. eBay order ID, once that integration exists
    status = Column(String(20), nullable=False, default="new")

    # The eBay buyer behind an imported order. It's how an account-deletion
    # notification from eBay finds this buyer's data (see
    # app/services/ebay_deletion_service.py).
    buyer_username = Column(String(255), index=True)
    # The buyer's (masked, for eBay) e-mail address, for sending them their invoice.
    buyer_email = Column(String(255))
    # The shipping service the buyer chose at the marketplace, printed on the invoice.
    shipping_service = Column(String(100))

    # Recipient shipping address - needed to actually create a DHL shipment
    # label later (see app/routers/dhl.py). Populated from eBay's
    # Fulfillment API shipTo data for imported orders, and typed in by the
    # seller for a full manual order (POST /orders with recipient_address).
    # Null only for older/manual orders created without an address.
    recipient_name = Column(String(255))
    recipient_street1 = Column(String(255))
    recipient_street2 = Column(String(255))
    recipient_city = Column(String(100))
    recipient_state = Column(String(100))
    recipient_zip = Column(String(20))
    recipient_country_code = Column(String(2))
    recipient_phone = Column(String(50))

    # Set once a DHL shipment is actually created for this order (see
    # app/services/dhl_service.py) - null until then, and for orders never
    # shipped through the DHL integration at all.
    tracking_number = Column(String(50), nullable=True)

    # Total marketplace/payment fees for this sale (eBay Finances API, or the
    # Shopify Payments fees on the order's transactions); null until known.
    ebay_fees = Column(DECIMAL(10, 2), nullable=True)

    # Returns / refunds. refund_amount is what was paid back to the buyer
    # (taken from eBay's payment summary on sync, or edited by hand). By
    # default the goods are treated as LOST (the buyer keeps them), so their
    # cost still counts; item_returned_to_stock=True means the item came back
    # and is resellable, so its cost is not a loss. return_shipping_cost is
    # what the seller paid to get it back.
    refund_amount = Column(DECIMAL(10, 2), nullable=True)
    # Day of a refund eBay reported no transaction for; typed in for the VAT return.
    refund_date = Column(Date, nullable=True)
    item_returned_to_stock = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    return_shipping_cost = Column(DECIMAL(10, 2), nullable=True)
    # When the seller packed it ("Verpackt" on the orders page). Printing marks an order as shipped at
    # eBay at once, so this - not the status - tells which orders still have to be picked from the shelves.
    packed_at = Column(DateTime(timezone=True), nullable=True)

    # What eBay itself reports for the sale (Fulfillment API): the amount the buyer paid
    # (items - multi-buy discount + shipping), what is due to the seller after fees and
    # refunds, and the payment status (PAID / PARTIALLY_REFUNDED / FULLY_REFUNDED ...).
    ebay_buyer_total = Column(DECIMAL(10, 2), nullable=True)
    # The two parts between the item prices and what the buyer paid, from eBay's pricing
    # summary: the discount eBay took off (multi-buy etc., stored as a positive amount) and
    # the shipping the buyer paid. Without them the order card showed the pre-discount item
    # total next to a profit computed from the paid total, which looked like wrong arithmetic.
    ebay_discount = Column(DECIMAL(10, 2), nullable=True)
    ebay_delivery_cost = Column(DECIMAL(10, 2), nullable=True)
    # Shipping the buyer paid on a MANUAL order (typed in with the order).
    # Kept apart from ebay_delivery_cost so a manual order never looks
    # imported; order_money.revenue adds it to the item prices, and the
    # invoice shows it as its shipping line. Null = not recorded (older
    # manual orders), 0 = free shipping.
    delivery_amount = Column(DECIMAL(10, 2), nullable=True)
    ebay_payout = Column(DECIMAL(10, 2), nullable=True)
    ebay_payment_status = Column(String(30), nullable=True)

    # From eBay's Finances API: what the seller paid for the shipping label of this order,
    # and the part of the fees eBay gave back when the order was (partly) refunded.
    shipping_label_cost = Column(DECIMAL(10, 2), nullable=True)
    # What a label bought elsewhere cost: the seller's own DHL contract or an uploaded PDF (see
    # label_price_service). label_price_open: such a label was printed but nobody knows its price yet.
    own_label_cost = Column(DECIMAL(10, 2), nullable=True)
    label_price_open = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    # The Deutsche Post stamp this order gets from its products' postage setup, written when the order
    # arrives and kept up to date while it is open; postage_reason says why the seller has to choose instead.
    postage_code = Column(Integer, nullable=True)
    postage_price_cents = Column(Integer, nullable=True)
    postage_reason = Column(String(255), nullable=True)
    # Set when the automatic stamp purchase clearly failed for lack of Portokasse
    # balance (nothing was charged): the stamp is bought and printed by itself once
    # the seller has topped up. Cleared when bought, handled by hand, or given up.
    postage_waiting_since = Column(DateTime(timezone=True), nullable=True)
    # Why the last unattended stamp purchase for this order did not happen, shown on
    # the orders page instead of only in the server log. Cleared once bought.
    postage_auto_error = Column(String(500), nullable=True)
    # Why eBay was not told that this printed order has shipped (cleared once it is). The orders page
    # shows it, so a broken eBay connection does not leave printed orders open at eBay unnoticed.
    ebay_report_error = Column(String(500), nullable=True)
    ebay_fee_credit = Column(DECIMAL(10, 2), nullable=True)

    # Which connected eBay account this order came from (null for manual orders).
    ebay_account_id = Column(UUID(as_uuid=True), ForeignKey("ebay_accounts.id", ondelete="SET NULL"), nullable=True)

    # Which connected Shopify store this order came from (null otherwise).
    shopify_account_id = Column(UUID(as_uuid=True), ForeignKey("shopify_accounts.id", ondelete="SET NULL"), nullable=True)

    # Which connected Amazon seller account this order came from (null otherwise).
    amazon_account_id = Column(UUID(as_uuid=True), ForeignKey("amazon_accounts.id", ondelete="SET NULL"), nullable=True)

    # When the sale happened at eBay (created_at is only when we imported it).
    ordered_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "status IN ('new','ready_to_print','printed','shipped','canceled')",
            name="ck_orders_status",
        ),
    )

    items = relationship("OrderItem", back_populates="order", cascade="all, delete-orphan")
    replacements = relationship("ReplacementShipment", back_populates="order", cascade="all, delete-orphan",
                                order_by="ReplacementShipment.created_at")
    ebay_account = relationship("EbayAccount", foreign_keys=[ebay_account_id])
    shopify_account = relationship("ShopifyAccount", foreign_keys=[shopify_account_id])
    amazon_account = relationship("AmazonAccount", foreign_keys=[amazon_account_id])

    # What the Deutsche Post stamp of this order cost (bought through NettoDesk, paid from the seller's
    # Portokasse), in cents; 0 without one. Read with the order itself, so lists need no extra query.
    # A stamp kept for a later order no longer belongs to this one (its order_id moved on).
    stamp_cost_cents = column_property(
        select(func.coalesce(func.sum(InternetmarkePurchase.price_cents), 0))
        .where(InternetmarkePurchase.order_id == id, InternetmarkePurchase.status == "BOUGHT")
        .correlate_except(InternetmarkePurchase)
        .scalar_subquery()
    )


class OrderItem(Base):
    __tablename__ = "order_items"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id = Column(UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id"), nullable=True)

    quantity = Column(Integer, nullable=False, default=1)
    unit_price = Column(DECIMAL(10, 2))

    # Snapshot of the product's purchase_price at order time, so profit
    # stays accurate even if the product's cost later changes (e.g. a new
    # purchase batch at a different price). Same reasoning as shelf_location
    # below: history should reflect what was true when the order happened.
    purchase_price = Column(DECIMAL(10, 2))

    # A shelf_location SNAPSHOT, captured at order-import time. This exists
    # as a fallback/audit trail (e.g. if a product is later deleted or
    # re-SKU'd, this order still shows where it was picked from). It is
    # deliberately NOT the primary source for what a picker sees on screen -
    # see the note in schemas/order.py: the dashboard/label always prefers
    # the PRODUCT's current shelf_location, since that reflects where the
    # item actually is right now. If stock gets relocated after the order
    # comes in but before it's picked, showing the live location prevents
    # sending someone to an empty shelf.
    shelf_location = Column(String(50))

    # Photo of the exact VARIATION that was ordered (e.g. the black cable of
    # a black/white listing). The product only keeps the listing's main
    # photo, which can show a different colour; when this is set it wins.
    image_url = Column(String(1000))

    order = relationship("Order", back_populates="items")
    product = relationship("Product")