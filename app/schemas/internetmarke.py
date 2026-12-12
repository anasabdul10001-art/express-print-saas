from pydantic import BaseModel, ConfigDict, Field


class InternetmarkeConnect(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    username: str = Field(..., min_length=3, max_length=100)
    password: str = Field(..., min_length=1, max_length=22)  # the API's own limit
    sender_name: str = Field(..., min_length=1, max_length=50)
    sender_street: str = Field(..., min_length=1, max_length=50)
    sender_zip: str = Field(..., min_length=3, max_length=10)
    sender_city: str = Field(..., min_length=1, max_length=35)
    accept_terms: bool = False


class InternetmarkePageFormat(BaseModel):
    page_format_id: int


class InternetmarkePrintSettings(BaseModel):
    # Both sizes empty: print Deutsche Post's file as it is.
    paper_width_mm: int | None = Field(None, ge=40, le=210)
    paper_height_mm: int | None = Field(None, ge=30, le=300)
    zoom_percent: int = Field(100, ge=50, le=200)
    turn: bool = False


class InternetmarkeBuy(BaseModel):
    product_code: int
    # The price the seller saw and agreed to.
    price_cents: int = Field(..., gt=0)
    accept_terms: bool = False


class InternetmarkeChoice(BaseModel):
    """The stamp the seller sees next to the order when they click "buy & print"."""
    product_code: int
    price_cents: int = Field(..., gt=0)  # the price shown; a changed price list is refused


class InternetmarkeOwnAddress(BaseModel):
    own_address: bool


class InternetmarkeSendStampNumber(BaseModel):
    send: bool


class InternetmarkePrintMode(BaseModel):
    mode: str = Field(..., pattern="^(manual|auto)$")


class PostageTier(BaseModel):
    min_quantity: int = Field(..., ge=1, le=10000)
    product_code: int
    intl_product_code: int | None = None


class DefaultPostage(BaseModel):
    product_code: int | None = None
    intl_product_code: int | None = None


class PostageWeight(BaseModel):
    piece_weight_g: int | None = Field(None, ge=1, le=100000)
    packaging_g: int | None = Field(None, ge=0, le=100000)
    tracked: bool = False


class PostageTiers(BaseModel):
    tiers: list[PostageTier] = Field(default_factory=list, max_length=20)
