"""Amazon: offer a product (existing ASIN / new product), prices and stock."""

import uuid

import httpx
import pytest

from app.config import settings
from app.database import SessionLocal
from app.models.product import Product
from app.services import amazon_listing_service, amazon_oauth_service
from tests.amazon_fake import MARKET, FakeAmazon, Resp
from tests.test_amazon import SELLER, _account, _tenant


@pytest.fixture
def amazon(monkeypatch):
    fake = FakeAmazon()
    monkeypatch.setattr(settings, "amazon_lwa_client_id", "id")
    monkeypatch.setattr(settings, "amazon_lwa_client_secret", "secret")
    monkeypatch.setattr(amazon_oauth_service, "get_access_token", lambda account, db: "Atza|token")
    monkeypatch.setattr(httpx, "request", fake.request)
    monkeypatch.setattr(amazon_listing_service.httpx, "get", fake.schema)
    monkeypatch.setattr(amazon_listing_service.time, "sleep", lambda s: None)
    amazon_listing_service._CACHE.clear()
    return fake


def _product(tenant_id, sku="USB/C 1", **more):
    values = {"title": "USB-C Adapter", "selling_price": 2.99, "stock_quantity": 7,
              "image_url": "https://pics.example/1.jpg", **more}
    with SessionLocal() as db:
        product = Product(id=uuid.uuid4(), tenant_id=tenant_id, sku=sku, **values)
        db.add(product)
        db.commit()
        return str(product.id)


@pytest.fixture
def shop(register, client, amazon):
    headers, tenant_id = _tenant(register, client)
    _account(tenant_id)
    return headers, tenant_id, _product(tenant_id)


def _offer(product_id, **more):
    return {"product_id": product_id, "kind": "offer", "asin": "B0CABLE001", "price": "2.99", "quantity": 5, **more}


def _new(product_id, **more):
    return {"product_id": product_id, "kind": "new", "product_type": "ADAPTER", "price": "2.99", "quantity": 5,
            "title": "USB-C Adapter", "brand": "Markenwelt", "description": "Ein Adapter.", "bullets": ["Klein", " ", "Leicht"],
            "ean": "4006381333931", "values": {
                "color": {"value": "Schwarz"}, "batteries_required": {"value": "false"},
                "item_package_weight": {"value": "12,5", "unit": "grams"}, "item_length": {"parts[]/value": "10"}}, **more}


def _puts(amazon):
    return [(path, params, body) for method, path, params, body in amazon.sent if method == "PUT"]


# ---------------------------------------------------------------- finding it

@pytest.mark.parametrize("text, expected", [
    ("4006381333931", {"identifiers": "4006381333931", "identifiersType": "EAN"}),
    ("b0cable001", {"identifiers": "B0CABLE001", "identifiersType": "ASIN"}),
    ("usb-c, adapter", {"keywords": "usb-c  adapter"})])
def test_catalog_search_by_code_or_words(shop, client, amazon, text, expected):
    r = client.get("/amazon/listing/catalog", params={"q": text}, headers=shop[0])
    assert r.status_code == 200, r.text
    assert [i["asin"] for i in r.json()["items"]] == ["B0CABLE001", "B0BLOCKED1"]  # parents cannot be offered
    sent = amazon.sent[0][2]
    assert {k: sent[k] for k in expected} == expected and ("keywords" in sent) != ("identifiers" in sent)


def test_restrictions_tell_the_reason_and_only_link_to_amazon(shop, client, amazon):
    amazon.blocked.add("B0BLOCKED1")
    ask = lambda asin: client.get("/amazon/listing/restrictions", params={"asin": asin}, headers=shop[0])
    assert ask("B0CABLE001").json() == {"reasons": []}
    assert ask("B0BLOCKED1").json() == {"reasons": [{"message": "Genehmigung nötig", "link": "https://sellercentral.amazon.de/approval"}]}
    assert ask("../x").status_code == 400
    assert not amazon_listing_service._is_amazon("https://evil-amazon.de/x")
    assert not amazon_listing_service._is_amazon("https://amazon.de.evil.com/x")


