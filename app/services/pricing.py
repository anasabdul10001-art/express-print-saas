"""
Pricing calculator: from unit cost + eBay fees + VAT mode + a profit target to a selling price.

Conventions (same as the accounting overview, see app/routers/accounting.py):
- The selling price, the purchase price, supplier shipping, packaging and the shipping
  label are GROSS amounts (they include VAT where VAT exists).
- vat_mode "kleinunternehmer": no VAT at all, every amount counts as it is.
- vat_mode "regular" (19%): the price contains VAT, so net revenue = price / 1.19.
  Input VAT on the goods and the label is deductible, so those costs count net (cost / 1.19).
  eBay fees are charged on the GROSS price and are NOT treated as deductible (this matches
  the accounting overview, which is the conservative choice). eBay quotes its rates NET
  (zzgl. MwSt): 19% VAT on the fees themselves is a real extra cost, also for
  Kleinunternehmer, so net rates are grossed up by 1.19 here. Only an observed average
  from real orders (fee_includes_vat=True) is already gross and is not grossed up again.

  profit(P) = P/f - (goods + label)/f - (P * fee_pct + fee_fixed) * 1.19
"""

from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

ZERO = Decimal("0")
ONE = Decimal("1")
CENT = Decimal("0.01")
HUNDRED = Decimal("100")

DEFAULT_VAT_RATE = Decimal("19")
# eBay.de 2026, gewerblich, NET rates (zzgl. 19% MwSt on the fees):
# Technik-Geraete 7%, Technik-Zubehoer 12%, Standardkategorien 14%.
CATEGORY_FEE_PERCENT = {
    "devices": Decimal("7"),
    "accessories": Decimal("12"),
    "standard": Decimal("14"),
}
DEFAULT_FEE_CATEGORY = "accessories"  # adapters/cables/card readers: this shop's range
DEFAULT_FEE_PERCENT = CATEGORY_FEE_PERCENT[DEFAULT_FEE_CATEGORY]
DEFAULT_FEE_FIXED = Decimal("0.35")        # net, per order up to 10 EUR
FEE_FIXED_OVER_10 = Decimal("0.45")        # net, per order over 10 EUR
FEE_VAT_FACTOR = ONE + DEFAULT_VAT_RATE / HUNDRED  # VAT on eBay fees: 1.19
# From this many clean orders on, the seller's own average replaces the default percent.
MIN_ORDERS_FOR_AVERAGE = 5


class PricingError(ValueError):
    """The target cannot be reached (fees + margin eat the whole price)."""


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _factor(vat_mode: str, vat_rate: Decimal) -> Decimal:
    return ONE + vat_rate / HUNDRED if vat_mode == "regular" else ONE


def fixed_fee_for(price: Decimal, fee_fixed: Decimal | None = None) -> Decimal:
    """Net fixed fee per order: 0.35 EUR up to 10 EUR order value, 0.45 EUR above."""
    if fee_fixed is not None:
        return fee_fixed
    return DEFAULT_FEE_FIXED if price <= Decimal("10") else FEE_FIXED_OVER_10


def gross_fee_parts(price, fee_percent, fee_fixed=None, fee_includes_vat=False):
    """(effective percent, gross fixed fee, gross total fees) for one sale.

    Net rates (category/manual) get 19% VAT on the fees added; an observed average
    already includes that VAT and passes through unchanged.
    """
    fixed_net = fixed_fee_for(price, fee_fixed)
    factor = ONE if fee_includes_vat else FEE_VAT_FACTOR
    return fee_percent * factor, fixed_net * factor, (price * fee_percent / HUNDRED + fixed_net) * factor


def breakdown(
    price: Decimal,
    *,
    goods_cost: Decimal,
    label_cost: Decimal,
    fee_percent: Decimal,
    fee_fixed: Decimal | None = None,
    fee_includes_vat: bool = False,
    vat_mode: str,
    vat_rate: Decimal,
) -> dict:
    """Everything that happens to one sale at a given gross price."""
    f = _factor(vat_mode, vat_rate)
    net_revenue = price / f
    sales_vat = price - net_revenue
    fee_pct_effective, fee_fixed_gross, fees = gross_fee_parts(price, fee_percent, fee_fixed, fee_includes_vat)
    net_costs = (goods_cost + label_cost) / f
    input_vat = (goods_cost + label_cost) - net_costs
    profit = net_revenue - net_costs - fees
    margin = (profit / net_revenue * HUNDRED) if net_revenue > 0 else ZERO
    return {
        "price": str(money(price)),
        "net_revenue": str(money(net_revenue)),
        "sales_vat": str(money(sales_vat)),
        "ebay_fees": str(money(fees)),
        "fee_percent_net": str(fee_percent),
        "fee_percent_effective": str(fee_pct_effective.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "fee_fixed_gross": str(money(fee_fixed_gross)),
        "fee_includes_vat": fee_includes_vat,
        "goods_and_label_net": str(money(net_costs)),
        "input_vat": str(money(input_vat)),
        "vat_payable": str(money(sales_vat - input_vat)),
        "profit": str(money(profit)),
        "margin_percent": str(margin.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)),
    }


