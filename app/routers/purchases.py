"""Supplier invoices: preview the new average costs, book, download, take back."""

import json
import uuid
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field, ValidationError, model_validator
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.errors import readable
from app.core.deps import get_current_user, get_db
from app.core.rate_limit import limiter
from app.models.product import Product
from app.models.purchase import Purchase, PurchaseLine
from app.models.stock_movement import StockMovement
from app.models.supplier_item import SupplierItem
from app.models.user import User
from app.services import (document_files, ebay_quantity_push, fx_service, invoice_ai_service, purchase_service,
                          supplier_item_service)

router = APIRouter(prefix="/purchases", tags=["purchases"])

MAX_FILE_BYTES = document_files.MAX_FILE_BYTES
ZERO = Decimal("0")


class LineIn(BaseModel):
    product_id: uuid.UUID
    quantity: int = Field(..., ge=1, le=100000)
    # Goods price of the whole line (without shipping), in the invoice currency.
    line_total: Decimal = Field(..., ge=0, le=1000000, decimal_places=2)


class SupplierItemIn(BaseModel):
    """What this invoice calls one of the products, to recognise it next time."""
    name: str = Field("", max_length=500)
    code: str = Field("", max_length=100)
    product_id: uuid.UUID
    units_per_pack: int = Field(1, ge=1, le=10000)


class MatchItemIn(BaseModel):
    name: str = Field("", max_length=500)
    code: str = Field("", max_length=100)


class MatchIn(BaseModel):
    supplier: str = Field("", max_length=255)
    items: list[MatchItemIn] = Field(..., min_length=1, max_length=100)


class PurchaseIn(BaseModel):
    supplier: str = Field(..., min_length=1, max_length=255)
    invoice_number: str = Field("", max_length=100)
    invoice_date: date
    paid_date: date | None = None
    extra_costs: Decimal = Field(ZERO, ge=0, le=1000000, decimal_places=2)
    add_to_stock: bool = True
    # Not arrived yet: only the invoice is saved; /arrive books the goods later.
    in_transit: bool = False
    # With "USD", lines, extra costs and expected_total are in dollars, and exactly one of the
    # two says what that is in euros: the euros really paid, or the day of the ECB rate.
    currency: Literal["EUR", "USD"] = "EUR"
    eur_total: Decimal | None = Field(None, gt=0, le=1000000, decimal_places=2)
    rate_date: date | None = None
    # The grand total on the invoice, if the seller types it in: it must match the lines.
    expected_total: Decimal | None = Field(None, ge=0, decimal_places=2)
    lines: list[LineIn] = Field(..., min_length=1, max_length=100)
    supplier_items: list[SupplierItemIn] = Field(default_factory=list, max_length=300)

    @model_validator(mode="after")
    def checks(self):
        if len({line.product_id for line in self.lines}) != len(self.lines):
            raise ValueError("Jedes Produkt darf nur in einer Zeile stehen.")
        if {item.product_id for item in self.supplier_items} - {line.product_id for line in self.lines}:
            raise ValueError("Eine Zuordnung gehört zu keinem Produkt dieser Rechnung.")
        total = sum((line.line_total for line in self.lines), ZERO) + self.extra_costs
        if self.expected_total is not None and self.expected_total != total:
            sign = "$" if self.currency == "USD" else "€"
            raise ValueError(f"Die Zeilen und Nebenkosten ergeben {total} {sign}, "
                             f"auf der Rechnung steht {self.expected_total} {sign}.")
        if self.currency == "USD":
            if (self.eur_total is None) == (self.rate_date is None):
                raise ValueError("Bitte entweder den Euro-Betrag aus der Rechnung oder das Datum für den EZB-Kurs angeben.")
            if total <= 0:
                raise ValueError("Der Dollar-Betrag der Rechnung muss größer als 0 sein.")
            if self.eur_total is not None and not (
                    fx_service.PLAUSIBLE[0] <= total / self.eur_total <= fx_service.PLAUSIBLE[1]):
                raise ValueError(f"{total} $ und {self.eur_total} € passen nicht zusammen. Bitte beide Beträge prüfen "
                                 "(der Euro-Betrag ist das, was für die ganze Rechnung bezahlt wurde).")
        return self


class ArrivalLineIn(BaseModel):
    line_id: uuid.UUID
    quantity: int = Field(..., ge=1, le=100000)  # the pieces that really came


class ArrivalIn(BaseModel):
    arrived_on: date
    costs: Decimal = Field(ZERO, ge=0, le=1000000, decimal_places=2)  # EUR, paid on that day
    add_to_stock: bool = True
    lines: list[ArrivalLineIn] = Field(..., min_length=1, max_length=100)


