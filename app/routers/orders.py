import uuid
from zoneinfo import ZoneInfo
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload
from app.core.deps import get_current_user, get_db
from app.config import settings
from app.models.amazon_account import AmazonAccount
from app.models.ebay_account import EbayAccount
from app.models.ebay_inquiry import EbayInquiry
from app.models.shopify_account import ShopifyAccount
from app.models.ebay_return import EbayReturn
from app.models.internetmarke import InternetmarkePurchase
from app.models.order import Order, OrderItem
from app.models.sales_invoice import SalesInvoice
from app.models.product import Product
from app.models.replacement import REPLACEMENT_REASONS, ReplacementShipment, ReplacementShipmentItem
from app.models.stock_movement import StockMovement
from app.models.user import User
from app.services import (browser_print_service, ebay_cancel_service, ebay_quantity_push,
                          internetmarke_products, manual_order, order_money)
from app.schemas.order import LabelCostUpdate, OrderCreate, OrderItemOut, OrderOut, OrderSummaryOut, PackedUpdate, ProfitHistoryPoint, RecipientAddressOut, RefundUpdate, ReplacementCreate, ReplacementItemOut, ReplacementOut, ReplacementSendCreate
router = APIRouter(prefix="/orders", tags=["orders"])
def _is_manual(order: Order) -> bool:
    """Typed in by the seller, not imported. The account links alone are not enough: they are
    emptied when an account row is removed, so anything a sales channel sends counts as imported too."""
    # recipient_name is NOT a channel marker any more: a full manual order
    # carries the customer's address too. Imported orders still always
    # carry at least one of the markers below (account link, buyer
    # username, sale date or the marketplace paid total/status).
    from_channel = (
        order.ebay_account_id, order.shopify_account_id, order.amazon_account_id, order.buyer_username,
        order.ordered_at, order.ebay_buyer_total, order.ebay_payment_status,
    )
    return all(value is None for value in from_channel)


def _serialize_replacement(replacement: ReplacementShipment) -> ReplacementOut:
    return ReplacementOut(
        id=replacement.id,
        order_id=replacement.order_id,
        reason=replacement.reason,
        note=replacement.note,
        items=[
            ReplacementItemOut(
                id=item.id,
                order_item_id=item.order_item_id,
                product_id=item.product_id,
                product_title=item.product_title,
                quantity=item.quantity,
                unit_cost=item.unit_cost,
                goods_cost=(item.unit_cost or Decimal("0")) * item.quantity,
            )
            for item in replacement.items
        ],
        goods_cost=replacement.goods_cost,
        postage_cost=replacement.postage_cost or Decimal("0"),
        total_cost=replacement.total_cost,
        cost_missing=replacement.cost_missing,
        created_at=replacement.created_at,
    )


def _serialize_order(order: Order, has_browser_label: bool = False) -> OrderOut:
    """
    Builds OrderItemOut manually rather than relying on automatic ORM->schema
    mapping, because image_url/sku intentionally come from the
    linked Product (live data), not straight off the OrderItem row -
    see the note in models/order.py. Profit uses the item's OWN unit_price
    and purchase_price snapshots (not live product prices), so a later
    price change never rewrites the profit of a past order.
    """
    items_out = []
    total_profit = Decimal("0")
    profit_known = True
    goods_cost = Decimal("0")

    for item in order.items:
        product = item.product

        if item.unit_price is not None and item.purchase_price is not None:
            profit = (item.unit_price - item.purchase_price) * item.quantity
        else:
            profit = None
            profit_known = False

        if profit is not None:
            total_profit += profit
            goods_cost += item.purchase_price * item.quantity

        items_out.append(
            OrderItemOut(
                id=item.id,
                product_id=item.product_id,
                product_title=product.title if product else "Produkt nicht mehr vorhanden",
                quantity=item.quantity,
                unit_price=item.unit_price,
                image_url=item.image_url or (product.image_url if product else None),
                # Prefer the product's CURRENT SKU; fall back to the
                # order_item's snapshot only if the product was removed.
                sku=(product.sku if product else None) or item.sku,
                profit=profit,
            )
        )
    recipient_address = None
    if order.recipient_name or order.recipient_street1:
        recipient_address = RecipientAddressOut(
            name=order.recipient_name,
            street1=order.recipient_street1,
            street2=order.recipient_street2,
            city=order.recipient_city,
            state=order.recipient_state,
            zip=order.recipient_zip,
            country_code=order.recipient_country_code,
            phone=order.recipient_phone,
        )

    # A replacement piece without a known cost would make the total look
    # better than it is, exactly like an original item without a cost.
    if any(r.cost_missing for r in order_money.replacements(order)):
        profit_known = False

    # Same rules as the accounting page (app/services/order_money.py): what the buyer
    # actually paid, minus refund, fees, goods cost and return shipping.
    if profit_known:
        total_profit = order_money.profit(order)

    # The lines between the item prices and the margin, so the card adds up:
    # subtotal - discount + delivery = paid, then fees/labels/goods to the margin.
    breakdown = order_money.price_breakdown(order)

    return OrderOut(
        id=order.id,
        external_order_ref=order.external_order_ref,
        status=order.status,
        items=items_out,
        total_profit=total_profit if profit_known else None,
        total_amount=order_money.revenue(order) - order_money.refund(order),
        discount_amount=breakdown["discount"] if breakdown else None,
        delivery_amount=breakdown["delivery"] if breakdown else None,
        paid_amount=breakdown["paid"] if breakdown else None,
        goods_cost=order_money.original_goods(order) if profit_known else None,
        ebay_fees=order_money.fees(order),
        shipping_label_cost=order.shipping_label_cost,
        own_label_cost=order.own_label_cost,
        label_price_missing=order_money.label_price_missing(order),
        stamp_cost=order_money.stamp(order) or None,
        ordered_at=order.ordered_at or order.created_at,
        refund_amount=order.refund_amount,
        fully_refunded=order_money.fully_refunded(order),
        can_delete=_is_manual(order),
        item_returned_to_stock=bool(order.item_returned_to_stock),
        return_shipping_cost=order.return_shipping_cost,
        ebay_account_name=order.ebay_account.ebay_user_id if order.ebay_account else None,
        shopify_account_name=(order.shopify_account.shop_name or order.shopify_account.shop_domain) if order.shopify_account else None,
        amazon_account_name=order.amazon_account.seller_id if order.amazon_account else None,
        source="amazon" if order.amazon_account_id else ("shopify" if order.shopify_account_id else ("ebay" if order.ebay_account_id else "manual")),
        recipient_address=recipient_address,
        buyer_email=order.buyer_email,
        shipping_service=order.shipping_service,
        tracking_number=order.tracking_number,
        ebay_report_error=order.ebay_report_error if order.status != "shipped" else None,
        packed_at=order.packed_at,
        replacements=[_serialize_replacement(r) for r in order_money.replacements(order)],
        replacement_cost=order_money.replacement_cost(order),
        has_browser_label=has_browser_label,
    )