def solve_price(
    *,
    goods_cost: Decimal,
    label_cost: Decimal,
    fee_percent: Decimal,
    fee_fixed: Decimal | None = None,
    fee_includes_vat: bool = False,
    vat_mode: str,
    vat_rate: Decimal,
    target_profit: Decimal | None = None,
    target_margin_percent: Decimal | None = None,
) -> Decimal:
    """Smallest gross price (rounded UP to the cent) that reaches the target.

    With neither target given this is the break-even price (profit 0).
    A margin target is a percentage of NET revenue.
    """
    f = _factor(vat_mode, vat_rate)
    factor = ONE if fee_includes_vat else FEE_VAT_FACTOR
    fee_pct = fee_percent / HUNDRED * factor
    net_costs = (goods_cost + label_cost) / f
    margin = (target_margin_percent or ZERO) / HUNDRED
    profit = target_profit or ZERO

    # profit = P/f - net_costs - (P*fee_pct_net + fixed_net)*1.19 (factor 1 if already gross)
    denominator = (ONE - margin) / f - fee_pct
    if denominator <= 0:
        raise PricingError("Mit diesen Gebühren und diesem Ziel ist kein Preis möglich (Marge zu hoch).")
    # The fixed fee tier depends on the solved price: try the <=10 EUR tier first.
    for fixed_net in ([fee_fixed] if fee_fixed is not None else [DEFAULT_FEE_FIXED, FEE_FIXED_OVER_10]):
        price = ((profit + net_costs + fixed_net * factor) / denominator).quantize(CENT, rounding=ROUND_CEILING)
        if fee_fixed is not None or fixed_fee_for(price) == fixed_net:
            return price
    return price


def round_up_to_ending(price: Decimal, ending: str) -> Decimal:
    """Round UP to the next price ending: 'x.99', 'x.49' (every half euro .49/.99) or 'x.90'."""
    if ending == "x.99":
        steps = [Decimal("0.99")]
    elif ending == "x.49":
        steps = [Decimal("0.49"), Decimal("0.99")]
    elif ending == "x.90":
        steps = [Decimal("0.90")]
    else:
        return price
    whole = price.to_integral_value(rounding="ROUND_FLOOR")
    for base in (whole - 1, whole, whole + 1):
        for step in steps:
            candidate = base + step
            if candidate >= price and candidate >= 0:
                return candidate
    return price


def observed_fee_percent(orders, product_id, fee_fixed: Decimal | None = None):
    """Fee percent eBay really charged, from past orders: (fees - fixed fee) / buyer total.

    ebay_fees (totalFeeAmount) already includes 19% VAT on the fees, so the GROSS fixed
    fee (0.35/0.45 EUR net x 1.19, by order value) is subtracted. The result is an
    effective percent INCLUDING VAT on fees -- never gross it up again.

    For one product, or over all products with product_id None.
    Only clean orders count: a single line item (of this product), fees known, no refund (a refund
    distorts both numbers). Returns (percent rounded to 0.1, number of orders) or (None, 0).
    """
    from app.services import order_money  # local import keeps this module importable without models

    fees = ZERO
    base = ZERO
    used = 0
    for order in orders:
        if order.status == "canceled" or order.ebay_fees is None:
            continue
        if len(order.items) != 1 or (product_id is not None and order.items[0].product_id != product_id):
            continue
        if order_money.refund(order) > 0 or order.ebay_payment_status in ("FULLY_REFUNDED", "PARTIALLY_REFUNDED"):
            continue
        total = order_money.revenue(order)
        if total <= 0:
            continue
        fees += max(order.ebay_fees - fixed_fee_for(total, fee_fixed) * FEE_VAT_FACTOR, ZERO)
        base += total
        used += 1
    if used == 0 or base <= 0:
        return None, 0
    return (fees / base * HUNDRED).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP), used


def usual_fee_percent(orders) -> tuple[Decimal, str, int]:
    """(percent, source, orders used) for a product without sales: the seller's own average over all
    sales ("shop"), or the general default while there are too few of them."""
    average, used = observed_fee_percent(orders, None)
    if average is not None and used >= MIN_ORDERS_FOR_AVERAGE:
        return average, "shop", used
    return DEFAULT_FEE_PERCENT, "default", 0


def category_fee_percent(category: str | None) -> Decimal:
    return CATEGORY_FEE_PERCENT.get(category or DEFAULT_FEE_CATEGORY, DEFAULT_FEE_PERCENT)
