"""
Picks the cheapest stamp that fits an order from its weight: pieces x piece weight + packaging weight.
Only the common letter formats are considered; the seller can always set own tiers per product instead.
"""

from app.services import internetmarke_products

# Cheapest first wins, so the order here does not matter. A code missing from today's price list is skipped:
# 41, 1042, 10091 and 11096 end with list 6.00 on 31.12.2026. From 1.1.2027 (list 6.10) Großbrief (21, 1022)
# goes up to 1000 g and Maxibrief (31, 1032) up to 2000 g, both at most 3 cm thick; abroad stops at 1000 g.
DOMESTIC = (11, 21, 31, 41)
DOMESTIC_TRACKED = (1012, 1022, 1032, 1042)  # Einschreiben Einwurf
ABROAD = (10011, 10051, 10071, 10091)
ABROAD_TRACKED = (11016, 11056, 11076, 11096)


def total_weight_g(piece_weight_g: float, packaging_g: float, quantity: int) -> int:
    return round(piece_weight_g * quantity + packaging_g)


def choose(weight_g: int, tracked: bool, abroad: bool, length_cm=None, width_cm=None, height_cm=None):
    """(Product, None) or (None, reason in German)."""
    codes = (ABROAD_TRACKED if tracked else ABROAD) if abroad else (DOMESTIC_TRACKED if tracked else DOMESTIC)
    available = {p.code: p for p in internetmarke_products.available()}
    fits = []
    for code in codes:
        p = available.get(code)
        if not p or p.contract_required:
            continue
        if p.max_weight_g is not None and weight_g > p.max_weight_g:
            continue
        if height_cm and p.max_height_mm is not None and height_cm * 10 > p.max_height_mm:
            continue
        if length_cm and width_cm and p.max_length_mm is not None and p.max_width_mm is not None:
            long_side, short_side = max(length_cm, width_cm) * 10, min(length_cm, width_cm) * 10
            if long_side > p.max_length_mm or short_side > p.max_width_mm:
                continue
        fits.append(p)
    if not fits:
        return None, f"Für {weight_g} g gibt es kein passendes Porto - bitte das Porto selbst wählen."
    return min(fits, key=lambda p: p.price_cents), None
