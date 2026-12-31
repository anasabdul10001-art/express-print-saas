"""New eBay listings: business policies, a dry-run check, and the confirmed publish."""

import json
import re
import unicodedata
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.ebay_account import EbayAccount
from app.models.listing_draft import ListingDraft
from app.models.product import Product
from app.services import listing_snapshot_service, stock_listing_service
from app.models.user import User
from app.services import ebay_create_listing_service as service
from app.services import ebay_markets, ebay_oauth_service, listing_pictures, page_details, supplier_listing_service

router = APIRouter(prefix="/ebay/new-listing", tags=["ebay-new-listing"])

Market = Literal[tuple(ebay_markets.MARKETS)]
Language = Literal["de", "en", "fr", "it", "es", "nl", "pl"]
PictureStyle = Literal[listing_pictures.STYLES]
COLOR = r"^#[0-9A-Fa-f]{6}$"


def _valid_gtin(code: str) -> bool:
    """EAN-8, UPC-A (12), EAN-13 or GTIN-14 with a correct check digit."""
    if not code.isdigit() or len(code) not in (8, 12, 13, 14):
        return False
    digits = [int(c) for c in code]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(digits[:-1])))
    return (10 - total % 10) % 10 == digits[-1]


class ProductFacts(BaseModel):
    """What only the seller sees: stored with the product in NettoDesk, never sent to eBay. Per piece, in EUR."""
    purchase_price: Decimal | None = Field(None, ge=0, le=100000, decimal_places=2)
    supplier_shipping_cost: Decimal | None = Field(None, ge=0, le=100000, decimal_places=2)
    packaging_cost: Decimal | None = Field(None, ge=0, le=100000, decimal_places=2)
    ebay_fee_percent: Decimal | None = Field(None, ge=0, lt=100, decimal_places=2)
    shelf_location: str | None = Field(None, max_length=50)
    weight_kg: Decimal | None = Field(None, gt=0, lt=1000, decimal_places=3)
    length_cm: int | None = Field(None, gt=0, le=1000)
    width_cm: int | None = Field(None, gt=0, le=1000)
    height_cm: int | None = Field(None, gt=0, le=1000)


class VariationIn(BaseModel):
    """One value of the variation attribute (e.g. Farbe: Weiß), with its own stock."""
    value: str = Field(..., min_length=1, max_length=65)
    # Empty: made from the listing SKU (or the draft) plus the value, so every
    # variation still has the SKU eBay order lines carry and stock can follow it.
    sku: str = Field("", max_length=50)
    price: Decimal = Field(..., ge=1, le=100000, decimal_places=2)
    quantity: int = Field(..., ge=1, le=10000)
    # One of the gallery pictures: eBay shows it when the buyer picks this value.
    picture_url: str = Field(..., min_length=10, max_length=500, pattern=r"^https://")

    @field_validator("value", "sku")
    @classmethod
    def no_control_characters(cls, value):
        if any(ord(c) < 32 for c in value):
            raise ValueError("Der Text enthält unzulässige Steuerzeichen.")
        return value.strip()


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
    # Variations of one attribute (e.g. Farbe with Weiß/Schwarz); empty = a plain listing.
    variation_name: str = Field("", max_length=50)
    variations: list[VariationIn] = Field(default_factory=list, max_length=30)
    schedule_at: AwareDatetime | None = None
    confirm: bool = False
    # The saved draft ("Entwurf") this listing came from: deleted once eBay took the listing.
    listing_draft_id: uuid.UUID | None = None
    product: ProductFacts = Field(default_factory=ProductFacts)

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

    @model_validator(mode="after")
    def sound_variations(self):
        self.variation_name = self.variation_name.strip()
        if any(ord(c) < 32 for c in self.variation_name):
            raise ValueError("Der Text enthält unzulässige Steuerzeichen.")
        if not self.variations:
            if self.variation_name:
                raise ValueError("Bitte mindestens zwei Varianten eintragen oder das Varianten-Merkmal leer lassen.")
            return self
        if not self.variation_name:
            raise ValueError("Bitte das Varianten-Merkmal eintragen (z. B. Farbe).")
        if len(self.variations) < 2:
            raise ValueError("Ein Angebot mit Varianten braucht mindestens zwei Werte (z. B. Weiß und Schwarz).")
        values = [v.value.lower() for v in self.variations]
        if len(set(values)) != len(values):
            raise ValueError("Jeder Varianten-Wert darf nur einmal vorkommen.")
        skus = [v.sku.lower() for v in self.variations if v.sku]
        if len(set(skus)) != len(skus):
            raise ValueError("Jede Variante braucht eine eigene Artikelnummer (SKU).")
        if sum(v.quantity for v in self.variations) > 10000:
            raise ValueError("Die Gesamtmenge aller Varianten ist zu groß.")
        for v in self.variations:
            if v.picture_url not in self.picture_urls:
                raise ValueError("Das Bild jeder Variante muss eines der Angebotsbilder sein.")
        return self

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


