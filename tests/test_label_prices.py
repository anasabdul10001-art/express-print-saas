"""Labels of the own DHL contract and uploaded PDFs count in the result of an order, to the cent."""
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text

from app.config import settings
from app.services.dhl_service import DhlShipmentResult
from tests.test_print_jobs import _connect_production, _make_agent, _make_order, _make_product, _set_recipient_address

PRICES = {"dhl": [{"max_kg": "5", "price": "4.63"}, {"max_kg": "2", "price": "3.87"}], "pdf": None}


def _sql(statement, **values):
    with create_engine(settings.database_url).begin() as conn:
        conn.execute(text(statement), values)


def _order_of(client, headers, order):
    return next(o for o in client.get("/orders", headers=headers).json() if o["id"] == order["id"])


def _print(client, headers, order):
    with patch("app.routers.print_jobs.dhl_service.create_shipment_label",
               return_value=DhlShipmentResult(tracking_number="0034", shipment_number="0034", label_pdf=b"%PDF-1.4 x")):
        response = client.post(f"/print-jobs/order/{order['id']}", headers=headers)
    assert response.status_code == 201, response.text


def _upload(client, headers, order, **data):
    return client.post(f"/print-jobs/order/{order['id']}/upload-label", headers=headers, data=data,
                       files={"file": ("l.pdf", b"%PDF-1.4 x", "application/pdf")})


def _report(client, headers):
    year = date.today().year
    response = client.get("/accounting/summary", headers=headers, params={"start": f"{year}-01-01", "end": f"{year}-12-31"})
    assert response.status_code == 200, response.text
    return response.json()["totals"]


@pytest.mark.parametrize("weight, cost", [(2, "3.87"), (2.001, "4.63"), (5, "4.63")])
def test_a_dhl_label_costs_what_the_contract_says_for_its_weight(client, register, weight, cost):
    headers = register()[0]
    _connect_production(client, headers)
    _make_agent(client, headers)
    assert client.put("/dhl/label-prices", headers=headers, json=PRICES).json()["dhl"][0]["price"] == "3.87"
    order = _make_order(client, headers, _make_product(client, headers, weight_kg=weight))
    _set_recipient_address(order["id"])
    _print(client, headers, order)
    _print(client, headers, order)  # a reprint is not posted twice
    shown = _order_of(client, headers, order)
    assert Decimal(shown["own_label_cost"]) == Decimal(cost) and not shown["label_price_missing"]
    assert Decimal(shown["total_profit"]) == Decimal("10") - Decimal(cost)
    totals = _report(client, headers)
    assert Decimal(totals["shipping_labels"]) == Decimal(cost)
    assert Decimal(totals["net_profit"]) == Decimal(shown["total_profit"])
    assert totals["orders_missing_label_price"] == 0


def test_a_label_without_a_known_price_is_pointed_out_until_it_is_typed_in(client, register):
    headers = register()[0]
    _connect_production(client, headers)
    _make_agent(client, headers)
    client.put("/dhl/label-prices", headers=headers, json=PRICES)
    order = _make_order(client, headers, _make_product(client, headers, weight_kg=9))
    _set_recipient_address(order["id"])
    _print(client, headers, order)
    assert _order_of(client, headers, order)["label_price_missing"]
    assert _report(client, headers)["orders_missing_label_price"] == 1
    fixed = client.patch(f"/orders/{order['id']}/label-cost", headers=headers, json={"cost": "7.19"}).json()
    assert Decimal(fixed["total_profit"]) == Decimal("2.81") and not fixed["label_price_missing"]
    _print(client, headers, order)
    assert Decimal(_order_of(client, headers, order)["own_label_cost"]) == Decimal("7.19")


def test_an_uploaded_label_takes_the_price_given_or_the_one_ebay_reports(client, register):
    headers = register()[0]
    _make_agent(client, headers)
    product = _make_product(client, headers)
    paid, from_ebay = _make_order(client, headers, product), _make_order(client, headers, product)
    assert _upload(client, headers, paid, label_cost="4.49").status_code == 201
    assert _upload(client, headers, paid, label_cost="-1").status_code == 422
    assert _upload(client, headers, from_ebay).status_code == 201
    assert Decimal(_order_of(client, headers, paid)["total_profit"]) == Decimal("5.51")
    assert _order_of(client, headers, from_ebay)["label_price_missing"]
    _sql("UPDATE orders SET shipping_label_cost=4.19 WHERE id=:i", i=from_ebay["id"])
    shown = _order_of(client, headers, from_ebay)
    assert not shown["label_price_missing"] and Decimal(shown["total_profit"]) == Decimal("5.81")


def test_the_label_is_in_the_profit_and_loss_statement_but_not_for_a_canceled_order(client, register):
    headers = register()[0]
    order = _make_order(client, headers, _make_product(client, headers))
    client.patch(f"/orders/{order['id']}/label-cost", headers=headers, json={"cost": "3.87"})
    from app.database import SessionLocal
    from app.models.user import User
    from app.services import euer_service

    def labels():
        with SessionLocal() as db:
            tenant = db.query(User).first().tenant_id
            year = date.today().year
            rows = euer_service.entries(db, tenant, date(year, 1, 1), date(year, 12, 31))[0]
            return sum((r["amount"] for r in rows if r["kind"] == "labels"), Decimal("0"))

    assert labels() == Decimal("3.87")
    _sql("UPDATE orders SET status='canceled'")
    assert labels() == 0


def test_prices_are_checked_and_belong_to_one_account(client, register):
    first, second = register()[0], register()[0]
    for bad in ({"dhl": [{"max_kg": 2, "price": "3.877"}]}, {"dhl": [{"max_kg": 40, "price": 3}]},
                {"dhl": [{"max_kg": 2, "price": 3}, {"max_kg": "2.0", "price": 4}]}):
        assert client.put("/dhl/label-prices", headers=first, json=bad).status_code == 422
    client.put("/dhl/label-prices", headers=first, json=PRICES)
    assert client.get("/dhl/label-prices", headers=second).json() == {"dhl": [], "pdf": None}
    order = _make_order(client, first, _make_product(client, first))
    assert client.patch(f"/orders/{order['id']}/label-cost", headers=second, json={"cost": 1}).status_code == 404
