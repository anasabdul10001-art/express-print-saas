import uuid
from datetime import date, datetime
from decimal import Decimal
from pydantic import BaseModel, Field
class OrderItemCreate(BaseModel):
    product_id: uuid.UUID
    quantity: int = Field(1, ge=1)
class OrderCreate(BaseModel):
    external_order_ref: str | None = None
    items: list[OrderItemCreate] = Field(..., min_length=1)
class OrderItemOut(BaseModel):
    id: uuid.UUID
    # None once the product itself no longer exists; the orders page filters by it.
    product_id: uuid.UUID | None = None
    product_title: str
    quantity: int
    unit_price: Decimal | None
    # These two always come from the PRODUCT, not the order_item snapshot -
    # see the comment in models/order.py for why (live shelf location beats
    # a stale one). shelf_location falls back to the order_item's own
    # snapshot only if the linked product no longer exists.
    image_url: str | None
    shelf_location: str | None
    # Computed from unit_price and the purchase_price SNAPSHOT (not the
    # product's current cost) - see models/order.py for why the snapshot
    # is used here instead of a live value.
    profit: Decimal | None = None
    class Config:
        from_attributes = True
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
    # None for manually-created orders (nothing to ship to on file) or if
    # eBay didn't return address data (e.g. very old orders - see
    # ebay_order_service.py).
    recipient_address: RecipientAddressOut | None = None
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
