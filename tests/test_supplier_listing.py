"""Drafting a listing from a supplier's page. Network, AI and eBay are always faked."""
import io
import json

import pytest
from PIL import Image

from app.services import supplier_listing_service as s
from tests.test_ebay_create_listing import _seller, ebay  # noqa: F401  (fixture)

ALI_PAGE = """<html><head><meta property="og:title" content="OTG Adapter F&uuml;r iPhone SD Karte - AliExpress 44" />
<meta property="og:image" content="https://ae-pic-a1.aliexpress-media.com/kf/A.jpg" />
<meta name="description" content="Smarter Shopping, Better Living! Aliexpress.com" /></head>
<script>window.x={"imagePathList":["https://ae-pic-a1.aliexpress-media.com/kf/A.jpg","//ae-pic-a1.aliexpress-media.com/kf/B.jpg_220x220.jpg"]};</script></html>"""

SHOP_PAGE = """<html><script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":"Product",
"name":"USB-C Kabel 1m","image":["/img/1.png",{"url":"https://shop.example/img/2.jpg"}],"description":"Nylon, 60 W",
"additionalProperty":[{"name":"Länge","value":"1 m"}]}]}</script></html>"""


def test_aliexpress_page_gives_title_and_full_size_pictures():
    r = s.extract(ALI_PAGE, "https://de.aliexpress.com/item/1.html")
    assert r["title"] == "OTG Adapter Für iPhone SD Karte"
    assert r["pictures"] == ["https://ae-pic-a1.aliexpress-media.com/kf/A.jpg",
                             "https://ae-pic-a1.aliexpress-media.com/kf/B.jpg"]
    assert r["text"] == ""  # AliExpress' generic slogan is not product text


def test_shop_page_with_structured_data():
    r = s.extract(SHOP_PAGE, "https://shop.example/p/1")
    assert r["title"] == "USB-C Kabel 1m"
    assert r["pictures"] == ["https://shop.example/img/1.png", "https://shop.example/img/2.jpg"]
    assert "Nylon, 60 W" in r["text"] and "Länge: 1 m" in r["text"]


def test_page_without_product_is_refused():
    with pytest.raises(s.SupplierPageError):
        s.extract("<html><title>Bitte bestätigen</title></html>", "https://shop.example/")


@pytest.mark.parametrize("url", ["http://127.0.0.1/x", "https://localhost/x", "http://10.0.0.5/", "http://[::1]/",
                                 "http://169.254.169.254/latest/meta-data", "file:///etc/passwd", "ftp://x.de/a"])
def test_private_and_odd_addresses_are_never_fetched(url, monkeypatch):
    monkeypatch.setattr(s.httpx.Client, "stream", lambda *a, **k: pytest.fail("must not fetch"))
    with pytest.raises(s.SupplierPageError):
        s.safe_get(url, 1000)