def _variation_sku(base: str, value: str) -> str:
    """A readable, unique-enough SKU for a variation the seller left blank."""
    german = value.translate(str.maketrans({"ß": "ss", "ä": "ae", "ö": "oe", "ü": "ue",
                                            "Ä": "Ae", "Ö": "Oe", "Ü": "Ue"}))
    plain = unicodedata.normalize("NFKD", german).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^A-Za-z0-9]+", "-", plain).strip("-").upper() or "VAR"
    return f"{base}-{slug}"[:50]


def _draft(payload: DraftIn) -> dict:
    # A listing never goes out with an empty description, no item specifics or
    # unfinished placeholders: the seller is told exactly what to complete.
    if "[BITTE" in payload.description or "[BITTE" in payload.title:
        raise HTTPException(status_code=400, detail="Im Titel oder in der Beschreibung steht noch "
                            "[BITTE PRÜFEN]/[BITTE ERGÄNZEN]. Bitte diese Stellen ausfüllen.")
    if len(payload.description.strip()) < 80:
        raise HTTPException(status_code=400, detail="Die Beschreibung ist zu kurz. Bitte eine vollständige "
                            "Beschreibung mit Eigenschaften und Lieferumfang eintragen.")
    if not {k.strip(): v.strip() for k, v in payload.specifics.items() if k.strip() and v.strip()}:
        raise HTTPException(status_code=400, detail="Die Artikelmerkmale sind leer. Bitte mindestens Marke, "
                            "Produktart und Kompatibilität eintragen.")
    if payload.schedule_at and not service.is_future(payload.schedule_at):
        raise HTTPException(status_code=400, detail="Der geplante Zeitpunkt muss in der Zukunft liegen.")
    if payload.schedule_at and not service.is_within_schedule_limit(payload.schedule_at):
        raise HTTPException(status_code=400, detail="eBay erlaubt das Planen höchstens 3 Wochen im Voraus.")
    draft = payload.model_dump(exclude={"account_id", "confirm", "listing_draft_id", "product"})
    draft["postal_code"] = payload.postal_code.upper()
    draft["draft_id"] = str(payload.draft_id)
    draft["specifics"] = {k.strip(): v.strip() for k, v in payload.specifics.items() if k.strip() and v.strip()}
    if payload.variations:
        # The variation attribute travels in Variations, not again as an item specific.
        draft["specifics"] = {k: v for k, v in draft["specifics"].items()
                              if k.lower() != payload.variation_name.lower()}
        base = payload.sku or f"ND{str(payload.draft_id).replace('-', '')[:8].upper()}"
        used = {v.sku.lower() for v in payload.variations if v.sku}
        for row in draft["variations"]:
            if not row["sku"]:
                row["sku"] = _variation_sku(base, row["value"])
                while row["sku"].lower() in used:  # two values that slug alike (Weiß / Weiss)
                    row["sku"] = f"{row['sku'][:47]}-2"
                used.add(row["sku"].lower())
        # eBay's listing-level price/quantity are the lowest price and the total.
        draft["price"] = min(v.price for v in payload.variations)
        draft["quantity"] = sum(v.quantity for v in payload.variations)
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
    language: Language = "de"
    market: Market = "DE"
    style: PictureStyle = "white"
    color: str = Field(listing_pictures.DEFAULT_COLOR, pattern=COLOR)


