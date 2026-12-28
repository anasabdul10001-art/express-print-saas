import math
import uuid
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.core.rate_limit import limiter
from app.models.order import Order, OrderItem
from app.models.product import Product
from app.models.purchase import PurchaseLine
from app.models.replacement import ReplacementShipment, ReplacementShipmentItem
from app.models.stock_movement import StockMovement
from app.models.supplier_item import SupplierItem
from app.models.user import User
from app.models.ebay_account import EbayAccount
from app.services import (ebay_listing_service, ebay_quantity_push, listing_group_service,
                          page_details, sku_number_service, supplier_listing_service)
from app.services.ebay_csv_import import CsvImportError, parse_active_listings_csv
from app.schemas.product import ProductCreate, ProductOut, ProductUpdate, RestockCreate, StockMovementOut

router = APIRouter(prefix="/products", tags=["products"])


def _with_profit(product: Product) -> ProductOut:
    """
    Computes profit_per_unit and margin_percent server-side so the frontend
    never has to (and can never show a number that disagrees with the
    backend). Margin = profit / selling_price - NOT profit / cost
    (that's markup, a different number - see project notes).
    """
    out = ProductOut.model_validate(product)
    if product.selling_price is not None and product.unit_cost is not None:
        profit = product.selling_price - product.unit_cost
        out.profit_per_unit = profit
        if product.selling_price != 0:
            out.margin_percent = (profit / product.selling_price * 100).quantize(Decimal("0.01"))
    return out


MAX_IMPORT_BYTES = 2 * 1024 * 1024


class BulkPriceIn(BaseModel):
    product_ids: list[str] | None = None  # None = all active products
    mode: Literal["percent", "amount"]
    value: Decimal = Field(..., description="Negative lowers the price, positive raises it")
    round_to_99: bool = False
    dry_run: bool = True


def _new_price(old: Decimal, mode: str, value: Decimal, round_to_99: bool) -> Decimal:
    new = old * (1 + value / 100) if mode == "percent" else old + value
    if round_to_99:
        new = Decimal(math.floor(new + Decimal("0.5"))) - Decimal("0.01")
    new = max(new, Decimal("0.01"))
    return new.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@router.post("/bulk-price")