def test_pictures_become_white_squares_without_cropping():
    img = Image.new("RGBA", (400, 100), (255, 0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    out = Image.open(io.BytesIO(s.square_picture(buf.getvalue())))
    assert out.size == (1600, 1600) and out.format == "JPEG"
    assert out.getpixel((5, 5)) == (255, 255, 255)  # transparent and padded parts are white


def test_ai_answer_is_cleaned():
    answer = "Hier: " + json.dumps({
        "title": "Lightning Adapter " + "sehr gut " * 12, "description": "Ein Adapter mit Lightning Stecker für iPhone.",
        "specifics": {"Anschluss": "Lightning", "": "x", "Marke": "Markenlos"}, "category_query": "Adapter iPhone"})
    r = s._parse(answer)
    assert len(r["title"]) <= 80 and "Lightning" not in r["title"] and r["title"].startswith("8-Pin")
    assert "Lightning" not in r["description"]
    assert r["specifics"] == {"Anschluss": "8-polig", "Marke": "Markenlos"}


def test_unusable_ai_answer_tries_the_next_provider(monkeypatch):
    providers = [{"name": "A", "url": "https://a", "key": "k", "model": "m", "max_images": 1, "extra": {}},
                 {"name": "B", "url": "https://b", "key": "k", "model": "m", "max_images": 0, "extra": {}}]
    monkeypatch.setattr(s.invoice_ai_service, "providers", lambda: providers)
    sent = []

    def post(url, headers, json, timeout):
        sent.append((url, json))
        content = "kaputt" if url == "https://a" else '{"title":"USB Adapter","description":"Ein guter Adapter für USB.","specifics":{}}'
        return s.httpx.Response(200, json={"choices": [{"message": {"content": content}}]},
                                request=s.httpx.Request("POST", url))
    monkeypatch.setattr(s.httpx, "post", post)
    r = s.write_listing({"title": "x", "text": ""}, "de", [b"img1", b"img2"])
    assert r["provider"] == "B" and r["title"] == "USB Adapter"
    assert len(sent[0][1]["messages"][1]["content"]) == 2  # A: text + one picture
    assert "Deutsch" in sent[0][1]["messages"][0]["content"]


def _limited(monkeypatch, limits, retry_after):
    """One AI provider that refuses the first `limits` requests with "too many requests"."""
    monkeypatch.setattr(s.invoice_ai_service, "providers", lambda: [
        {"name": "A", "url": "https://a", "key": "k", "model": "m", "max_images": 1, "extra": {}}])
    calls, waits = [], []

    def post(url, headers, json, timeout):
        calls.append(url)
        request = s.httpx.Request("POST", url)
        if len(calls) <= limits:
            return s.httpx.Response(429, headers=retry_after, request=request)
        content = '{"title":"USB Adapter","description":"Ein guter Adapter für USB.","specifics":{}}'
        return s.httpx.Response(200, json={"choices": [{"message": {"content": content}}]}, request=request)
    monkeypatch.setattr(s.httpx, "post", post)
    monkeypatch.setattr(s.time, "sleep", waits.append)
    return calls, waits


@pytest.mark.parametrize("header,wait", [({"retry-after": "17"}, 17.0), ({}, 60.0), ({"retry-after": "soon"}, 60.0)])
def test_ai_over_its_limit_is_asked_again_after_the_wait(monkeypatch, header, wait):
    calls, waits = _limited(monkeypatch, 1, header)
    assert s.write_listing({"title": "x", "text": ""}, "de", [])["title"] == "USB Adapter"
    assert len(calls) == 2 and waits == [wait]


def test_ai_limit_is_retried_only_once_and_named(monkeypatch):
    calls, waits = _limited(monkeypatch, 9, {"retry-after": "20"})
    with pytest.raises(ValueError, match="Limit erreicht. Bitte in einer Minute"):
        s.write_listing({"title": "x", "text": ""}, "de", [])
    assert len(calls) == 2 and waits == [20.0]


def test_a_daily_ai_limit_is_not_waited_for(monkeypatch):
    calls, waits = _limited(monkeypatch, 9, {"retry-after": "3600"})
    with pytest.raises(ValueError, match="Limit erreicht. Bitte später"):
        s.write_listing({"title": "x", "text": ""}, "de", [])
    assert len(calls) == 1 and waits == []


def test_endpoint_fills_the_form_and_lists_nothing(client, register, ebay, monkeypatch):  # noqa: F811
    headers, account_id = _seller(client, register)
    monkeypatch.setattr(s, "read_page", lambda url: {"title": "OTG", "pictures": ["https://p/1.jpg"], "text": ""})
    monkeypatch.setattr(s, "prepare_pictures", lambda *a: ([{"url": "https://i.ebayimg.com/1.jpg", "source": "s"}], [b"x"], [], []))
    monkeypatch.setattr(s, "write_listing", lambda source, lang, pics: {
        "title": "OTG Adapter", "description": "Beschreibung lang genug", "specifics": {"Marke": "Markenlos"},
        "category_query": "OTG Adapter", "provider": "Groq"})
    monkeypatch.setattr(s, "suggest_categories", lambda q, lang: ([{"id": "123", "name": "Adapter"}], ""))
    r = client.post("/ebay/new-listing/from-supplier", headers=headers,
                    json={"account_id": account_id, "url": "https://de.aliexpress.com/item/1.html", "language": "de"})
    assert r.status_code == 200
    assert r.json()["picture_urls"] == ["https://i.ebayimg.com/1.jpg"] and r.json()["categories"][0]["id"] == "123"
    assert ebay.calls == [] and client.get("/products", headers=headers).json() == []


def test_endpoint_reports_unreadable_pages(client, register, ebay, monkeypatch):  # noqa: F811
    headers, account_id = _seller(client, register)

    def refuse(url):
        raise s.SupplierPageError("Sicherheitsabfrage")
    monkeypatch.setattr(s, "read_page", refuse)
    r = client.post("/ebay/new-listing/from-supplier", headers=headers,
                    json={"account_id": account_id, "url": "https://de.aliexpress.com/item/1.html"})
    assert r.status_code == 422 and "Sicherheitsabfrage" in r.json()["detail"]


def test_without_ai_the_form_still_gets_title_and_pictures(client, register, ebay, monkeypatch):  # noqa: F811
    headers, account_id = _seller(client, register)
    monkeypatch.setattr(s, "read_page", lambda url: {"title": "Lightning auf SD Kartenleser", "pictures": ["https://p/1.jpg"],
                                                     "text": "Farbe: weiß"})
    monkeypatch.setattr(s, "prepare_pictures", lambda *a: ([{"url": "https://i.ebayimg.com/1.jpg", "source": "s"}], [], [], []))
    monkeypatch.setattr(s.invoice_ai_service, "providers", lambda: [])
    monkeypatch.setattr(s, "suggest_categories", lambda q, lang: ([], "nichts gefunden"))
    r = client.post("/ebay/new-listing/from-supplier", headers=headers,
                    json={"account_id": account_id, "url": "https://de.aliexpress.com/item/1.html"})
    assert r.status_code == 200
    d = r.json()
    assert d["title"] == "8-Pin auf SD Kartenleser" and "- Farbe: weiß" in d["description"]
    assert d["provider"] == "ohne KI" and "nicht eingerichtet" in d["warnings"][0]


def test_category_search_falls_back_to_other_words(monkeypatch):
    asked = []

    def fake(query, market):
        asked.append(query)
        if query == "boom":
            raise s.httpx.ConnectError("x")
        return [{"id": "51082", "name": "Kartenleser"}] if query == "Kartenleser" else []
    monkeypatch.setattr(s, "_category_suggestions", fake)
    assert s.suggest_categories(["", "boom", "OTG Dings", "Kartenleser", "nie"], "DE") == ([{"id": "51082", "name": "Kartenleser"}], "")
    assert asked == ["boom", "OTG Dings", "Kartenleser"]
    found, problem = s.suggest_categories(["boom"], "DE")
    assert found == [] and "fehlgeschlagen" in problem
