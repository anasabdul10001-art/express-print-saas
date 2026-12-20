"""What a shipping label costs that was bought outside eBay and NettoDesk.

DHL bills labels of the seller's own contract by invoice and its shipping API reports no price, so the
seller enters the contract prices once, by weight. An uploaded PDF has no known price at all: the seller
types it in, or sets one price that is suggested for every upload. Where no price is known the order says
so (Order.label_price_open) instead of silently showing a result that is too high.
"""
from decimal import Decimal


def settings_of(tenant) -> dict:
    stored = tenant.label_prices or {}
    return {"dhl": stored.get("dhl") or [], "pdf": stored.get("pdf")}


def dhl_price(tenant, weight_kg) -> Decimal | None:
    """The contract price of the lightest tier this weight fits in; None if there is none."""
    for tier in sorted(settings_of(tenant)["dhl"], key=lambda t: Decimal(t["max_kg"])):
        if Decimal(weight_kg) <= Decimal(tier["max_kg"]):
            return Decimal(tier["price"])
    return None


def book(order, price: Decimal | None) -> None:
    """Puts the price of a new label on the order. A reprint replaces it: DHL bills a label once it is
    in the post, not when it is created. Without a price, one typed in before stays."""
    if price is not None:
        order.own_label_cost = price
    order.label_price_open = order.own_label_cost is None
