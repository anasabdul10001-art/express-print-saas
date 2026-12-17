"""Offer a product on Amazon (page amazon-listing.html) and send prices / stock."""

import re
import uuid
from decimal import Decimal
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.amazon_account import AmazonAccount
from app.models.product import Product
from app.models.user import User
from app.routers.amazon import _connected, _run_for_all
from app.services import amazon_listing_service as service
from app.services import stock_listing_service

router = APIRouter(prefix="/amazon", tags=["amazon-listing"])

MAX_PUSH = 200
PRODUCT_TYPE = r"^[A-Z0-9_]{1,100}$"


def _account(db: Session, user: User, account_id: uuid.UUID | None) -> AmazonAccount:
    rows = _connected(user, db)
    if account_id:
        rows = rows.filter(AmazonAccount.id == account_id)
    rows = rows.all()
    if not rows:
        raise HTTPException(status_code=400, detail="Kein verbundenes Amazon-Konto gefunden.")
    if len(rows) > 1:
        raise HTTPException(status_code=400, detail="Mehrere Amazon-Konten verbunden: bitte eines auswählen.")
    return rows[0]


def _product(db: Session, user: User, product_id: uuid.UUID) -> Product:
    product = db.query(Product).filter(
        Product.id == product_id, Product.tenant_id == user.tenant_id, Product.active.is_(True)).first()
    if not product:
        raise HTTPException(status_code=404, detail="Produkt nicht gefunden")
    return product


def _ask(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Amazon ist gerade nicht erreichbar. Bitte später erneut versuchen.")
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=f"Amazon: {exc}")


# ---------------------------------------------------------------- listing

