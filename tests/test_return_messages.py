"""Fixed messages about a return: which one fits, the seller's own list, and sending one."""

import httpx
import pytest

from app.services import return_message_service as messages
from tests.test_ebay_returns import RETURN_ID, FakeEbay, _member, _Resp, shop  # noqa: F401 - fixture


def _list(client, headers):
    return client.get("/ebay/returns", headers=headers).json()


def _send(client, shop, text="Hallo"):  # noqa: F811
    return client.post(f"/ebay/returns/{shop[2]}/{RETURN_ID}/message", headers=shop[0], json={"text": text})


@pytest.mark.parametrize("status, refunded, expected", [
    ("RETURN_REQUESTED", False, "requested"), ("READY_FOR_SHIPPING", False, "accepted"),
    ("ITEM_SHIPPED", False, "on_way"), ("ITEM_DELIVERED", False, "arrived"), ("ITEM_DELIVERED", True, "refunded"),
    ("CLOSED", True, "refunded"), ("CLOSED", False, None), ("ESCALATED", False, None), (None, False, None)])
def test_stage(status, refunded, expected):
    assert messages.stage(status, refunded) == expected


def test_every_stage_has_a_default_text_that_can_be_sent_as_it_is():
    assert {m["stage"] for m in messages.DEFAULTS} == set(messages.STAGES)
    assert len(messages._MEANING) == len(messages.DEFAULTS)
    for m in messages.DEFAULTS:
        assert len(m["text"]) <= messages.MAX_TEXT and not set(m["text"]) & set("[]{}")


def test_list_names_the_stage_and_the_default_messages(client, shop, monkeypatch):  # noqa: F811
    FakeEbay(monkeypatch, _member(status="ITEM_SHIPPED"))
    out = _list(client, shop[0])
    assert out["items"][0]["stage"] == "on_way" and "status_code" not in out["items"][0]
    assert [m["label"] for m in out["messages"]] == [m["label"] for m in messages.DEFAULTS]
    assert all(m["ar"] for m in out["messages"])


def test_the_seller_keeps_an_own_list(client, register, shop, monkeypatch):  # noqa: F811
    FakeEbay(monkeypatch, _member())
    own = [{"label": " Kurz ", "stage": "arrived", "text": "Ist da."}]
    saved = client.put("/ebay/returns/messages", headers=shop[0], json={"messages": own})
    assert saved.status_code == 200, saved.text
    expected = [{"label": "Kurz", "stage": "arrived", "text": "Ist da.", "ar": None}]
    assert saved.json()["messages"] == expected == _list(client, shop[0])["messages"]
    assert client.put("/ebay/returns/messages", headers=shop[0], json={"messages": []}).json()["messages"] == []
    stranger, _ = register()  # another seller still has the defaults
    assert len(client.put("/ebay/returns/messages", headers=stranger, json={"messages": None}).json()["messages"]) == len(messages.DEFAULTS)
    assert _list(client, shop[0])["messages"] == []
    assert len(client.put("/ebay/returns/messages", headers=shop[0], json={"messages": None}).json()["messages"]) == len(messages.DEFAULTS)


@pytest.mark.parametrize("bad", [
    {"label": "", "stage": "arrived", "text": "x"}, {"label": "x", "stage": "other", "text": "x"},
    {"label": "x", "stage": "arrived", "text": "  "}, {"label": "x", "stage": "arrived", "text": "x" * 1001}])
def test_unusable_messages_are_refused(client, shop, bad):  # noqa: F811
    assert client.put("/ebay/returns/messages", headers=shop[0], json={"messages": [bad]}).status_code == 422


def test_sending_goes_into_the_return_at_ebay(client, shop, monkeypatch):  # noqa: F811
    ebay = FakeEbay(monkeypatch, _member(), answer=_Resp(200, None))  # eBay answers without a body
    done = _send(client, shop, "  Ihre Rücksendung ist da.\n\nViele Grüße ")
    assert done.status_code == 200, done.text
    ((url, headers, body),) = ebay.posts
    assert url.endswith(f"/post-order/v2/return/{RETURN_ID}/send_message") and headers["Authorization"] == "IAF tok"
    assert body == {"message": {"content": "Ihre Rücksendung ist da.\n\nViele Grüße"}}


def test_what_goes_wrong_is_said(client, register, shop, monkeypatch):  # noqa: F811
    ebay = FakeEbay(monkeypatch, _member(), answer=_Resp(400, {"errors": [{"message": "Nope"}]}))
    assert "Nope" in _send(client, shop).json()["detail"]
    ebay.answer = httpx.ReadTimeout("slow")  # may have arrived
    assert "prüfen" in _send(client, shop).json()["detail"]
    sent = len(ebay.posts)
    assert _send(client, shop, "   ").status_code == 422
    stranger, _ = register()
    assert _send(client, (stranger, None, shop[2])).status_code == 404
    ebay.members = [_member(buyerLoginName="Shop")]  # the seller's own purchase
    assert _send(client, shop).status_code == 502
    ebay.members = []
    assert _send(client, shop).status_code == 502
    assert len(ebay.posts) == sent
