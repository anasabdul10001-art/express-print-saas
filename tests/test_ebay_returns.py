"""eBay returns: what the page shows, the bell, and the three answers (accept, arrived, refund)."""

import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.models.ebay_return import EbayReturn
from app.models.order import Order
from app.services import alerts_service, ebay_deletion_service, ebay_return_service as service
from tests.test_print_jobs import _make_order, _make_product

RETURN_ID = "5334347205"
REF = "21-15411-18885"


class _Resp:
    def __init__(self, code=200, body=None):
        self.status_code, self._body = code, body

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


def _iso(hours):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _member(options=("SELLER_APPROVE_REQUEST", "SELLER_ISSUE_REFUND"), **changes):
    return {"returnId": RETURN_ID, "orderId": REF, "buyerLoginName": "buyer-1", "state": "RETURN_REQUESTED",
            "status": "RETURN_REQUESTED",
            "creationInfo": {"item": {"itemId": "920131841385", "transactionId": "1", "returnQuantity": 1},
                             "reason": "WITHDRAW_FROM_PURCHASE_CONTRACT", "comments": {"content": "Passt leider nicht"},
                             "creationDate": {"value": _iso(-24)}},
            "sellerTotalRefund": {"estimatedRefundAmount": {"value": 7.44, "currency": "EUR"}},
            "sellerResponseDue": {"activityDue": "SELLER_APPROVE_REQUEST", "respondByDate": {"value": _iso(72)}},
            "sellerAvailableOptions": [{"actionType": o} for o in options], **changes}


DETAIL = {"detail": {"refundInfo": {"estimatedRefundDetail": {"itemizedRefundDetails": [
    {"refundFeeType": "PURCHASE_PRICE", "estimatedAmount": {"value": 5.44, "currency": "EUR"}},
    {"refundFeeType": "ORIGINAL_SHIPPING", "estimatedAmount": {"value": 2.0, "currency": "EUR"}},
    {"refundFeeType": "RETURN_SHIPPING", "estimatedAmount": {"value": 0, "currency": "EUR"}}]}}}}


class FakeEbay:
    def __init__(self, monkeypatch, *members, detail=DETAIL, answer=None):
        self.members, self.detail, self.answer = list(members), detail, answer or _Resp(200, {"refundStatus": "SUCCESS"})
        self.gets, self.posts = [], []
        monkeypatch.setattr(service.ebay_oauth_service, "get_valid_access_token", lambda a, d: "tok")
        monkeypatch.setattr(service.ebay_signing_service, "ensure_signing_key", lambda a, d: None)
        monkeypatch.setattr(service.ebay_signing_service, "signed_headers",
                            lambda a, d, method, url, body=None: {"Signature": "sig"})
        monkeypatch.setattr(service.httpx, "get", self.get)
        monkeypatch.setattr(service.httpx, "post", self.post)

    def get(self, url, headers=None, params=None, timeout=None):
        self.gets.append((url, params))
        return _Resp(200, {"members": self.members}) if url.endswith("/search") else _Resp(200, self.detail)

    def post(self, url, headers=None, content=None, timeout=None):
        self.posts.append((url, headers, json.loads(content)))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def shop(client, register):
    headers, _ = register()
    product = _make_product(client, headers)
    order_id = _make_order(client, headers, product)["id"]
    with SessionLocal() as db:
        order = db.get(Order, uuid.UUID(order_id))
        account = EbayAccount(id=uuid.uuid4(), tenant_id=order.tenant_id, environment="PRODUCTION",
                              status="CONNECTED", ebay_user_id="shop")
        db.add(account)
        db.flush()
        order.ebay_account_id, order.external_order_ref, order.buyer_username = account.id, REF, "buyer-1"
        order.status = "shipped"
        db.commit()
        return headers, order_id, str(account.id), order.tenant_id


def _rows():
    with SessionLocal() as db:
        return db.query(EbayReturn).all()


def _post(client, shop, **body):
    return client.post(f"/ebay/returns/{shop[2]}/{RETURN_ID}", headers=shop[0], json=body)


