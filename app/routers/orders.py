import uuid
from zoneinfo import ZoneInfo
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload
from app.core.deps import get_current_user, get_db
from app.models.ebay_inquiry import EbayInquiry
from app.models.ebay_return import EbayReturn
from app.models.internetmarke import InternetmarkePurchase
from app.models.order import Order, OrderItem
from app.models.sales_invoice import SalesInvoice
from app.models.product import Product
from app.models.stock_movement import StockMovement
from app.models.user import User
from app.services import ebay_cancel_service, ebay_quantity_push, order_money
from app.schemas.order import LabelCostUpdate, OrderCreate, OrderItemOut, OrderOut, OrderSummaryOut, PackedUpdate, ProfitHistoryPoint, RecipientAddressOut, RefundUpdate
router = APIRouter(prefix="/orders", tags=["orders"])
def _is_manual(order: Order) -> bool:
    """Typed in by the seller, not imported. The account links alone are not enough: they are
    emptied when an account row is removed, so anything a sales channel sends counts as imported too."""
    from_channel = (
        order.ebay_account_id, order.shopify_account_id, order.amazon_account_id, order.buyer_username,
        order.ordered_at, order.ebay_buyer_total, order.ebay_payment_status, order.recipient_name,
    )
    return all(value is None for value in from_channel)


def _serialize_order(order: Order) -> OrderOut:
    """
    Builds OrderItemOut manually rather than relying on automatic ORM->schema
    mapping, because image_url/shelf_location intentionally come from the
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
                # Prefer the product's CURRENT shelf location; fall back to
                # the order_item's snapshot only if the product was removed.
                shelf_location=(product.shelf_location if product else None) or item.shelf_location,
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

    # Same rules as the accounting page (app/services/order_money.py): what the buyer
    # actually paid, minus refund, fees, goods cost and return shipping.
    if profit_known:
        total_profit = order_money.profit(order)

    return OrderOut(
        id=order.id,
        external_order_ref=order.external_order_ref,
        status=order.status,
        items=items_out,
        total_profit=total_profit if profit_known else None,
        total_amount=order_money.revenue(order) - order_money.refund(order),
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
        tracking_number=order.tracking_number,
        ebay_report_error=order.ebay_report_error if order.status != "shipped" else None,
        packed_at=order.packed_at,
    )
@router.get("", response_model=list[OrderOut])
def list_orders(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Feeds the dashboard's Orders table: thumbnail, name, shelf location, status."""
    orders = (
        db.query(Order)
        .filter(Order.tenant_id == current_user.tenant_id)
        .options(joinedload(Order.items).joinedload(OrderItem.product), joinedload(Order.ebay_account), joinedload(Order.shopify_account), joinedload(Order.amazon_account))
        .order_by(func.coalesce(Order.ordered_at, Order.created_at).desc(), Order.created_at.desc())
        .all()
    )
    return [_serialize_order(o) for o in orders]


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
        .options(joinedload(Order.items))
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
    return OrderSummaryOut(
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
    Creates a real order from actual products the seller owns. Price and
    shelf_location are always pulled fresh from the product at creation
    time - never trusted from the request - so a seller can't be tricked
    into an order with a wrong price, and the shelf_location/purchase_price
    snapshots reflect what was true when the order came in.

    Stock is checked and decremented here too: an order can't be created
    for more units than are currently on hand, and once created, those
    units are immediately removed from stock_quantity. All products are
    checked BEFORE any stock is touched, so a failure on item 3 of 3
    never leaves items 1-2 partially decremented. Each decrement is also
    logged as a StockMovement row for the audit trail.
    """
    products_by_id = {}
    for item_in in payload.items:
        product = (
            db.query(Product)
            .filter(Product.id == item_in.product_id, Product.tenant_id == current_user.tenant_id)
            .first()
        )
        if not product:
            raise HTTPException(status_code=404, detail=f"Produkt {item_in.product_id} nicht gefunden.")
        if product.stock_quantity < item_in.quantity:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Nicht genügend Lagerbestand für '{product.title}': "
                    f"{product.stock_quantity} verfügbar, {item_in.quantity} angefordert."
                ),
            )
        products_by_id[item_in.product_id] = product

    order = Order(tenant_id=current_user.tenant_id, external_order_ref=payload.external_order_ref, status="new")
    db.add(order)
    db.flush()

    for item_in in payload.items:
        product = products_by_id[item_in.product_id]

        db.add(OrderItem(
            order_id=order.id,
            product_id=product.id,
            quantity=item_in.quantity,
            unit_price=product.selling_price,
            purchase_price=product.unit_cost,
            shelf_location=product.shelf_location,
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
        .options(joinedload(Order.items).joinedload(OrderItem.product))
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
        .options(joinedload(Order.items).joinedload(OrderItem.product), joinedload(Order.ebay_account), joinedload(Order.shopify_account), joinedload(Order.amazon_account))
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
