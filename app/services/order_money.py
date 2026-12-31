"""One place for what an order is worth, so Orders and Accounting always agree.

- revenue : what the buyer paid according to eBay (items - discount + shipping); for manual
            orders the item prices plus the shipping charged (delivery_amount), and just the
            item prices for orders imported/created before any of this was stored.
- labels  : shipping label bought through eBay, the Deutsche Post stamp bought through NettoDesk, and
            a label of the seller's own DHL contract or an uploaded PDF.
- fees    : eBay fees; a FULLY refunded order gets its fees back from eBay, so they count as 0.
- refund  : money paid back to the buyer.
- goods   : cost of the goods; not a loss when the item came back to stock after a refund.
            Pieces sent again as a replacement (Ersatzlieferung) are goods of this
            same order - the buyer paid once, so revenue never grows, only cost.
- replacement postage paid outside NettoDesk counts in labels; a stamp bought
  through NettoDesk for this order is already in labels via stamp().
"""
from decimal import Decimal

ZERO = Decimal("0")


def items_subtotal(order) -> Decimal:
    """The item prices added up, before any discount and before shipping."""
    return sum(((i.unit_price or ZERO) * i.quantity for i in order.items), ZERO)


def revenue(order) -> Decimal:
    if order.ebay_buyer_total is not None:
        return order.ebay_buyer_total
    # Manual order: the shipping the buyer paid on top of the item prices
    # is revenue too (the invoice shows it as its shipping line).
    return items_subtotal(order) + (getattr(order, "delivery_amount", None) or ZERO)


def price_breakdown(order) -> dict | None:
    """How the item prices become what the buyer paid, for the order card:
    subtotal - discount + delivery = paid. None when eBay never reported a paid
    total (manual orders), so the card shows no invented lines.

    Orders imported before discount/delivery were stored carry neither figure;
    for those the difference between the item prices and the paid total stands
    in as discount (or as shipping the buyer paid, when the paid total is the
    higher one), so old orders explain themselves too. The next sync replaces
    that stand-in with eBay's own figures."""
    paid = order.ebay_buyer_total
    if paid is None:
        # Full manual order: item prices + shipping charged = paid. Older
        # manual orders recorded no shipping (None) and keep no breakdown.
        delivery = getattr(order, "delivery_amount", None)
        if delivery is None:
            return None
        subtotal = items_subtotal(order)
        return {"subtotal": subtotal, "discount": ZERO, "delivery": delivery,
                "paid": subtotal + delivery}
    subtotal = items_subtotal(order)
    discount = getattr(order, "ebay_discount", None)
    delivery = getattr(order, "ebay_delivery_cost", None)
    if discount is None and delivery is None:
        difference = subtotal - paid
        discount = difference if difference > 0 else ZERO
        delivery = -difference if difference < 0 else ZERO
    return {
        "subtotal": subtotal,
        "discount": discount or ZERO,
        "delivery": delivery or ZERO,
        "paid": paid,
    }


def fees(order) -> Decimal:
    """eBay fees minus what eBay gave back on a refund (a fully refunded order ends at 0)."""
    if order.ebay_fee_credit is not None:
        return max((order.ebay_fees or ZERO) - order.ebay_fee_credit, ZERO)
    if order.ebay_payment_status == "FULLY_REFUNDED":
        return ZERO
    return order.ebay_fees or ZERO


def ebay_label(order) -> Decimal:
    """What the seller paid eBay for the shipping label (eBay Finances API); kept even if refunded."""
    return order.shipping_label_cost or ZERO


def stamp(order) -> Decimal:
    """What the Deutsche Post stamp bought through NettoDesk cost (from the seller's Portokasse)."""
    cents = getattr(order, "stamp_cost_cents", None) or 0
    return Decimal(cents) / 100


def own_label(order) -> Decimal:
    """A label bought outside eBay and NettoDesk: own DHL contract or uploaded PDF."""
    return order.own_label_cost or ZERO


def label_price_missing(order) -> bool:
    """A label was printed whose price is not known yet. eBay reports its own labels a little later."""
    return bool(order.label_price_open) and order.own_label_cost is None and order.shipping_label_cost is None


def replacements(order) -> list:
    return list(getattr(order, "replacements", None) or [])


def replacement_goods(order) -> Decimal:
    """Cost of the pieces sent again; unknown unit costs count 0 (flagged in the UI)."""
    return sum((r.goods_cost for r in replacements(order)), ZERO)


def replacement_postage(order) -> Decimal:
    """Replacement postage paid outside NettoDesk/eBay (never the NettoDesk stamp)."""
    return sum(((r.postage_cost or ZERO) for r in replacements(order)), ZERO)


def replacement_cost(order) -> Decimal:
    return replacement_goods(order) + replacement_postage(order)


def labels(order) -> Decimal:
    """All postage of the order; kept even if refunded."""
    return ebay_label(order) + stamp(order) + own_label(order) + replacement_postage(order)


def refund(order) -> Decimal:
    return order.refund_amount or ZERO


def fully_refunded(order) -> bool:
    """The buyer got everything back, so there is nothing left to ship."""
    if order.ebay_payment_status == "FULLY_REFUNDED":
        return True
    return revenue(order) > 0 and refund(order) >= revenue(order)


def original_goods(order) -> Decimal:
    """Cost of the pieces first sent. No loss when they came back resellable
    after a refund; replacement pieces are counted separately (see goods())."""
    if order.item_returned_to_stock and refund(order) > 0:
        return ZERO
    return sum(((i.purchase_price or ZERO) * i.quantity for i in order.items), ZERO)


def goods(order) -> Decimal:
    # Pieces sent as a replacement left the shelf for good either way.
    return original_goods(order) + replacement_goods(order)


def profit(order) -> Decimal:
    """Net result of one order by the same rules the accounting page uses."""
    return (
        revenue(order) - refund(order) - fees(order) - goods(order) - labels(order)
        - (order.return_shipping_cost or ZERO)
    )
