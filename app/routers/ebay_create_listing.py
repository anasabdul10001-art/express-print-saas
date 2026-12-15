"""New eBay listings: business policies, a dry-run check, and the confirmed publish."""

import json
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.ebay_account import EbayAccount
from app.models.listing_draft import ListingDraft
from app.models.product import Product
from app.services import stock_listing_service
from app.models.user import User
from app.services import ebay_create_listing_service as service
from app.services import ebay_markets, ebay_oauth_service, supplier_listing_service

router = APIRouter(prefix="/ebay/new-listing", tags=["ebay-new-listing"])

Market = Literal[tuple(ebay_markets.MARKETS)]


def _valid_gtin(code: str) -> bool:
    """EAN-8, UPC-A (12), EAN-13 or GTIN-14 with a correct check digit."""
    if not code.isdigit() or len(code) not in (8, 12, 13, 14):
        return False
    digits = [int(c) for c in code]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(digits[:-1])))
    return (10 - total % 10) % 10 == digits[-1]


class DraftIn(BaseModel):
    account_id: uuid.UUID
    # The eBay site the listing goes on; price and shipping costs are in its currency.
    market: Market = "DE"
    # Where the item is (ISO country code): may differ from the site, e.g. from Germany on eBay.com.
    country: str = Field("DE", pattern=r"^[A-Z]{2}$")
    # Made by the page once per draft; eBay refuses the same one twice.
    draft_id: uuid.UUID
    title: str = Field(..., min_length=3, max_length=80)
    description: str = Field(..., min_length=10, max_length=20000)
    category_id: str = Field(..., pattern=r"^\d{1,10}$")
    price: Decimal = Field(..., ge=1, le=100000, decimal_places=2)
    quantity: int = Field(..., ge=1, le=10000)
    condition_id: int = Field(1000, ge=1000, le=7000)
    location: str = Field(..., min_length=2, max_length=45)
    postal_code: str = Field(..., pattern=r"^[A-Za-z0-9][A-Za-z0-9 -]{1,8}[A-Za-z0-9]$")
    picture_urls: list[str] = Field(..., min_length=1, max_length=12)
    # Either all three business policies, or none of them and the direct terms below.
    shipping_policy_id: str = Field("", pattern=r"^\d*$")
    return_policy_id: str = Field("", pattern=r"^\d*$")
    payment_policy_id: str = Field("", pattern=r"^\d*$")
    # A service code eBay named for this site (GeteBayDetails); eBay itself rejects unknown ones.
    shipping_service: str = Field("", pattern=r"^[A-Za-z0-9_]{0,60}$")
    shipping_cost: Decimal = Field(Decimal("0"), ge=0, le=100, decimal_places=2)
    dispatch_days: int = Field(1, ge=0, le=3)
    return_days: Literal[30, 60] = 30
    return_paid_by: Literal["Seller", "Buyer"] = "Seller"
    sku: str = Field("", max_length=50)
    # "": no EAN sent, "none": the product has none ("Nicht zutreffend"), "code": the EAN below.
    ean_mode: Literal["", "none", "code"] = ""
    ean: str = Field("", max_length=20)
    specifics: dict[str, str] = Field(default_factory=dict, max_length=30)
    schedule_at: AwareDatetime | None = None
    confirm: bool = False
    # The saved draft ("Entwurf") this listing came from: deleted once eBay took the listing.
    listing_draft_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def one_kind_of_terms(self):
        policies = [self.shipping_policy_id, self.return_policy_id, self.payment_policy_id]
        if any(policies) and not all(policies):
            raise ValueError("Bitte Versand, Rückgabe und Zahlung auswählen.")
        if not any(policies) and not self.shipping_service:
            raise ValueError("Bitte eine Versandart auswählen.")
        return self

    @model_validator(mode="after")
    def german_postcode(self):
        if self.country == "DE" and not (self.postal_code.isdigit() and len(self.postal_code) == 5):
            raise ValueError("Eine deutsche PLZ hat 5 Ziffern.")
        return self

    @model_validator(mode="after")
    def valid_ean(self):
        self.ean = self.ean.replace(" ", "")
        if self.ean_mode == "code" and not _valid_gtin(self.ean):
            raise ValueError("Die EAN ist ungültig: 8 oder 13 Ziffern mit richtiger Prüfziffer (UPC: 12 Ziffern).")
        return self

    @field_validator("picture_urls")
    @classmethod
    def https_only(cls, urls):
        if any(not u.startswith("https://") or len(u) > 500 for u in urls):
            raise ValueError("Bild-Adressen müssen mit https:// beginnen.")
        return urls

    @field_validator("title", "description", "location", "sku")
    @classmethod
    def no_control_characters(cls, value):
        if any(ord(c) < 32 and c not in "\n\r\t" for c in value):
            raise ValueError("Der Text enthält unzulässige Steuerzeichen.")
        return value.strip()