# ------------------------------------------------------- an existing product

def test_offer_is_checked_without_listing_then_listed(shop, client, amazon):
    headers, _, product_id = shop
    r = client.post("/amazon/listing/verify", headers=headers, json=_offer(product_id))
    assert r.json() == {"ok": True, "listed": False, "issues": []}
    path, params, body = _puts(amazon)[0]
    assert path == f"/listings/2021-08-01/items/{SELLER}/USB%2FC%201" and params["mode"] == "VALIDATION_PREVIEW"
    assert body["productType"] == "PRODUCT" and body["requirements"] == "LISTING_OFFER_ONLY"
    assert body["attributes"] == {
        "condition_type": [{"marketplace_id": MARKET, "value": "new_new"}],
        "purchasable_offer": [{"currency": "EUR", "marketplace_id": MARKET, "our_price": [{"schedule": [{"value_with_tax": 2.99}]}]}],
        "fulfillment_availability": [{"fulfillment_channel_code": "DEFAULT", "quantity": 5}],
        "merchant_suggested_asin": [{"marketplace_id": MARKET, "value": "B0CABLE001"}]}

    assert client.post("/amazon/listing/publish", headers=headers, json=_offer(product_id)).status_code == 400  # no confirm
    assert len(_puts(amazon)) == 1
    r = client.post("/amazon/listing/publish", headers=headers, json=_offer(product_id, confirm=True))
    assert r.json()["listed"] is True and "mode" not in _puts(amazon)[1][1]
    state = client.get("/amazon/listing/state", params={"product_id": product_id}, headers=headers).json()
    assert state == {"buyable": False, "asin": "B0NEW00001", "issues": [], "url": "https://www.amazon.de/dp/B0NEW00001"}


def test_blocked_product_is_never_sent(shop, client, amazon):
    amazon.blocked.add("B0CABLE001")
    r = client.post("/amazon/listing/publish", headers=shop[0], json=_offer(shop[2], confirm=True)).json()
    assert r["ok"] is False and r["issues"][0]["message"] == "Genehmigung nötig" and not _puts(amazon)


def test_an_existing_listing_is_never_overwritten(shop, client, amazon):
    amazon.listings["USB/C 1"] = {"summaries": []}
    r = client.post("/amazon/listing/publish", headers=shop[0], json=_offer(shop[2], confirm=True))
    assert r.status_code == 502 and "schon ein Angebot" in r.json()["detail"] and not _puts(amazon)


@pytest.mark.parametrize("answer", [httpx.ReadTimeout("slow"), Resp({"errors": []}, 503), Resp({"foo": 1})])
def test_unclear_answer_says_look_first(shop, client, amazon, answer):
    amazon.put_answer = answer
    r = client.post("/amazon/listing/publish", headers=shop[0], json=_offer(shop[2], confirm=True))
    assert r.status_code == 502 and "Seller Central" in r.json()["detail"]


def test_stock_goods_count_as_offered_after_listing(shop, client, amazon):
    headers, tenant_id, _ = shop
    product_id = _product(tenant_id, sku="LAGER", unlisted=True)
    client.post("/amazon/listing/verify", headers=headers, json=_offer(product_id))
    assert client.get(f"/products/{product_id}", headers=headers).json()["unlisted"] is True
    client.post("/amazon/listing/publish", headers=headers, json=_offer(product_id, confirm=True))
    assert client.get(f"/products/{product_id}", headers=headers).json()["unlisted"] is False


# ------------------------------------------------------------- a new product

