"""Pricing calculator endpoints (see app/services/pricing.py for the math and conventions)."""

from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, joinedload

from app.core.deps import get_current_user, get_db
from app.models.order import Order
from app.models.product import Product
from app.models.tenant import Tenant
from app.models.user import User
from app.services import pricing

router = APIRouter(prefix="/pricing", tags=["pricing"])



class PricingParams(BaseModel):
    # None = use the tenant's saved VAT setting.
    vat_mode: Literal["kleinunternehmer", "regular"] | None = None
    label_cost: Decimal = Field(default=Decimal("1.10"), ge=0, le=1000)
    # Net eBay rate (zzgl. 19% MwSt on the fees). None = category rate below.
    fee_percent: Decimal | None = Field(default=None, ge=0, lt=100)
    fee_category: Literal["devices", "accessories", "standard"] = "accessories"
    # True only for an observed average from real orders (already incl. VAT on fees).
    fee_includes_vat: bool = False
    # Net fixed fee; None = automatic 0.35 EUR (<=10 EUR) / 0.45 EUR (>10 EUR).
    fee_fixed: Decimal | None = Field(default=None, ge=0, le=1000)
    # Exactly one target; with neither, the result is the break-even price.
    target_profit: Decimal | None = Field(default=None, ge=0, le=100000)
    target_margin_percent: Decimal | None = Field(default=None, ge=0, lt=100)
    round_to: Literal["none", "x.99", "x.49", "x.90"] = "none"


class CalculateIn(PricingParams):
    purchase_price: Decimal = Field(default=Decimal("0"), ge=0, le=100000)
    supplier_shipping_cost: Decimal = Field(default=Decimal("0"), ge=0, le=100000)
    packaging_cost: Decimal = Field(default=Decimal("0"), ge=0, le=100000)
    # Optional: evaluate an existing price instead of / in addition to solving for one.
    check_price: Decimal | None = Field(default=None, ge=0, le=100000)


def _vat_mode(db: Session, user: User, requested: str | None) -> str:
    if requested:
        return requested
    return db.query(Tenant).filter(Tenant.id == user.tenant_id).one().vat_mode


def _common(params: PricingParams, vat_mode: str, fee_percent: Decimal | None = None,
            fee_includes_vat: bool | None = None) -> dict:
    return dict(
        label_cost=params.label_cost,
        fee_percent=(params.fee_percent if params.fee_percent is not None
                     else pricing.category_fee_percent(params.fee_category)) if fee_percent is None else fee_percent,
        fee_fixed=params.fee_fixed,
        fee_includes_vat=params.fee_includes_vat if fee_includes_vat is None else fee_includes_vat,
        vat_mode=vat_mode,
        vat_rate=pricing.DEFAULT_VAT_RATE,
    )


def _solve(goods: Decimal, params: PricingParams, vat_mode: str, fee_percent: Decimal | None = None, fee_includes_vat: bool | None = None) -> dict:
    if params.target_profit is not None and params.target_margin_percent is not None:
        raise HTTPException(status_code=400, detail="Bitte nur ein Ziel angeben: Gewinn in Euro ODER Marge in Prozent.")
    common = _common(params, vat_mode, fee_percent, fee_includes_vat)
    try:
        break_even = pricing.solve_price(goods_cost=goods, **common)
        suggested = pricing.solve_price(
            goods_cost=goods,
            target_profit=params.target_profit,
            target_margin_percent=params.target_margin_percent,
            **common,
        )
    except pricing.PricingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    suggested = pricing.round_up_to_ending(suggested, params.round_to)
    return {
        "break_even_price": str(break_even),
        "suggested_price": str(suggested),
        "at_suggested": pricing.breakdown(suggested, goods_cost=goods, **common),
    }


