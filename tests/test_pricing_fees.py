from decimal import Decimal
from types import SimpleNamespace
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from app.services import pricing

D = Decimal
KW = dict(goods_cost=D("0.95"), label_cost=D("1.10"), vat_mode="kleinunternehmer", vat_rate=D("19"))

def test_accessories_net_rate_grossed_up_with_fee_vat():
    b = pricing.breakdown(D("2.98"), fee_percent=D("12"), **KW)
    # (2.98*12% + 0.35) * 1.19 = 0.842... ; effective 14.28% + 0.42 EUR
    assert b["ebay_fees"] == "0.84"
    assert b["fee_percent_effective"] == "14.28"
    assert b["fee_fixed_gross"] == "0.42"
    assert b["fee_includes_vat"] is False

def test_fixed_fee_tier_over_10_eur():
    b = pricing.breakdown(D("20"), fee_percent=D("12"), **KW)
    assert b["fee_fixed_gross"] == "0.54"  # 0.45 * 1.19
    assert b["ebay_fees"] == "3.39"        # (2.40 + 0.45) * 1.19

def test_category_rates():
    assert pricing.category_fee_percent("devices") == D("7")
    assert pricing.category_fee_percent("accessories") == D("12")
    assert pricing.category_fee_percent("standard") == D("14")
    assert pricing.DEFAULT_FEE_PERCENT == D("12")

def test_observed_average_subtracts_gross_fixed_and_is_not_regrossed(monkeypatch):
    import types
    fake = types.ModuleType("app.services.order_money")
    fake.refund = lambda o: D("0")
    fake.revenue = lambda o: D("2.98")
    monkeypatch.setitem(sys.modules, "app.services.order_money", fake)
    # Order 2.98 EUR, eBay charged exactly (12% + 0.35) * 1.19 = 0.842028
    order = SimpleNamespace(status="completed", ebay_fees=D("0.842028"),
                            items=[SimpleNamespace(product_id="p1")],
                            ebay_payment_status="PAID")
    pct, used = pricing.observed_fee_percent([order], "p1")
    assert used == 1 and pct == D("14.3")  # 14.28 effective, not inflated toward 15.7
    b = pricing.breakdown(D("2.98"), fee_percent=pct, fee_includes_vat=True, **KW)
    assert b["fee_percent_effective"] == "14.30"

def test_solve_price_break_even_with_fee_vat():
    price = pricing.solve_price(goods_cost=D("0.95"), label_cost=D("1.10"),
                                fee_percent=D("12"), vat_mode="kleinunternehmer", vat_rate=D("19"))
    b = pricing.breakdown(price, fee_percent=D("12"), **KW)
    assert D(b["profit"]) >= 0
    b_below = pricing.breakdown(price - D("0.01"), fee_percent=D("12"), **KW)
    assert D(b_below["profit"]) <= D("0.01")
