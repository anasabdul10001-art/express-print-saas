import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, EmailStr, Field, field_validator

from app.schemas.tenant import BillingProfile, BillingProfileOut

# admin: the operator's own account, never changed here. blocked: cannot sign in. expired: access date has passed.
# paid: running subscription. unpaid: the paid month is over or the last charge failed. free: given for free by the admin. trial: free time without an agreement.
# open: none of these, e.g. the free plan or no plan.
CustomerState = Literal["admin", "blocked", "expired", "paid", "unpaid", "free", "trial", "open"]


class CustomerOut(BaseModel):
    id: uuid.UUID  # of the account (tenant)
    full_name: str | None
    email: str
    company_name: str
    registered_at: datetime
    state: CustomerState
    plan_id: uuid.UUID | None
    plan_name: str | None
    plan_price: Decimal | None  # the plan's normal price
    price: Decimal | None  # what this customer pays
    currency: str
    is_special_price: bool
    access_until: date | None  # last day, None = no end


class CustomerDetailOut(CustomerOut):
    country_code: str
    billing: BillingProfileOut
    admin_note: str | None
    subscription_status: str | None
    stripe_running: bool  # the plan and price are then changed in Stripe, not here
    paid_until: date | None
    # {"order_limit": {"plan": 300, "own": true, "value": 500, "used": 12}, ...}
    permissions: dict


class CustomerUpdate(BaseModel):
    full_name: str | None = Field(None, max_length=255)
    email: EmailStr | None = None
    company_name: str | None = Field(None, min_length=1, max_length=255)
    country_code: str | None = Field(None, pattern=r"^[A-Z]{2}$")
    admin_note: str | None = Field(None, max_length=2000)
    billing: BillingProfile | None = None


class CustomerPlan(BaseModel):
    plan_id: uuid.UUID | None
    price_mode: Literal["plan", "custom", "free"]
    custom_price: Decimal | None = Field(None, gt=0, max_digits=8, decimal_places=2)
    access_until: date | None = None


class CustomerPermissions(BaseModel):
    """Only the fields that are sent differ from the plan; null = unlimited."""
    order_limit: int | None = Field(None, ge=0, le=1_000_000)
    tracked_search_limit: int | None = Field(None, ge=0, le=10_000)
    seller_watch_limit: int = Field(0, ge=0, le=10_000)
    item_watch_limit: int = Field(0, ge=0, le=10_000)
    accounting_enabled: bool = True


class CustomerPassword(BaseModel):
    new_password: str = Field(..., min_length=8)

    @field_validator("new_password")
    @classmethod
    def _fits_bcrypt(cls, value):
        if len(value.encode()) > 72:
            raise ValueError("Das Passwort ist zu lang.")
        return value


class CustomerActive(BaseModel):
    active: bool
