import math
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, computed_field, field_validator

# INTEGRATED (label + packing slip) was removed; startup turns old rows back to DASHBOARD_MANUAL.
PrintMode = Literal["INSTANT", "DASHBOARD_MANUAL"]


class PrintModeUpdate(BaseModel):
    print_mode: PrintMode


def _days_left(end: datetime | None) -> int | None:
    """Started days until `end` (a 14-day trial shows 14 right after sign-up); 0 once it has passed."""
    if end is None:
        return None
    return max(math.ceil((end - datetime.now(timezone.utc)).total_seconds() / 86400), 0)


LabelPaper = Literal["100x150", "105x148", "100x200", "original"]


class LabelPaperUpdate(BaseModel):
    label_paper: LabelPaper


class TenantUpdate(BaseModel):
    company_name: str | None = None
    country_code: str | None = None
    default_package_weight_kg: Decimal | None = Field(None, gt=0)
    default_package_length_cm: int | None = Field(None, gt=0)
    default_package_width_cm: int | None = Field(None, gt=0)
    default_package_height_cm: int | None = Field(None, gt=0)


class NotificationSettings(BaseModel):
    auto_feedback_enabled: bool | None = None
    auto_feedback_text: str | None = Field(None, max_length=80)
    auto_feedback_reply_enabled: bool | None = None
    auto_feedback_reply_text: str | None = Field(None, max_length=2000)

    @field_validator("auto_feedback_reply_text")
    @classmethod
    def _reply_lines_fit_ebay(cls, value):
        if any(len(line.strip()) > 500 for line in (value or "").splitlines()):
            raise ValueError("Eine Antwort darf höchstens 500 Zeichen haben.")
        return value
    alert_email_enabled: bool | None = None
    auto_ack_enabled: bool | None = None
    auto_ack_text: str | None = Field(None, max_length=1000)
    ai_chat_enabled: bool | None = None


class BillingProfile(BaseModel):
    """Recipient on the subscription invoices. Only German addresses for now: other
    countries need different tax wording, which has not been confirmed."""

    billing_name: str = Field(..., max_length=255)
    billing_street: str = Field(..., max_length=255)
    billing_zip: str = Field(..., max_length=20)
    billing_city: str = Field(..., max_length=100)
    billing_country: str = Field("DE", max_length=2)
    billing_vat_id: str | None = Field(None, max_length=30)


class BillingProfileOut(BaseModel):
    billing_name: str | None = None
    billing_street: str | None = None
    billing_zip: str | None = None
    billing_city: str | None = None
    billing_country: str | None = None
    billing_vat_id: str | None = None
    complete: bool = False


class TenantOut(BaseModel):
    id: uuid.UUID
    company_name: str
    country_code: str
    print_mode: PrintMode
    label_paper: LabelPaper
    default_package_weight_kg: Decimal
    default_package_length_cm: int
    default_package_width_cm: int
    default_package_height_cm: int
    # Billing (see app/routers/billing.py) - plan_name is computed, not
    # stored, same pattern as app/schemas/admin.py's TenantAdminOut.
    plan_id: uuid.UUID | None = None
    plan_name: str | None = None
    # This customer's own price for the plan (services/customer_deal.py); 0 = free, None = normal price.
    custom_price_monthly: Decimal | None = None
    # This calendar month's printed orders against the plan's limit (None = unlimited) - see plan_limit.py.
    order_limit: int | None = None
    orders_used: int | None = None
    # The plan's other services (plan_features.py), with what is in use now. None = unlimited.
    seller_watch_limit: int | None = None
    sellers_watched: int | None = None
    item_watch_limit: int | None = None
    items_watched: int | None = None
    tracked_search_limit: int | None = None
    searches_tracked: int | None = None
    accounting_enabled: bool = True
    auto_feedback_enabled: bool = False
    auto_feedback_text: str | None = None
    auto_feedback_reply_enabled: bool = False
    auto_feedback_reply_text: str | None = None
    alert_email_enabled: bool = True
    auto_ack_enabled: bool = False
    auto_ack_text: str | None = None
    auto_ack_since: datetime | None = None
    ai_chat_enabled: bool = False
    trial_ends_at: datetime | None = None
    subscription_status: str | None = None
    current_period_end: datetime | None = None
    has_stripe_subscription: bool = False

    @computed_field
    @property
    def trial_days_left(self) -> int | None:
        # a paid subscription replaces the trial
        return None if self.subscription_status == "active" else _days_left(self.trial_ends_at)

    @computed_field
    @property
    def period_days_left(self) -> int | None:
        return _days_left(self.current_period_end) if self.subscription_status == "active" else None

    class Config:
        from_attributes = True