def bulk_price(
    payload: BulkPriceIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Raises/lowers the selling price of many products at once. Only changes
    the price in NettoDesk - nothing is sent to eBay. dry_run=True only previews."""
    if payload.value == 0:
        raise HTTPException(status_code=400, detail="Der Wert darf nicht 0 sein.")
    query = db.query(Product).filter(Product.tenant_id == current_user.tenant_id, Product.active.is_(True))
    if payload.product_ids is not None:
        if not payload.product_ids:
            raise HTTPException(status_code=400, detail="Keine Produkte ausgewählt.")
        query = query.filter(Product.id.in_(payload.product_ids))
    # A duplicate parent row of a variation listing is not a product of its
    # own: its price is the listing's, the variations carry theirs.
    parents = listing_group_service.duplicate_parent_ids(
        db.query(Product).filter(Product.tenant_id == current_user.tenant_id).all())
    changes, skipped = [], 0
    for product in query.all():
        if product.id in parents:
            skipped += 1
            continue
        if product.selling_price is None:
            skipped += 1
            continue
        new = _new_price(Decimal(product.selling_price), payload.mode, payload.value, payload.round_to_99)
        changes.append({"id": str(product.id), "sku": product.sku, "title": product.title,
                        "old_price": str(product.selling_price), "new_price": str(new)})
        if not payload.dry_run:
            product.selling_price = new
    if not payload.dry_run:
        db.commit()
    return {"applied": not payload.dry_run, "changed": len(changes), "skipped_no_price": skipped, "items": changes}


class RenumberSkusIn(BaseModel):
    dry_run: bool = True


@router.post("/renumber-skus")
def renumber_skus(
    payload: RenumberSkusIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Short numbers (1, 2, 3, ...; the shelf place where one is entered)
    instead of the long eBay item number as SKU. dry_run=True only previews
    old -> new per product/variant. Applying sends each new number to the
    live eBay listing in the same operation; a number eBay refuses stays
    unchanged on both sides and is reported (see sku_number_service)."""
    if payload.dry_run:
        return {"applied": False, **sku_number_service.plan(db, current_user.tenant_id)}
    return sku_number_service.apply(db, current_user.tenant_id)


@router.post("/import-ebay-csv")
async def import_ebay_csv(
    file: UploadFile,
    dry_run: bool = Query(True, description="True = only report what would change, write nothing"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Imports the 'Active listings' CSV downloaded from eBay Seller Hub.
    Read-only towards eBay (the seller downloads the file himself). Matches
    existing products by SKU: updates title, selling price, stock and image,
    NEVER touches purchase_price/shelf/package data; creates the rest.
    Default is a dry run so the seller sees the result before anything is written.
    """
    content = await file.read()
    if len(content) > MAX_IMPORT_BYTES:
        raise HTTPException(status_code=413, detail="Datei zu groß (max. 2 MB).")
    try:
        parsed = parse_active_listings_csv(content)
    except CsvImportError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    existing = {
        p.sku: p
        for p in db.query(Product).filter(
            Product.tenant_id == current_user.tenant_id,
            Product.sku.in_([item["sku"] for item in parsed["products"]]),
        )
    }
    # A product NettoDesk already gave a short number is found by its eBay
    # item number, so the CSV row (SKU = item number) does not create it twice.
    by_item_id = {
        p.ebay_item_id: p
        for p in db.query(Product).filter(
            Product.tenant_id == current_user.tenant_id,
            Product.ebay_item_id.in_(
                [item["item_number"] for item in parsed["products"] if item.get("item_number")]),
        )
    }
    created = updated = unchanged = short_numbers = 0
    assigned: set[str] = set()
    for item in parsed["products"]:
        product = existing.get(item["sku"]) or by_item_id.get(item.get("item_number"))
        if product is None:
            created += 1
            # No own SKU in the file: a short number instead of the long
            # eBay item number. The CSV import stays read-only towards
            # eBay, so the number reaches eBay with the next
            # "Kurze SKU-Nummern vergeben" (which re-sends every number).
            sku = item["sku"]
            if item.get("sku_from_item_number"):
                sku = sku_number_service.next_number(db, current_user.tenant_id, assigned)
                assigned.add(sku)
                short_numbers += 1
            if not dry_run:
                stock = item["stock_quantity"] or 0
                product = Product(
                    tenant_id=current_user.tenant_id, sku=sku, title=item["title"],
                    selling_price=item["selling_price"], stock_quantity=stock,
                    image_url=item["image_url"], ebay_item_id=item.get("item_number"),
                )
                db.add(product)
                db.flush()
                if stock:
                    db.add(StockMovement(
                        tenant_id=current_user.tenant_id, product_id=product.id, quantity_change=stock,
                        reason="manual_correction", reference="ebay-csv-import",
                    ))
            continue

        changes = {}
        if product.title != item["title"]:
            changes["title"] = item["title"]
        if item["selling_price"] is not None and product.selling_price != item["selling_price"]:
            changes["selling_price"] = item["selling_price"]
        if item["image_url"] and product.image_url != item["image_url"]:
            changes["image_url"] = item["image_url"]
        if not product.active:
            changes["active"] = True
        new_stock = item["stock_quantity"]
        if product.unlisted:
            changes["unlisted"] = False
            new_stock = None
        if new_stock is not None and product.stock_quantity != new_stock:
            changes["stock_quantity"] = new_stock
        if not changes:
            unchanged += 1
            continue
        updated += 1
        if not dry_run:
            delta = changes.get("stock_quantity", product.stock_quantity) - product.stock_quantity
            for field, value in changes.items():
                setattr(product, field, value)
            if delta:
                db.add(StockMovement(
                    tenant_id=current_user.tenant_id, product_id=product.id, quantity_change=delta,
                    reason="manual_correction", reference="ebay-csv-import",
                ))
    if not dry_run:
        db.commit()

    return {
        "dry_run": dry_run,
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "skipped": parsed["skipped"],
        "short_numbers_assigned": short_numbers,
        "warnings": parsed["warnings"][:50],
    }


@router.get("", response_model=list[ProductOut])
def list_products(
    search: str | None = Query(None, description="Matches SKU or title"),
    active: bool | None = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = db.query(Product).filter(Product.tenant_id == current_user.tenant_id, Product.merged_into.is_(None))
    if active is not None:
        query = query.filter(Product.active == active)
    if search:
        like = f"%{search}%"
        # The item number finds the whole variation listing, not only a
        # parent row that may carry it as SKU.
        query = query.filter((Product.title.ilike(like)) | (Product.sku.ilike(like))
                             | (Product.ebay_item_id.ilike(like)))
    products = query.order_by(Product.created_at.desc()).all()
    # One variation listing, one listing: a duplicate parent row (SKU =
    # item number, stock = listing total) next to the variation products
    # is left out, so counts and stock are never doubled. The row stays
    # in the database with its orders; the import merges it away.
    products = listing_group_service.without_duplicate_parents(products)
    sold = dict(
        db.query(OrderItem.product_id, func.sum(OrderItem.quantity))
        .join(Order, Order.id == OrderItem.order_id)
        .filter(Order.tenant_id == current_user.tenant_id, Order.status != "canceled", OrderItem.product_id.isnot(None))
        .group_by(OrderItem.product_id)
        .all()
    )
    replaced = {
        product_id: (int(quantity or 0), cost or Decimal("0"))
        for product_id, quantity, cost in (
            db.query(
                ReplacementShipmentItem.product_id,
                func.sum(ReplacementShipmentItem.quantity),
                func.sum(ReplacementShipmentItem.quantity * ReplacementShipmentItem.unit_cost),
            )
            .join(ReplacementShipment, ReplacementShipment.id == ReplacementShipmentItem.replacement_id)
            .filter(ReplacementShipment.tenant_id == current_user.tenant_id,
                    ReplacementShipmentItem.product_id.isnot(None))
            .group_by(ReplacementShipmentItem.product_id)
            .all()
        )
    }
    out = []
    for p in products:
        item = _with_profit(p)
        item.sold_quantity = int(sold.get(p.id) or 0)
        item.replacement_quantity, item.replacement_cost = replaced.get(p.id, (0, Decimal("0")))
        out.append(item)
    return out


@router.post("", response_model=ProductOut, status_code=201)
def create_product(
    payload: ProductCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    data = payload.model_dump()
    data["sku"] = (data.get("sku") or "").strip() or sku_number_service.next_number(
        db, current_user.tenant_id)
    duplicate = (
        db.query(Product)
        .filter(Product.tenant_id == current_user.tenant_id, Product.sku == data["sku"])
        .first()
    )
    if duplicate:
        raise HTTPException(status_code=409, detail=f"SKU '{data['sku']}' existiert bereits.")

    product = Product(tenant_id=current_user.tenant_id, **data)
    db.add(product)
    db.commit()
    db.refresh(product)
    return _with_profit(product)


class FromLinkIn(BaseModel):
    url: str = Field(..., min_length=5, max_length=2000)


def _source_for_form(read, *args) -> dict:
    try:
        source = read(*args)
    except supplier_listing_service.SupplierPageError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {k: source[k] for k in ("title", "pictures", "description", "specifics", *page_details.SOURCE)}


@router.post("/from-link")
@limiter.limit("20/minute")
def product_from_link(request: Request, payload: FromLinkIn, current_user: User = Depends(get_current_user)):
    """What the page behind a link says about its product, to fill the add-product form. Saves nothing."""
    return _source_for_form(supplier_listing_service.read_page, payload.url.strip())


@router.post("/from-saved-page")
@limiter.limit("20/minute")
def product_from_saved_page(request: Request, url: str = Form("", max_length=2000), file: UploadFile = File(...),
                            current_user: User = Depends(get_current_user)):
    """The same from a page saved in the seller's own browser. Keeps neither the file nor its content."""
    return _source_for_form(supplier_listing_service.read_saved_page, file.file, url)


COST_FIELDS = ("purchase_price", "supplier_shipping_cost", "packaging_cost")


class LinkIn(BaseModel):
    """Joins stock goods with the product that came from the listing."""
    listing_product_id: uuid.UUID
    # How many pieces there really are. Asked, never added up: the listing may already count them.
    stock_quantity: int = Field(..., ge=0, le=1000000)
    cost_from: Literal["stock", "listing"] | None = None


@router.post("/{product_id}/link", response_model=ProductOut)
def link_stock_to_listing(
    product_id: uuid.UUID,
    payload: LinkIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """One product remains: the listing's (SKU, title, picture, orders). It takes over the
    cost, the purchases, the supplier links and the history of the stock goods."""
    def own(pid):
        return (db.query(Product).filter(Product.id == pid, Product.tenant_id == current_user.tenant_id,
                                         Product.merged_into.is_(None)).with_for_update().first())

    stock, listing = own(product_id), own(payload.listing_product_id)
    if not stock or not listing:
        raise HTTPException(status_code=404, detail="Produkt nicht gefunden")
    if stock.id == listing.id or not stock.unlisted or not stock.active:
        raise HTTPException(status_code=400, detail="Verknüpfen geht nur von Lagerware, die noch nicht angeboten wird.")
    if listing.unlisted or not listing.active:
        raise HTTPException(status_code=400, detail="Bitte ein aktives, angebotenes Produkt wählen.")

    both_known = stock.unit_cost is not None and listing.unit_cost is not None
    differ = both_known and any((getattr(stock, f) or 0) != (getattr(listing, f) or 0) for f in COST_FIELDS)
    if differ and payload.cost_from is None:
        raise HTTPException(status_code=422, detail="Beide Produkte haben unterschiedliche Kosten. "
                            "Bitte wählen, welche gelten.")
    if stock.unit_cost is not None and (listing.unit_cost is None or payload.cost_from == "stock"):
        for field in COST_FIELDS:
            setattr(listing, field, getattr(stock, field))

    for model in (PurchaseLine, SupplierItem, StockMovement, OrderItem, ReplacementShipmentItem):
        db.query(model).filter(model.product_id == stock.id).update(
            {model.product_id: listing.id}, synchronize_session=False)
    change = payload.stock_quantity - listing.stock_quantity
    if change:
        db.add(StockMovement(tenant_id=current_user.tenant_id, product_id=listing.id, quantity_change=change,
                             reason="manual_correction", reference=f"Verknüpft mit Lagerware {stock.sku}"[:255]))
    listing.stock_quantity = payload.stock_quantity
    for field in ("shelf_location", "image_url", "acquired_on"):
        if not getattr(listing, field):
            setattr(listing, field, getattr(stock, field))
    # as when a cost is typed in by hand: fill only sales that have no cost yet
    if listing.unit_cost is not None:
        db.query(OrderItem).filter(OrderItem.product_id == listing.id, OrderItem.purchase_price.is_(None)
                                   ).update({OrderItem.purchase_price: listing.unit_cost}, synchronize_session=False)
    stock.merged_into, stock.active, stock.unlisted, stock.stock_quantity = listing.id, False, False, 0
    db.commit()
    sent = ebay_quantity_push.send(db, current_user.tenant_id,
                                   [ebay_quantity_push.set_to(listing.id, payload.stock_quantity)])
    db.refresh(listing)
    out = _with_profit(listing)
    out.ebay_quantity_results = sent
    return out


@router.get("/{product_id}", response_model=ProductOut)
def get_product(
    product_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    product = (
        db.query(Product)
        .filter(Product.id == product_id, Product.tenant_id == current_user.tenant_id)
        .first()
    )
    if not product:
        raise HTTPException(status_code=404, detail="Produkt nicht gefunden")
    return _with_profit(product)


@router.patch("/{product_id}", response_model=ProductOut)
def update_product(
    product_id: str,
    payload: ProductUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    product = (
        db.query(Product)
        .filter(Product.id == product_id, Product.tenant_id == current_user.tenant_id)
        .first()
    )
    if not product:
        raise HTTPException(status_code=404, detail="Produkt nicht gefunden")

    update_data = payload.model_dump(exclude_unset=True)
    stock_seen = update_data.pop("stock_seen", None)
    quantity_to_send = None
    if stock_seen is not None and update_data.get("stock_quantity") is not None:
        if update_data["stock_quantity"] == stock_seen:
            update_data.pop("stock_quantity")
        elif update_data["stock_quantity"] < 0:
            raise HTTPException(status_code=400, detail="Die Menge darf nicht negativ sein.")
        else:
            quantity_to_send = update_data["stock_quantity"]
    if update_data.get("unlisted") is None:
        update_data.pop("unlisted", None)

    new_sku = update_data.get("sku")
    if new_sku and new_sku != product.sku:
        duplicate = (
            db.query(Product)
            .filter(
                Product.tenant_id == current_user.tenant_id,
                Product.sku == new_sku,
                Product.id != product.id,
            )
            .first()
        )
        if duplicate:
            raise HTTPException(status_code=409, detail=f"SKU '{new_sku}' existiert bereits.")

    # A renamed SKU must reach the live eBay listing in the same save, else the
    # next order line carries the old SKU and no longer matches this product
    # (wrong colour's stock). eBay first: if it refuses, nothing is saved here
    # either, so the two sides never silently disagree.
    sku_result = None
    if new_sku and new_sku != product.sku and product.ebay_item_id and product.ebay_ended_at is None:
        accounts = db.query(EbayAccount).filter(
            EbayAccount.tenant_id == current_user.tenant_id,
            EbayAccount.status == "CONNECTED").all()
        if not accounts:
            raise HTTPException(status_code=502, detail=(
                "SKU wurde nicht gespeichert: kein verbundenes eBay-Konto, um die neue SKU "
                "ans laufende Angebot zu senden."))
        errors = []
        for account in accounts:
            try:
                error = ebay_listing_service.revise_sku(
                    account, db, product.ebay_item_id, product.sku, new_sku)
            except Exception as exc:  # token/network/eBay refusal text
                db.rollback()
                error = str(exc)[:300]
            if error is None:
                errors = []
                break
            errors.append(error)
        if errors:
            raise HTTPException(status_code=502, detail=(
                f"SKU wurde nicht gespeichert, eBay hat die Änderung abgelehnt: {errors[0]}"))
        sku_result = {"status": "ok", "item_id": product.ebay_item_id,
                      "old_sku": product.sku, "new_sku": new_sku}

    for field, value in update_data.items():
        setattr(product, field, value)

    # Orders imported before the cost was known have no cost snapshot, so
    # their profit was blank. Fill those (only those) now; costs already
    # snapshotted on past orders are never rewritten by a plain cost edit.
    # Correcting a wrong snapshot is the explicit apply-cost action below.
    if product.unit_cost is not None:
        db.query(OrderItem).filter(
            OrderItem.product_id == product.id, OrderItem.purchase_price.is_(None)
        ).update({OrderItem.purchase_price: product.unit_cost}, synchronize_session=False)

    db.commit()
    sent = None
    if quantity_to_send is not None:
        sent = ebay_quantity_push.send(db, current_user.tenant_id,
                                       [ebay_quantity_push.set_to(product.id, quantity_to_send)])
    db.refresh(product)
    out = _with_profit(product)
    out.ebay_quantity_results = sent
    out.ebay_sku_result = sku_result
    return out


@router.post("/{product_id}/apply-cost-to-past-orders")
def apply_cost_to_past_orders(
    product_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Rewrite this product's cost snapshot on every past order line (and
    replacement line) to the product's current unit cost.

    A plain cost edit never touches past orders, so profit history keeps
    the cost that was true when each piece sold. This is the deliberate
    correction for a snapshot that was simply wrong: the seller confirms
    it in the UI, and only this product's lines change."""
    product = (
        db.query(Product)
        .filter(Product.id == product_id, Product.tenant_id == current_user.tenant_id)
        .first()
    )
    if not product:
        raise HTTPException(status_code=404, detail="Produkt nicht gefunden")
    if product.unit_cost is None:
        raise HTTPException(
            status_code=400,
            detail="Für dieses Produkt ist kein Einkaufspreis eingetragen. "
                   "Bitte zuerst den Einkaufspreis speichern.",
        )
    order_items = (
        db.query(OrderItem)
        .filter(OrderItem.product_id == product.id)
        .update({OrderItem.purchase_price: product.unit_cost}, synchronize_session=False)
    )
    replacement_items = (
        db.query(ReplacementShipmentItem)
        .filter(ReplacementShipmentItem.product_id == product.id)
        .update({ReplacementShipmentItem.unit_cost: product.unit_cost}, synchronize_session=False)
    )
    db.commit()
    return {
        "unit_cost": str(product.unit_cost),
        "order_items_updated": order_items,
        "replacement_items_updated": replacement_items,
    }


@router.delete("/{product_id}", status_code=204)
def deactivate_product(
    product_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Soft delete: sets active=False rather than removing the row. Order
    items can reference a product's id (see models/order.py), so a hard
    delete would either fail on the foreign key or silently orphan order
    history - neither is acceptable. A deactivated product simply stops
    showing up by default and can't be picked for new orders.
    """
    product = (
        db.query(Product)
        .filter(Product.id == product_id, Product.tenant_id == current_user.tenant_id)
        .first()
    )
    if not product:
        raise HTTPException(status_code=404, detail="Produkt nicht gefunden")

    product.active = False
    db.commit()


@router.post("/{product_id}/restock", response_model=ProductOut)
def restock_product(
    product_id: str,
    payload: RestockCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Adds stock via a dedicated endpoint (not a plain PATCH to stock_quantity)
    so every increase is always logged as a StockMovement with reason
    "restock" - a PATCH would silently overwrite the number with no record
    of why it changed.
    """
    product = (
        db.query(Product)
        .filter(Product.id == product_id, Product.tenant_id == current_user.tenant_id)
        .first()
    )
    if not product:
        raise HTTPException(status_code=404, detail="Produkt nicht gefunden")

    product.stock_quantity += payload.quantity
    db.add(StockMovement(
        tenant_id=current_user.tenant_id,
        product_id=product.id,
        quantity_change=payload.quantity,
        reason="restock",
        reference=None,
    ))
    db.commit()
    sent = ebay_quantity_push.send(db, current_user.tenant_id,
                                   [ebay_quantity_push.add(product.id, payload.quantity)])
    db.refresh(product)
    out = _with_profit(product)
    out.ebay_quantity_results = sent
    return out


@router.get("/{product_id}/movements", response_model=list[StockMovementOut])
def list_stock_movements(
    product_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Full movement history for one product, newest first."""
    product = (
        db.query(Product)
        .filter(Product.id == product_id, Product.tenant_id == current_user.tenant_id)
        .first()
    )
    if not product:
        raise HTTPException(status_code=404, detail="Produkt nicht gefunden")

    movements = (
        db.query(StockMovement)
        .filter(StockMovement.product_id == product_id, StockMovement.tenant_id == current_user.tenant_id)
        .order_by(StockMovement.created_at.desc())
        .all()
    )
    return movements