def test_list_shows_the_return_with_its_order_and_deadline(client, shop, monkeypatch):
    ebay = FakeEbay(monkeypatch, _member(), _member(returnId="1", state="CLOSED", status="CLOSED", orderId="x"))
    out = client.get("/ebay/returns", headers=shop[0]).json()
    first, closed = out["items"]
    assert out["errors"] == []
    assert first["id"] == RETURN_ID and first["open"] and first["order_id"] == shop[1]
    assert first["reason"] == "Widerruf" and first["status"] == "Rückgabe angefragt" and first["estimated"] == "7.44"
    assert first["due"] == "Anfrage beantworten" and first["respond_by"] and first["comment"] == "Passt leider nicht"
    assert first["actions"] == ["approve", "refund"] and first["restockable"] is False
    assert closed["open"] is False and closed["actions"] == [] and closed["due"] is None
    assert ebay.gets[0][1]["role"] == "SELLER"  # not the seller's own purchases
    (row,) = _rows()  # only the open one, without anything about the buyer
    assert row.return_id == RETURN_ID and str(row.order_id) == shop[1]


def test_row_goes_when_ebay_closed_the_return(client, shop, monkeypatch):
    ebay = FakeEbay(monkeypatch, _member())
    client.get("/ebay/returns", headers=shop[0])
    ebay.members = [_member(state="CLOSED", status="CLOSED", sellerTotalRefund={
        "actualRefundAmount": {"value": 7.44, "currency": "EUR"}})]
    (item,) = client.get("/ebay/returns", headers=shop[0]).json()["items"]
    assert item["refunded"] == "7.44" and item["restockable"] is True
    assert _rows() == []


def test_accepting_is_signed_and_sent_once_ebay_offers_it(client, shop, monkeypatch):
    ebay = FakeEbay(monkeypatch, _member())
    client.get("/ebay/returns", headers=shop[0])
    done = _post(client, shop, action="approve")
    assert done.status_code == 200, done.text
    ((url, headers, body),) = ebay.posts
    assert url.endswith(f"/post-order/v2/return/{RETURN_ID}/decide") and body == {"decision": "APPROVE"}
    assert headers["Signature"] == "sig" and headers["Authorization"] == "IAF tok"
    ebay.members = [_member(options=())]
    assert _post(client, shop, action="approve").status_code == 502
    assert len(ebay.posts) == 1


def test_a_return_that_needs_a_return_number_is_accepted_at_ebay(client, shop, monkeypatch):
    for key in ("rmaRequired", "rmarequired"):
        ebay = FakeEbay(monkeypatch, _member(returnPolicy={key: True}))
        (item,) = client.get("/ebay/returns", headers=shop[0]).json()["items"]
        assert item["rma"] is True and "approve" not in item["actions"]
        assert _post(client, shop, action="approve").status_code == 502 and ebay.posts == []


def test_confirming_the_arrival(client, shop, monkeypatch):
    ebay = FakeEbay(monkeypatch, _member(options=["SELLER_MARK_AS_RECEIVED"], status="ITEM_SHIPPED"),
                    answer=_Resp(200, None))  # eBay answers without a body
    client.get("/ebay/returns", headers=shop[0])
    assert _post(client, shop, action="received").status_code == 200
    assert ebay.posts[0][0].endswith("/mark_as_received") and ebay.posts[0][2] == {}


def test_refund_pays_exactly_what_ebay_calculated_and_only_once(client, shop, monkeypatch):
    ebay = FakeEbay(monkeypatch, _member())
    client.get("/ebay/returns", headers=shop[0])
    preview = client.get(f"/ebay/returns/{shop[2]}/{RETURN_ID}/refund-preview", headers=shop[0]).json()
    assert preview == {"total": "7.44", "min": "7.44", "currency": "EUR", "items": [
        {"label": "Kaufpreis", "amount": "5.44"}, {"label": "Versandkosten", "amount": "2.00"}]}
    assert ebay.posts == []
    assert _post(client, shop, action="refund").status_code == 409           # nothing confirmed
    assert _post(client, shop, action="refund", amount="7.00").status_code == 409  # another amount
    assert ebay.posts == []
    done = _post(client, shop, action="refund", amount="7.44")
    assert done.status_code == 200 and "7,44 €" in done.json()["message"]
    ((url, headers, body),) = ebay.posts
    assert url.endswith("/issue_refund") and headers["Signature"] == "sig"
    assert body == {"refundDetail": {"totalAmount": {"value": 7.44, "currency": "EUR"}, "itemizedRefundDetail": [
        {"refundFeeType": "PURCHASE_PRICE", "refundAmount": {"value": 5.44, "currency": "EUR"}},
        {"refundFeeType": "ORIGINAL_SHIPPING", "refundAmount": {"value": 2.0, "currency": "EUR"}}]}}
    # eBay still offers the refund for a moment: the second click pays nothing
    assert _post(client, shop, action="refund", amount="7.44").status_code == 502
    assert len(ebay.posts) == 1
    (item,) = client.get("/ebay/returns", headers=shop[0]).json()["items"]
    assert item["refund_sent"] is True and "refund" not in item["actions"] and item["due"] is None


