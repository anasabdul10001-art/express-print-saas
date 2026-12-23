"""eBay's own money figures drive revenue, refunds and fees (reconciled against Seller Hub)."""
from decimal import Decimal

from app.models.order import Order, OrderItem
from app.services import order_money
from app.services.ebay_order_service import _apply_amounts, _fill_missing_buyer_totals, _unit_price


def _fully_refunded_with_discount():
    # real order 21-15411-18885: 4 x 2.49, multi-buy discount -2.52, fully refunded
    return {
        "orderPaymentStatus": "FULLY_REFUNDED",
        "pricingSummary": {"priceSubtotal": {"value": "9.96"}, "priceDiscount": {"value": "-2.52"}, "total": {"value": "7.44"}},
        "paymentSummary": {"refunds": [{"amount": {"value": "5.96"}}], "totalDueSeller": {"value": "0.0"}},
    }


def test_fully_refunded_order_nets_to_zero():
    order = Order(ebay_fees=Decimal("1.48"))
    order.items = [OrderItem(quantity=4, unit_price=Decimal("2.49"), purchase_price=Decimal("0"))]
    _apply_amounts(order, _fully_refunded_with_discount())
    assert order.ebay_buyer_total == Decimal("7.44") and order.ebay_payout == Decimal("0.00")
    assert order.refund_amount == Decimal("7.44")  # buyer got everything back, not eBay's fee-net 5.96
    assert order_money.fees(order) == 0  # eBay returned the fee
    assert order_money.revenue(order) - order_money.refund(order) - order_money.fees(order) == 0


def test_partial_refund_keeps_fee_and_shipping_counts_as_revenue():
    # real order 20-15414-71177: 2.99 + 1.10 shipping, refund 0.94, fee 1.00, payout 2.15
    order = Order(ebay_fees=Decimal("1.00"))
    order.items = [OrderItem(quantity=1, unit_price=Decimal("2.99"), purchase_price=Decimal("0"))]
    _apply_amounts(order, {
        "orderPaymentStatus": "PARTIALLY_REFUNDED",
        "pricingSummary": {"total": {"value": "4.09"}},
        "paymentSummary": {"refunds": [{"amount": {"value": "0.94"}}], "totalDueSeller": {"value": "2.15"}},
    })
    assert order_money.revenue(order) == Decimal("4.09")
    assert order.refund_amount == Decimal("0.94")
    assert order_money.revenue(order) - order_money.refund(order) - order_money.fees(order) == Decimal("2.15")


def test_unit_price_is_actual_line_price():
    assert _unit_price({"lineItemCost": {"value": "5.78"}}, 2) == Decimal("2.89")


def test_manual_order_falls_back_to_item_prices():
    order = Order()
    order.items = [OrderItem(quantity=2, unit_price=Decimal("3.00"))]
    assert order_money.revenue(order) == 6


def _sale(ref, basis):
    return {"orderId": ref, "totalFeeBasisAmount": {"value": basis}}


def test_missing_buyer_total_comes_from_the_sale_transaction():
    # eBay's order list no longer returned this order, so only 4 x 2.49 was known, not the 7.44 paid
    order = Order(refund_amount=Decimal("7.44"))
    order.items = [OrderItem(quantity=4, unit_price=Decimal("2.49"))]
    assert not order_money.fully_refunded(order)
    assert _fill_missing_buyer_totals([_sale("A", "7.44")], {"A": order}.get) == 1
    assert order_money.revenue(order) == Decimal("7.44") and order_money.fully_refunded(order)


def test_sale_transaction_never_overrides_or_guesses_a_buyer_total():
    known, split, empty = Order(ebay_buyer_total=Decimal("4.09")), Order(), Order()
    orders = {"K": known, "S": split, "E": empty}
    sales = [_sale("K", "9.00"), _sale("S", "2.00"), _sale("S", "3.00"), {"orderId": "E"}, _sale("unknown", "1.00")]
    assert _fill_missing_buyer_totals(sales, orders.get) == 0
    assert known.ebay_buyer_total == Decimal("4.09") and split.ebay_buyer_total is None and empty.ebay_buyer_total is None


