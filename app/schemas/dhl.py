from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator

DhlStatus = Literal["CONNECTED", "DISCONNECTED", "ERROR"]


class LabelTier(BaseModel):
    max_kg: Decimal = Field(..., gt=0, le=Decimal("31.5"), decimal_places=3)
    price: Decimal = Field(..., ge=0, le=1000, decimal_places=2)


class LabelPrices(BaseModel):
    dhl: list[LabelTier] = Field(default_factory=list, max_length=12)
    pdf: Decimal | None = Field(None, ge=0, le=1000, decimal_places=2)

    @field_validator("dhl")
    @classmethod
    def one_price_per_weight(cls, tiers):
        if len({t.max_kg for t in tiers}) != len(tiers):
            raise ValueError("Jedes Gewicht darf nur einmal vorkommen.")
        return sorted(tiers, key=lambda t: t.max_kg)


class DhlAccountConnect(BaseModel):
    billing_number: str = Field(..., min_length=1, max_length=20)
    api_username: str = Field(..., min_length=1)
    api_password: str = Field(..., min_length=1)
    sender_name: str = Field(..., min_length=1, max_length=255)
    sender_street: str = Field(..., min_length=1, max_length=255)
    sender_zip: str = Field(..., min_length=1, max_length=20)
    sender_city: str = Field(..., min_length=1, max_length=100)
    sender_country: str = Field("DE", min_length=2, max_length=2)


class DhlAccountOut(BaseModel):
    # Never echoes api_username/api_password back - those stay write-only.
    billing_number: str | None
    sender_name: str | None
    sender_street: str | None
    sender_zip: str | None
    sender_city: str | None
    sender_country: str
    status: DhlStatus
    environment: str
    connected_at: datetime | None

    class Config:
        from_attributes = True