def _in_euro(data: PurchaseIn) -> tuple[PurchaseIn, dict]:
    """The invoice with all amounts in euros, and how they were converted (empty for euro invoices)."""
    if data.currency == "EUR":
        return data, {}
    amounts = [line.line_total for line in data.lines] + [data.extra_costs]
    original = sum(amounts, ZERO)
    if data.eur_total is not None:
        target, rate, source, published = data.eur_total, original / data.eur_total, "invoice", None
    else:
        try:
            rate, published = fx_service.ecb_rate(data.rate_date)
        except fx_service.RateError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        target, source = (original / rate).quantize(fx_service.CENT, rounding=ROUND_HALF_UP), "ecb"
    parts = fx_service.split(amounts, target)
    lines = [line.model_copy(update={"line_total": part}) for line, part in zip(data.lines, parts)]
    converted = data.model_copy(update={"lines": lines, "extra_costs": parts[-1]})
    return converted, {
        "original_currency": data.currency, "original_total": original,
        "exchange_rate": rate.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP),
        "rate_source": source, "rate_date": published,
    }


def _fx_out(fx: dict) -> dict | None:
    if not fx.get("original_currency"):
        return None
    return {"currency": fx["original_currency"], "original_total": str(fx["original_total"]),
            "exchange_rate": str(fx["exchange_rate"]), "rate_source": fx["rate_source"],
            "rate_date": fx["rate_date"].isoformat() if fx["rate_date"] else None}


def _plan(db: Session, tenant_id, data: PurchaseIn, lock: bool) -> list[tuple]:
    """(product, line, computed values) per line. Changes nothing."""
    unit_extra = data.extra_costs / sum(line.quantity for line in data.lines)
    plan = []
    for line in data.lines:
        product = _product(db, tenant_id, line.product_id, lock)
        plan.append((product, line, _values(product, line.quantity, line.line_total, unit_extra, data.add_to_stock)))
    return plan


def _product(db: Session, tenant_id, product_id, lock: bool) -> Product:
    query = db.query(Product).filter(Product.id == product_id, Product.tenant_id == tenant_id)
    product = (query.with_for_update() if lock else query).first()
    if not product:
        raise HTTPException(status_code=404, detail="Produkt nicht gefunden.")
    return product


def _values(product: Product, quantity: int, line_total: Decimal, unit_extra: Decimal, add_to_stock: bool) -> dict:
    """What booking these pieces changes on the product."""
    before = purchase_service.old_pieces(product.stock_quantity, quantity, add_to_stock)
    # Shipping counts as 0 once the purchase price is known; with no known price there is nothing to average.
    old_shipping = None if product.purchase_price is None else (product.supplier_shipping_cost or ZERO)
    return {
        "stock_before": before,
        "old_purchase_price": product.purchase_price,
        "old_shipping_cost": product.supplier_shipping_cost,
        "new_purchase_price": purchase_service.average(before, product.purchase_price, quantity, line_total / quantity),
        "new_shipping_cost": purchase_service.average(before, old_shipping, quantity, unit_extra),
        "unit_extra": unit_extra.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
    }


def _apply(db: Session, purchase: Purchase, product: Product, quantity: int, values: dict, add_to_stock: bool):
    product.purchase_price = values["new_purchase_price"]
    product.supplier_shipping_cost = values["new_shipping_cost"]
    if add_to_stock:
        product.stock_quantity += quantity
        db.add(StockMovement(tenant_id=purchase.tenant_id, product_id=product.id, quantity_change=quantity,
                             reason="restock", reference=(purchase.invoice_number or purchase.supplier)[:255]))