def test_questions_come_from_amazons_schema(shop, client, amazon):
    ask = lambda **more: client.post("/amazon/listing/questions", headers=shop[0], json={
        "kind": "new", "product_type": "ADAPTER", **more}).json()["fields"]
    fields = {f["name"]: f for f in ask()}
    assert set(fields) == {"color", "item_package_weight", "batteries_required", "item_length", "gpsr_manufacturer_reference"}
    assert fields["gpsr_manufacturer_reference"]["required"] is False
    weight = {leaf["path"]: leaf for leaf in fields["item_package_weight"]["leaves"]}
    assert weight["unit"]["options"][0] == {"value": "grams", "label": "Gramm"} and weight["value"]["type"] == "number"
    assert fields["item_length"]["leaves"][0]["path"] == "parts[]/value"
    extra = {f["name"]: f for f in ask(extra=["connector_type", "brand", "nonsense"])}
    assert set(extra) - set(fields) == {"connector_type"}
    assert extra["connector_type"]["leaves"][0]["options"] == [{"value": "usb_c", "label": "USB-C"}]
    assert sum(path.startswith("/definitions/") for _, path, _, _ in amazon.sent) == 1  # kept for the next time


def test_new_product_is_built_in_amazons_structure(shop, client, amazon):
    r = client.post("/amazon/listing/verify", headers=shop[0], json=_new(shop[2]))
    assert r.json()["ok"] is True, r.text
    body = _puts(amazon)[0][2]
    here = {"marketplace_id": MARKET}
    assert body["productType"] == "ADAPTER" and body["requirements"] == "LISTING"
    a = body["attributes"]
    assert a["item_name"] == [here | {"language_tag": "de_DE", "value": "USB-C Adapter"}]
    assert [b["value"] for b in a["bullet_point"]] == ["Klein", "Leicht"]
    assert a["externally_assigned_product_identifier"] == [here | {"type": "ean", "value": "4006381333931"}]
    assert a["main_product_image_locator"] == [here | {"media_location": "https://pics.example/1.jpg"}]
    assert a["color"] == [here | {"language_tag": "de_DE", "value": "Schwarz"}]
    assert a["batteries_required"] == [here | {"value": False}]
    assert a["item_package_weight"] == [here | {"value": 12.5, "unit": "grams"}]
    assert a["item_length"] == [here | {"parts": [{"value": 10}]}]
    assert "merchant_suggested_asin" not in a


def test_without_ean_the_exemption_is_declared(shop, client, amazon):
    client.post("/amazon/listing/verify", headers=shop[0], json=_new(shop[2], ean=""))
    a = _puts(amazon)[0][2]["attributes"]
    assert a["supplier_declared_has_product_identifier_exemption"] == [{"marketplace_id": MARKET, "value": True}]
    assert "externally_assigned_product_identifier" not in a


def test_values_cannot_replace_the_form_fields_or_invent_attributes(shop, client, amazon):
    client.post("/amazon/listing/verify", headers=shop[0], json=_new(shop[2], values={
        "brand": {"value": "Andere"}, "nonsense": {"value": "x"}, "color": {"marketplace_id": "X", "value": "Rot"}}))
    a = _puts(amazon)[0][2]["attributes"]
    assert a["brand"][0]["value"] == "Markenwelt" and "nonsense" not in a and a["color"][0]["marketplace_id"] == MARKET


def test_amazons_complaints_reach_the_page(shop, client, amazon):
    amazon.needs = ["item_shape"]
    r = client.post("/amazon/listing/publish", headers=shop[0], json=_new(shop[2], confirm=True)).json()
    assert r["ok"] is False and r["listed"] is False
    assert r["issues"][0]["attributes"] == ["item_shape"] and r["issues"][0]["severity"] == "ERROR"


@pytest.mark.parametrize("change", [
    {"ean": "4006381333932"}, {"title": " "}, {"bullets": [" "]}, {"product_type": ""}, {"price": "0"}, {"quantity": 0}])
def test_incomplete_input_is_refused_before_amazon(shop, client, amazon, change):
    assert client.post("/amazon/listing/verify", headers=shop[0], json=_new(shop[2], **change)).status_code == 422
    assert not amazon.sent


@pytest.mark.parametrize("values", [
    {"item_package_weight": {"value": "schwer"}}, {"item_package_weight": {"value": "1", "unit": "tonnen"}},
    {"item_package_weight": {"value": "NaN"}}, {"color": {"value": "x" * 51}}, {"batteries_required": {"value": "vielleicht"}}])
