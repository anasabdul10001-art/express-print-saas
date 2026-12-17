"""Pieces of an order that a sales channel cancelled go back on the shelf."""

from sqlalchemy.orm import Session

from app.models.order import Order
from app.models.stock_movement import StockMovement


def give_back(db: Session, order: Order, sale_reason: str) -> None:
    """Only what the import of this order really took out, and only once."""
    if order.item_returned_to_stock or not db.query(StockMovement.id).filter(
            StockMovement.tenant_id == order.tenant_id, StockMovement.reason == sale_reason,
            StockMovement.reference == order.external_order_ref).first():
        return
    order.item_returned_to_stock = True
    for item in order.items:
        if item.product is not None:
            item.product.stock_quantity += item.quantity
            db.add(StockMovement(tenant_id=order.tenant_id, product_id=item.product_id, quantity_change=item.quantity,
                                 reason="order_canceled", reference=order.external_order_ref))