def _arrive(db: Session, tenant_id, purchase_id, data: ArrivalIn) -> tuple:
    """Books goods that were in transit, without committing: (purchase, previews, eBay changes)."""
    purchase = _own(db, tenant_id, purchase_id)
    db.refresh(purchase, with_for_update=True)  # two clicks must not add the goods twice
    if purchase.cancelled_at is not None or not purchase.in_transit:
        raise HTTPException(status_code=409, detail="Dieser Einkauf ist nicht (mehr) unterwegs.")
    if data.arrived_on > date.today():
        raise HTTPException(status_code=400, detail="Das Ankunftsdatum liegt in der Zukunft.")
    if data.arrived_on < purchase.invoice_date:
        raise HTTPException(status_code=400, detail="Das Ankunftsdatum liegt vor dem Rechnungsdatum.")
    came = {line.line_id: line.quantity for line in data.lines}
    if len(came) != len(data.lines) or set(came) != {line.id for line in purchase.lines}:
        raise HTTPException(status_code=400, detail="Bitte für jede Position die angekommene Menge angeben.")
    # the whole invoice and what arriving cost, split over the pieces that really came
    unit_extra = (purchase.extra_costs + data.costs) / sum(came.values())
    previews, changes = [], []
    for line in purchase.lines:
        if line.product_id is None:
            raise HTTPException(status_code=409, detail=f"Das Produkt zu „{line.title}“ wurde gelöscht. "
                                "Bitte diesen Einkauf zurücknehmen und neu erfassen.")
        product = _product(db, tenant_id, line.product_id, lock=True)
        quantity = came[line.id]
        values = _values(product, quantity, line.line_total, unit_extra, data.add_to_stock)
        line.quantity = quantity
        for key, value in values.items():
            setattr(line, key, value)
        # applied line by line: after joining two products, two lines can name the same one
        _apply(db, purchase, product, quantity, values, data.add_to_stock)
        previews.append({
            "title": product.title, "ordered_quantity": line.ordered_quantity, "quantity": quantity,
            "stock_before": values["stock_before"],
            "old_purchase_price": _text(values["old_purchase_price"]),
            "old_shipping_cost": _text(values["old_shipping_cost"]),
            "new_purchase_price": str(values["new_purchase_price"]),
            "new_shipping_cost": str(values["new_shipping_cost"]),
        })
        if data.add_to_stock:
            changes.append(ebay_quantity_push.add(product.id, quantity))
    purchase.in_transit = False
    purchase.arrived_on = data.arrived_on
    purchase.arrival_costs = data.costs
    purchase.added_to_stock = data.add_to_stock
    return purchase, previews, changes


def _text(value):
    return None if value is None else str(value)


def _line_preview(product, line, v) -> dict:
    return {
        "product_id": str(product.id), "title": product.title, "quantity": line.quantity,
        "unit_price": str((line.line_total / line.quantity).quantize(Decimal("0.0001"))),
        "unit_extra": str(v["unit_extra"]), "stock_before": v["stock_before"],
        "old_purchase_price": _text(v["old_purchase_price"]), "old_shipping_cost": _text(v["old_shipping_cost"]),
        "new_purchase_price": str(v["new_purchase_price"]), "new_shipping_cost": str(v["new_shipping_cost"]),
    }


def _out(purchase: Purchase) -> dict:
    return {
        "id": str(purchase.id), "supplier": purchase.supplier, "invoice_number": purchase.invoice_number,
        "invoice_date": purchase.invoice_date.isoformat(),
        "paid_date": purchase.paid_date.isoformat() if purchase.paid_date else None,
        "extra_costs": str(purchase.extra_costs), "total": str(purchase.total),
        "added_to_stock": purchase.added_to_stock, "file_name": purchase.file_name,
        "in_transit": purchase.in_transit,
        "arrived_on": purchase.arrived_on.isoformat() if purchase.arrived_on else None,
        "arrival_costs": _text(purchase.arrival_costs),
        "cancelled": purchase.cancelled_at is not None,
        "fx": _fx_out({key: getattr(purchase, key) for key in
                       ("original_currency", "original_total", "exchange_rate", "rate_source", "rate_date")}),
        "lines": [{
            "id": str(l.id), "title": l.title, "quantity": l.quantity, "ordered_quantity": l.ordered_quantity,
            "line_total": str(l.line_total),
            "old_purchase_price": _text(l.old_purchase_price), "new_purchase_price": str(l.new_purchase_price),
            "new_shipping_cost": str(l.new_shipping_cost),
        } for l in purchase.lines],
    }


def _own(db: Session, tenant_id, purchase_id) -> Purchase:
    purchase = db.query(Purchase).filter(Purchase.id == purchase_id, Purchase.tenant_id == tenant_id).first()
    if not purchase:
        raise HTTPException(status_code=404, detail="Einkauf nicht gefunden.")
    return purchase


@router.get("/ai-status")
def ai_status(current_user: User = Depends(get_current_user)):
    return {"providers": [p["name"] for p in invoice_ai_service.providers()]}


@router.get("/exchange-rate")
@limiter.limit("30/minute")
def exchange_rate(request: Request, day: date, current_user: User = Depends(get_current_user)):
    try:
        rate, published = fx_service.ecb_rate(day)
    except fx_service.RateError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"usd_per_eur": str(rate), "rate_date": published.isoformat()}