@router.post("/from-supplier")
def from_supplier(payload: SupplierIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Drafts title, description, item specifics, pictures and categories from a supplier's page.

    Nothing is listed: the answer only fills the form."""
    account = _account(db, current_user.tenant_id, payload.account_id)
    try:
        source = supplier_listing_service.read_page(payload.url.strip())
    except supplier_listing_service.SupplierPageError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return _from_source(source, account, payload.style, payload.color, payload.language, payload.market, current_user, db)


@router.post("/from-saved-page")
def from_saved_page(account_id: uuid.UUID = Form(...), url: str = Form("", max_length=2000), language: Language = Form("de"),
                    market: Market = Form("DE"), style: PictureStyle = Form("white"),
                    color: str = Form(listing_pictures.DEFAULT_COLOR, pattern=COLOR), file: UploadFile = File(...),
                    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The same from a page the seller saved in their own browser, for shops that show programs a robot check."""
    account = _account(db, current_user.tenant_id, account_id)
    try:
        source = supplier_listing_service.read_saved_page(file.file, url)
    except supplier_listing_service.SupplierPageError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return _from_source(source, account, style, color, language, market, current_user, db)


def _from_source(source: dict, account: EbayAccount, style: str, color: str, language: str, market: str,
                 user: User, db: Session) -> dict:
    pictures, for_ai, warnings, for_browser = supplier_listing_service.prepare_pictures(
        user.tenant_id, source["pictures"], account.environment, _token(account, db), style, color,
        source.get("source_url", ""), source.get("picture_alternatives"))
    if not pictures and not for_browser:
        raise HTTPException(status_code=422,
                            detail="Keines der Bilder konnte übernommen werden. " + " ".join(warnings))
    # Pictures the shop would not give this server go back as addresses: the seller's
    # own browser fetches them and uploads them to /pictures/browser, in the same click.
    return {**_written(source, language, market, for_ai, warnings), "pictures": pictures,
            "browser_pictures": for_browser,
            "picture_urls": [p["url"] for p in pictures], "supplier_title": source["title"],
            # for the cost fields and the choice of the variant, never part of the listing itself
            "source": {k: source.get(k, v) for k, v in page_details.SOURCE.items()}}


def _written(source: dict, language: str, market: str, for_ai: list[bytes], warnings: list[str]) -> dict:
    """Title, description, item specifics and categories for the form; without AI a frame to complete."""
    try:
        written = supplier_listing_service.write_listing(source, language, for_ai)
    except ValueError as exc:
        written = supplier_listing_service.basic_listing(source, language)
        warnings.insert(0, f"{exc} Es wurde ein deutscher Entwurf aus den Seitendaten erstellt; bitte die markierten Angaben prüfen.")
    if "lightning" in f"{source['title']} {source['text']}".lower():
        warnings.append("Auf der Seite steht „Lightning“, ein geschützter Name von Apple. Im Angebot steht dafür „8-Pin“.")
    written = supplier_listing_service.enrich_listing(written, source, language)
    title_words = " ".join(written["title"].split()[:4])
    categories, problem = supplier_listing_service.suggest_categories(
        [written.pop("category_query"), written["specifics"].get("Produktart", ""), title_words,
         " ".join(source["title"].split()[:4])], market,
        context=f"{written['title']} {written['specifics'].get('Produktart', '')} {source['title']}")
    if not categories:
        warnings.append(f"Keine Kategorie vorgeschlagen ({problem}): bitte die Kategorie-Nummer selbst eintragen.")
    if categories:
        # eBay's required/recommended aspects for the suggested category are
        # filled from the documented source data under eBay's exact names
        # before the result is shown; a required aspect that still cannot be
        # derived goes through one AI self-repair round, and only what remains
        # unproven is named as missing — never invented.
        try:
            aspects = supplier_listing_service.category_aspects(categories[0]["id"], market)
            written = supplier_listing_service.repair_for_required_aspects(
                written, source, language, for_ai, aspects)
            written.pop("category_query", None)
            have = {k.lower() for k in written["specifics"]}
            inapplicable = supplier_listing_service.inapplicable_aspects(written, source)
            for aspect in aspects:
                if (aspect["required"] or aspect["recommended"]) and aspect["name"].lower() not in have \
                        and aspect["name"].lower() not in inapplicable:
                    written["missing"].append(
                        f"Artikelmerkmal „{aspect['name']}“"
                        + (" (von eBay gefordert)" if aspect["required"] else " (von eBay empfohlen)"))
        except Exception:
            pass  # aspects are a completeness check, never a reason to lose the draft
    written["missing"] = list(dict.fromkeys(written.get("missing") or []))[:15]
    if written["missing"]:
        warnings.append("Bitte vor dem Einstellen ergänzen: " + "; ".join(written["missing"]))
    return {**written, "categories": categories, "warnings": warnings}


def _token(account: EbayAccount, db: Session) -> str:
    try:
        return ebay_oauth_service.get_valid_access_token(account, db)
    except (ValueError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail=f"eBay-Anmeldung fehlgeschlagen: {exc}")


def _finished(tenant_id, data: bytes, style: str, color: str, account: EbayAccount, db: Session, source=None) -> dict:
    token = _token(account, db)
    try:
        return listing_pictures.finish(tenant_id, data, style, color, account.environment, token, source)
    except (ValueError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=422, detail=f"Das Bild konnte nicht übernommen werden ({exc}). "
                            "Möglich sind JPG, PNG, WEBP und GIF.")


@router.post("/pictures")
def add_picture(account_id: uuid.UUID = Form(...), style: PictureStyle = Form("white"),
                color: str = Form(listing_pictures.DEFAULT_COLOR, pattern=COLOR), file: UploadFile = File(...),
                current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """One photo from the seller's device, finished in the chosen look and hosted by eBay. Lists nothing."""
    account = _account(db, current_user.tenant_id, account_id)
    data = file.file.read(listing_pictures.MAX_UPLOAD_BYTES + 1)
    if len(data) > listing_pictures.MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Das Bild ist zu groß (höchstens 15 MB).")
    return _finished(current_user.tenant_id, data, style, color, account, db)


@router.post("/pictures/browser")
def add_browser_pictures(account_id: uuid.UUID = Form(...), style: PictureStyle = Form("white"),
                         color: str = Form(listing_pictures.DEFAULT_COLOR, pattern=COLOR),
                         numbers: str = Form("", max_length=100), files: list[UploadFile] = File(...),
                         current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Pictures the seller's browser fetched from the supplier's page, because the shop
    would not give them to this server. Checked and finished like the seller's own
    photos; nothing is trusted just because the browser sent it. Lists nothing."""
    account = _account(db, current_user.tenant_id, account_id)
    if len(files) > supplier_listing_service.MAX_PICTURES:
        raise HTTPException(status_code=422,
                            detail=f"Höchstens {supplier_listing_service.MAX_PICTURES} Bilder auf einmal.")
    wanted = [int(n) for n in numbers.split(",") if n.strip().isdigit()]
    pictures, warnings = [], []
    for index, file in enumerate(files):
        number = wanted[index] if index < len(wanted) else index + 1
        data = file.file.read(supplier_listing_service.MAX_IMAGE_BYTES + 1)
        if len(data) > supplier_listing_service.MAX_IMAGE_BYTES:
            warnings.append(f"Bild {number} wurde übersprungen (größer als 8 MB).")
            continue
        if not supplier_listing_service.is_picture(data):
            warnings.append(f"Bild {number} wurde übersprungen (kein Bild).")
            continue
        try:
            done = _finished(current_user.tenant_id, data, style, color, account, db)
        except HTTPException as exc:
            warnings.append(f"Bild {number} wurde übersprungen ({exc.detail})")
            continue
        pictures.append({"number": number, "url": done["url"], "source": done["source"]})
        if done.get("warning"):
            warnings.append(f"Bild {number}: {done['warning']}")
    return {"pictures": pictures, "warnings": warnings}


class RestyleIn(BaseModel):
    account_id: uuid.UUID
    # The stored original if there is one, else the address of the picture itself.
    url: str = Field(..., min_length=10, max_length=500, pattern=r"^https://")
    style: PictureStyle
    color: str = Field(listing_pictures.DEFAULT_COLOR, pattern=COLOR)


@router.get("/pictures/listing/{picture_id}.jpg")
@router.get("/pictures/listing/{picture_id}.png")
def serve_picture(picture_id: uuid.UUID):
    """A finished picture eBay would not host, served by NettoDesk itself.

    The id is unguessable and the picture is meant for the public listing, so
    no sign-in: eBay fetches this address when the listing is published."""
    found = listing_pictures.serve(picture_id)
    if not found:
        raise HTTPException(status_code=404, detail="Bild nicht gefunden.")
    data, content_type = found
    return Response(content=data, media_type=content_type,
                    headers={"Cache-Control": "public, max-age=86400"})


def _source_bytes(tenant_id, url: str) -> bytes:
    """The original behind a source address of this account."""
    if listing_pictures.own_picture(url):
        data = listing_pictures.load(tenant_id, url)
        if data is None:
            raise HTTPException(status_code=422, detail="Diese Bilder gehören nicht zu deinem Konto.")
        return data
    return supplier_listing_service.picture_bytes(url)


@router.post("/pictures/restyle")
def restyle_picture(payload: RestyleIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The same picture in another look, always made from the original."""
    account = _account(db, current_user.tenant_id, payload.account_id)
    try:
        data = _source_bytes(current_user.tenant_id, payload.url)
    except (ValueError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=422, detail=f"Das Bild konnte nicht geladen werden ({exc}).")
    source = payload.url if listing_pictures.is_source(current_user.tenant_id, payload.url) else None
    return _finished(current_user.tenant_id, data, payload.style, payload.color, account, db, source)


class OwnMaterialIn(BaseModel):
    account_id: uuid.UUID
    text: str = Field("", max_length=8000)
    sources: list[str] = Field(default_factory=list, max_length=12)
    language: Language = "de"
    market: Market = "DE"


@router.post("/from-photos")
def from_photos(payload: OwnMaterialIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Drafts the texts from the seller's uploaded photos and pasted text, for shops that cannot be read."""
    _account(db, current_user.tenant_id, payload.account_id)
    text = payload.text.strip()
    if any(not listing_pictures.is_source(current_user.tenant_id, url) for url in payload.sources):
        raise HTTPException(status_code=422, detail="Diese Bilder gehören nicht zu deinem Konto.")
    if not text and not payload.sources:
        raise HTTPException(status_code=422, detail="Bitte zuerst Fotos hochladen oder den Text des Produkts einfügen.")
    warnings, for_ai = [], []
    for url in payload.sources[:supplier_listing_service.AI_PICTURES]:
        try:
            for_ai.append(supplier_listing_service.square_picture(_source_bytes(current_user.tenant_id, url)))
        except (ValueError, httpx.HTTPError) as exc:
            warnings.append(f"Ein Bild konnte die KI nicht ansehen ({exc}).")
    title = next((line.strip() for line in text.splitlines() if line.strip()), "")[:300]
    return _written({"title": title, "text": text[:4000]}, payload.language, payload.market, for_ai, warnings)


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
        # One NettoDesk product per variation SKU: order lines carry that SKU,
        # so a sale takes stock from the colour that was actually bought.
        rows = draft["variations"] or [{"sku": draft["sku"] or result["item_id"], "value": "",
                                        "price": payload.price, "quantity": payload.quantity,
                                        "picture_url": draft["picture_urls"][0]}]
        stock_listing_service.seen_in_shop(db, current_user.tenant_id,
                                           [(r["sku"], r["picture_url"], r["price"]) for r in rows])
        db.commit()
        for row in rows:
            product = db.query(Product).filter(Product.tenant_id == current_user.tenant_id,
                                               Product.sku == row["sku"]).first()
            if not product:
                title = draft["title"] + (f" – {draft['variation_name']}: {row['value']}" if row["value"] else "")
                product = Product(tenant_id=current_user.tenant_id, sku=row["sku"], title=title[:500],
                                  selling_price=row["price"], stock_quantity=row["quantity"],
                                  image_url=row["picture_url"])
                db.add(product)
            elif draft["variations"]:
                # This listing is the stock truth for its variations from now on.
                product.stock_quantity = row["quantity"]
                product.selling_price = row["price"]
                product.image_url = row["picture_url"]
            product.ebay_item_id = result["item_id"]
            product.ebay_ended_at = None
            # Full local copy BEFORE the draft is gone: ending this listing
            # later must not lose description/pictures/specifics.
            listing_snapshot_service.store(
                product, listing_snapshot_service.from_draft(draft, result["item_id"]))
            for name, value in payload.product.model_dump(exclude_none=True).items():
                setattr(product, name, value)  # only what the seller filled in; the rest stays as it was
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
