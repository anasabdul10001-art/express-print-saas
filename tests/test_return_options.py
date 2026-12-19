"""The other answers to a return (part of the money, decline, return number, eBay steps in) and paying
back a part of an order that has no return."""

import json
import uuid
from decimal import Decimal

import pytest

from app.database import SessionLocal
from app.models.ebay_inquiry import EbayInquiry
from app.models.ebay_return import EbayReturn
from app.models.order import Order
from app.services import ebay_cancel_service
from tests.test_ebay_returns import DETAIL, RETURN_ID, FakeEbay, _member, _post, _Resp, shop  # noqa: F401 - fixture

EUR = "EUR"


def _open(client, shop, monkeypatch, *options, member=None, **kw):  # noqa: F811
    ebay = FakeEbay(monkeypatch, _member(options=options, **(member or {})), **kw)
    (item,) = client.get("/ebay/returns", headers=shop[0]).json()["items"]
    return ebay, item


def _detail(least):
    parts = [dict(p) for p in DETAIL["detail"]["refundInfo"]["estimatedRefundDetail"]["itemizedRefundDetails"]]
    parts[0]["minAmount"] = {"value": least, "currency": EUR}
    parts[1]["minAmount"] = {"value": 0.5, "currency": EUR}  # the postage is never reduced here
    return {"detail": {"refundInfo": {"estimatedRefundDetail": {"itemizedRefundDetails": parts}}}}


def test_offering_a_part_of_the_money(client, shop, monkeypatch):  # noqa: F811
    ebay, item = _open(client, shop, monkeypatch, "SELLER_OFFER_PARTIAL_REFUND", "SELLER_DECLINE_REQUEST")
    assert item["actions"] == ["partial", "decline"]
    assert _post(client, shop, action="partial", amount="3.72").status_code == 409  # eBay's full amount was not seen
    assert _post(client, shop, action="partial", amount="3.72", total="7.00").status_code == 409
    assert _post(client, shop, action="partial", amount="7.44", total="7.44").status_code == 502
    assert ebay.posts == []
    done = _post(client, shop, action="partial", amount="3.72", total="7.44", text=" Als Ausgleich ")
    assert done.status_code == 200 and "3,72 €" in done.json()["message"] and "zustimmen" in done.json()["message"]
    ((url, headers, body),) = ebay.posts
    assert url.endswith("/decide") and headers["Signature"] == "sig"
    assert body == {"decision": "OFFER_PARTIAL_REFUND", "partialRefundAmount": {"value": 3.72, "currency": EUR},
                    "comments": {"content": "Als Ausgleich"}}
    with SessionLocal() as db:  # an offer is not a payment: the full refund stays possible
        assert db.query(EbayReturn).one().refund_sent_at is None


def test_declining_needs_a_reason(client, shop, monkeypatch):  # noqa: F811
    ebay, _ = _open(client, shop, monkeypatch, "SELLER_DECLINE_REQUEST")
    assert _post(client, shop, action="decline", text="  ").status_code == 502 and ebay.posts == []
    assert _post(client, shop, action="decline", text="Frist vorbei").status_code == 200
    assert ebay.posts[0][2] == {"decision": "DECLINE", "comments": {"content": "Frist vorbei"}}


@pytest.mark.parametrize("option, decision", [("SELLER_APPROVE_REQUEST", "APPROVE"), ("SELLER_PROVIDE_RMA", "PROVIDE_RMA")])
def test_return_number(client, shop, monkeypatch, option, decision):  # noqa: F811
    ebay, item = _open(client, shop, monkeypatch, option, member={"returnPolicy": {"rmaRequired": True}})
    assert item["actions"] == ["rma"]
    assert _post(client, shop, action="rma").status_code == 502 and ebay.posts == []
    assert _post(client, shop, action="rma", text="R-17").status_code == 200
    assert ebay.posts[0][2] == {"decision": decision, "RMANumber": "R-17"}