def test_a_lost_answer_blocks_a_second_refund_but_a_refusal_does_not(client, shop, monkeypatch):
    ebay = FakeEbay(monkeypatch, _member(), answer=_Resp(400, {"errors": [{"message": "Nope"}]}))
    client.get("/ebay/returns", headers=shop[0])
    refused = _post(client, shop, action="refund", amount="7.44")
    assert refused.status_code == 502 and "Nope" in refused.json()["detail"]
    ebay.answer = _Resp(200, {"refundStatus": "FAILED"})
    assert _post(client, shop, action="refund", amount="7.44").status_code == 502
    ebay.answer = httpx.ConnectError("down")  # never reached eBay
    assert _post(client, shop, action="refund", amount="7.44").status_code == 502
    assert _rows()[0].refund_sent_at is None
    ebay.answer = httpx.ReadTimeout("slow")   # may have arrived
    assert "prüfen" in _post(client, shop, action="refund", amount="7.44").json()["detail"]
    assert _rows()[0].refund_sent_at is not None
    sent = len(ebay.posts)
    assert _post(client, shop, action="refund", amount="7.44").status_code == 502 and len(ebay.posts) == sent


def test_no_amount_from_ebay_means_no_refund_here(client, shop, monkeypatch):
    ebay = FakeEbay(monkeypatch, _member(), detail={"detail": {}})
    client.get("/ebay/returns", headers=shop[0])
    assert client.get(f"/ebay/returns/{shop[2]}/{RETURN_ID}/refund-preview", headers=shop[0]).status_code == 502
    assert _post(client, shop, action="refund", amount="7.44").status_code == 502 and ebay.posts == []


def test_other_sellers_cannot_touch_the_return(client, register, shop, monkeypatch):
    ebay = FakeEbay(monkeypatch, _member())
    client.get("/ebay/returns", headers=shop[0])
    stranger, _ = register()
    for answer in (client.get(f"/ebay/returns/{shop[2]}/{RETURN_ID}/refund-preview", headers=stranger),
                   client.post(f"/ebay/returns/{shop[2]}/{RETURN_ID}", headers=stranger, json={"action": "approve"})):
        assert answer.status_code == 404
    assert client.post(f"/ebay/returns/{shop[2]}/unknown", headers=shop[0], json={"action": "approve"}).status_code == 422
    assert ebay.posts == []


def test_the_bell_learns_about_returns_in_the_background(client, shop, monkeypatch):
    ebay = FakeEbay(monkeypatch, _member())
    service._checked.clear()
    with SessionLocal() as db:
        service.run_due(db)
        service.run_due(db)  # not again before half an hour is over
        assert len(ebay.gets) == 1
        (alert,) = [a for a in alerts_service.build_alerts(db, shop[3]) if a["type"] == "return_due"]
        assert alert["severity"] == "warning" and alert["items"][0].startswith(f"{REF}: Anfrage beantworten bis ")
        assert alert["links"] == [f"ebay-tools.html?tab=cases&return={RETURN_ID}"]
        later = datetime.now(timezone.utc) + timedelta(hours=30)
        assert [a["severity"] for a in alerts_service.build_alerts(db, shop[3], now=later)
                if a["type"] == "return_due"] == ["critical"]
        db.query(EbayAccount).update({EbayAccount.status: "ERROR"})
        db.commit()
        assert not [a for a in alerts_service.build_alerts(db, shop[3]) if a["type"] == "return_due"]


def test_background_check_survives_an_ebay_error(client, shop, monkeypatch):
    FakeEbay(monkeypatch)
    monkeypatch.setattr(service.httpx, "get", lambda *a, **k: _Resp(403, {}))
    service._checked.clear()
    with SessionLocal() as db:
        service.run_due(db)
    assert _rows() == []
    out = client.get("/ebay/returns", headers=shop[0]).json()
    assert out["items"] == [] and "403" in out["errors"][0]


def test_account_deletion_removes_the_return(client, shop, monkeypatch):
    FakeEbay(monkeypatch, _member())
    client.get("/ebay/returns", headers=shop[0])
    with SessionLocal() as db:
        ebay_deletion_service.delete_user_data("buyer-1", None, db)
    assert _rows() == []
