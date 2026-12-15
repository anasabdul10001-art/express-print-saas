"""Cancelling an eBay order from NettoDesk: eBay cancels it (or refunds it in full when it is already
marked as shipped), the pieces go back on the shelf and the stamp is kept for the next order."""

import uuid
from decimal import Decimal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.models.internetmarke import InternetmarkePurchase
from app.models.order import Order
from app.models.product import Product
from app.services import ebay_cancel_service, ebay_signing_service
from tests.test_internetmarke import _buy, _ready
from tests.test_print_jobs import _make_order, _make_product
from tests.test_stamp_own_address import StampPost, _own_address_on


class _Resp:
    def __init__(self, code=200, body=None):
        self.status_code = code
        self._body = body if body is not None else {}
        self.text = str(self._body)

    def json(self):
        return self._body


class FakeEbay:
    """Answers eBay's calls and remembers what NettoDesk sent."""

    def __init__(self, monkeypatch, eligibility, create=None, refund=None):
        self.calls = []
        self.answers = {"check_eligibility": eligibility,
                        "/cancellation": create or _Resp(201, {"cancelId": "5000123"}),
                        "issue_refund": refund or _Resp(200, {"refundId": "R-1", "refundStatus": "PENDING"})}
        monkeypatch.setattr(ebay_cancel_service.ebay_oauth_service, "get_valid_access_token", lambda a, d: "tok")
        monkeypatch.setattr(ebay_cancel_service.ebay_signing_service, "signed_headers",
                            lambda account, db, method, url, body=None: {"Signature": "sig", "Content-Digest": "d"})
        monkeypatch.setattr(ebay_cancel_service.httpx, "post", self.post)

    def post(self, url, **kw):
        self.calls.append((url, kw))
        for key, answer in self.answers.items():
            if url.endswith(key) or key in url:
                return answer
        raise AssertionError(url)

    def sent(self, key):
        import json
        return [json.loads(kw["content"]) if "content" in kw else kw["json"] for url, kw in self.calls if key in url]


def _ebay_order(client, register, monkeypatch, stamp=True):
    """An eBay order (3,99 paid) of a product with 10 in stock; with a stamp bought without address."""
    StampPost(monkeypatch)
    headers, order_id = _ready(client, register)
    purchase_id = None
    if stamp:
        _own_address_on(client, headers)
        bought = _buy(client, headers, order_id)
        assert bought.status_code == 201, bought.text
        purchase_id = bought.json()["id"]
    with SessionLocal() as db:
        order = db.get(Order, uuid.UUID(order_id))
        account = EbayAccount(id=uuid.uuid4(), tenant_id=order.tenant_id, environment="PRODUCTION",
                              status="CONNECTED", ebay_user_id="seller-1")
        db.add(account)
        db.flush()
        order.ebay_account_id = account.id
        order.external_order_ref = "26-15530-92999"
        order.ebay_buyer_total = Decimal("3.99")
        order.status = "shipped" if stamp else "new"
        db.commit()
    return headers, order_id, purchase_id


def _order(order_id):
    with SessionLocal() as db:
        order = db.get(Order, uuid.UUID(order_id))
        stock = db.get(Product, order.items[0].product_id).stock_quantity
        return order.status, order.item_returned_to_stock, stock


def _purchase(purchase_id):
    with SessionLocal() as db:
        p = db.get(InternetmarkePurchase, uuid.UUID(purchase_id))
        return p.order_id, p.spare_since, p.previous_order_id


def test_open_order_is_cancelled_at_ebay_and_the_stamp_is_kept(client, register, monkeypatch):
    headers, order_id, purchase_id = _ebay_order(client, register, monkeypatch)
    ebay = FakeEbay(monkeypatch, _Resp(200, {"eligible": True, "eligibleCancelReason": ["BUYER_ASKED_CANCEL"]}))
    check = client.get(f"/orders/{order_id}/cancel-check", headers=headers)
    assert check.status_code == 200, check.text
    assert check.json()["way"] == "cancel" and check.json()["stamp_keepable"] is True
    assert check.json()["amount"] == "3.99"
    assert ebay.sent("/cancellation") == [{"legacyOrderId": "26-15530-92999"}]  # only the read-only check

    done = client.post(f"/orders/{order_id}/cancel", headers=headers, json={"reason": "buyer_asked"})
    assert done.status_code == 200, done.text
    assert done.json()["way"] == "cancel" and done.json()["ebay_id"] == "5000123"
    assert done.json()["stamp"]["kept"] is True
    created = [kw for url, kw in ebay.calls if url.endswith("/post-order/v2/cancellation")]
    assert len(created) == 1
    assert created[0]["headers"]["Signature"] == "sig" and created[0]["headers"]["Authorization"] == "IAF tok"
    body = ebay.sent("/post-order/v2/cancellation")[-1]
    assert body["cancelReason"] == "BUYER_ASKED_CANCEL" and body["buyerPaid"] is True
    assert body["legacyOrderId"] == "26-15530-92999"
    status, returned, stock = _order(order_id)
    assert status == "canceled" and returned is True and stock == 10  # 9 after the sale, back to 10
    order_ref, spare_since, previous = _purchase(purchase_id)
    assert order_ref is None and spare_since is not None and str(previous) == order_id


