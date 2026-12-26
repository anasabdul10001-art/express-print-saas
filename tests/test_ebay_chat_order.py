"""Matching a conversation to the buyer's order for the chat header."""

from app.routers.ebay_chat import _match_order


def order(ref, buyer="buyer1", account="acc-1", items=(), tracking=None):
    return {"ref": ref, "ordered_at": "2026-12-25T10:00:00+01:00", "status": "shipped",
            "packed": True, "tracking_number": tracking, "buyer": buyer,
            "account_id": account, "item_ids": set(items),
            "items": [{"title": "Adapter", "quantity": 1}],
            "shipping_address": {"name": "Max Muster", "street1": "Hauptstr. 1",
                                 "street2": None, "zip": "04720", "city": "Döbeln",
                                 "state": None, "country_code": "DE"}}


def test_no_order_for_unknown_buyer():
    chat = {"partner": "someone", "account_id": "acc-1", "item_id": "123"}
    assert _match_order(chat, [order("11-11111-11111")]) is None
    assert _match_order(chat, []) is None


def test_item_match_beats_newer_order_of_same_buyer():
    chat = {"partner": "Buyer1", "account_id": "acc-1", "item_id": "123"}
    orders = [order("22-22222-22222", items=("999",)),  # newest first
              order("11-11111-11111", items=("123",), tracking="00340434161094042557")]
    found = _match_order(chat, orders)
    assert found["ref"] == "11-11111-11111"
    assert found["tracking_number"] == "00340434161094042557"
    assert found["shipping_address"]["city"] == "Döbeln"
    assert "buyer" not in found and "item_ids" not in found


def test_newest_order_wins_without_item():
    chat = {"partner": "buyer1", "account_id": "acc-1", "item_id": None}
    orders = [order("22-22222-22222"), order("11-11111-11111")]
    assert _match_order(chat, orders)["ref"] == "22-22222-22222"