def test_asking_ebay_to_step_in(client, shop, monkeypatch):  # noqa: F811
    ebay, item = _open(client, shop, monkeypatch, "SELLER_ESCALATE")
    assert item["actions"] == ["escalate"]
    assert _post(client, shop, action="escalate", reason="SELLER_NO_RESPONSE").status_code == 422  # a buyer's reason
    assert _post(client, shop, action="escalate", reason="RECEIVED_EMPTY_BOX", text="Leer").status_code == 200
    ((url, _, body),) = ebay.posts
    assert url.endswith(f"/{RETURN_ID}/escalate")
    assert body == {"reason": "RECEIVED_EMPTY_BOX", "comments": {"content": "Leer"}}


@pytest.mark.parametrize("action", ["partial", "decline", "rma", "escalate", "refund", "received"])
def test_nothing_is_sent_that_ebay_does_not_offer(client, shop, monkeypatch, action):  # noqa: F811
    ebay, item = _open(client, shop, monkeypatch, "SELLER_APPROVE_REQUEST")
    assert item["actions"] == ["approve"]
    assert _post(client, shop, action=action, amount="1.00", total="7.44", text="x", reason="OTHER").status_code == 502
    assert ebay.posts == []


def test_paying_less_only_down_to_ebays_minimum(client, shop, monkeypatch):  # noqa: F811
    ebay, _ = _open(client, shop, monkeypatch, "SELLER_ISSUE_REFUND", detail=_detail(2.72))
    preview = client.get(f"/ebay/returns/{shop[2]}/{RETURN_ID}/refund-preview", headers=shop[0]).json()
    assert (preview["total"], preview["min"]) == ("7.44", "4.72")
    assert _post(client, shop, action="refund", amount="4.71", total="7.44").status_code == 502
    assert _post(client, shop, action="refund", amount="7.45", total="7.44").status_code == 502
    assert ebay.posts == []
    assert _post(client, shop, action="refund", amount="5.00", total="7.44", text="Kratzer").status_code == 200
    body = ebay.posts[0][2]
    assert body["refundDetail"] == {"totalAmount": {"value": 5.0, "currency": EUR}, "itemizedRefundDetail": [
        {"refundFeeType": "PURCHASE_PRICE", "refundAmount": {"value": 3.0, "currency": EUR}},
        {"refundFeeType": "ORIGINAL_SHIPPING", "refundAmount": {"value": 2.0, "currency": EUR}}]}
    assert body["comments"] == {"content": "Kratzer"}
    assert _post(client, shop, action="refund", amount="5.00", total="7.44").status_code == 502  # only once
    assert len(ebay.posts) == 1


def test_without_a_minimum_from_ebay_only_the_full_amount_is_paid(client, shop, monkeypatch):  # noqa: F811
    ebay, _ = _open(client, shop, monkeypatch, "SELLER_ISSUE_REFUND")
    assert _post(client, shop, action="refund", amount="5.00", total="7.44").status_code == 502 and ebay.posts == []


# ---- an order without a return ----

class OrderEbay:
    """eBay's order with its refunds; `answer`: what issue_refund says instead of paying."""

    def __init__(self, monkeypatch, answer=None):
        self.refunds, self.answer, self.posts = [], answer, []
        monkeypatch.setattr(ebay_cancel_service.ebay_oauth_service, "get_valid_access_token", lambda a, d: "tok")
        monkeypatch.setattr(ebay_cancel_service.ebay_signing_service, "ensure_signing_key", lambda a, d: None)
        monkeypatch.setattr(ebay_cancel_service.ebay_signing_service, "signed_headers", lambda *a, **k: {"Signature": "sig"})
        monkeypatch.setattr(ebay_cancel_service.httpx, "get", self.get)
        monkeypatch.setattr(ebay_cancel_service.httpx, "post", self.post)

    def get(self, url, **kw):
        return _Resp(200, {"pricingSummary": {"total": {"value": "3.99", "currency": EUR}}, "orderPaymentStatus": "PAID",
                           "paymentSummary": {"refunds": [{"amount": {"value": v, "currency": EUR}} for v in self.refunds]}})

    def post(self, url, headers=None, content=None, timeout=None):
        body = json.loads(content)
        self.posts.append((url, headers, body))
        if isinstance(self.answer, _Resp):
            return self.answer
        self.refunds.append(body["orderLevelRefundAmount"]["value"])
        if self.answer is not None:  # paid, but the answer got lost
            raise self.answer
        return _Resp(200, {"refundId": "R-1", "refundStatus": "PENDING"})


