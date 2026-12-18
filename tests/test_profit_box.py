"""The profit per piece is shown inside the product form and the new-listing form, with the server's math."""
from decimal import Decimal
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "frontend" / "app"


def test_both_forms_show_the_profit_box():
    for page, box in {"products": "profit-box", "new-listing": "profit_box"}.items():
        html = (APP / f"{page}.html").read_text(encoding="utf-8")
        assert '<script src="profit-box.js"></script>' in html
        assert f'<div id="{box}"' in html
    assert "/pricing/calculate" in (APP / "profit-box.js").read_text(encoding="utf-8")


def test_calculate_without_a_target_gives_profit_and_minimum_price(client, register):
    headers, _ = register()
    # The request the box sends: costs 2.00 + 0.30 + 0.20, postage 1.10, fee 11 %, price 9.99.
    r = client.post("/pricing/calculate", headers=headers, json={
        "purchase_price": "2.00", "supplier_shipping_cost": "0.30", "packaging_cost": "0.20",
        "label_cost": "1.10", "fee_percent": "11", "check_price": "9.99"})
    assert r.status_code == 200, r.text
    sale = r.json()["at_check_price"]
    # 9.99 - 2.50 - 1.10 - (1.0989 + 0.35) = 4.9411
    assert Decimal(sale["profit"]) == Decimal("4.94") and Decimal(sale["ebay_fees"]) == Decimal("1.45")
    # (3.60 + 0.35) / 0.89 = 4.4382, rounded up
    assert Decimal(r.json()["break_even_price"]) == Decimal("4.44")
