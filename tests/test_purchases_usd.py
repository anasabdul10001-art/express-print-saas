"""Dollar invoices: converted once to euros, by the euros paid or by the ECB rate."""
import json
from datetime import date
from decimal import Decimal

import pytest

from app.services import fx_service, invoice_ai_service
from tests.test_purchases import _book, _cost, _data, _product


def _usd(lines, **extra):
    return _data(lines, currency="USD", **extra)


def test_the_euros_paid_set_the_cost_of_every_piece(client, register):
    headers, _ = register()
    a = _product(client, headers, "A", 0)
    b = _product(client, headers, "B", 0)
    # 400 + 80 goods + 20 shipping = 500 $, the bank took 450 €: every dollar is 0.90 €
    data = _usd([(a, 200, "400.00"), (b, 80, "80.00")], extra_costs="20.00", expected_total="500.00",
                eur_total="450.00")
    preview = client.post("/purchases/preview", headers=headers, json=data).json()
    assert preview["total"] == "450.00"
    r = _book(client, headers, data)
    assert r.status_code == 201, r.text
    assert r.json()["total"] == "450.00"
    assert r.json()["fx"] == {"currency": "USD", "original_total": "500.00", "exchange_rate": "1.111111",
                              "rate_source": "invoice", "rate_date": None}
    assert client.get("/purchases", headers=headers).json()[0]["fx"] == r.json()["fx"]
    assert _cost(client, headers, a)[0] == Decimal("1.80")
    assert _cost(client, headers, b)[0] == Decimal("0.90")


def test_ecb_rate_of_the_chosen_day(client, register, monkeypatch):
    headers, _ = register()
    pid = _product(client, headers, "A", 0)
    asked = []

    def rate(day):
        asked.append(day)
        return Decimal("1.2500"), date(2026, 11, 20)

    monkeypatch.setattr(fx_service, "ecb_rate", rate)
    r = _book(client, headers, _usd([(pid, 10, "25.00")], rate_date="2026-11-22"))
    assert r.status_code == 201, r.text
    assert asked == [date(2026, 11, 22)]
    assert r.json()["total"] == "20.00"
    assert r.json()["fx"]["rate_source"] == "ecb" and r.json()["fx"]["rate_date"] == "2026-11-20"
    assert _cost(client, headers, pid)[0] == Decimal("2.00")


def test_rate_not_available_books_nothing(client, register, monkeypatch):
    headers, _ = register()
    pid = _product(client, headers, "A", 5, cost=1.0)

    def broken(day):
        raise fx_service.RateError("nicht abrufbar")

    monkeypatch.setattr(fx_service, "ecb_rate", broken)
    assert _book(client, headers, _usd([(pid, 10, "25.00")], rate_date="2026-11-20")).status_code == 502
    assert client.get("/purchases", headers=headers).json() == []
    assert client.get("/purchases/exchange-rate?day=2026-11-20", headers=headers).status_code == 502


@pytest.mark.parametrize("extra", [{}, {"eur_total": "22.00", "rate_date": "2026-11-20"},
                                   {"eur_total": "250.00"}, {"eur_total": "2.50"}])
def test_missing_double_or_implausible_conversion_is_refused(client, register, extra):
    headers, _ = register()
    pid = _product(client, headers, "A", 0)
    assert _book(client, headers, _usd([(pid, 10, "25.00")], **extra)).status_code == 422


def test_a_euro_invoice_is_not_converted(client, register):
    headers, _ = register()
    pid = _product(client, headers, "A", 0)
    r = _book(client, headers, _data([(pid, 10, "25.00")]))
    assert r.json()["total"] == "25.00" and r.json()["fx"] is None


def test_split_is_exact_to_the_cent():
    parts = fx_service.split([Decimal("1"), Decimal("1"), Decimal("1"), Decimal("0")], Decimal("1.00"))
    assert sum(parts) == Decimal("1.00") and parts[-1] == 0 and all(p >= 0 for p in parts)


def test_reading_the_ecb_answer_takes_the_last_day_up_to_the_chosen_one(monkeypatch):
    class Answer:
        text = "TIME_PERIOD,OBS_VALUE\n2026-11-19,1.1000\n2026-11-20,1.0990\n"

        def raise_for_status(self):
            pass

    monkeypatch.setattr(fx_service.httpx, "get", lambda *a, **k: Answer())
    assert fx_service.ecb_rate(date(2026, 11, 22)) == (Decimal("1.0990"), date(2026, 11, 20))
    with pytest.raises(fx_service.RateError):
        fx_service.ecb_rate(date(2999, 1, 1))


@pytest.mark.parametrize("currency,paid,expected", [("USD", 450, Decimal("450.00")), ("USD", None, None),
                                                    ("EUR", 450, None)])
def test_euros_printed_on_a_dollar_invoice_are_read(currency, paid, expected):
    answer = json.dumps({"lines": [{"description": "Kabel", "quantity": 1, "line_total": 500}],
                         "currency": currency, "total": 500, "paid_eur": paid})
    assert invoice_ai_service.parse(answer, 0)["paid_eur"] == expected
