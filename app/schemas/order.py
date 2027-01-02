import uuid
from datetime import date, datetime
from decimal import Decimal
from pydantic import BaseModel, Field
class OrderItemCreate(BaseModel):
    product_id: uuid.UUID
    quantity: int = Field(1, ge=1, le=100000)
    # Price actually charged for one piece. None keeps the old behaviour
    # (the product's current selling price); a sent price is stored as the
    # order item's unit_price snapshot, so a negotiated/manual price is
    # what profit and the invoice are computed from.
    unit_price: Decimal | None = Field(None, ge=0, le=999999, decimal_places=2)
class RecipientAddressCreate(BaseModel):
    # Same shape as RecipientAddressOut, so clients send back what they read.
    # When an address is sent at all, name/street1/zip/city are mandatory -
    # enforced in app/services/manual_order.py with a German message.
    name: str | None = Field(None, max_length=255)
    street1: str | None = Field(None, max_length=255)
    street2: str | None = Field(None, max_length=255)
    city: str | None = Field(None, max_length=100)
    state: str | None = Field(None, max_length=100)
    zip: str | None = Field(None, max_length=20)
    country_code: str | None = Field(None, max_length=2)
    phone: str | None = Field(None, max_length=50)
class OrderCreate(BaseModel):
    external_order_ref: str | None = Field(None, max_length=100)
    items: list[OrderItemCreate] = Field(..., min_length=1, max_length=100)
    # Full manual order (customer + address + shipping charged). All
    # optional so older clients sending only reference + items keep
    # working exactly as before.
    recipient_address: RecipientAddressCreate | None = None
    buyer_email: str | None = Field(None, max_length=255)
    shipping_service: str | None = Field(None, max_length=100)
    # Shipping the buyer paid on top of the item prices (manual orders;
    # eBay orders keep ebay_delivery_cost). Counts into revenue/profit and
    # appears as the shipping line on the invoice via order_money.
    delivery_amount: Decimal | None = Field(None, ge=0, le=999999, decimal_places=2)
class OrderItemOut(BaseModel):
    id: uuid.UUID
    # None once the product itself no longer exists; the orders page filters by it.
    product_id: uuid.UUID | None = None
    product_title: str
    quantity: int
    unit_price: Decimal | None
    # These two always come from the PRODUCT, not the order_item snapshot;
    # sku falls back to the order_item's own snapshot only if the linked
    # product no longer exists.
    image_url: str | None
    sku: str | None
    # Computed from unit_price and the purchase_price SNAPSHOT (not the
    # product's current cost) - see models/order.py for why the snapshot
    # is used here instead of a live value.
    profit: Decimal | None = None
    class Config:
        from_attributes = True
class ReplacementItemCreate(BaseModel):
    order_item_id: uuid.UUID
    quantity: int = Field(1, ge=1, le=100000)


class ReplacementCreate(BaseModel):
    # eBay's ReasonForRefundEnum codes; the router validates against the list.
    reason: str = Field(..., min_length=1, max_length=40)
    note: str | None = Field(None, max_length=2000)
    items: list[ReplacementItemCreate] = Field(..., min_length=1, max_length=100)
    # Postage paid outside NettoDesk/eBay only; a NettoDesk stamp for this
    # order already counts in the label costs.
    postage_cost: Decimal = Field(Decimal("0"), ge=0, le=1000, decimal_places=2)
    idempotency_key: str | None = Field(None, min_length=8, max_length=64)


class ReplacementSendCreate(ReplacementCreate):
    """Send a replacement piece from the conversation menu: record the
    replacement and buy+print the same stamp as the order's previous ticket.
    product_code/price_cents are the stamp the seller saw in the dialog; a
    changed price list is refused instead of silently charging more.
    postage_cost stays 0 - the NettoDesk stamp counts via the order's labels."""
    product_code: int
    price_cents: int = Field(..., gt=0)


class ReplacementItemOut(BaseModel):
    id: uuid.UUID
    order_item_id: uuid.UUID | None = None
    product_id: uuid.UUID | None = None
    product_title: str
    quantity: int
    unit_cost: Decimal | None = None
    goods_cost: Decimal = Decimal("0")


class ReplacementOut(BaseModel):
    id: uuid.UUID
    order_id: uuid.UUID
    reason: str
    note: str | None = None
    items: list[ReplacementItemOut] = []
    goods_cost: Decimal = Decimal("0")
    postage_cost: Decimal = Decimal("0")
    total_cost: Decimal = Decimal("0")
    cost_missing: bool = False
    created_at: datetime | None = None
    ebay_quantity_results: list[dict] | None = None


class RecipientAddressOut(BaseModel):
    name: str | None
    street1: str | None
    street2: str | None
    city: str | None
    state: str | None
    zip: str | None
    country_code: str | None
    phone: str | None