@router.post("/calculate")
def calculate(payload: CalculateIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    vat_mode = _vat_mode(db, current_user, payload.vat_mode)
    goods = payload.purchase_price + payload.supplier_shipping_cost + payload.packaging_cost
    result = {"vat_mode": vat_mode, "vat_rate": str(pricing.DEFAULT_VAT_RATE), "goods_cost": str(pricing.money(goods))}
    result.update(_solve(goods, payload, vat_mode))
    if payload.check_price is not None:
        result["at_check_price"] = pricing.breakdown(payload.check_price, goods_cost=goods, **_common(payload, vat_mode))
    return result


def _product_fee(product: Product, orders: list, params: PricingParams) -> tuple[Decimal, str, Decimal | None, int, bool]:
    """(percent, source, observed percent, observed count, percent includes VAT on fees).

    Manual (net category rate stored on the product) > observed (effective, incl. VAT)
    > category default (net)."""
    observed, count = pricing.observed_fee_percent(orders, product.id, params.fee_fixed)
    if product.ebay_fee_percent is not None:
        return product.ebay_fee_percent, "product", observed, count, False
    if observed is not None:
        return observed, "observed", observed, count, True
    default = params.fee_percent if params.fee_percent is not None else pricing.category_fee_percent(params.fee_category)
    return default, "default", None, 0, params.fee_includes_vat and params.fee_percent is not None


def _orders(db: Session, user: User) -> list:
    return (
        db.query(Order)
        .options(joinedload(Order.items))
        .filter(Order.tenant_id == user.tenant_id)
        .all()
    )


def _orders_by_product(orders: list) -> dict:
    grouped: dict = {}
    for order in orders:
        if len(order.items) == 1 and order.items[0].product_id is not None:
            grouped.setdefault(order.items[0].product_id, []).append(order)
    return grouped


@router.get("/usual-fee")
def usual_fee(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The eBay fee percent for a product that has no sales yet (a new one)."""
    fee, source, count = pricing.usual_fee_percent(_orders(db, current_user))
    # "shop" = observed average incl. VAT on fees; "default" = net category rate.
    return {"fee_percent": str(fee), "source": source, "observed_orders": count,
            "fee_includes_vat": source == "shop"}


@router.get("/fee-info/{product_id}")
def fee_info(product_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Which eBay fee percent applies to one product, and where it comes from."""
    product = db.query(Product).filter(Product.id == product_id, Product.tenant_id == current_user.tenant_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="Produkt nicht gefunden")
    orders = _orders(db, current_user)
    fee, source, observed, count, includes_vat = _product_fee(product, _orders_by_product(orders).get(product.id, []), PricingParams())
    # What counts without a value stored on the product: its own sales, else the seller's average.
    automatic, automatic_includes_vat = observed, observed is not None
    if observed is None:
        automatic, usual_source, usual_count = pricing.usual_fee_percent(orders)
        automatic_includes_vat = usual_source == "shop"
        if source == "default":
            fee, source, count, includes_vat = automatic, usual_source, usual_count, automatic_includes_vat
    return {"fee_percent": str(fee), "source": source, "observed_percent": str(observed) if observed is not None else None,
            "observed_orders": count, "automatic_percent": str(automatic),
            "fee_includes_vat": includes_vat, "automatic_includes_vat": automatic_includes_vat}


@router.post("/products")
def price_all_products(params: PricingParams, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Suggested price for every active product that has a known unit cost, next to its current price.

    The eBay fee percent is per product: the value stored on the product, else the rate observed on its
    past orders, else params.fee_percent (the default).
    """
    vat_mode = _vat_mode(db, current_user, params.vat_mode)
    products = (
        db.query(Product)
        .filter(Product.tenant_id == current_user.tenant_id, Product.active.is_(True))
        .order_by(Product.title)
        .all()
    )
    orders = _orders_by_product(_orders(db, current_user))
    rows = []
    for product in products:
        goods = product.unit_cost
        if goods is None:
            continue
        fee, source, observed, count, includes_vat = _product_fee(product, orders.get(product.id, []), params)
        solved = _solve(goods, params, vat_mode, fee, includes_vat)
        row = {
            "id": str(product.id),
            "sku": product.sku,
            "title": product.title,
            "goods_cost": str(pricing.money(goods)),
            "fee_percent": str(fee),
            "fee_includes_vat": includes_vat,
            "fee_source": source,
            "observed_fee_percent": str(observed) if observed is not None else None,
            "observed_orders": count,
            "current_price": str(product.selling_price) if product.selling_price is not None else None,
            "break_even_price": solved["break_even_price"],
            "suggested_price": solved["suggested_price"],
            "at_suggested": solved["at_suggested"],
            "at_current": None,
        }
        if product.selling_price is not None:
            row["at_current"] = pricing.breakdown(product.selling_price, goods_cost=goods, **_common(params, vat_mode, fee, includes_vat))
        rows.append(row)
    return {"vat_mode": vat_mode, "vat_rate": str(pricing.DEFAULT_VAT_RATE), "products": rows}