@router.get("/listing/catalog")
def catalog(q: str, account_id: uuid.UUID | None = None, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Products already on Amazon.de, by barcode (EAN), ASIN or words."""
    if not 2 <= len(q.strip()) <= 200:
        raise HTTPException(status_code=400, detail="Bitte EAN oder Suchwörter eingeben (2 bis 200 Zeichen).")
    return {"items": _ask(service.search_catalog, _account(db, current_user, account_id), db, q)}


@router.get("/listing/restrictions")
def restrictions(asin: str, account_id: uuid.UUID | None = None, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not re.fullmatch(r"[0-9A-Z]{10}", asin):
        raise HTTPException(status_code=400, detail="Ungültige ASIN.")
    return {"reasons": _ask(service.restrictions, _account(db, current_user, account_id), db, asin)}


@router.get("/listing/product-types")
def product_types(title: str, account_id: uuid.UUID | None = None, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not title.strip():
        raise HTTPException(status_code=400, detail="Bitte zuerst einen Titel eingeben.")
    return {"product_types": _ask(service.suggest_product_types, _account(db, current_user, account_id), db, title.strip())}


class QuestionsIn(BaseModel):
    kind: Literal["offer", "new"]
    product_type: str = Field(default="PRODUCT", pattern=PRODUCT_TYPE)
    extra: list[str] = Field(default=[], max_length=100)  # attributes Amazon's check asked for
    account_id: uuid.UUID | None = None


@router.post("/listing/questions")
def questions(body: QuestionsIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The details Amazon wants for this product type, beyond the normal form fields."""
    product_type = "PRODUCT" if body.kind == "offer" else body.product_type
    return {"fields": _ask(service.questions, _account(db, current_user, body.account_id), db, product_type, body.kind, body.extra)}


def _valid_ean(code: str) -> bool:
    if not re.fullmatch(r"\d{8}|\d{13}", code):
        return False
    digits = [int(c) for c in reversed(code)]
    return sum(d * (3 if i % 2 else 1) for i, d in enumerate(digits)) % 10 == 0


class ListingIn(BaseModel):
    product_id: uuid.UUID
    account_id: uuid.UUID | None = None
    kind: Literal["offer", "new"]
    price: Decimal = Field(gt=0, le=100000, decimal_places=2)
    quantity: int = Field(ge=1, le=100000)
    asin: str = ""
    product_type: str = ""
    title: str = Field(default="", max_length=200)
    brand: str = Field(default="", max_length=100)
    description: str = Field(default="", max_length=2000)
    bullets: list[str] = Field(default=[], max_length=10)
    ean: str = ""
    values: dict[str, dict[str, str | int | float | bool | None]] = Field(default={}, max_length=200)
    confirm: bool = False

    @field_validator("title", "brand", "description", "asin", "product_type")
    @classmethod
    def trimmed(cls, value):
        return value.strip()

    @field_validator("bullets")
    @classmethod
    def filled_bullets(cls, value):
        value = [b.strip() for b in value if b.strip()]
        if any(len(b) > 500 for b in value):
            raise ValueError("Stichpunkte: höchstens 500 Zeichen je Punkt.")
        return value

    @field_validator("ean")
    @classmethod
    def real_ean(cls, value):
        value = re.sub(r"[\s-]", "", value)
        if value and not _valid_ean(value):
            raise ValueError("Die EAN stimmt nicht (8 oder 13 Ziffern mit richtiger Prüfziffer).")
        return value

    @model_validator(mode="after")
    def complete(self):
        if self.kind == "offer":
            if not re.fullmatch(r"[0-9A-Z]{10}", self.asin):
                raise ValueError("Bitte zuerst das passende Produkt bei Amazon auswählen.")
            return self
        if not re.fullmatch(PRODUCT_TYPE, self.product_type):
            raise ValueError("Bitte eine Produktart auswählen.")
        missing = [label for label, value in (("Titel", self.title), ("Marke", self.brand), ("Beschreibung", self.description),
                                              ("mindestens ein Stichpunkt", self.bullets)) if not value]
        if missing:
            raise ValueError("Es fehlt: " + ", ".join(missing) + ".")
        return self


def _submit(body: ListingIn, user: User, db: Session, check_only: bool):
    account, product = _account(db, user, body.account_id), _product(db, user, body.product_id)
    try:
        return product, _ask(service.submit, account, db, product, body.model_dump(), check_only)
    except service.PublishUncertain:
        raise HTTPException(status_code=502, detail="Keine eindeutige Antwort von Amazon. Bitte zuerst in Seller Central prüfen, "
                            "ob das Angebot angelegt wurde, bevor du es erneut versuchst.")


@router.post("/listing/verify")
def verify(body: ListingIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Amazon checks the listing (VALIDATION_PREVIEW) without creating it."""
    return _submit(body, current_user, db, check_only=True)[1]


@router.post("/listing/publish")
def publish(body: ListingIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not body.confirm:
        raise HTTPException(status_code=400, detail="Das Veröffentlichen muss ausdrücklich bestätigt werden.")
    product, result = _submit(body, current_user, db, check_only=False)
    if result["listed"]:
        stock_listing_service.seen_in_shop(db, current_user.tenant_id, [(product.sku, product.image_url, body.price)])
        db.commit()
    return result


@router.get("/listing/state")
def state(product_id: uuid.UUID, account_id: uuid.UUID | None = None, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    product = _product(db, current_user, product_id)
    return _ask(service.listing_state, _account(db, current_user, account_id), db, product.sku)


# ------------------------------------------------------- prices and stock

class PushIn(BaseModel):
    product_ids: list[uuid.UUID] | None = None
    include_price: bool = True
    include_quantity: bool = False
    # True only compares. Nothing is written to Amazon unless this is False.
    dry_run: bool = True


@router.post("/push-listings")
def push_listings(payload: PushIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Sends NettoDesk prices / stock to the connected accounts (matched by SKU)."""
    query = db.query(Product).filter(Product.tenant_id == current_user.tenant_id, Product.active.is_(True),
                                     Product.unlisted.is_(False))
    if payload.product_ids is not None:
        query = query.filter(Product.id.in_(payload.product_ids))
    products = {p.sku: p for p in query.all()}

    def run(account):
        changes = service.plan_push(account, db, products, payload.include_price, payload.include_quantity)
        if len(changes) > MAX_PUSH:
            raise ValueError(f"Maximal {MAX_PUSH} Änderungen pro Vorgang.")
        if not payload.dry_run:
            service.apply_push(account, db, changes)
        return [{**c, "shop": account.seller_id} for c in changes]

    results, errors = _run_for_all(current_user, db, run, "Abgleich")
    items = [{k: v for k, v in change.items() if not k.startswith("_")} for group in results for change in group]
    return {
        "applied": not payload.dry_run, "to_change": len(items),
        "updated": 0 if payload.dry_run else sum(1 for c in items if not c["errors"]),
        "failed": sum(1 for c in items if c["errors"]), "items": items, "errors": errors,
    }