class OrderOut(BaseModel):
    id: uuid.UUID
    external_order_ref: str | None
    status: str
    items: list[OrderItemOut]
    # Sum of all items' profit. None if any item is missing cost data
    # (can't claim a total profit that's silently partial).
    total_profit: Decimal | None = None
    # What the buyer paid minus any refund (order_money.revenue - refund); for amount displays.
    total_amount: Decimal = Decimal("0")
    # How the item prices become what the buyer paid (order_money.price_breakdown):
    # discount eBay took off, shipping the buyer paid, and the paid total itself.
    # None when no paid total is known; zero lines are not shown on the card.
    discount_amount: Decimal | None = None
    delivery_amount: Decimal | None = None
    paid_amount: Decimal | None = None
    # Cost of the pieces first sent; None while any purchase price is unknown,
    # so the card never shows a partial figure as if it were the whole cost.
    goods_cost: Decimal | None = None
    # None when no address is on file (older manual orders) or if
    # eBay didn't return address data (e.g. very old orders - see
    # ebay_order_service.py). Full manual orders carry it too.
    recipient_address: RecipientAddressOut | None = None
    # The buyer's e-mail (invoice recipient) and the shipping service the
    # buyer chose; set on imported and on full manual orders.
    buyer_email: str | None = None
    shipping_service: str | None = None
    # Set once a real DHL shipment has been created for this order (see
    # app/services/dhl_service.py) - null otherwise.
    tracking_number: str | None = None
    # Real eBay fees for this sale; None until fetched (needs the finances scope).
    ebay_fees: Decimal | None = None
    # Username of the eBay account the order came from (None for manual orders).
    ebay_account_name: str | None = None
    # Name of the Shopify store the order came from, and where it came from overall.
    shopify_account_name: str | None = None
    amazon_account_name: str | None = None
    source: str = "manual"  # ebay / shopify / amazon / manual
    # When the sale happened (eBay creation date, else import time); the list is newest first.
    ordered_at: datetime | None = None
    shipping_label_cost: Decimal | None = None
    own_label_cost: Decimal | None = None
    label_price_missing: bool = False
    # Deutsche Post stamp bought through NettoDesk (counted in total_profit like the eBay label).
    stamp_cost: Decimal | None = None
    # Return handling (see models/order.py).
    refund_amount: Decimal | None = None
    item_returned_to_stock: bool = False
    return_shipping_cost: Decimal | None = None
    fully_refunded: bool = False
    can_delete: bool = False  # typed in by the seller, so it may be removed again
    ebay_quantity_results: list[dict] | None = None
    # Printed, but eBay was not told it shipped: why (see stamp_ship_service).
    ebay_report_error: str | None = None
    # Set once the seller marked it as packed; the pick list only adds up orders without it.
    packed_at: datetime | None = None
    # Replacement shipments sent for this order (no new revenue, only cost).
    replacements: list[ReplacementOut] = []
    replacement_cost: Decimal = Decimal("0")
    # A stored label exists, so it can be printed from the browser as-is.
    has_browser_label: bool = False

    class Config:
        from_attributes = True
class OrderSummaryOut(BaseModel):
    orders_today: int
    profit_today: Decimal
    orders_month: int
    profit_month: Decimal
    # Today's profit breakdown (order_money rules); revenue - fees - shipping - goods == profit_today.
    revenue_today: Decimal = Decimal("0")   # what buyers paid today, minus refunds
    fees_today: Decimal = Decimal("0")      # eBay fees after any fee credit
    shipping_today: Decimal = Decimal("0")  # all postage labels/stamps + return shipping
    goods_today: Decimal = Decimal("0")     # cost of the goods sold today
    # Yesterday (Berlin calendar day), also across a month boundary.
    profit_yesterday: Decimal = Decimal("0")
    orders_yesterday: int = 0
    # Orders still to ship (new / ready_to_print / printed), all time.
    open_orders: int = 0
    # Units on the shelf across all products, and how many products are running low.
    total_stock: int = 0
    low_stock_products: int = 0
    # Freshness of the numbers above: they only count orders already synced
    # into NettoDesk. last_sync_at is the newest channel sync of this tenant
    # (None = never synced / manual orders only); auto_sync_paused says the
    # operator paused the background loops, so new orders may be missing
    # here until the sync runs again. The UI must say so instead of showing
    # a stale count as if it were live.
    last_sync_at: datetime | None = None
    auto_sync_paused: bool = False


class ProfitHistoryPoint(BaseModel):
    date: date
    profit: Decimal
    revenue: Decimal = Decimal("0")  # what buyers paid, minus refunds
    orders: int = 0


class PackedUpdate(BaseModel):
    order_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=500)
    packed: bool = True


class LabelCostUpdate(BaseModel):
    cost: Decimal | None = Field(..., ge=0, le=1000, decimal_places=2)


class RefundUpdate(BaseModel):
    refund_amount: Decimal | None = Field(None, ge=0)
    item_returned_to_stock: bool | None = None
    return_shipping_cost: Decimal | None = Field(None, ge=0)