@router.post("/read")
@limiter.limit("6/minute")
def read_with_ai(
    request: Request,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Suggests the form's content from the invoice file. Saves and changes nothing."""
    content = file.file.read(MAX_FILE_BYTES + 1)
    content_type = document_files.file_type(content)
    products = (db.query(Product.id, Product.title).filter(Product.tenant_id == current_user.tenant_id)
                .order_by(Product.title).limit(300).all())
    db.close()  # reading takes a while; no database connection is held during it
    try:
        result = invoice_ai_service.read_invoice(content, content_type, [p.title for p in products])
    except invoice_ai_service.InvoiceReadError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    for line in result["lines"]:
        number = line.pop("product_number")
        line["product_id"] = str(products[number - 1].id) if number else None
        line["line_total"] = str(line["line_total"])
    for key in ("extra_costs", "tax_amount", "total", "paid_eur"):
        result[key] = _text(result[key])
    return result


@router.post("/match")
def match_items(payload: MatchIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Which product each invoice item is: remembered, otherwise suggestions. Saves nothing."""
    return supplier_item_service.match(db, current_user.tenant_id, payload.supplier,
                                       [(item.name, item.code) for item in payload.items])


@router.get("/supplier-items")
def list_supplier_items(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = (db.query(SupplierItem, Product.title).join(Product, Product.id == SupplierItem.product_id)
            .filter(SupplierItem.tenant_id == current_user.tenant_id)
            .order_by(SupplierItem.supplier_norm, SupplierItem.item_name))
    return [{"id": str(item.id), "supplier": item.supplier, "name": item.item_name, "code": item.item_code,
             "units_per_pack": item.units_per_pack, "product": title} for item, title in rows]


@router.delete("/supplier-items/{item_id}", status_code=204)
def delete_supplier_item(item_id: uuid.UUID, current_user: User = Depends(get_current_user),
                         db: Session = Depends(get_db)):
    item = db.query(SupplierItem).filter(SupplierItem.id == item_id,
                                         SupplierItem.tenant_id == current_user.tenant_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Zuordnung nicht gefunden.")
    db.delete(item)
    db.commit()


@router.post("/preview")
def preview(payload: PurchaseIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    payload, fx = _in_euro(payload)
    plan = _plan(db, current_user.tenant_id, payload, lock=False)
    total = sum((l.line_total for l in payload.lines), ZERO) + payload.extra_costs
    # for goods in transit the costs shown would be today's guess, so only the invoice itself is shown
    lines = [{"title": product.title, "quantity": line.quantity,
              "unit_price": str((line.line_total / line.quantity).quantize(Decimal("0.0001")))}
             if payload.in_transit else _line_preview(product, line, v) for product, line, v in plan]
    return {"total": str(total), "fx": _fx_out(fx), "in_transit": payload.in_transit, "lines": lines}


@router.post("", status_code=201)
async def book(
    data: str = Form(...),
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        payload = PurchaseIn.model_validate(json.loads(data))
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=readable([{**e, "loc": ("body", *e["loc"])} for e in exc.errors()]))
    except ValueError:
        raise HTTPException(status_code=422, detail="Ungültige Eingabe.")
    content = await file.read(MAX_FILE_BYTES + 1)
    content_type = document_files.file_type(content)

    tenant_id = current_user.tenant_id
    payload, fx = await run_in_threadpool(_in_euro, payload)  # before any row is locked
    number = payload.invoice_number.strip()
    plan = _plan(db, tenant_id, payload, lock=True)
    if number and db.query(Purchase.id).filter(
            Purchase.tenant_id == tenant_id, Purchase.cancelled_at.is_(None),
            Purchase.supplier == payload.supplier.strip(), Purchase.invoice_number == number).first():
        db.rollback()
        raise HTTPException(status_code=409, detail="Diese Rechnung (Lieferant und Nummer) ist schon gebucht.")

    purchase = Purchase(
        tenant_id=tenant_id, supplier=payload.supplier.strip(), invoice_number=number,
        invoice_date=payload.invoice_date, paid_date=payload.paid_date, extra_costs=payload.extra_costs,
        total=sum((l.line_total for l in payload.lines), ZERO) + payload.extra_costs,
        added_to_stock=payload.add_to_stock and not payload.in_transit, in_transit=payload.in_transit, **fx,
        file_name=(file.filename or "rechnung")[-255:], content_type=content_type, file_data=content,
    )
    for position, (product, line, v) in enumerate(plan):
        if payload.in_transit:  # nothing is booked on the product until the goods are here
            v = {"stock_before": 0, "old_purchase_price": None, "old_shipping_cost": None,
                 "new_purchase_price": ZERO, "new_shipping_cost": ZERO, "unit_extra": v["unit_extra"]}
        else:
            _apply(db, purchase, product, line.quantity, v, payload.add_to_stock)
        purchase.lines.append(PurchaseLine(
            product_id=product.id, position=position, title=product.title, quantity=line.quantity,
            ordered_quantity=line.quantity if payload.in_transit else None, line_total=line.line_total, **v))
    db.add(purchase)
    # only a booked invoice teaches a link: every product was checked against the account above
    supplier_item_service.remember(db, tenant_id, payload.supplier, payload.supplier_items)
    came_in = [ebay_quantity_push.add(product.id, line.quantity)
               for product, line, _ in plan] if payload.add_to_stock and not payload.in_transit else []
    db.commit()
    sent = await run_in_threadpool(ebay_quantity_push.send, db, tenant_id, came_in)
    db.refresh(purchase)
    return {**_out(purchase), "ebay_quantity_results": sent}


@router.get("")
def list_purchases(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = (db.query(Purchase).filter(Purchase.tenant_id == current_user.tenant_id)
            .order_by(Purchase.invoice_date.desc(), Purchase.created_at.desc()).all())
    return [_out(p) for p in rows]


@router.get("/{purchase_id}/file")
def download(purchase_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    purchase = _own(db, current_user.tenant_id, purchase_id)
    return document_files.download(purchase.file_name, purchase.content_type, purchase.file_data)


@router.post("/{purchase_id}/arrive/preview")
def arrive_preview(purchase_id: uuid.UUID, payload: ArrivalIn, current_user: User = Depends(get_current_user),
                   db: Session = Depends(get_db)):
    try:
        _, lines, _ = _arrive(db, current_user.tenant_id, purchase_id, payload)
    finally:
        db.rollback()  # a preview changes nothing
    return {"lines": lines}


@router.post("/{purchase_id}/arrive")
def arrive(purchase_id: uuid.UUID, payload: ArrivalIn, current_user: User = Depends(get_current_user),
           db: Session = Depends(get_db)):
    tenant_id = current_user.tenant_id
    purchase, _, changes = _arrive(db, tenant_id, purchase_id, payload)
    db.commit()
    sent = ebay_quantity_push.send(db, tenant_id, changes)
    db.refresh(purchase)
    return {**_out(purchase), "ebay_quantity_results": sent}


@router.post("/{purchase_id}/cancel")
def cancel(purchase_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Takes a wrong booking back. Only possible while the products' costs are still the ones
    this booking set; the invoice and its file stay on record, marked as cancelled."""
    purchase = _own(db, current_user.tenant_id, purchase_id)
    db.refresh(purchase, with_for_update=True)
    if purchase.cancelled_at is not None:
        raise HTTPException(status_code=409, detail="Dieser Einkauf ist bereits zurückgenommen.")
    changes = []
    # goods still in transit never touched a product
    for line in [] if purchase.in_transit else purchase.lines:
        product = (db.query(Product).filter(Product.id == line.product_id).with_for_update().first()
                   if line.product_id else None)
        if product is None:
            continue
        if (product.purchase_price != line.new_purchase_price
                or (product.supplier_shipping_cost or ZERO) != line.new_shipping_cost):
            db.rollback()
            raise HTTPException(status_code=409, detail=f"Die Kosten von „{line.title}“ wurden danach geändert. "
                                "Bitte zuerst den neueren Einkauf zurücknehmen.")
        changes.append((product, line))
    taken_out = []
    for product, line in changes:
        product.purchase_price = line.old_purchase_price
        product.supplier_shipping_cost = line.old_shipping_cost
        if purchase.added_to_stock:
            removed = min(line.quantity, product.stock_quantity)
            product.stock_quantity -= removed
            # the whole line: eBay's own number decides what is left to take away
            taken_out.append(ebay_quantity_push.add(product.id, -line.quantity))
            db.add(StockMovement(tenant_id=purchase.tenant_id, product_id=product.id, quantity_change=-removed,
                                 reason="manual_correction", reference=f"Einkauf zurückgenommen {purchase.invoice_number}"[:255]))
    purchase.cancelled_at = datetime.now(timezone.utc)
    db.commit()
    sent = ebay_quantity_push.send(db, current_user.tenant_id, taken_out)
    return {**_out(purchase), "ebay_quantity_results": sent}
