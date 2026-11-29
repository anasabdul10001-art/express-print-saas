"""Invoices whose goods are still on the way."""
from datetime import date, timedelta
from decimal import Decimal

from tests.test_purchases import _book, _cost, _data, _get, _product

TODAY = date.today().isoformat()


def _transit(client, headers, lines, **extra):
    data = _data(lines, in_transit=True, invoice_date=TODAY, **extra)
    r = _book(client, headers, data)
    assert r.status_code == 201, r.text
    return r.json()


def _arrival(purchase, quantities, **extra):
    return {"arrived_on": TODAY, "lines": [{"line_id": line["id"], "quantity": q}
                                           for line, q in zip(purchase["lines"], quantities)], **extra}


def _arrive(client, headers, purchase, body, preview=False):
    tail = "/arrive/preview" if preview else "/arrive"
    return client.post(f"/purchases/{purchase['id']}{tail}", headers=headers, json=body)


def test_in_transit_changes_neither_stock_nor_cost_until_it_arrives(client, register):
    headers, _ = register()
    pid = _product(client, headers, "A", 10, cost=1.0)
    purchase = _transit(client, headers, [(pid, 30, "18.00")])
    assert purchase["in_transit"] is True and purchase["total"] == "18.00"
    assert _get(client, headers, pid)["stock_quantity"] == 10
    assert Decimal(str(_get(client, headers, pid)["purchase_price"])) == Decimal("1.00")

    preview = _arrive(client, headers, purchase, _arrival(purchase, [30]), preview=True)
    assert preview.status_code == 200, preview.text
    assert preview.json()["lines"][0]["new_purchase_price"] == "0.70"
    assert _get(client, headers, pid)["stock_quantity"] == 10
    assert client.get("/purchases", headers=headers).json()[0]["in_transit"] is True

    done = _arrive(client, headers, purchase, _arrival(purchase, [30]))
    assert done.status_code == 200, done.text
    assert done.json()["in_transit"] is False and done.json()["arrived_on"] == TODAY
    assert _cost(client, headers, pid) == (Decimal("0.70"), Decimal("0"), 40)
    # a second click must not add the goods again
    assert _arrive(client, headers, purchase, _arrival(purchase, [30])).status_code == 409
    assert _get(client, headers, pid)["stock_quantity"] == 40


def test_fewer_pieces_and_costs_on_arrival_raise_the_unit_cost(client, register):
    headers, _ = register()
    pid = _product(client, headers, "A", 0)
    # 100 paid for 18.00 + 2.00 shipping, 80 came, 6.00 customs: (2 + 6) / 80 and 18 / 80
    purchase = _transit(client, headers, [(pid, 100, "18.00")], extra_costs="2.00")
    r = _arrive(client, headers, purchase, _arrival(purchase, [80], costs="6.00"))
    assert r.status_code == 200, r.text
    assert r.json()["total"] == "20.00" and r.json()["arrival_costs"] == "6.00"
    assert r.json()["lines"][0]["ordered_quantity"] == 100 and r.json()["lines"][0]["quantity"] == 80
    assert _cost(client, headers, pid) == (Decimal("0.23"), Decimal("0.10"), 80)


def test_cancel_in_transit_and_after_arrival(client, register):
    headers, _ = register()
    pid = _product(client, headers, "A", 10, cost=1.0)
    waiting = _transit(client, headers, [(pid, 30, "18.00")])
    assert client.post(f"/purchases/{waiting['id']}/cancel", headers=headers).status_code == 200
    assert _get(client, headers, pid)["stock_quantity"] == 10
    assert _arrive(client, headers, waiting, _arrival(waiting, [30])).status_code == 409

    arrived = _transit(client, headers, [(pid, 30, "18.00")], invoice_number="A-2")
    assert _arrive(client, headers, arrived, _arrival(arrived, [20])).status_code == 200
    assert client.post(f"/purchases/{arrived['id']}/cancel", headers=headers).status_code == 200
    p = _get(client, headers, pid)
    assert p["stock_quantity"] == 10 and Decimal(str(p["purchase_price"])) == Decimal("1.00")


def test_already_counted_goods_are_not_added_again(client, register):
    headers, _ = register()
    pid = _product(client, headers, "A", 40, cost=1.0)
    purchase = _transit(client, headers, [(pid, 30, "18.00")])
    assert _arrive(client, headers, purchase, _arrival(purchase, [30], add_to_stock=False)).status_code == 200
    assert _cost(client, headers, pid) == (Decimal("0.70"), Decimal("0"), 40)


def test_wrong_arrivals_and_strangers_are_refused(client, register):
    headers, _ = register()
    other, _ = register()
    pid = _product(client, headers, "A", 0)
    purchase = _transit(client, headers, [(pid, 30, "18.00")])
    good = _arrival(purchase, [30])
    assert _arrive(client, other, purchase, good).status_code == 404
    assert _arrive(client, headers, purchase, {**good, "arrived_on": (date.today() + timedelta(days=1)).isoformat()}).status_code == 400
    assert _arrive(client, headers, purchase, {**good, "arrived_on": (date.today() - timedelta(days=1)).isoformat()}).status_code == 400
    assert _arrive(client, headers, purchase, _arrival(purchase, [0])).status_code == 422
    stranger = {**good, "lines": [{"line_id": "00000000-0000-0000-0000-000000000000", "quantity": 30}]}
    assert _arrive(client, headers, purchase, stranger).status_code == 400
    assert _get(client, headers, pid)["stock_quantity"] == 0


def test_paid_invoice_and_arrival_costs_are_each_booked_on_their_day(client, register):
    headers, _ = register()
    pid = _product(client, headers, "A", 0)
    paid = date(date.today().year, 1, 10).isoformat()
    purchase = _book(client, headers, _data([(pid, 10, "20.00")], in_transit=True, invoice_date=paid,
                                            paid_date=paid)).json()

    def goods():
        year = date.today().year
        r = client.get("/accounting/euer/bookings.csv", headers=headers,
                       params={"start": f"{year}-01-01", "end": f"{year}-12-31", "group_by": "month"})
        assert r.status_code == 200, r.text
        return r.text

    assert "20,00" in goods()  # counted when paid, although nothing has arrived
    assert _arrive(client, headers, purchase, _arrival(purchase, [10], costs="3.33")).status_code == 200
    report = goods()
    paid_line = next(line for line in report.splitlines() if "20,00" in line)
    arrival_line = next(line for line in report.splitlines() if "Kosten bei Ankunft" in line)
    assert paid_line.startswith(f"10.01.{date.today().year}")
    assert "3,33" in arrival_line and arrival_line.startswith(date.today().strftime("%d.%m.%Y"))