def test_wrong_answers_name_the_field(shop, client, amazon, values):
    r = client.post("/amazon/listing/verify", headers=shop[0], json=_new(shop[2], values=values))
    assert r.status_code == 502 and not _puts(amazon)
    assert any(title in r.json()["detail"] for title in ("Paketgewicht", "Farbe", "Batterien"))


# ------------------------------------------------------------- who may do it

def test_other_tenants_and_missing_accounts(shop, register, client, amazon):
    other, other_tenant = _tenant(register, client)
    r = client.post("/amazon/listing/verify", headers=other, json=_offer(shop[2]))
    assert r.status_code == 400 and "Kein verbundenes" in r.json()["detail"]
    _account(other_tenant)
    assert client.post("/amazon/listing/verify", headers=other, json=_offer(shop[2])).status_code == 404
    assert client.post("/amazon/listing/verify", json=_offer(shop[2])).status_code in (401, 403)


# --------------------------------------------------------- prices and stock

def _listing(price, quantity, channel="DEFAULT", more_offers=(), **offer):
    return {"summaries": [{"marketplaceId": MARKET, "productType": "ADAPTER"}],
            "attributes": {"purchasable_offer": [{"marketplace_id": MARKET, "currency": "EUR", "our_price": [
                {"schedule": [{"value_with_tax": price}]}], **offer}, *more_offers]},
            "fulfillmentAvailability": [{"fulfillmentChannelCode": channel, "quantity": quantity}]}


def _push(client, headers, **more):
    r = client.post("/amazon/push-listings", headers=headers, json={"include_quantity": True, **more})
    assert r.status_code == 200, r.text
    return r.json()


def test_push_compares_first_and_writes_only_when_told(shop, client, amazon):
    business = {"marketplace_id": MARKET, "audience": "B2B", "our_price": [{"schedule": [{"value_with_tax": 2.5}]}]}
    sale = [{"schedule": [{"value_with_tax": 1.99, "start_at": "2026-12-01", "end_at": "2026-12-31"}]}]
    amazon.listings = {"USB/C 1": _listing(3.49, 2, more_offers=[business], discounted_price=sale), "FREMD": _listing(1, 1)}
    plan = _push(client, shop[0])
    assert plan["applied"] is False and plan["to_change"] == 1
    assert plan["items"] == [{"sku": "USB/C 1", "title": "USB-C Adapter", "shop_price": "3.49", "new_price": "2.99",
                              "shop_quantity": 2, "new_quantity": 7, "errors": [], "shop": SELLER}]
    assert not [s for s in amazon.sent if s[0] == "PATCH"]

    done = _push(client, shop[0], dry_run=False)
    assert (done["updated"], done["failed"]) == (1, 0)
    (_, path, _, body), = [s for s in amazon.sent if s[0] == "PATCH"]
    assert path.endswith("/USB%2FC%201") and body["productType"] == "ADAPTER"
    price, stock = body["patches"]
    assert price["value"][0]["our_price"] == [{"schedule": [{"value_with_tax": 2.99}]}]
    assert price["value"][0]["discounted_price"] == sale and price["value"][1] == business
    assert stock["value"] == [{"fulfillment_channel_code": "DEFAULT", "quantity": 7}]


def test_push_leaves_amazons_warehouse_and_equal_values_alone(shop, client, amazon):
    amazon.listings = {"USB/C 1": _listing(2.99, 2, channel="AMAZON_EU")}
    assert _push(client, shop[0])["to_change"] == 0
    amazon.listings = {"USB/C 1": _listing(2.99, 7)}
    assert _push(client, shop[0])["to_change"] == 0


def test_push_reports_what_amazon_refused(shop, client, amazon, monkeypatch):
    amazon.listings = {"USB/C 1": _listing(3.49, 7)}
    normal = amazon.request
    monkeypatch.setattr(httpx, "request", lambda method, *a, **k: Resp({"status": "INVALID", "issues": [
        {"severity": "ERROR", "message": "Preis zu niedrig"}]}) if method == "PATCH" else normal(method, *a, **k))
    done = _push(client, shop[0], dry_run=False)
    assert (done["updated"], done["failed"]) == (0, 1) and done["items"][0]["errors"] == ["Preis zu niedrig"]
