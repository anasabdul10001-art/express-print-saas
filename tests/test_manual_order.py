"""Full manual order (POST /orders with customer, address and shipping).

Two layers:
- Pure unit tests for app/services/manual_order.py and the manual-order
  behaviour of app/services/order_money.py (stdlib only, also runnable
  with `python3 -m unittest tests.test_manual_order` from the repo root
  without a database).
- FastAPI/DB tests through the shared `client`/`register` fixtures from
  tests/conftest.py (need the Postgres test database, like every other
  API test here).

Creating a manual order deliberately does NOT trigger the automatic
customer invoice - that stays the existing behaviour of create_order;
whether a manual order with buyer_email should send one is a product
decision, not something this change invents.
"""

import types
import unittest
import uuid
from decimal import Decimal

from app.services import manual_order, order_money


def full_payload(product_id="p1"):
    return {
        "external_order_ref": "Telefonbestellung",
        "recipient_address": {
            "name": "  Anna Beispiel ",
            "street1": "Musterstraße 12",
            "street2": None,
            "city": "Berlin",
            "state": None,
            "zip": "10115",
            "country_code": "de",
            "phone": "+49 30 123456",
        },
        "buyer_email": "anna@example.de",
        "shipping_service": "Deutsche Post",
        "delivery_amount": "1.80",
        "items": [
            {"product_id": product_id, "quantity": 2, "unit_price": "2.50"},
            {"product_id": "p2", "quantity": 1, "unit_price": None},
        ],
    }


class ManualOrderFieldsTest(unittest.TestCase):
    def test_full_order_is_normalised(self):
        fields = manual_order.manual_order_fields(full_payload())
        self.assertEqual(fields["recipient_name"], "Anna Beispiel")
        self.assertEqual(fields["recipient_street1"], "Musterstraße 12")
        self.assertEqual(fields["recipient_zip"], "10115")
        self.assertEqual(fields["recipient_city"], "Berlin")
        self.assertEqual(fields["recipient_country_code"], "DE")
        self.assertEqual(fields["buyer_email"], "anna@example.de")
        self.assertEqual(fields["shipping_service"], "Deutsche Post")
        self.assertEqual(fields["delivery_amount"], Decimal("1.80"))
        self.assertEqual(fields["items"][0]["unit_price"], Decimal("2.50"))
        self.assertIsNone(fields["items"][1]["unit_price"])

    def test_total_uses_sent_price_fallback_and_shipping(self):
        fields = manual_order.manual_order_fields(full_payload())
        total = manual_order.manual_order_total(
            fields, {"p1": Decimal("2.89"), "p2": Decimal("3.49")}
        )
        # 2 x 2.50 (sent) + 1 x 3.49 (product price) + 1.80 shipping
        self.assertEqual(total, Decimal("10.29"))

    def test_old_client_payload_still_works(self):
        fields = manual_order.manual_order_fields(
            {"external_order_ref": None,
             "items": [{"product_id": "p1", "quantity": 1}]}
        )
        self.assertIsNone(fields["recipient_name"])
        self.assertIsNone(fields["buyer_email"])
        self.assertIsNone(fields["delivery_amount"])
        self.assertIsNone(fields["items"][0]["unit_price"])

    def test_half_address_is_rejected_with_german_message(self):
        payload = full_payload()
        payload["recipient_address"]["zip"] = "  "
        payload["recipient_address"]["city"] = None
        with self.assertRaises(manual_order.ManualOrderError) as ctx:
            manual_order.manual_order_fields(payload)
        self.assertIn("PLZ", str(ctx.exception))
        self.assertIn("Ort", str(ctx.exception))

    def test_bad_email_country_and_money_are_rejected(self):
        for mutate in (
            lambda p: p.update(buyer_email="keine-mail"),
            lambda p: p["recipient_address"].update(country_code="DEU"),
            lambda p: p["recipient_address"].update(country_code="D1"),
            lambda p: p.update(delivery_amount="-1.00"),
            lambda p: p.update(delivery_amount="1.234"),
            lambda p: p.update(delivery_amount="1000000.00"),
            lambda p: p["items"][0].update(unit_price="abc"),
            lambda p: p["items"][0].update(unit_price="-0.01"),
            lambda p: p["items"][0].update(quantity=0),
            lambda p: p["items"][0].update(quantity=100001),
            lambda p: p["items"][0].update(quantity=True),
            lambda p: p.update(items=[]),
            lambda p: p.update(items=[{"product_id": "p1", "quantity": 1}] * 101),
        ):
            payload = full_payload()
            mutate(payload)
            with self.assertRaises(manual_order.ManualOrderError):
                manual_order.manual_order_fields(payload)

    def test_free_shipping_is_zero_not_missing(self):
        payload = full_payload()
        payload["delivery_amount"] = "0"
        fields = manual_order.manual_order_fields(payload)
        self.assertEqual(fields["delivery_amount"], Decimal("0.00"))


