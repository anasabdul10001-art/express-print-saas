"""
Letter products that can be bought: product code, price and size limits.

The tables come from Deutsche Post's partner price lists (developer.dhl.com, INTERNETMARKE downloads,
"Produkt-/Preisliste für Partner"), converted with scripts/internetmarke_price_list.py:

- internetmarke_ppl600.json: list 6.00 ("PPL60_EPORTO_komplett_20260513"), 51 products, until 31.12.2026.
- internetmarke_ppl610.json: list 6.10 ("20261116_PARTNER_PPL61"), 43 products, from 1.1.2027. It has
  no end date: it stays valid until a newer list is added here.

Checkout must send the exact current price, so only the list valid today (Berlin time) is offered: the
switch to a new list happens by itself at midnight, and a price from an older list is never sent.
Kompaktbrief is listed first and Großbrief second; the first domestic one is preselected when buying.
"""

import json
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Product:
    code: int
    name: str
    price_cents: int
    valid_from: date
    valid_to: date
    international: bool = False
    tracking: bool = False
    contract_required: bool = False
    min_length_mm: int | None = None
    max_length_mm: int | None = None
    min_width_mm: int | None = None
    max_width_mm: int | None = None
    max_height_mm: int | None = None
    min_weight_g: int | None = None
    max_weight_g: int | None = None
    note: str = ""


# Oldest first. A new list gets its own file (with --from its first day) and the one before it an end
# date (--to the day before), so that two lists never overlap.
PRICE_LISTS = ("internetmarke_ppl600.json", "internetmarke_ppl610.json")


def _load() -> tuple[Product, ...]:
    products = []
    for name in PRICE_LISTS:
        rows = json.loads(Path(__file__).with_name(name).read_text(encoding="utf-8"))
        products += [Product(**{**row, "valid_from": date.fromisoformat(row["valid_from"]),
                                "valid_to": date.fromisoformat(row["valid_to"])}) for row in rows]
    return tuple(products)


PRODUCTS: tuple[Product, ...] = _load()


def available(today: date | None = None) -> list[Product]:
    today = today or datetime.now(ZoneInfo("Europe/Berlin")).date()
    return [p for p in PRODUCTS if p.valid_from <= today <= p.valid_to]
