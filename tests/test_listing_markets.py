"""Listing on other eBay sites than eBay.de. eBay is always faked: nothing is ever listed."""
import xml.etree.ElementTree as ET

import httpx
import pytest

from app.services import ebay_create_listing_service as service
from app.services import supplier_listing_service as s
from tests.test_ebay_create_listing import NS, _body, _direct, _seller, ebay  # noqa: F401  (fixture)


@pytest.fixture
def headers_seen(monkeypatch, ebay):  # noqa: F811
    seen = []
    original = ebay.post

    def post(url, headers, content, **kwargs):
        seen.append(headers)
        return original(url, headers, content, **kwargs)
    monkeypatch.setattr(service.httpx, "post", post)
    return seen


def test_markets_are_listed(client, register):
    headers, _ = register()
    codes = {m["code"]: m for m in client.get("/ebay/new-listing/markets", headers=headers).json()}
    assert codes["US"]["currency"] == "USD" and codes["GB"]["currency"] == "GBP" and codes["DE"]["language"] == "de"


def test_listing_on_ebay_com_from_germany(client, register, ebay, headers_seen):  # noqa: F811
    headers, account_id = _seller(client, register)
    r = client.post("/ebay/new-listing/verify", headers=headers, json=_body(account_id, market="US", country="DE"))
    assert r.status_code == 200
    item = ET.fromstring(ebay.calls[0][1].encode()).find("e:Item", NS)
    assert [item.findtext(f"e:{n}", namespaces=NS) for n in ("Site", "Currency", "Country", "PostalCode")] == [
        "US", "USD", "DE", "04720"]
    assert headers_seen[0]["X-EBAY-API-SITEID"] == "0"


def test_uk_listing_takes_a_uk_postcode(client, register, ebay, headers_seen):  # noqa: F811
    headers, account_id = _seller(client, register)
    r = client.post("/ebay/new-listing/verify", headers=headers,
                    json=_body(account_id, market="GB", country="GB", postal_code="sw1a 1aa", location="London"))
    assert r.status_code == 200
    item = ET.fromstring(ebay.calls[0][1].encode()).find("e:Item", NS)
    assert [item.findtext(f"e:{n}", namespaces=NS) for n in ("Site", "Currency", "Country", "PostalCode")] == [
        "UK", "GBP", "GB", "SW1A 1AA"]
    assert headers_seen[0]["X-EBAY-API-SITEID"] == "3"


def test_default_is_still_ebay_de(client, register, ebay, headers_seen):  # noqa: F811
    headers, account_id = _seller(client, register)
    client.post("/ebay/new-listing/verify", headers=headers, json=_body(account_id))
    item = ET.fromstring(ebay.calls[0][1].encode()).find("e:Item", NS)
    assert [item.findtext(f"e:{n}", namespaces=NS) for n in ("Site", "Currency", "Country")] == ["Germany", "EUR", "DE"]
    assert headers_seen[0]["X-EBAY-API-SITEID"] == "77"


@pytest.mark.parametrize("extra", [
    {"market": "XX"}, {"country": "Deutschland"}, {"country": "DE", "postal_code": "SW1A 1AA"},
    {"country": "GB", "postal_code": "<b>"}, {"shipping_service": "DE_DHL Paket"},
])
def test_bad_market_input_never_reaches_ebay(client, register, ebay, extra):  # noqa: F811
    headers, account_id = _seller(client, register)
    r = client.post("/ebay/new-listing/publish", headers=headers, json=_body(account_id, confirm=True, **extra))
    assert r.status_code == 422 and ebay.calls == []