def fake_order(**overrides):
    order = types.SimpleNamespace(
        ebay_buyer_total=None,
        ebay_discount=None,
        ebay_delivery_cost=None,
        delivery_amount=None,
        ebay_fees=None,
        ebay_fee_credit=None,
        ebay_payment_status=None,
        shipping_label_cost=None,
        own_label_cost=None,
        label_price_open=False,
        stamp_cost_cents=0,
        refund_amount=None,
        item_returned_to_stock=False,
        return_shipping_cost=None,
        replacements=[],
        items=[
            types.SimpleNamespace(
                unit_price=Decimal("2.50"), purchase_price=Decimal("0.82"),
                quantity=2,
            )
        ],
    )
    for key, value in overrides.items():
        setattr(order, key, value)
    return order


class OrderMoneyTest(unittest.TestCase):
    def test_manual_shipping_counts_into_revenue_and_breakdown(self):
        order = fake_order(delivery_amount=Decimal("1.80"))
        self.assertEqual(order_money.revenue(order), Decimal("6.80"))
        breakdown = order_money.price_breakdown(order)
        self.assertEqual(breakdown["subtotal"], Decimal("5.00"))
        self.assertEqual(breakdown["delivery"], Decimal("1.80"))
        self.assertEqual(breakdown["paid"], Decimal("6.80"))
        # profit: 6.80 revenue - 1.64 goods, no fees/labels yet
        self.assertEqual(order_money.profit(order), Decimal("5.16"))

    def test_old_manual_order_without_shipping_is_unchanged(self):
        order = fake_order()
        self.assertEqual(order_money.revenue(order), Decimal("5.00"))
        self.assertIsNone(order_money.price_breakdown(order))

    def test_manual_free_shipping_still_has_a_breakdown(self):
        order = fake_order(delivery_amount=Decimal("0"))
        self.assertEqual(order_money.revenue(order), Decimal("5.00"))
        breakdown = order_money.price_breakdown(order)
        self.assertEqual(breakdown["delivery"], Decimal("0"))
        self.assertEqual(breakdown["paid"], Decimal("5.00"))

    def test_ebay_total_and_ebay_delivery_still_win(self):
        # delivery_amount (manual) must never leak into an imported
        # order's figures: the eBay paid total and ebay_delivery_cost
        # stay authoritative.
        order = fake_order(
            ebay_buyer_total=Decimal("7.58"),
            ebay_delivery_cost=Decimal("1.80"),
            delivery_amount=Decimal("9.99"),
        )
        self.assertEqual(order_money.revenue(order), Decimal("7.58"))
        self.assertEqual(
            order_money.price_breakdown(order)["delivery"], Decimal("1.80")
        )


# ---------------------------------------------------------------------------
# FastAPI / DB tests (shared fixtures from tests/conftest.py)
# ---------------------------------------------------------------------------

def _make_product(client, headers, **overrides):
    payload = {"sku": "MAN-1", "title": "Manual Order Product",
               "purchase_price": 10, "selling_price": 25, "stock_quantity": 5}
    payload.update(overrides)
    response = client.post("/products", headers=headers, json=payload)
    assert response.status_code in (200, 201), response.text
    return response.json()


def _full_order_payload(product_id):
    payload = full_payload(product_id)
    payload["items"] = [{"product_id": product_id, "quantity": 2,
                         "unit_price": "20.00"}]
    payload["delivery_amount"] = "4.90"
    return payload


