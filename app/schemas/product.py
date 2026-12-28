import uuid
from datetime import date, datetime
from decimal import Decimal
from pydantic import BaseModel, Field
class ProductCreate(BaseModel):
    # Empty/missing = NettoDesk assigns the next short number (1, 2, 3, ...).
    sku: str | None = Field(None, max_length=100)
    title: str = Field(..., min_length=1, max_length=500)
    image_url: str | None = None
    shelf_location: str | None = None
    purchase_price: Decimal | None = None
    supplier_shipping_cost: Decimal | None = Field(None, ge=0)
    packaging_cost: Decimal | None = Field(None, ge=0)
    ebay_fee_percent: Decimal | None = Field(None, ge=0, lt=100)
    selling_price: Decimal | None = None
    stock_quantity: int = 0
    unlisted: bool = False
    acquired_on: date | None = None
    weight_kg: Decimal | None = Field(None, gt=0)
    length_cm: int | None = Field(None, gt=0)
    width_cm: int | None = Field(None, gt=0)
    height_cm: int | None = Field(None, gt=0)
class ProductUpdate(BaseModel):
    """All fields optional - PATCH semantics, only sent fields get changed."""
    sku: str | None = Field(None, min_length=1, max_length=100)
    title: str | None = Field(None, min_length=1, max_length=500)
    image_url: str | None = None
    shelf_location: str | None = None
    purchase_price: Decimal | None = None
    supplier_shipping_cost: Decimal | None = Field(None, ge=0)
    packaging_cost: Decimal | None = Field(None, ge=0)
    ebay_fee_percent: Decimal | None = Field(None, ge=0, lt=100)
    selling_price: Decimal | None = None
    active: bool | None = None
    stock_quantity: int | None = None
    # The quantity the seller saw when editing. Only with it is a change sent to eBay,
    # and an untouched field cannot overwrite a newer number.
    stock_seen: int | None = None
    unlisted: bool | None = None
    acquired_on: date | None = None
    weight_kg: Decimal | None = Field(None, gt=0)
    length_cm: int | None = Field(None, gt=0)
    width_cm: int | None = Field(None, gt=0)
    height_cm: int | None = Field(None, gt=0)
class ProductOut(BaseModel):
    id: uuid.UUID
    sku: str
    title: str
    image_url: str | None
    shelf_location: str | None
    purchase_price: Decimal | None
    supplier_shipping_cost: Decimal | None = None
    packaging_cost: Decimal | None = None
    ebay_fee_percent: Decimal | None = None
    unit_cost: Decimal | None = None
    selling_price: Decimal | None
    active: bool
    stock_quantity: int
    unlisted: bool = False
    acquired_on: date | None = None
    # Set while the eBay listing is no longer active; the product is then shown apart.
    ebay_item_id: str | None = None
    ebay_ended_at: datetime | None = None
    ebay_listing_end_at: datetime | None = None
    weight_kg: Decimal | None
    length_cm: int | None
    width_cm: int | None
    height_cm: int | None
    # Computed, not stored - always derived fresh from the two price fields
    # above so it can never drift out of sync with them.
    profit_per_unit: Decimal | None = None
    margin_percent: Decimal | None = None
    # Units sold so far (non-canceled orders); filled by the list endpoint.
    sold_quantity: int = 0
    # Pieces sent again as replacements (not sales) and what they cost;
    # filled by the list endpoint.
    replacement_quantity: int = 0
    replacement_cost: Decimal = Decimal("0")
    # After a quantity change: what happened at eBay (see services/ebay_quantity_push).
    ebay_quantity_results: list[dict] | None = None
    # After a SKU rename on a live listing: what happened at eBay (see routers/products).
    ebay_sku_result: dict | None = None
    class Config:
        from_attributes = True
class RestockCreate(BaseModel):
    """Adds stock through a dedicated endpoint (not a plain PATCH) so the
    addition is always logged as a StockMovement - a PATCH to stock_quantity
    overwrites the number with no history of why it changed."""
    quantity: int = Field(..., gt=0)
class StockMovementOut(BaseModel):
    id: uuid.UUID
    quantity_change: int
    reason: str
    reference: str | None
    created_at: datetime
    class Config:
        from_attributes = True