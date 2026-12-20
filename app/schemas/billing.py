import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel

from app.schemas.admin import PlanOut


class CheckoutSessionRequest(BaseModel):
    plan_id: uuid.UUID


class CheckoutSessionOut(BaseModel):
    url: str


class PortalSessionOut(BaseModel):
    url: str


class MyOfferOut(BaseModel):
    plan: PlanOut | None
    price_monthly: Decimal | None  # what this customer pays, 0 = free
    is_special: bool
    access_until: datetime | None