def test_full_manual_order_is_stored_and_priced(client, register):
    headers, _ = register()
    product = _make_product(client, headers)

    response = client.post("/orders", headers=headers,
                           json=_full_order_payload(product["id"]))
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["source"] == "manual"
    # An address no longer makes the order look imported.
    assert body["can_delete"] is True
    assert body["recipient_address"]["name"] == "Anna Beispiel"
    assert body["recipient_address"]["street1"] == "Musterstraße 12"
    assert body["recipient_address"]["zip"] == "10115"
    assert body["recipient_address"]["city"] == "Berlin"
    assert body["recipient_address"]["country_code"] == "DE"
    assert body["buyer_email"] == "anna@example.de"
    assert body["shipping_service"] == "Deutsche Post"
    # Sent unit price wins over the product's 25.00; shipping counts in.
    assert Decimal(body["items"][0]["unit_price"]) == Decimal("20.00")
    assert Decimal(body["delivery_amount"]) == Decimal("4.90")
    assert Decimal(body["paid_amount"]) == Decimal("44.90")
    assert Decimal(body["total_amount"]) == Decimal("44.90")
    assert Decimal(body["total_profit"]) == Decimal("24.90")  # 44.90 - 2*10

    # The manual shipping lives in its own column, never in eBay's.
    from app.database import SessionLocal
    from app.models.order import Order

    with SessionLocal() as db:
        stored = db.get(Order, uuid.UUID(body["id"]))
        assert stored.delivery_amount == Decimal("4.90")
        assert stored.ebay_delivery_cost is None
        assert stored.ebay_buyer_total is None
        assert stored.buyer_email == "anna@example.de"

    updated = client.get(f"/products/{product['id']}", headers=headers).json()
    assert updated["stock_quantity"] == 3


def test_old_client_order_is_unchanged(client, register):
    headers, _ = register()
    product = _make_product(client, headers)

    response = client.post(
        "/orders", headers=headers,
        json={"items": [{"product_id": product["id"], "quantity": 1}]})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["recipient_address"] is None
    assert body["buyer_email"] is None
    assert body["shipping_service"] is None
    assert body["delivery_amount"] is None
    assert Decimal(body["total_amount"]) == Decimal("25.00")
    assert Decimal(body["items"][0]["unit_price"]) == Decimal("25.00")


def test_half_address_and_bad_values_are_rejected(client, register):
    headers, _ = register()
    product = _make_product(client, headers)

    payload = _full_order_payload(product["id"])
    payload["recipient_address"]["zip"] = ""
    response = client.post("/orders", headers=headers, json=payload)
    assert response.status_code == 400
    assert "PLZ" in response.json()["detail"]

    payload = _full_order_payload(product["id"])
    payload["buyer_email"] = "keine-mail"
    assert client.post("/orders", headers=headers,
                       json=payload).status_code == 400

    # Schema bounds: negative / 3-decimal / oversized money, huge quantity.
    for mutate in (
        lambda p: p.update(delivery_amount="-1.00"),
        lambda p: p.update(delivery_amount="1.234"),
        lambda p: p["items"][0].update(unit_price="-5.00"),
        lambda p: p["items"][0].update(quantity=100001),
        lambda p: p["items"][0].update(quantity=0),
    ):
        payload = _full_order_payload(product["id"])
        mutate(payload)
        assert client.post("/orders", headers=headers,
                           json=payload).status_code == 422

    # Nothing was created and no stock was touched by any rejection.
    assert client.get("/orders", headers=headers).json() == []
    unchanged = client.get(f"/products/{product['id']}",
                           headers=headers).json()
    assert unchanged["stock_quantity"] == 5


def test_duplicate_rows_cannot_overdraw_stock(client, register):
    headers, _ = register()
    product = _make_product(client, headers)  # stock 5

    payload = _full_order_payload(product["id"])
    payload["items"] = [
        {"product_id": product["id"], "quantity": 3},
        {"product_id": product["id"], "quantity": 3},
    ]
    assert client.post("/orders", headers=headers,
                       json=payload).status_code == 400
    unchanged = client.get(f"/products/{product['id']}",
                           headers=headers).json()
    assert unchanged["stock_quantity"] == 5


def test_manual_order_is_tenant_isolated(client, register):
    headers_a, _ = register()
    headers_b, _ = register()
    product_a = _make_product(client, headers_a)

    # Another tenant cannot order (or even see) tenant A's product.
    response = client.post("/orders", headers=headers_b,
                           json=_full_order_payload(product_a["id"]))
    assert response.status_code == 404

    created = client.post("/orders", headers=headers_a,
                          json=_full_order_payload(product_a["id"]))
    assert created.status_code == 201, created.text
    assert client.get("/orders", headers=headers_b).json() == []
    assert len(client.get("/orders", headers=headers_a).json()) == 1


if __name__ == "__main__":
    unittest.main()