def test_order_already_shipped_at_ebay_is_refunded_in_full(client, register, monkeypatch):
    headers, order_id, purchase_id = _ebay_order(client, register, monkeypatch)
    ebay = FakeEbay(monkeypatch, _Resp(200, {"eligible": False, "failureReason": ["SHIPPED_ORDER"]}))
    assert client.get(f"/orders/{order_id}/cancel-check", headers=headers).json()["way"] == "refund"
    done = client.post(f"/orders/{order_id}/cancel", headers=headers, json={"reason": "out_of_stock"})
    assert done.status_code == 200, done.text
    assert done.json()["way"] == "refund"
    refund = [kw for url, kw in ebay.calls if "issue_refund" in url]
    assert len(refund) == 1 and refund[0]["headers"]["Authorization"] == "Bearer tok"
    assert [url for url, kw in ebay.calls if "issue_refund" in url][0].endswith(
        "/sell/fulfillment/v1/order/26-15530-92999/issue_refund")
    body = ebay.sent("issue_refund")[0]
    assert body["reasonForRefund"] == "SELLER_OUT_OF_STOCK"
    assert body["orderLevelRefundAmount"] == {"value": "3.99", "currency": "EUR"}
    assert not [url for url, kw in ebay.calls if url.endswith("/post-order/v2/cancellation")]
    assert _order(order_id)[0] == "canceled" and _purchase(purchase_id)[1] is not None


def test_ebay_saying_no_changes_nothing(client, register, monkeypatch):
    headers, order_id, purchase_id = _ebay_order(client, register, monkeypatch)
    ebay = FakeEbay(monkeypatch, _Resp(200, {"eligible": False, "failureReason": ["CASE_EXIST"]}))
    check = client.get(f"/orders/{order_id}/cancel-check", headers=headers).json()
    assert check["way"] is None and "offenen Fall" in check["problem"]
    done = client.post(f"/orders/{order_id}/cancel", headers=headers, json={"reason": "buyer_asked"})
    assert done.status_code == 502 and "offenen Fall" in done.json()["detail"]
    assert len(ebay.calls) == 2  # two checks, nothing sent
    assert _order(order_id) == ("shipped", False, 9)
    assert _purchase(purchase_id)[1] is None


def test_a_refused_cancellation_leaves_the_order_open(client, register, monkeypatch):
    headers, order_id, _ = _ebay_order(client, register, monkeypatch, stamp=False)
    FakeEbay(monkeypatch, _Resp(200, {"eligible": True}),
             create=_Resp(400, {"errors": [{"message": "Signature validation failed"}]}))
    done = client.post(f"/orders/{order_id}/cancel", headers=headers,
                       json={"reason": "address", "back_to_stock": True})
    assert done.status_code == 502 and "Signature validation failed" in done.json()["detail"]
    assert _order(order_id) == ("new", False, 9)


def test_without_a_stamp_and_without_restocking(client, register, monkeypatch):
    headers, order_id, _ = _ebay_order(client, register, monkeypatch, stamp=False)
    FakeEbay(monkeypatch, _Resp(200, {"eligible": True}))
    done = client.post(f"/orders/{order_id}/cancel", headers=headers,
                       json={"reason": "address", "back_to_stock": False})
    assert done.status_code == 200 and done.json()["stamp"]["stamp"] is False
    assert _order(order_id) == ("canceled", False, 9)
    again = client.post(f"/orders/{order_id}/cancel", headers=headers, json={"reason": "address"})
    assert again.status_code == 400


def test_only_own_ebay_orders(client, register, monkeypatch):
    headers, order_id, _ = _ebay_order(client, register, monkeypatch, stamp=False)
    FakeEbay(monkeypatch, _Resp(200, {"eligible": True}))
    other, _ = register()
    assert client.post(f"/orders/{order_id}/cancel", headers=other, json={"reason": "address"}).status_code == 404
    manual = _make_order(client, headers, _make_product(client, headers, sku="MAN-1"))
    r = client.post(f"/orders/{manual['id']}/cancel", headers=headers, json={"reason": "address"})
    assert r.status_code == 400 and "eBay" in r.json()["detail"]
    assert client.post(f"/orders/{order_id}/cancel", headers=headers, json={"reason": "whim"}).status_code == 422


def test_body_is_signed_with_content_digest():
    # eBay's own example: the payload {"hello": "world"}.
    assert ebay_signing_service.content_digest(b'{"hello": "world"}') == \
        "sha-256=:X48E9qOokqqrvdts8nOJRJN3OWDUoyWxBf7kbu9DBPE=:"
    key = Ed25519PrivateKey.generate()
    h = ebay_signing_service.signature_headers("JWE", key, "post", "https://api.ebay.com/post-order/v2/cancellation",
                                               created=1700000000, body=b'{"hello": "world"}')
    assert h["Content-Digest"] == "sha-256=:X48E9qOokqqrvdts8nOJRJN3OWDUoyWxBf7kbu9DBPE=:"
    assert h["Signature-Input"] == ('sig1=("content-digest" "x-ebay-signature-key" "@method" "@path" "@authority")'
                                    ";created=1700000000")
    get = ebay_signing_service.signature_headers("JWE", key, "get", "https://apiz.ebay.com/x", created=1)
    assert "Content-Digest" not in get and '"content-digest"' not in get["Signature-Input"]