@router.get("", response_model=list[OrderOut])
def list_orders(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Feeds the dashboard's Orders table: thumbnail, name, shelf location, status."""
    orders = (
        db.query(Order)
        .filter(Order.tenant_id == current_user.tenant_id)
        .options(joinedload(Order.items).joinedload(OrderItem.product), joinedload(Order.replacements).joinedload(ReplacementShipment.items), joinedload(Order.ebay_account), joinedload(Order.shopify_account), joinedload(Order.amazon_account))
        .order_by(func.coalesce(Order.ordered_at, Order.created_at).desc(), Order.created_at.desc())
        .all()
    )
    with_label = browser_print_service.order_ids_with_label(
        db, current_user.tenant_id, [o.id for o in orders])
    return [_serialize_order(o, o.id in with_label) for o in orders]


BERLIN = ZoneInfo("Europe/Berlin")


def _order_profit(order: Order) -> Decimal:
    """Profit of one order by the same rules as the accounting page (fees, refunds, returns)."""
    return order_money.profit(order)


def _sale_day(order: Order):
    return (order.ordered_at or order.created_at).astimezone(BERLIN).date()


def _recent_orders(db: Session, tenant_id, since_day):
    """Non-canceled orders sold on or after since_day (Berlin date), with their items."""
    lo = datetime.combine(since_day - timedelta(days=1), datetime.min.time()).replace(tzinfo=BERLIN)
    orders = (
        db.query(Order)
        .options(joinedload(Order.items), joinedload(Order.replacements).joinedload(ReplacementShipment.items))
        .filter(
            Order.tenant_id == tenant_id,
            Order.status != "canceled",
            func.coalesce(Order.ordered_at, Order.created_at) >= lo,
        )
        .all()
    )
    return [o for o in orders if _sale_day(o) >= since_day]


# Products have no per-product reorder threshold, so "running low" is a fixed
# shelf count: some units left, but at most this many. Sold-out (0) is not "low".
LOW_STOCK_THRESHOLD = 5


@router.get("/summary", response_model=OrderSummaryOut)
def order_summary(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """
    Powers the dashboard's quick numbers, by the Berlin calendar day/month of the sale. Profit
    follows the accounting page's rules (eBay's real amounts, fees, refunds, returns); items
    with unknown cost simply count as 0 cost - an estimate is more useful than blank.
    """
    today = datetime.now(BERLIN).date()
    yesterday = today - timedelta(days=1)
    month_start = today.replace(day=1)
    # Load from yesterday too: on the 1st of a month yesterday belongs to the
    # previous month, but the month totals below still count this month only.
    orders = _recent_orders(db, current_user.tenant_id, min(month_start, yesterday))
    todays = [o for o in orders if _sale_day(o) == today]
    yesterdays = [o for o in orders if _sale_day(o) == yesterday]
    months = [o for o in orders if _sale_day(o) >= month_start]

    def total(day_orders, amount) -> Decimal:
        return sum((amount(o) for o in day_orders), Decimal("0"))

    open_orders = (
        db.query(func.count(Order.id))
        .filter(Order.tenant_id == current_user.tenant_id,
                Order.status.in_(("new", "ready_to_print", "printed")))
        .scalar()
    )
    total_stock, low_stock_products = (
        db.query(
            func.coalesce(func.sum(Product.stock_quantity), 0),
            func.count(Product.id).filter(
                Product.stock_quantity > 0,
                Product.stock_quantity <= LOW_STOCK_THRESHOLD,
            ),
        )
        .filter(Product.tenant_id == current_user.tenant_id)
        .one()
    )
    # Newest channel sync of this tenant - reading stored timestamps only,
    # this never triggers a sync (no extra traffic).
    last_sync_at = None
    for model in (EbayAccount, ShopifyAccount, AmazonAccount):
        newest = (
            db.query(func.max(model.last_sync_at))
            .filter(model.tenant_id == current_user.tenant_id)
            .scalar()
        )
        if newest is not None and (last_sync_at is None or newest > last_sync_at):
            last_sync_at = newest
    return OrderSummaryOut(
        last_sync_at=last_sync_at,
        auto_sync_paused=(not settings.background_jobs_enabled
                          or settings.auto_sync_minutes <= 0),
        orders_today=len(todays),
        profit_today=total(todays, _order_profit),
        orders_month=len(months),
        profit_month=total(months, _order_profit),
        # Same order_money pieces profit() is built from, so the four numbers
        # always add back up to profit_today.
        revenue_today=total(todays, lambda o: order_money.revenue(o) - order_money.refund(o)),
        fees_today=total(todays, order_money.fees),
        shipping_today=total(todays, lambda o: order_money.labels(o) + (o.return_shipping_cost or Decimal("0"))),
        goods_today=total(todays, order_money.goods),
        profit_yesterday=total(yesterdays, _order_profit),
        orders_yesterday=len(yesterdays),
        open_orders=open_orders,
        total_stock=int(total_stock),
        low_stock_products=low_stock_products,
    )


MAX_HISTORY_DAYS = 3660


@router.get("/profit-history", response_model=list[ProfitHistoryPoint])
def profit_history(
    days: int = 14,
    start: date | None = None,
    end: date | None = None,
    group: Literal["day", "month"] = "day",
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Totals per day or per month for the dashboard's trend chart. Without start/end it covers
    the last `days` days including today. Days (months) with no orders come back as 0 so the
    x-axis stays evenly spaced. With group=month each point is dated on the 1st of its month,
    but only sales inside start..end are counted.
    """
    today = datetime.now(BERLIN).date()
    end = min(end or today, today)
    if start is None:
        start = end - timedelta(days=max(1, min(days, MAX_HISTORY_DAYS)) - 1)
    if start > end:
        raise HTTPException(status_code=400, detail="Das Startdatum liegt nach dem Enddatum oder in der Zukunft.")
    if (end - start).days >= MAX_HISTORY_DAYS:
        raise HTTPException(status_code=400, detail="Der Zeitraum darf höchstens 10 Jahre umfassen.")

    def bucket(day: date) -> date:
        return day.replace(day=1) if group == "month" else day

    points: dict = {}
    for offset in range((end - start).days + 1):
        key = bucket(start + timedelta(days=offset))
        if key not in points:
            points[key] = ProfitHistoryPoint(date=key, profit=Decimal("0"))

    for order in _recent_orders(db, current_user.tenant_id, start):
        day = _sale_day(order)
        if day > end:
            continue
        point = points[bucket(day)]
        point.profit += _order_profit(order)
        point.revenue += order_money.revenue(order) - order_money.refund(order)
        point.orders += 1
    return list(points.values())


@router.post("", response_model=OrderOut, status_code=201)
def create_order(
    payload: OrderCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Creates a real order from actual products the seller owns.

    Full manual order: the seller may also send the customer/shipping
    address (recipient_address), buyer_email, shipping_service, the
    shipping charged to the buyer (delivery_amount) and the price actually
    charged per item (items[].unit_price). Those are the seller's own
    figures for their own sale, so they are stored as sent (validated and
    bounded in app/services/manual_order.py); without a sent unit_price
    the product's current selling price is used, exactly as before, and
    sku/purchase_price snapshots always come from the product.

    Stock is checked and decremented here too: an order can't be created
    for more units than are currently on hand (rows of the same product
    add up), and once created, those units are immediately removed from
    stock_quantity. All products are checked BEFORE any stock is touched,
    so a failure on item 3 of 3 never leaves items 1-2 partially
    decremented. Each decrement is also logged as a StockMovement row.
    """
    try:
        fields = manual_order.manual_order_fields(payload.model_dump())
    except manual_order.ManualOrderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    products_by_id = {}
    wanted: dict = {}
    for item_in in payload.items:
        wanted[item_in.product_id] = wanted.get(item_in.product_id, 0) + item_in.quantity
    for product_id, quantity in wanted.items():
        product = (
            db.query(Product)
            .filter(Product.id == product_id, Product.tenant_id == current_user.tenant_id)
            .first()
        )
        if not product:
            raise HTTPException(status_code=404, detail=f"Produkt {product_id} nicht gefunden.")
        if product.stock_quantity < quantity:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Nicht genügend Lagerbestand für '{product.title}': "
                    f"{product.stock_quantity} verfügbar, {quantity} angefordert."
                ),
            )
        products_by_id[product_id] = product

    order = Order(
        tenant_id=current_user.tenant_id,
        external_order_ref=payload.external_order_ref,
        status="new",
        recipient_name=fields["recipient_name"],
        recipient_street1=fields["recipient_street1"],
        recipient_street2=fields["recipient_street2"],
        recipient_city=fields["recipient_city"],
        recipient_state=fields["recipient_state"],
        recipient_zip=fields["recipient_zip"],
        recipient_country_code=fields["recipient_country_code"],
        recipient_phone=fields["recipient_phone"],
        buyer_email=fields["buyer_email"],
        shipping_service=fields["shipping_service"],
        delivery_amount=fields["delivery_amount"],
    )
    db.add(order)
    db.flush()

    for item_in, item_fields in zip(payload.items, fields["items"]):
        product = products_by_id[item_in.product_id]

        db.add(OrderItem(
            order_id=order.id,
            product_id=product.id,
            quantity=item_in.quantity,
            unit_price=item_fields["unit_price"]
            if item_fields["unit_price"] is not None
            else product.selling_price,
            purchase_price=product.unit_cost,
            sku=product.sku,
        ))
        product.stock_quantity -= item_in.quantity

        db.add(StockMovement(
            tenant_id=current_user.tenant_id,
            product_id=product.id,
            quantity_change=-item_in.quantity,
            reason="order",
            reference=payload.external_order_ref,
        ))

    db.commit()
    sent = ebay_quantity_push.send(db, current_user.tenant_id, [
        ebay_quantity_push.add(item_in.product_id, -item_in.quantity) for item_in in payload.items])
    order = (
        db.query(Order)
        .options(joinedload(Order.items).joinedload(OrderItem.product),
                 joinedload(Order.replacements).joinedload(ReplacementShipment.items))
        .filter(Order.id == order.id)
        .first()
    )
    out = _serialize_order(order)
    out.ebay_quantity_results = sent
    return out


@router.patch("/packed")
def set_packed(payload: PackedUpdate, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Marks orders as packed (or not packed again). Only the seller's own orders are touched."""
    orders = (db.query(Order)
              .filter(Order.tenant_id == current_user.tenant_id, Order.id.in_(payload.order_ids))
              .all())
    if not orders:
        raise HTTPException(status_code=404, detail="Bestellung nicht gefunden.")
    now = datetime.now(timezone.utc)
    for order in orders:
        if payload.packed:
            order.packed_at = order.packed_at or now  # packing twice keeps the first time
        else:
            order.packed_at = None
    db.commit()
    return {"updated": len(orders), "packed": payload.packed}


@router.patch("/{order_id}/label-cost", response_model=OrderOut)
def update_label_cost(order_id: uuid.UUID, payload: LabelCostUpdate,
                      current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """What a label bought outside eBay and NettoDesk cost; empty takes the amount off again."""
    order = db.query(Order).filter(Order.id == order_id, Order.tenant_id == current_user.tenant_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Bestellung nicht gefunden.")
    order.own_label_cost = payload.cost
    if payload.cost is not None:
        order.label_price_open = False
    db.commit()
    db.refresh(order)
    return _serialize_order(order)


@router.patch("/{order_id}/refund", response_model=OrderOut)
def update_refund(
    order_id: uuid.UUID,
    payload: RefundUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Sets the return details of an order (refund amount, item back in stock, return shipping)."""
    order = (
        db.query(Order)
        .options(joinedload(Order.items).joinedload(OrderItem.product), joinedload(Order.replacements).joinedload(ReplacementShipment.items), joinedload(Order.ebay_account), joinedload(Order.shopify_account), joinedload(Order.amazon_account))
        .filter(Order.id == order_id, Order.tenant_id == current_user.tenant_id)
        .first()
    )
    if not order:
        raise HTTPException(status_code=404, detail="Bestellung nicht gefunden.")
    was_returned = bool(order.item_returned_to_stock)
    for field in payload.model_fields_set:
        setattr(order, field, getattr(payload, field))
    # Marking the item as back (and resellable) puts it on the shelf again; unmarking takes it off.
    stock_changes = []
    now_returned = bool(order.item_returned_to_stock)
    if now_returned != was_returned:
        sign = 1 if now_returned else -1
        for item in order.items:
            if item.product is None:
                continue
            item.product.stock_quantity = max(0, item.product.stock_quantity + sign * item.quantity)
            stock_changes.append(ebay_quantity_push.add(item.product.id, sign * item.quantity))
            db.add(StockMovement(
                tenant_id=order.tenant_id, product_id=item.product.id, quantity_change=sign * item.quantity,
                reason="manual_correction", reference=f"return {order.external_order_ref or order.id}",
            ))
    db.commit()
    sent = ebay_quantity_push.send(db, current_user.tenant_id, stock_changes)
    db.refresh(order)
    out = _serialize_order(order)
    out.ebay_quantity_results = sent
    return out


@router.post("/{order_id}/replacements", response_model=ReplacementOut, status_code=201)
def create_replacement(order_id: uuid.UUID, payload: ReplacementCreate,
                       current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Records a replacement shipment for this order: pieces leave the shelf
    again and their cost (plus postage paid outside NettoDesk) counts against
    this order's profit. No new sale, invoice or refund is created - the
    buyer paid once. A stamp bought through NettoDesk for this order already
    counts in its label costs and must not be entered as postage here."""
    if payload.reason not in REPLACEMENT_REASONS:
        raise HTTPException(status_code=422, detail="Bitte einen Grund aus der eBay-Liste wählen.")

    # A retried submit with the same key gets the shipment it already made.
    if payload.idempotency_key:
        existing = (
            db.query(ReplacementShipment)
            .options(joinedload(ReplacementShipment.items))
            .filter(ReplacementShipment.tenant_id == current_user.tenant_id,
                    ReplacementShipment.idempotency_key == payload.idempotency_key)
            .first()
        )
        if existing is not None:
            if existing.order_id != order_id:
                raise HTTPException(status_code=409, detail="Dieser Vorgang gehört zu einer anderen Bestellung.")
            return _serialize_replacement(existing)

    # Lock the order row alone first: FOR UPDATE cannot ride on the outer
    # joins joinedload adds for items/products.
    locked = (
        db.query(Order.id)
        .filter(Order.id == order_id, Order.tenant_id == current_user.tenant_id)
        .with_for_update()
        .first()
    )
    order = (
        db.query(Order)
        .options(joinedload(Order.items).joinedload(OrderItem.product))
        .filter(Order.id == order_id, Order.tenant_id == current_user.tenant_id)
        .first()
    ) if locked else None
    if not order:
        raise HTTPException(status_code=404, detail="Bestellung nicht gefunden.")
    if order.status == "canceled":
        raise HTTPException(status_code=400, detail="Diese Bestellung ist storniert, eine Ersatzlieferung geht nicht.")
    if order_money.fully_refunded(order):
        raise HTTPException(status_code=400, detail="Diese Bestellung ist schon voll erstattet, eine Ersatzlieferung geht nicht.")

    # The same order line may be listed twice; together it is one amount.
    wanted: dict[uuid.UUID, int] = {}
    for item_in in payload.items:
        wanted[item_in.order_item_id] = wanted.get(item_in.order_item_id, 0) + item_in.quantity
    lines = {item.id: item for item in order.items}
    for line_id, quantity in wanted.items():
        line = lines.get(line_id)
        if line is None:
            raise HTTPException(status_code=422, detail="Ein Artikel gehört nicht zu dieser Bestellung.")
        if quantity > line.quantity:
            raise HTTPException(
                status_code=422,
                detail=f"Mehr als bestellt geht nicht: {quantity} von {line.quantity} Stück angefordert.",
            )

    # Lock the products in a fixed order and check every shelf before any
    # piece is taken, so a failure never leaves a half-recorded shipment.
    product_ids = sorted({lines[line_id].product_id for line_id in wanted if lines[line_id].product_id},
                         key=str)
    products = {}
    if product_ids:
        products = {
            product.id: product
            for product in db.query(Product)
            .filter(Product.id.in_(product_ids), Product.tenant_id == current_user.tenant_id)
            .order_by(Product.id)
            .with_for_update()
            .all()
        }
    needed: dict[uuid.UUID, int] = {}
    for line_id, quantity in wanted.items():
        product_id = lines[line_id].product_id
        if product_id:
            needed[product_id] = needed.get(product_id, 0) + quantity
    for product_id, quantity in needed.items():
        product = products.get(product_id)
        if product is None:
            continue  # product row gone: record the cost, nothing to take from a shelf
        if product.stock_quantity < quantity:
            raise HTTPException(
                status_code=400,
                detail=(f"Nicht genügend Lagerbestand für '{product.title}': "
                        f"{product.stock_quantity} verfügbar, {quantity} angefordert."),
            )

    replacement = ReplacementShipment(
        tenant_id=current_user.tenant_id,
        order_id=order.id,
        reason=payload.reason,
        note=(payload.note or "").strip() or None,
        postage_cost=payload.postage_cost,
        idempotency_key=payload.idempotency_key,
    )
    db.add(replacement)
    db.flush()

    reference = f"Ersatzlieferung {order.external_order_ref or order.id}"[:255]
    stock_changes = []
    for line_id, quantity in wanted.items():
        line = lines[line_id]
        product = products.get(line.product_id) if line.product_id else None
        # The original line's cost snapshot is the cost of the piece that was
        # sold; only when it is missing does today's product cost stand in.
        unit_cost = line.purchase_price
        if unit_cost is None and product is not None:
            unit_cost = product.unit_cost
        db.add(ReplacementShipmentItem(
            replacement_id=replacement.id,
            order_item_id=line.id,
            product_id=line.product_id,
            product_title=product.title if product else "Produkt nicht mehr vorhanden",
            quantity=quantity,
            unit_cost=unit_cost,
        ))
    for product_id, quantity in needed.items():
        product = products.get(product_id)
        if product is None:
            continue
        product.stock_quantity -= quantity
        stock_changes.append(ebay_quantity_push.add(product.id, -quantity))
        db.add(StockMovement(
            tenant_id=current_user.tenant_id,
            product_id=product.id,
            quantity_change=-quantity,
            reason="replacement",
            reference=reference,
        ))

    try:
        db.commit()
    except IntegrityError:
        # Two submits raced with the same idempotency key; the other one won.
        db.rollback()
        if payload.idempotency_key:
            existing = (
                db.query(ReplacementShipment)
                .options(joinedload(ReplacementShipment.items))
                .filter(ReplacementShipment.tenant_id == current_user.tenant_id,
                        ReplacementShipment.idempotency_key == payload.idempotency_key)
                .first()
            )
            if existing is not None and existing.order_id == order_id:
                return _serialize_replacement(existing)
        raise
    db.refresh(replacement)
    out = _serialize_replacement(replacement)
    out.ebay_quantity_results = ebay_quantity_push.send(db, current_user.tenant_id, stock_changes)
    return out



# --- Ersatzteil aus dem Nachrichten-Menü: same stamp as the previous ticket ---

def _replacement_send_plan(db: Session, tenant_id, order: Order) -> dict:
    """What sending a replacement piece for this order would buy, or why not.
    Strictly the same stamp product as the order's previous NettoDesk ticket
    (at today's price for that product); without a previous ticket nothing
    is guessed - the seller is told plainly instead."""
    from app.models.internetmarke import InternetmarkeAccount

    def no(reason: str) -> dict:
        return {"ok": False, "reason": reason}

    if order.status == "canceled":
        return no("Diese Bestellung ist storniert, eine Ersatzlieferung geht nicht.")
    if order_money.fully_refunded(order):
        return no("Diese Bestellung ist schon voll erstattet, eine Ersatzlieferung geht nicht.")
    if not all(value and value.strip() for value in
               (order.recipient_name, order.recipient_street1, order.recipient_zip, order.recipient_city)):
        return no("Für diese Bestellung fehlt eine vollständige Lieferadresse.")
    account = db.query(InternetmarkeAccount).filter(
        InternetmarkeAccount.tenant_id == tenant_id).first()
    if account is None:
        return no("Bitte zuerst deine Portokasse in den Einstellungen verbinden.")
    if account.page_format_id is None:
        return no("Bitte zuerst in den Einstellungen ein Druckformat wählen.")
    previous = (db.query(InternetmarkePurchase)
                .filter(InternetmarkePurchase.tenant_id == tenant_id,
                        InternetmarkePurchase.order_id == order.id,
                        InternetmarkePurchase.replacement_id.is_(None),
                        InternetmarkePurchase.status == "BOUGHT")
                .order_by(InternetmarkePurchase.created_at.desc()).first())
    if previous is None:
        return no("Für diese Bestellung wurde keine Marke über NettoDesk gekauft, "
                  "also gibt es kein vorheriges Ticket zum Wiederholen. "
                  "Bitte die Ersatzlieferung in den Bestellungen eintragen und das Porto dort wählen.")
    product = next((p for p in internetmarke_products.available()
                    if p.code == previous.product_code), None)
    if product is None:
        return no("Die Marke des vorherigen Tickets wird von der Deutschen Post nicht mehr angeboten.")
    if product.international != ((order.recipient_country_code or "DE").upper() != "DE"):
        return no("Die Marke des vorherigen Tickets passt nicht zum Zielland dieser Bestellung.")
    return {"ok": True, "account": account, "previous": previous, "product": product}


def _replacement_send_out(order: Order, plan: dict) -> dict:
    product, previous = plan["product"], plan["previous"]
    return {
        "ok": True,
        "order_id": str(order.id),
        "order_ref": order.external_order_ref,
        "customer": order.recipient_name,
        "address": " ".join(part for part in
                             ((order.recipient_zip or "").strip(), (order.recipient_city or "").strip()) if part),
        "items": [{
            "order_item_id": str(item.id),
            "title": item.product.title if item.product else "Produkt nicht mehr vorhanden",
            "quantity": item.quantity,
            "sku": ((item.product.sku if item.product else None)
                    or item.sku or "").strip(),
        } for item in order.items],
        "stamp": {"product_code": product.code, "name": product.name,
                  "price_cents": product.price_cents,
                  "previous_price_cents": previous.price_cents},
    }


@router.get("/{order_id}/replacement-send")
def replacement_send_preview(order_id: uuid.UUID,
                             current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """For the confirmation dialog in Nachrichten: item, quantity and the
    exact stamp (same as the previous ticket) that confirming would buy.
    Buys and records nothing."""
    order = (db.query(Order)
             .options(joinedload(Order.items).joinedload(OrderItem.product))
             .filter(Order.id == order_id, Order.tenant_id == current_user.tenant_id).first())
    if not order:
        raise HTTPException(status_code=404, detail="Bestellung nicht gefunden.")
    plan = _replacement_send_plan(db, current_user.tenant_id, order)
    if not plan["ok"]:
        return {"ok": False, "reason": plan["reason"], "order_id": str(order.id),
                "order_ref": order.external_order_ref}
    return _replacement_send_out(order, plan)


@router.post("/{order_id}/replacement-send", status_code=201)
def replacement_send(request: Request, order_id: uuid.UUID, payload: ReplacementSendCreate,
                     current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """One confirmed click in Nachrichten: record the replacement (stock and
    goods cost on the order, no new revenue/invoice), buy exactly one new
    stamp - the same product as the order's previous ticket - and send it to
    the print agent for the same address. Retrying with the same
    idempotency key reuses the recorded replacement and its bought stamp;
    it never buys or stocks out twice."""
    from app.routers.internetmarke import _execute_buy, _login, _receiver
    from app.services.internetmarke_service import InsufficientBalance, InternetmarkeError

    order = (db.query(Order)
             .options(joinedload(Order.items).joinedload(OrderItem.product))
             .filter(Order.id == order_id, Order.tenant_id == current_user.tenant_id).first())
    if not order:
        raise HTTPException(status_code=404, detail="Bestellung nicht gefunden.")
    plan = _replacement_send_plan(db, current_user.tenant_id, order)
    if not plan["ok"]:
        raise HTTPException(status_code=400, detail=plan["reason"])
    product, account = plan["product"], plan["account"]
    if payload.product_code != product.code:
        raise HTTPException(status_code=409, detail=(
            "Das ist nicht die Marke des vorherigen Tickets. Bitte den Dialog neu öffnen."))
    if payload.price_cents != product.price_cents:
        raise HTTPException(status_code=409, detail="Der Preis hat sich geändert. Bitte den Dialog neu öffnen.")
    _receiver(order)  # a complete address, checked before anything is recorded

    # A retry of an already recorded replacement skips the balance check:
    # its stamp may already be bought, and _execute_buy reuses it.
    already = None
    if payload.idempotency_key:
        already = (db.query(ReplacementShipment)
                   .filter(ReplacementShipment.tenant_id == current_user.tenant_id,
                           ReplacementShipment.idempotency_key == payload.idempotency_key)
                   .first())
    if already is None:
        # Check the Portokasse before recording anything, so a top-up case
        # leaves no half-sent replacement behind. A kept spare stamp of the
        # same product needs no balance, so it skips the check.
        spare = (db.query(InternetmarkePurchase.id)
                 .filter(InternetmarkePurchase.tenant_id == current_user.tenant_id,
                         InternetmarkePurchase.status == "BOUGHT",
                         InternetmarkePurchase.spare_since.isnot(None),
                         InternetmarkePurchase.order_id.is_(None),
                         InternetmarkePurchase.product_code == product.code,
                         InternetmarkePurchase.price_cents == product.price_cents,
                         InternetmarkePurchase.label_pdf.isnot(None)).first())
        if spare is None:
            try:
                session = _login(account)
            except InternetmarkeError as exc:
                raise HTTPException(status_code=502, detail=str(exc))
            if session.wallet_cents is not None and session.wallet_cents < product.price_cents:
                account.wallet_cents = session.wallet_cents
                account.wallet_checked_at = datetime.now(timezone.utc)
                db.commit()
                raise HTTPException(status_code=502, detail=(
                    f"{InsufficientBalance(session.wallet_cents, product.price_cents)} "
                    "Es wurde nichts eingetragen und nichts gekauft. Bitte Portokasse aufladen "
                    "und dann erneut bestätigen."))

    replacement = create_replacement(
        order_id,
        ReplacementCreate(reason=payload.reason,
                          note=(payload.note or "").strip() or "Ersatzteil aus Nachrichten",
                          items=payload.items, postage_cost=Decimal("0"),
                          idempotency_key=payload.idempotency_key),
        current_user, db)
    try:
        bought = _execute_buy(str(request.base_url), db, account, order, product,
                              account.terms_accepted_at, replacement_id=replacement.id)
    except InsufficientBalance as exc:
        raise HTTPException(status_code=502, detail=(
            f"{exc} Die Ersatzlieferung ist eingetragen, die Marke aber nicht gekauft. "
            "Bitte Portokasse aufladen und denselben Vorgang erneut bestätigen - "
            "es wird nichts doppelt eingetragen."))
    except HTTPException as exc:
        raise HTTPException(status_code=exc.status_code, detail=(
            f"{exc.detail} Die Ersatzlieferung ist eingetragen. Denselben Vorgang erneut "
            "bestätigen kauft keine zweite Marke."))
    if not bought.get("print_job_id") and bought.get("status") == "BOUGHT" and bought.get("has_label"):
        # Bought and waiting for the print program; no PDF download on top,
        # or the same stamp would come out twice.
        bought["message"] = ("Ersatzmarke gekauft. Das Druckprogramm läuft nicht - "
                             "sie wird gedruckt, sobald es wieder läuft. Nicht neu kaufen.")
    return {"replacement": replacement.model_dump(mode="json"), **bought,
            "stamp": {"product_code": product.code, "name": product.name,
                      "price_cents": product.price_cents}}

@router.delete("/{order_id}")
def delete_order(
    order_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Deletes an order the seller typed in (e.g. a test) and puts its pieces back into stock.
    Imported orders are real sales and stay."""
    order = (
        db.query(Order)
        .filter(Order.id == order_id, Order.tenant_id == current_user.tenant_id)
        .with_for_update()  # two clicks must not give the stock back twice
        .first()
    )
    if not order:
        raise HTTPException(status_code=404, detail="Bestellung nicht gefunden.")
    if not _is_manual(order):
        raise HTTPException(status_code=400, detail="Nur selbst angelegte Bestellungen können gelöscht werden.")
    invoices = db.query(SalesInvoice).filter(SalesInvoice.order_id == order.id).all()
    cancelled = {invoice.cancels_id for invoice in invoices}
    if any(invoice.kind == "invoice" and invoice.id not in cancelled for invoice in invoices):
        raise HTTPException(status_code=409, detail="Zu dieser Bestellung gibt es eine Rechnung. Bitte zuerst stornieren.")
    if db.query(ReplacementShipment.id).filter(ReplacementShipment.order_id == order.id).first():
        raise HTTPException(status_code=409, detail="Zu dieser Bestellung gibt es eine Ersatzlieferung, sie bleibt erhalten.")
    if db.query(InternetmarkePurchase).filter(
            InternetmarkePurchase.order_id == order.id, InternetmarkePurchase.status != "FAILED").first():
        raise HTTPException(status_code=409, detail="Für diese Bestellung wurde Porto gekauft, sie bleibt erhalten.")

    stock_changes = []
    if not order.item_returned_to_stock:  # otherwise the pieces are back already
        for item in order.items:
            if item.product is None:
                continue
            item.product.stock_quantity += item.quantity
            stock_changes.append(ebay_quantity_push.add(item.product.id, item.quantity))
            db.add(StockMovement(
                tenant_id=order.tenant_id, product_id=item.product.id, quantity_change=item.quantity,
                reason="order_deleted", reference=order.external_order_ref,
            ))
    db.delete(order)
    db.commit()
    return {"deleted": True, "ebay_quantity_results": ebay_quantity_push.send(db, current_user.tenant_id, stock_changes)}


# ---- cancelling an eBay order from NettoDesk ----

class CancelIn(BaseModel):
    reason: Literal["buyer_asked", "address", "out_of_stock"]
    back_to_stock: bool = True


def _cancellable(db: Session, tenant_id, order_id, lock: bool = False) -> tuple[Order, object]:
    query = db.query(Order).filter(Order.id == order_id, Order.tenant_id == tenant_id)
    order = (query.with_for_update() if lock else query).first()  # two clicks must not cancel twice
    if not order:
        raise HTTPException(status_code=404, detail="Bestellung nicht gefunden.")
    if order.status == "canceled":
        raise HTTPException(status_code=400, detail="Diese Bestellung ist schon storniert.")
    if order_money.fully_refunded(order):
        raise HTTPException(status_code=400, detail="Diese Bestellung ist schon voll erstattet.")
    if not order.ebay_account_id or not order.external_order_ref:
        raise HTTPException(status_code=400, detail="Nur eBay-Bestellungen können hier storniert werden.")
    account = ebay_cancel_service.account_for(db, order)
    if account is None:
        raise HTTPException(status_code=400, detail="Das eBay-Konto dieser Bestellung ist nicht verbunden.")
    return order, account


@router.get("/{order_id}/cancel-check")
def cancel_check(order_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """What a cancellation would do, before the seller confirms. Only reads (from eBay too)."""
    from app.routers.internetmarke import _keep_problem, stamp_of
    order, account = _cancellable(db, current_user.tenant_id, order_id)
    try:
        way = ebay_cancel_service.check(account, order, db)
    except ebay_cancel_service.CancelError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    stamp = stamp_of(db, order)
    problem = _keep_problem(stamp, order, cancelling=True) if stamp is not None else None
    return {
        "way": way["way"], "problem": way["problem"],
        "amount": str(order.ebay_buyer_total) if order.ebay_buyer_total is not None else None,
        "stamp": stamp is not None,
        "stamp_keepable": stamp is not None and problem is None,
        "stamp_problem": problem,
        "stamp_price_cents": stamp.price_cents if stamp is not None else None,
    }


@router.post("/{order_id}/cancel")
def cancel_order(order_id: uuid.UUID, payload: CancelIn,
                 current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Cancels the order at eBay (or refunds it in full when eBay already has it as shipped), then here:
    the order counts as cancelled, its pieces go back on the shelf, and its stamp is kept for the next order."""
    from app.routers.internetmarke import keep_stamp_of_cancelled_order
    order, account = _cancellable(db, current_user.tenant_id, order_id, lock=True)
    try:
        done = ebay_cancel_service.cancel(account, order, payload.reason, db)
    except ebay_cancel_service.CancelError as exc:
        db.rollback()
        raise HTTPException(status_code=502, detail=str(exc))
    order.status = "canceled"
    stock_changes = []
    if payload.back_to_stock and not order.item_returned_to_stock:
        # eBay does not put the quantity back by itself (no relisting was asked for): NettoDesk sends it.
        order.item_returned_to_stock = True
        for item in order.items:
            if item.product is None:
                continue
            item.product.stock_quantity += item.quantity
            stock_changes.append(ebay_quantity_push.add(item.product.id, item.quantity))
            db.add(StockMovement(
                tenant_id=order.tenant_id, product_id=item.product.id, quantity_change=item.quantity,
                reason="manual_correction", reference=f"storno {order.external_order_ref}",
            ))
    stamp = keep_stamp_of_cancelled_order(db, order)
    db.commit()
    return {**done, "status": order.status, "stamp": stamp,
            "ebay_quantity_results": ebay_quantity_push.send(db, current_user.tenant_id, stock_changes)}


# ---- paying back any part of an eBay order that has no return ----

class PayBackIn(BaseModel):
    amount: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    # from refund-check: they stop a second payment by mistake
    refunds_seen: int = Field(ge=0)
    refunded_seen: Decimal = Field(ge=0)
    comment: str = Field(default="", max_length=100)


def _payable(db: Session, tenant_id, order_id, lock: bool = False) -> tuple[Order, object]:
    order, account = _cancellable(db, tenant_id, order_id, lock)
    if db.query(EbayReturn.id).filter(EbayReturn.order_id == order.id).first():
        raise HTTPException(status_code=409, detail="Zu dieser Bestellung ist eine Rückgabe offen. Bitte dort erstatten: "
                                                    "eBay-Zentrale, Rückgaben & Streitfälle.")
    if db.query(EbayInquiry.id).filter(EbayInquiry.order_id == order.id).first():
        raise HTTPException(status_code=409, detail="Der Käufer hat bei eBay gemeldet, dass nichts angekommen ist. "
                                                    "Bitte in dieser Anfrage bei eBay erstatten, sonst zahlst du vielleicht doppelt.")
    return order, account


@router.get("/{order_id}/refund-check")
def refund_check(order_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """What the buyer paid and already got back, from eBay. Only reads."""
    order, account = _payable(db, current_user.tenant_id, order_id)
    try:
        state = ebay_cancel_service.refund_state(account, order, db)
    except ebay_cancel_service.CancelError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"paid": str(state["paid"]), "refunded": str(state["refunded"]), "refunds": state["refunds"],
            "left": str(max(state["paid"] - state["refunded"], Decimal("0")))}


@router.post("/{order_id}/pay-back")
def pay_back(order_id: uuid.UUID, payload: PayBackIn,
             current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Pays a part (or the rest) of the money back at eBay. Only called after the seller confirmed the amount."""
    tenant_id = current_user.tenant_id
    _, account = _payable(db, tenant_id, order_id)
    try:
        ebay_cancel_service.prepare(account, db)
        db.expire_all()  # read the order again once the lock is there
        order, account = _payable(db, tenant_id, order_id, lock=True)
        order.refund_amount = ebay_cancel_service.pay_back(
            account, order, payload.amount, (payload.refunded_seen, payload.refunds_seen), payload.comment.strip(), db)
    except ebay_cancel_service.CancelError as exc:
        db.rollback()
        raise HTTPException(status_code=502, detail=str(exc))
    db.commit()
    return {"refunded": str(order.refund_amount)}