def _check(client, shop):  # noqa: F811
    return client.get(f"/orders/{shop[1]}/refund-check", headers=shop[0])


def _pay(client, shop, amount, refunds=0, refunded="0", **more):  # noqa: F811
    return client.post(f"/orders/{shop[1]}/pay-back", headers=shop[0],
                       json={"amount": amount, "refunds_seen": refunds, "refunded_seen": refunded, **more})


def _order(shop):  # noqa: F811
    with SessionLocal() as db:
        order = db.get(Order, uuid.UUID(shop[1]))
        return order.refund_amount, order.status


def test_half_of_an_order_then_the_rest(client, shop, monkeypatch):  # noqa: F811
    ebay = OrderEbay(monkeypatch)
    assert _check(client, shop).json() == {"paid": "3.99", "refunded": "0", "refunds": 0, "left": "3.99"}
    assert ebay.posts == []
    paid = _pay(client, shop, "2.00", comment=" Kulanz ")
    assert paid.status_code == 200, paid.text
    ((url, headers, body),) = ebay.posts
    assert url.endswith("/sell/fulfillment/v1/order/21-15411-18885/issue_refund") and headers["Signature"] == "sig"
    assert body == {"reasonForRefund": "OTHER", "orderLevelRefundAmount": {"value": "2.00", "currency": EUR}, "comment": "Kulanz"}
    assert _order(shop) == (Decimal("2.00"), "shipped")
    assert _pay(client, shop, "1.99").status_code == 502  # a second click with what was seen before the first
    state = _check(client, shop).json()
    assert (Decimal(state["left"]), state["refunds"]) == (Decimal("1.99"), 1)
    assert _pay(client, shop, "2.00", 1, state["refunded"]).status_code == 502  # more than is left
    assert len(ebay.posts) == 1
    assert _pay(client, shop, "1.99", 1, state["refunded"]).status_code == 200
    assert _order(shop)[0] == Decimal("3.99")


def test_a_lost_answer_does_not_pay_twice(client, shop, monkeypatch):  # noqa: F811
    ebay = OrderEbay(monkeypatch, answer=ebay_cancel_service.httpx.ReadTimeout("slow"))
    assert "prüfen" in _pay(client, shop, "2.00").json()["detail"]
    assert _pay(client, shop, "2.00").status_code == 502 and len(ebay.posts) == 1


def test_a_refusal_changes_nothing(client, shop, monkeypatch):  # noqa: F811
    OrderEbay(monkeypatch, answer=_Resp(400, {"errors": [{"message": "Nope"}]}))
    assert "Nope" in _pay(client, shop, "2.00").json()["detail"]
    assert _order(shop)[0] is None
    assert _pay(client, shop, "0").status_code == 422 and _pay(client, shop, "1.001").status_code == 422


def test_an_open_return_is_paid_in_the_return(client, register, shop, monkeypatch):  # noqa: F811
    _open(client, shop, monkeypatch, "SELLER_ISSUE_REFUND")
    ebay = OrderEbay(monkeypatch)
    assert _check(client, shop).status_code == 409 and _pay(client, shop, "2.00").status_code == 409
    stranger, _ = register()
    assert _check(client, (stranger, shop[1])).status_code == 404
    assert _pay(client, (stranger, shop[1]), "2.00").status_code == 404
    assert ebay.posts == []


def test_an_open_inquiry_is_paid_in_the_inquiry(client, shop, monkeypatch):  # noqa: F811
    ebay = OrderEbay(monkeypatch)
    with SessionLocal() as db:
        db.add(EbayInquiry(tenant_id=shop[3], ebay_account_id=uuid.UUID(shop[2]), order_id=uuid.UUID(shop[1]), inquiry_id="7"))
        db.commit()
    assert _check(client, shop).status_code == 409 and _pay(client, shop, "2.00").status_code == 409
    assert ebay.posts == []
