"""Deutsche Post's price list 6.10 takes over from 6.00 on 1.1.2027 by itself, at midnight Berlin time."""

from datetime import date, datetime, timedelta, timezone

import pytest

from app.services import internetmarke_products, postage_auto
from tests.test_internetmarke import _order_of, _setup, _tiers
from tests.test_print_jobs import _make_product

LAST_OLD_DAY, FIRST_NEW_DAY = date(2026, 12, 31), date(2027, 1, 1)
REMOVED = {41, 1042, 1047, 1048, 10091, 10162, 10166, 11096}


def _prices(day):
    return {p.code: p.price_cents for p in internetmarke_products.available(day)}


class _Clock:
    """Stands in for datetime inside internetmarke_products; only now() is used there."""

    def __init__(self, utc: datetime):
        self.utc = utc

    def now(self, tz=None):
        return self.utc.astimezone(tz)


def _at(monkeypatch, utc: datetime):
    monkeypatch.setattr(internetmarke_products, "datetime", _Clock(utc))


@pytest.mark.parametrize("day,standard,kompakt,gross,maxi", [
    (LAST_OLD_DAY, 95, 110, 180, 290), (FIRST_NEW_DAY, 115, 125, 235, 500), (date(2030, 6, 1), 115, 125, 235, 500)])
def test_prices_of_the_usual_letters_before_and_after_new_year(day, standard, kompakt, gross, maxi):
    prices = _prices(day)
    assert (prices[1], prices[11], prices[21], prices[31]) == (standard, kompakt, gross, maxi)


def test_list_610_has_43_products_kompaktbrief_first_and_no_end_date():
    offered = internetmarke_products.available(FIRST_NEW_DAY)
    assert len(offered) == 43 and sum(p.international for p in offered) == 10
    assert [(p.code, p.price_cents) for p in offered[:2]] == [(11, 125), (21, 235)]
    assert all(p.max_length_mm and p.max_width_mm and p.max_height_mm for p in offered)
    assert internetmarke_products.available(date(2040, 1, 1)) == offered


def test_the_two_lists_never_overlap_and_no_day_is_without_a_list():
    day = date(2026, 12, 1)
    while day <= date(2027, 1, 31):
        codes = [p.code for p in internetmarke_products.available(day)]
        assert codes and len(codes) == len(set(codes)), day
        day += timedelta(days=1)
    assert REMOVED <= set(_prices(LAST_OLD_DAY)) and not REMOVED & set(_prices(FIRST_NEW_DAY))


def test_new_limits_grossbrief_to_1000_g_maxibrief_to_2000_g_but_only_3_cm():
    new = {p.code: p for p in internetmarke_products.available(FIRST_NEW_DAY)}
    assert (new[21].max_weight_g, new[21].max_height_mm) == (1000, 30)
    assert (new[31].max_weight_g, new[31].max_height_mm, new[31].max_length_mm, new[31].max_width_mm) == (
        2000, 30, 381, 305)
    assert (new[10051].name, new[10071].name) == ("Midibrief Intern. GK", "Großbrief Intern. bis 1.000g GK")


@pytest.mark.parametrize("utc,kompakt", [
    (datetime(2026, 12, 31, 22, 59, tzinfo=timezone.utc), 110),  # 23:59 in Berlin
    (datetime(2026, 12, 31, 23, 0, tzinfo=timezone.utc), 125),  # midnight in Berlin, still 2026 in UTC
])
def test_the_switch_happens_at_midnight_berlin_time(monkeypatch, utc, kompakt):
    _at(monkeypatch, utc)
    assert {p.code: p.price_cents for p in internetmarke_products.available()}[11] == kompakt