DETAILS = """<GeteBayDetailsResponse xmlns="urn:ebay:apis:eBLBaseComponents"><Ack>Success</Ack>
<ShippingServiceDetails><ShippingService>USPSPriority</ShippingService><Description>USPS Priority Mail</Description><ValidForSellingFlow>true</ValidForSellingFlow></ShippingServiceDetails>
<ShippingServiceDetails><ShippingService>StandardShippingFromOutsideUS</ShippingService><Description>Standard Shipping from outside US</Description><ValidForSellingFlow>true</ValidForSellingFlow></ShippingServiceDetails>
<ShippingServiceDetails><ShippingService>USPSPriorityMailInternational</ShippingService><Description>Intl</Description><InternationalService>true</InternationalService><ValidForSellingFlow>true</ValidForSellingFlow></ShippingServiceDetails>
<ShippingServiceDetails><ShippingService>LocalPickup</ShippingService><Description>Pickup</Description><ValidForSellingFlow>true</ValidForSellingFlow></ShippingServiceDetails>
<ShippingServiceDetails><ShippingService>USPSOld</ShippingService><Description>Old</Description><ValidForSellingFlow>false</ValidForSellingFlow></ShippingServiceDetails>
</GeteBayDetailsResponse>"""


def test_shipping_services_come_from_ebay_for_that_site(client, register, ebay, headers_seen):  # noqa: F811
    service._SERVICES_CACHE.clear()
    ebay.response = httpx.Response(200, text=DETAILS)
    headers, account_id = _seller(client, register)
    url = f"/ebay/new-listing/shipping-services?account_id={account_id}&market=US"
    r = client.get(url, headers=headers)
    assert r.status_code == 200
    assert [x["code"] for x in r.json()] == ["StandardShippingFromOutsideUS", "USPSPriority"]
    assert headers_seen[0]["X-EBAY-API-SITEID"] == "0" and ebay.calls[0][0] == "GeteBayDetails"
    client.get(url, headers=headers)
    assert len(ebay.calls) == 1  # asked once, then remembered
    service._SERVICES_CACHE.clear()


def test_direct_terms_use_the_sites_service(client, register, ebay):  # noqa: F811
    headers, account_id = _seller(client, register)
    r = client.post("/ebay/new-listing/verify", headers=headers,
                    json={**_direct(account_id, market="US"), "shipping_service": "StandardShippingFromOutsideUS"})
    assert r.status_code == 200
    option = ET.fromstring(ebay.calls[0][1].encode()).find("e:Item/e:ShippingDetails/e:ShippingServiceOptions", NS)
    assert option.findtext("e:ShippingService", namespaces=NS) == "StandardShippingFromOutsideUS"


def test_policies_are_asked_for_that_marketplace(client, register, ebay, monkeypatch):  # noqa: F811
    asked = []

    def get(url, headers, params, timeout):
        asked.append(params["marketplace_id"])
        return httpx.Response(200, json={})
    monkeypatch.setattr(service.httpx, "get", get)
    headers, account_id = _seller(client, register)
    r = client.get(f"/ebay/new-listing/policies?account_id={account_id}&market=GB", headers=headers)
    assert r.status_code == 200 and asked == ["EBAY_GB"] * 3


def test_fees_keep_their_currency():
    xml = ('<R xmlns="urn:ebay:apis:eBLBaseComponents"><Ack>Success</Ack><Fees><Fee><Name>InsertionFee</Name>'
           '<Fee currencyID="USD">0.35</Fee></Fee></Fees></R>')
    assert service.parse_response(xml)["fees"] == [{"name": "InsertionFee", "amount": "0.35", "currency": "USD"}]


def test_categories_come_from_the_chosen_site(monkeypatch):
    urls = []
    monkeypatch.setattr(s.ebay_browse_service, "_get_app_token", lambda: "app")

    def get(url, params, timeout, headers):
        urls.append(url)
        return httpx.Response(200, json={"categorySuggestions": [{"category": {"categoryId": "9", "categoryName": "Adapters"}}]})
    monkeypatch.setattr(s.httpx, "get", get)
    assert s.suggest_categories(["otg adapter"], "US") == ([{"id": "9", "name": "Adapters"}], "")
    assert "/category_tree/0/" in urls[0]


