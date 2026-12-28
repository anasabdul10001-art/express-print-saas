"""SKU rename in NettoDesk is sent to the live eBay listing in the same save."""
import uuid

from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.models.product import Product
from app.models.user import User
from app.services import ebay_listing_service


class _Resp:
    status_code = 200
    text = ('<?xml version="1.0"?><ReviseFixedPriceItemResponse '
            'xmlns="urn:ebay:apis:eBLBaseComponents"><Ack>Success</Ack></ReviseFixedPriceItemResponse>')


def _account():
    return EbayAccount(tenant_id=uuid.uuid4(), environment="PRODUCTION", status="CONNECTED")


def test_revise_sku_variation_identified_by_specifics(monkeypatch):
    sent = {}
    monkeypatch.setattr(ebay_listing_service, "get_item_variations", lambda a, db, i: {
        "item_sku": None, "variations": [
            {"sku": "OLD-W", "specifics": {"Farbe": "Weiß"}},
            {"sku": "OLD-S", "specifics": {"Farbe": "Schwarz"}}]})
    monkeypatch.setattr(ebay_listing_service.ebay_oauth_service,
                        "get_valid_access_token", lambda a, db: "tok")
    monkeypatch.setattr(ebay_listing_service.httpx, "post",
                        lambda url, headers, content, timeout: sent.update(xml=content) or _Resp())
    assert ebay_listing_service.revise_sku(_account(), None, "920300611237", "OLD-W", "12") is None
    assert "<VariationSpecifics>" in sent["xml"] and "<Value>Weiß</Value>" in sent["xml"]
    assert "<SKU>12</SKU>" in sent["xml"]
    assert "StartPrice" not in sent["xml"] and "Quantity" not in sent["xml"]


def test_revise_sku_single_item(monkeypatch):
    sent = {}
    monkeypatch.setattr(ebay_listing_service, "get_item_variations",
                        lambda a, db, i: {"item_sku": "OLD", "variations": []})
    monkeypatch.setattr(ebay_listing_service.ebay_oauth_service,
                        "get_valid_access_token", lambda a, db: "tok")
    monkeypatch.setattr(ebay_listing_service.httpx, "post",
                        lambda url, headers, content, timeout: sent.update(xml=content) or _Resp())
    assert ebay_listing_service.revise_sku(_account(), None, "123", "OLD", "NEW") is None
    assert "<Item><ItemID>123</ItemID><SKU>NEW</SKU></Item>" in sent["xml"]


def test_revise_sku_duplicate_on_other_variation_refused(monkeypatch):
    monkeypatch.setattr(ebay_listing_service, "get_item_variations", lambda a, db, i: {
        "item_sku": None, "variations": [
            {"sku": "OLD-W", "specifics": {"Farbe": "Weiß"}},
            {"sku": "12", "specifics": {"Farbe": "Schwarz"}}]})
    error = ebay_listing_service.revise_sku(_account(), None, "1", "OLD-W", "12")
    assert error and "anderen Variante" in error


def _linked_product(client, headers, sku="OLD-W"):
    pid = client.post("/products", headers=headers,
                      json={"sku": sku, "title": "Aux", "selling_price": 2.99}).json()["id"]
    with SessionLocal() as db:
        user = db.query(User).first()
        product = db.get(Product, uuid.UUID(pid))
        product.ebay_item_id = "920300611237"
        db.add(EbayAccount(tenant_id=user.tenant_id, ebay_user_id="seller",
                           environment="PRODUCTION", status="CONNECTED"))
        db.commit()
    return pid


def test_sku_rename_sent_to_ebay_and_saved(client, register, monkeypatch):
    headers, _ = register()
    pid = _linked_product(client, headers)
    calls = []
    monkeypatch.setattr(ebay_listing_service, "revise_sku",
                        lambda a, db, item, old, new: calls.append((item, old, new)) or None)
    r = client.patch(f"/products/{pid}", headers=headers, json={"sku": "12"})
    assert r.status_code == 200, r.text
    assert calls == [("920300611237", "OLD-W", "12")]
    assert r.json()["sku"] == "12"
    assert r.json()["ebay_sku_result"]["status"] == "ok"


def test_ebay_refusal_saves_nothing_locally(client, register, monkeypatch):
    headers, _ = register()
    pid = _linked_product(client, headers)
    monkeypatch.setattr(ebay_listing_service, "revise_sku",
                        lambda a, db, item, old, new: "eBay sagt nein")
    r = client.patch(f"/products/{pid}", headers=headers, json={"sku": "12", "title": "Neu"})
    assert r.status_code == 502
    assert "nicht gespeichert" in r.json()["detail"]
    after = client.get(f"/products/{pid}", headers=headers).json()
    assert after["sku"] == "OLD-W" and after["title"] == "Aux"


def test_duplicate_sku_rejected_before_ebay(client, register, monkeypatch):
    headers, _ = register()
    pid = _linked_product(client, headers)
    client.post("/products", headers=headers, json={"sku": "12", "title": "Other"})
    calls = []
    monkeypatch.setattr(ebay_listing_service, "revise_sku",
                        lambda a, db, item, old, new: calls.append(1) or None)
    r = client.patch(f"/products/{pid}", headers=headers, json={"sku": "12"})
    assert r.status_code == 409
    assert calls == []