@pytest.mark.parametrize("weight,tracked,abroad,height_cm,old,new", [
    (40, False, False, None, (11, 110), (11, 125)),
    (600, False, False, None, (31, 290), (21, 235)),  # Großbrief now goes up to 1000 g
    (1500, False, False, None, (41, 510), (31, 500)),  # Maxibrief now goes up to 2000 g
    (1500, False, False, 4, (41, 510), None),  # but no letter is thicker than 3 cm any more
    (600, True, False, None, (1032, 525), (1022, 470)),
    (1500, False, True, None, (10091, 1700), None),  # abroad, letters stop at 1000 g
    (800, False, True, None, (10071, 650), (10071, 680)),
])
def test_the_weight_rule_uses_the_list_of_the_day(monkeypatch, weight, tracked, abroad, height_cm, old, new):
    for day, expected in ((LAST_OLD_DAY, old), (FIRST_NEW_DAY, new)):
        _at(monkeypatch, datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc))
        chosen, reason = postage_auto.choose(weight, tracked, abroad, 10, 10, height_cm)
        assert ((chosen.code, chosen.price_cents) if chosen else None) == expected, day
        assert (reason is None) == (expected is not None)


def test_an_order_planned_in_2026_gets_the_new_price_in_2027(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    monkeypatch.setattr(internetmarke_products, "PRODUCTS", internetmarke_products._load())
    _at(monkeypatch, datetime(2026, 12, 31, 12, tzinfo=timezone.utc))
    product = _make_product(client, headers)
    assert _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 11},
                                             {"min_quantity": 3, "product_code": 41}]).status_code == 200
    small, big = _order_of(client, headers, [(product, 1)]), _order_of(client, headers, [(product, 3)])
    plans = client.get("/internetmarke/orders-plan", headers=headers).json()
    assert (plans[small]["code"], plans[small]["price_cents"]) == (11, 110)
    assert (plans[big]["code"], plans[big]["price_cents"]) == (41, 510)

    _at(monkeypatch, datetime(2027, 1, 1, 8, tzinfo=timezone.utc))
    plans = client.get("/internetmarke/orders-plan", headers=headers).json()
    assert (plans[small]["code"], plans[small]["price_cents"]) == (11, 125)
    # a tier with a stamp that list 6.10 no longer has needs the seller's choice: nothing is bought blindly
    assert plans[big]["ok"] is False and "nicht mehr in der Preisliste" in plans[big]["reason"]
    # the page still showing last year's price cannot buy at it
    stale = client.post(f"/internetmarke/orders/{small}/print-stamp", headers=headers,
                        json={"product_code": 11, "price_cents": 110})
    assert stale.status_code == 409 and post.checkouts == []
    bought = client.post(f"/internetmarke/orders/{small}/print-stamp", headers=headers,
                         json={"product_code": 11, "price_cents": 125})
    assert bought.status_code == 201, bought.text
    assert post.checkouts[0][2:4] == (11, 125)


def test_a_stamp_kept_at_the_2026_price_is_not_used_in_2027(client, register, monkeypatch):
    from tests.test_internetmarke import _buy, _ready
    from tests.test_stamp_own_address import StampPost, _own_address_on, _refund, _second_order
    post = StampPost(monkeypatch)
    monkeypatch.setattr(internetmarke_products, "PRODUCTS", internetmarke_products._load())
    _at(monkeypatch, datetime(2026, 12, 30, 12, tzinfo=timezone.utc))
    headers, order_id = _ready(client, register)
    _own_address_on(client, headers)
    first = _buy(client, headers, order_id, product_code=11, price_cents=110)
    assert first.status_code == 201, first.text
    _refund(order_id)
    assert client.post(f"/internetmarke/purchases/{first.json()['id']}/keep", headers=headers).status_code == 200

    _at(monkeypatch, datetime(2027, 1, 2, 12, tzinfo=timezone.utc))
    # 1,10 EUR is too little postage for a Kompaktbrief in 2027: a new stamp at 1,25 EUR is bought
    later = _buy(client, headers, _second_order(client, headers), product_code=11, price_cents=125)
    assert later.status_code == 201, later.text
    assert [c[2:4] for c in post.checkouts] == [(11, 110), (11, 125)]
    assert later.json()["id"] != first.json()["id"]