def _account(db: Session, tenant_id, account_id) -> EbayAccount:
    account = db.query(EbayAccount).filter(
        EbayAccount.id == account_id, EbayAccount.tenant_id == tenant_id, EbayAccount.status == "CONNECTED").first()
    if not account:
        raise HTTPException(status_code=404, detail="eBay-Konto nicht gefunden.")
    return account


def _draft(payload: DraftIn) -> dict:
    if payload.schedule_at and not service.is_future(payload.schedule_at):
        raise HTTPException(status_code=400, detail="Der geplante Zeitpunkt muss in der Zukunft liegen.")
    if payload.schedule_at and not service.is_within_schedule_limit(payload.schedule_at):
        raise HTTPException(status_code=400, detail="eBay erlaubt das Planen höchstens 3 Wochen im Voraus.")
    draft = payload.model_dump(exclude={"account_id", "confirm", "listing_draft_id"})
    draft["postal_code"] = payload.postal_code.upper()
    draft["draft_id"] = str(payload.draft_id)
    draft["specifics"] = {k.strip(): v.strip() for k, v in payload.specifics.items() if k.strip() and v.strip()}
    return draft


@router.get("/markets")
def markets(current_user: User = Depends(get_current_user)):
    return ebay_markets.public_list()


@router.get("/policies")
def policies(account_id: uuid.UUID, market: Market = "DE", current_user: User = Depends(get_current_user),
             db: Session = Depends(get_db)):
    account = _account(db, current_user.tenant_id, account_id)
    try:
        return service.business_policies(account, db, market)
    except (ValueError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@router.get("/shipping-services")
def shipping_services(account_id: uuid.UUID, market: Market = "DE", current_user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    account = _account(db, current_user.tenant_id, account_id)
    try:
        return service.shipping_services(account, db, market)
    except (ValueError, httpx.HTTPError, ET.ParseError) as exc:
        raise HTTPException(status_code=502, detail=str(exc))


class SupplierIn(BaseModel):
    account_id: uuid.UUID
    url: str = Field(..., min_length=10, max_length=2000)
    language: Literal["de", "en", "fr", "it", "es", "nl", "pl"] = "de"
    market: Market = "DE"


@router.post("/from-supplier")
def from_supplier(payload: SupplierIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Drafts title, description, item specifics, pictures and categories from a supplier's page.

    Nothing is listed: the answer only fills the form."""
    account = _account(db, current_user.tenant_id, payload.account_id)
    try:
        source = supplier_listing_service.read_page(payload.url.strip())
    except supplier_listing_service.SupplierPageError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    try:
        token = ebay_oauth_service.get_valid_access_token(account, db)
    except (ValueError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail=f"eBay-Anmeldung fehlgeschlagen: {exc}")
    pictures, for_ai, warnings = supplier_listing_service.prepare_pictures(
        current_user.tenant_id, source["pictures"], account.environment, token)
    if not pictures:
        raise HTTPException(status_code=422, detail="Keines der Bilder konnte übernommen werden. " + " ".join(warnings))
    try:
        written = supplier_listing_service.write_listing(source, payload.language, for_ai)
    except ValueError as exc:
        written = supplier_listing_service.basic_listing(source, payload.language)
        warnings.insert(0, f"{exc} Titel und Bilder wurden übernommen, die Beschreibung bitte selbst ergänzen.")
    title_words = " ".join(written["title"].split()[:4])
    categories, problem = supplier_listing_service.suggest_categories(
        [written.pop("category_query"), written["specifics"].get("Produktart", ""), title_words,
         " ".join(source["title"].split()[:4])], payload.market)
    if not categories:
        warnings.append(f"Keine Kategorie vorgeschlagen ({problem}): bitte die Kategorie-Nummer selbst eintragen.")
    return {**written, "picture_urls": pictures, "categories": categories,
            "supplier_title": source["title"], "warnings": warnings}


@router.post("/verify")
def verify(payload: DraftIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    account = _account(db, current_user.tenant_id, payload.account_id)
    try:
        result = service.verify(account, db, _draft(payload))
    except (ValueError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    result.pop("item_id", None)  # eBay returns a placeholder here, nothing was listed
    return result


@router.post("/publish")
def publish(payload: DraftIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="Das Veröffentlichen muss ausdrücklich bestätigt werden.")
    account = _account(db, current_user.tenant_id, payload.account_id)
    draft = _draft(payload)
    try:
        result = service.publish(account, db, draft)
    except service.PublishUncertain:
        raise HTTPException(status_code=502, detail="Keine eindeutige Antwort von eBay. Bitte zuerst im Verkäufer-Cockpit "
                            "prüfen, ob das Angebot angelegt wurde, bevor du es erneut versuchst.")
    except (ValueError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    if result["ok"] and result["item_id"]:
        if payload.listing_draft_id:
            db.query(ListingDraft).filter(ListingDraft.id == payload.listing_draft_id,
                                          ListingDraft.tenant_id == current_user.tenant_id).delete()
            db.commit()
        sku = draft["sku"] or result["item_id"]
        stock_listing_service.seen_in_shop(db, current_user.tenant_id,
                                           [(sku, draft["picture_urls"][0], payload.price)])
        db.commit()
        if not db.query(Product).filter(Product.tenant_id == current_user.tenant_id, Product.sku == sku).first():
            db.add(Product(tenant_id=current_user.tenant_id, sku=sku, title=draft["title"],
                           selling_price=payload.price, stock_quantity=payload.quantity,
                           image_url=draft["picture_urls"][0]))
            db.commit()
    return result


# ---------------------------------------------------------------- drafts ("Entwürfe")
# A draft may be incomplete: only its size is limited. It is checked like any
# listing when the seller later presses "Prüfen" or publishes it.

MAX_DRAFT_CHARS = 200_000


class SavedDraftIn(BaseModel):
    data: dict

    @field_validator("data")
    @classmethod
    def not_too_big(cls, data):
        if len(json.dumps(data, ensure_ascii=False)) > MAX_DRAFT_CHARS:
            raise ValueError("Der Entwurf ist zu groß.")
        return data


def _summary(d: ListingDraft) -> dict:
    return {"id": str(d.id), "title": d.title, "picture_url": d.picture_url,
            "updated_at": d.updated_at.isoformat() if d.updated_at else None}


def _fill(d: ListingDraft, data: dict) -> None:
    pictures = data.get("picture_urls") or []
    first = pictures[0] if isinstance(pictures, list) and pictures else (str(pictures).split("\n")[0] if pictures else "")
    d.title = str(data.get("title") or "")[:300]
    d.picture_url = first[:500] if str(first).startswith("https://") else ""
    d.data = json.dumps(data, ensure_ascii=False)


def _saved(db: Session, tenant_id, draft_id) -> ListingDraft:
    d = db.query(ListingDraft).filter(ListingDraft.id == draft_id, ListingDraft.tenant_id == tenant_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Entwurf nicht gefunden.")
    return d


@router.get("/drafts")
def list_drafts(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    drafts = db.query(ListingDraft).filter(ListingDraft.tenant_id == current_user.tenant_id) \
        .order_by(ListingDraft.updated_at.desc()).all()
    return [_summary(d) for d in drafts]


@router.post("/drafts")
def create_draft(payload: SavedDraftIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    d = ListingDraft(tenant_id=current_user.tenant_id)
    _fill(d, payload.data)
    db.add(d)
    db.commit()
    db.refresh(d)
    return _summary(d)


@router.get("/drafts/{draft_id}")
def get_draft(draft_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    d = _saved(db, current_user.tenant_id, draft_id)
    return {**_summary(d), "data": json.loads(d.data)}


@router.put("/drafts/{draft_id}")
def update_draft(draft_id: uuid.UUID, payload: SavedDraftIn, current_user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    d = _saved(db, current_user.tenant_id, draft_id)
    _fill(d, payload.data)
    db.commit()
    db.refresh(d)
    return _summary(d)


@router.delete("/drafts/{draft_id}")
def delete_draft(draft_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    db.delete(_saved(db, current_user.tenant_id, draft_id))
    db.commit()
    return {"deleted": True}