def test_supplier_link_suggests_categories_for_the_market(client, register, ebay, monkeypatch):  # noqa: F811
    headers, account_id = _seller(client, register)
    seen = []
    monkeypatch.setattr(s, "read_page", lambda url: {"title": "OTG", "pictures": ["https://p/1.jpg"], "text": ""})
    monkeypatch.setattr(s, "prepare_pictures", lambda *a: ([{"url": "https://i.ebayimg.com/1.jpg", "source": "s"}], [b"x"], [], []))
    monkeypatch.setattr(s, "write_listing", lambda source, lang, pics: {
        "title": "OTG Adapter", "description": "Long enough text", "specifics": {}, "category_query": "OTG",
        "provider": "Groq"})
    monkeypatch.setattr(s, "suggest_categories", lambda q, market: seen.append(market) or ([], "x"))
    r = client.post("/ebay/new-listing/from-supplier", headers=headers, json={
        "account_id": account_id, "url": "https://de.aliexpress.com/item/1.html", "language": "en", "market": "US"})
    assert r.status_code == 200 and seen == ["US"]


def test_english_listing_gets_english_fixed_words(monkeypatch):
    sent = []

    def post(url, headers, json, timeout):
        sent.append(json)
        return httpx.Response(200, json={"choices": [{"message": {"content": json_answer}}]},
                              request=httpx.Request("POST", url))
    json_answer = ('{"title": "OTG Lightning card reader for iPhone", "description": "Reads SD cards. Long enough text.",'
                   ' "specifics": {"Connector": "Lightning"}, "category_query": "card reader"}')
    monkeypatch.setattr(s.invoice_ai_service, "providers", lambda: [{"name": "A", "url": "https://ai.example/v1", "key": "k", "model": "m", "extra": {}}])
    monkeypatch.setattr(s.httpx, "post", post)
    r = s.write_listing({"title": "x", "text": ""}, "en", [])
    prompt = sent[0]["messages"][0]["content"]
    assert "Unbranded" in prompt and "not an original Apple product" in prompt and "Markenlos" not in prompt
    assert r["title"] == "OTG 8-Pin card reader for iPhone" and r["specifics"] == {"Connector": "8-Pin"}


def test_without_ai_english_frame():
    r = s.basic_listing({"title": "Card reader", "text": ""}, "en")
    assert r["specifics"] == {"Brand": "Unbranded", "MPN": "Does not apply"}
    assert "Features:" in r["description"] and "In the box:" in r["description"]


def _ean(ebay):  # noqa: F811
    item = ET.fromstring(ebay.calls[-1][1].encode()).find("e:Item", NS)
    return item.findtext("e:ProductListingDetails/e:EAN", namespaces=NS)


def test_ean_is_sent(client, register, ebay):  # noqa: F811
    headers, account_id = _seller(client, register)
    r = client.post("/ebay/new-listing/verify", headers=headers,
                    json=_body(account_id, ean_mode="code", ean="4006381 333931"))
    assert r.status_code == 200 and _ean(ebay) == "4006381333931"


@pytest.mark.parametrize("market,text", [("DE", "Nicht zutreffend"), ("US", "Does not apply"), ("FR", "Non applicable")])
def test_no_ean_uses_the_sites_words(client, register, ebay, market, text):  # noqa: F811
    headers, account_id = _seller(client, register)
    client.post("/ebay/new-listing/verify", headers=headers, json=_body(account_id, market=market, ean_mode="none"))
    assert _ean(ebay) == text


def test_without_ean_choice_nothing_is_sent(client, register, ebay):  # noqa: F811
    headers, account_id = _seller(client, register)
    client.post("/ebay/new-listing/verify", headers=headers, json=_body(account_id, ean="123"))
    assert _ean(ebay) is None


@pytest.mark.parametrize("ean", ["4006381333932", "12345", "40063813339a1", ""])
def test_wrong_ean_never_reaches_ebay(client, register, ebay, ean):  # noqa: F811
    headers, account_id = _seller(client, register)
    r = client.post("/ebay/new-listing/publish", headers=headers,
                    json=_body(account_id, confirm=True, ean_mode="code", ean=ean))
    assert r.status_code == 422 and ebay.calls == []
