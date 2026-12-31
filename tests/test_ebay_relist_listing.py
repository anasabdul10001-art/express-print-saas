"""Relist an ended eBay listing: RelistFixedPriceItem, new item number, SKU kept.

Service tests fake eBay's answer (like test_ebay_listing_editor.py); endpoint
tests use the shared client/register fixtures (like
test_ebay_ended_products.py) and fake only the service call, so JWT, tenant
isolation and the "only ended listings" rule are exercised for real.
Nothing here talks to eBay.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.models.product import Product
from app.services import ebay_relist_service as service

NS = 'xmlns="urn:ebay:apis:eBLBaseComponents"'
SUCCESS = (
    f'<RelistFixedPriceItemResponse {NS}><Ack>Success</Ack>'
    "<ItemID>920399999999</ItemID><EndTime>2027-02-01T10:00:00.000Z</EndTime>"
    "</RelistFixedPriceItemResponse>"
)
WARNING = (
    f'<RelistFixedPriceItemResponse {NS}><Ack>Warning</Ack>'
    "<ItemID>920388888888</ItemID></RelistFixedPriceItemResponse>"
)
FAILURE = (
    f'<RelistFixedPriceItemResponse {NS}><Ack>Failure</Ack><Errors>'
    "<ShortMessage>Item cannot be relisted</ShortMessage>"
    "<LongMessage>Das Angebot ist noch aktiv.</LongMessage></Errors>"
    "</RelistFixedPriceItemResponse>"
)
OLD_ITEM = "920300611237"
NEW_ITEM = "920399999999"


class Resp:
    def __init__(self, status_code, text):
        self.status_code, self.text = status_code, text


def _relist_with(monkeypatch, response, item_id=OLD_ITEM):
    calls = []

    def post(url, headers=None, content=None, timeout=None):
        calls.append({"url": url, "headers": headers, "content": content})
        return response

    monkeypatch.setattr(service.httpx, "post", post)
    monkeypatch.setattr(service.ebay_oauth_service, "get_valid_access_token",
                        lambda account, db: "test-token")
    account = EbayAccount(ebay_user_id="me", environment="PRODUCTION")
    return service.relist_listing(account, None, item_id), calls


def test_relist_sends_relist_call_and_returns_new_item_id(monkeypatch):
    result, calls = _relist_with(monkeypatch, Resp(200, SUCCESS))
    assert result["item_id"] == NEW_ITEM
    assert result["end_time"] == datetime(2027, 2, 1, 10, 0, tzinfo=timezone.utc)
    assert len(calls) == 1
    assert calls[0]["url"] == "https://api.ebay.com/ws/api.dll"
    assert calls[0]["headers"]["X-EBAY-API-CALL-NAME"] == "RelistFixedPriceItem"
    assert calls[0]["headers"]["X-EBAY-API-SITEID"] == "77"
    body = calls[0]["content"].decode("utf-8")
    assert "<RelistFixedPriceItemRequest" in body
    assert f"<ItemID>{OLD_ITEM}</ItemID>" in body


def test_relist_warning_without_end_time_is_accepted(monkeypatch):
    result, _ = _relist_with(monkeypatch, Resp(200, WARNING))
    assert result == {"item_id": "920388888888", "end_time": None}


def test_relist_failure_raises_ebays_message(monkeypatch):
    with pytest.raises(ValueError, match="noch aktiv"):
        _relist_with(monkeypatch, Resp(200, FAILURE))


def test_relist_http_error_raises(monkeypatch):
    with pytest.raises(ValueError, match="HTTP 500"):
        _relist_with(monkeypatch, Resp(500, "boom"))


def test_relist_xml_escapes_item_id():
    assert "<ItemID>1&lt;2&gt;</ItemID>" in service.build_relist_xml("1<2>")


def test_relist_success_without_item_id_raises():
    empty = f'<RelistFixedPriceItemResponse {NS}><Ack>Success</Ack></RelistFixedPriceItemResponse>'
    with pytest.raises(ValueError, match="Artikelnummer"):
        service.parse_relist_response(empty)


# --- Endpoint: POST /ebay/relist-listing/{product_id} -----------------------


@pytest.fixture
def tenant(register, client):
    headers, _ = register()
    tenant_id = client.get("/auth/me", headers=headers).json()["tenant_id"]
    return headers, tenant_id


def _add(tenant_id, **fields):
    with SessionLocal() as db:
        product = Product(tenant_id=tenant_id, title=fields.pop("title", "P"),
                          stock_quantity=fields.pop("qty", 3), **fields)
        db.add(product)
        db.commit()
        return product.id


def _get(product_id):
    with SessionLocal() as db:
        return db.get(Product, product_id)


def _connect(tenant_id):
    with SessionLocal() as db:
        db.add(EbayAccount(id=uuid.uuid4(), tenant_id=tenant_id,
                           environment="PRODUCTION", status="CONNECTED"))
        db.commit()


def _fake_relist(monkeypatch, end_time=None):
    calls = []

    def relist(account, db, item_id):
        calls.append(item_id)
        return {"item_id": NEW_ITEM, "end_time": end_time}

    monkeypatch.setattr(service, "relist_listing", relist)
    return calls


def test_relist_endpoint_moves_siblings_and_keeps_sku(tenant, client, monkeypatch):
    headers, tenant_id = tenant
    _connect(tenant_id)
    ended = datetime.now(timezone.utc) - timedelta(days=1)
    end_time = datetime(2027, 2, 1, 10, 0, tzinfo=timezone.utc)
    first = _add(tenant_id, sku="1", ebay_item_id=OLD_ITEM, ebay_ended_at=ended)
    second = _add(tenant_id, sku="2", ebay_item_id=OLD_ITEM, ebay_ended_at=ended)
    calls = _fake_relist(monkeypatch, end_time=end_time)

    response = client.post(f"/ebay/relist-listing/{first}", headers=headers)

    assert response.status_code == 200, response.text
    assert response.json() == {"item_id": NEW_ITEM, "old_item_id": OLD_ITEM,
                               "relisted": True,
                               "end_time": end_time.isoformat()}
    assert calls == [OLD_ITEM]
    for product_id, sku in ((first, "1"), (second, "2")):
        product = _get(product_id)
        assert product.ebay_item_id == NEW_ITEM
        assert product.ebay_ended_at is None
        assert product.ebay_listing_end_at == end_time
        assert product.sku == sku  # SKU never changes on relist


def test_relist_endpoint_refuses_a_still_active_listing(tenant, client, monkeypatch):
    headers, tenant_id = tenant
    _connect(tenant_id)
    product = _add(tenant_id, sku="1", ebay_item_id=OLD_ITEM)  # not ended
    calls = _fake_relist(monkeypatch)

    response = client.post(f"/ebay/relist-listing/{product}", headers=headers)

    assert response.status_code == 400
    assert calls == []  # eBay is never called for an active listing
    assert _get(product).ebay_item_id == OLD_ITEM


def test_relist_endpoint_is_tenant_isolated_and_needs_login(
        tenant, register, client, monkeypatch):
    headers, tenant_id = tenant
    _connect(tenant_id)
    ended = datetime.now(timezone.utc) - timedelta(days=1)
    product = _add(tenant_id, sku="1", ebay_item_id=OLD_ITEM, ebay_ended_at=ended)
    calls = _fake_relist(monkeypatch)

    other_headers, _ = register()
    assert client.post(f"/ebay/relist-listing/{product}",
                       headers=other_headers).status_code == 404
    assert client.post(f"/ebay/relist-listing/{product}").status_code == 401
    assert calls == []
    assert _get(product).ebay_ended_at is not None