def test_discount_and_delivery_are_stored_and_shown_in_the_breakdown():
    # real order 23-15575-33567: 5 x 2.48, 25% multi-buy discount -3.10, buyer paid 9.30,
    # fees 1.75, one stamp 1.10, goods 5 x 0.10 -> margin 5.95
    order = Order(ebay_fees=Decimal("1.75"))
    order.items = [OrderItem(quantity=5, unit_price=Decimal("2.48"), purchase_price=Decimal("0.10"))]
    _apply_amounts(order, {
        "orderPaymentStatus": "PAID",
        "pricingSummary": {
            "priceSubtotal": {"value": "12.40"},
            "priceDiscount": {"value": "-3.10"},
            "deliveryCost": {"value": "0.00"},
            "total": {"value": "9.30"},
        },
        "paymentSummary": {"totalDueSeller": {"value": "7.55"}},
    })
    assert order.ebay_discount == Decimal("3.10")  # stored positive
    assert order.ebay_delivery_cost == Decimal("0.00")
    breakdown = order_money.price_breakdown(order)
    assert breakdown == {
        "subtotal": Decimal("12.40"), "discount": Decimal("3.10"),
        "delivery": Decimal("0.00"), "paid": Decimal("9.30"),
    }
    assert breakdown["subtotal"] - breakdown["discount"] + breakdown["delivery"] == breakdown["paid"]
    assert order_money.original_goods(order) == Decimal("0.50")
    # margin unchanged: paid - fees - stamp - goods (stamp stands in via own label here)
    order.own_label_cost = Decimal("1.10")
    assert order_money.profit(order) == Decimal("5.95")


def test_order_without_discount_has_no_discount_line():
    order = Order(ebay_fees=Decimal("1.00"))
    order.items = [OrderItem(quantity=1, unit_price=Decimal("2.99"), purchase_price=Decimal("0.10"))]
    _apply_amounts(order, {
        "orderPaymentStatus": "PAID",
        "pricingSummary": {
            "priceSubtotal": {"value": "2.99"},
            "deliveryCost": {"value": "1.10"},
            "total": {"value": "4.09"},
        },
        "paymentSummary": {"totalDueSeller": {"value": "3.09"}},
    })
    breakdown = order_money.price_breakdown(order)
    assert breakdown["discount"] == 0 and breakdown["delivery"] == Decimal("1.10")
    assert breakdown["paid"] == Decimal("4.09")


def test_old_order_without_stored_discount_still_explains_itself():
    # imported before discount/delivery were stored: only the paid total is known
    order = Order(ebay_buyer_total=Decimal("9.30"))
    order.items = [OrderItem(quantity=5, unit_price=Decimal("2.48"), purchase_price=Decimal("0.10"))]
    breakdown = order_money.price_breakdown(order)
    assert breakdown["discount"] == Decimal("3.10") and breakdown["delivery"] == 0
    # and the other way round: buyer paid shipping on top of the item price
    order2 = Order(ebay_buyer_total=Decimal("4.09"))
    order2.items = [OrderItem(quantity=1, unit_price=Decimal("2.99"))]
    breakdown2 = order_money.price_breakdown(order2)
    assert breakdown2["discount"] == 0 and breakdown2["delivery"] == Decimal("1.10")
    # manual order without a paid total: no invented lines
    assert order_money.price_breakdown(Order(items=[OrderItem(quantity=1, unit_price=Decimal("2.99"))])) is None


def test_orders_card_shows_discount_paid_and_goods_lines():
    from pathlib import Path
    html = (Path(__file__).resolve().parent.parent / "frontend/app/orders.html").read_text()
    for marker in ("order.discount_amount", "order.paid_amount", "order.goods_cost",
                   't("orders.discount")', 't("orders.paid")', 't("orders.goodsCost")'):
        assert marker in html
    # zero lines stay hidden
    assert "Number(order.discount_amount) > 0" in html
