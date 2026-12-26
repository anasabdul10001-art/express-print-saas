"""Filling a form from a product link: what is read, what stays empty, and what the server refuses to open.
Shops and eBay are always faked."""
import gzip
import io
import json

import pytest

from app.services import ebay_browse_service, ebay_item_service, page_details
from app.services import supplier_listing_service as s

PRODUCT = {"@context": "https://schema.org", "@type": "Product", "name": "USB-C Kabel", "image": "/1.jpg", "color": "Schwarz",
           "brand": {"name": "Muster"}, "description": "Nylon", "offers": {"price": "4.99", "priceCurrency": "EUR"}}


def ld(*items):
    return "<html>" + "".join(f'<script type="application/ld+json">{json.dumps(i)}</script>' for i in items) + "</html>"


# ---------------------------------------------------------------- reading pages

@pytest.mark.parametrize("text,number", [
    ("4.99", "4.99"), ("12,99 €", "12.99"), ("1.299,00 €", "1299.00"), ("1,299.00", "1299.00"), ("1,299", "1299.00"),
    ("1.234.567", None), (0.9973, "0.9973"), (12.54, "12.54"), ("", None), (None, None), ("gratis", None), ("0", None)])
def test_amounts_of_all_countries(text, number):
    assert page_details.amount(text) == number


def test_any_shop_with_structured_data():
    r = s.extract(ld({"@type": "ItemList", "itemListElement": []}, PRODUCT,
                     {**PRODUCT, "name": "Empfehlung", "image": "/other.jpg"}), "https://shop.example/p/1")
    assert r["title"] == "USB-C Kabel" and r["price"] == {"value": "4.99", "currency": "EUR"}
    assert r["pictures"] == ["https://shop.example/1.jpg"]  # not the recommended product's
    assert r["specifics"] == [{"name": "Marke", "value": "Muster"}, {"name": "Farbe", "value": "Schwarz"}]
    assert r["source_url"] == "https://shop.example/p/1"


def test_a_price_without_currency_stays_empty():
    r = s.extract(ld({**PRODUCT, "offers": {"price": "4.99"}}), "https://shop.example/p/1")
    assert r["price"] is None


def test_price_from_meta_tags():
    page = ('<meta property="og:title" content="Kabel &quot;Pro&quot;"><meta property="og:image" content="https://x.example/a.jpg">'
            '<meta content="7,50" property="product:price:amount"><meta property="product:price:currency" content="EUR">')
    r = s.extract(page, "https://shop.example/p/1")
    assert r["title"] == 'Kabel "Pro"' and r["price"] == {"value": "7.50", "currency": "EUR"}


def test_variants_the_link_names_one():
    group = {"@type": "ProductGroup", "name": "Kabel", "image": "https://x.example/a.jpg", "hasVariant": [
        {"@type": "Product", "name": "Kabel - 1 m", "offers": {"price": "5.00", "priceCurrency": "USD", "url": "https://x.example/k?variant=11"}},
        {"@type": "Product", "name": "Kabel - 2 m", "offers": {"price": "8.00", "priceCurrency": "USD", "url": "https://x.example/k?variant=22"}}]}
    r = s.extract(ld(group), "https://x.example/k")
    assert r["price"]["value"] == "5.00" and "Variante" in r["notes"][0]
    assert r["options"] == [{"name": "Variante", "values": ["1 m", "2 m"]}]
    r = s.extract(ld(group), "https://x.example/k?variant=22")
    assert r["price"]["value"] == "8.00" and r["notes"] == []


def test_gallery_previews_lead_to_the_full_pictures_and_other_articles_stay_out():
    """The way Kaufland builds its pages, read without knowing Kaufland."""
    group = {"@type": "ProductGroup", "name": "Kabel 1 m Weiß", "image": "https://m.example/original/aaaaaaaa1111.jpg",
             "offers": {"price": 12.54, "priceCurrency": "EUR"},
             "hasVariant": [{"@type": "Product", "name": "Adapter", "image": "https://m.example/original/zzzzzzzz.jpg",
                             "url": "https://shop.example/product/2/"}]}
    page = ld(group) + "".join(f'<img src="https://m.example/100x100/{n}.webp" alt="{alt}">' for n, alt in (
        ("aaaaaaaa1111", "Kabel 1 m Weiß Vorschau 1"), ("bbbbbbbb2222", "Kabel 1 m Weiß Vorschau 2"), ("cccccccc", "Werbung")))
    r = s.extract(page, "https://shop.example/product/1/")
    assert r["pictures"] == ["https://m.example/original/aaaaaaaa1111.jpg", "https://m.example/original/bbbbbbbb2222.jpg"]


ALIBABA = """<title>Kabel - Buy Product on Alibaba.com</title><script>window.detailData={"subject":"Kabel 60W",
"productLadderPrices":[{"dollarPrice":0.76,"min":2000,"max":-1},{"dollarPrice":1.06,"min":500,"max":1999}],
"mediaItems":[{"imageUrl":{"big":"https://sc04.alicdn.com/kf/A.jpg","normal":"https://sc04.alicdn.com/kf/A_960x960.jpg","small":"https://sc04.alicdn.com/kf/A_350x350.jpg"}},{"imageUrl":{"big":"https://sc04.alicdn.com/kf/B.jpg"}},{"video":1}],
"productBasicProperties":[{"attrName":"Material","attrValue":"Nylon"}],
"skuAttrs":[{"name":"Länge","values":[{"name":"1 m"},{"name":"2 m"}]}]}</script>""" + ld(
    {**PRODUCT, "brand": {"name": "Shenzhen Supplier"}, "offers": {"price": "0.76", "priceCurrency": "USD"}})


def test_alibaba_suggests_the_price_of_the_smallest_order():
    r = s.extract(ALIBABA, "https://www.alibaba.com/product-detail/x_1.html")
    assert r["title"] == "Kabel 60W" and r["price"] == {"value": "1.06", "currency": "USD"}
    assert [(t["min"], t["max"], t["value"]) for t in r["price_tiers"]] == [(500, 1999, "1.06"), (2000, None, "0.76")]
    assert r["pictures"][:2] == ["https://sc04.alicdn.com/kf/A.jpg", "https://sc04.alicdn.com/kf/B.jpg"]
    # other sizes of the same picture stay as fallbacks, with their size suffix
    assert r["picture_alternatives"][:2] == [["https://sc04.alicdn.com/kf/A_960x960.jpg",
                                               "https://sc04.alicdn.com/kf/A_350x350.jpg"], []]
    assert r["specifics"] == [{"name": "Material", "value": "Nylon"}]  # the supplier is not the brand
    assert r["options"] == [{"name": "Länge", "values": ["1 m", "2 m"]}] and "Zoll" in r["notes"][0]


AMAZON = """<title>Lautsprecher : Amazon.de: Elektronik</title><span id="productTitle" class="a"> JBL Lautsprecher </span>
<div id="corePrice_feature_div"><span class="a-offscreen">1.133,67€</span></div>
<div class="similar"><span class="a-offscreen">9,99€</span></div>
<script>'colorImages': { 'initial': A.parseJSON('[{"hiRes":"https://m.media-amazon.com/1.jpg"},{"hiRes":null},{"hiRes":"https://m.media-amazon.com/2.jpg"}]')}
"variationValues" : {"color_name":["Blau","Schwarz"]}, "dimensionValuesDisplayData" : {"B000000001":["Schwarz"],"B000000002":["Blau"]}, "variationDisplayLabels" : {"color_name":"Farbe"}</script>
<div id="productOverview_feature_div"><table><tr class="po"><td class="a"><span>Marke</span></td><td><span>JBL</span></td></tr></table></div>
<div id="feature-bullets"><ul><li><span class="a-list-item"> Laut </span></li><li><span class="a-list-item">Dicht</span></li></ul></div>"""


def test_amazon_page():
    r = s.extract(AMAZON, "https://www.amazon.de/dp/B000000001")
    assert r["title"] == "JBL Lautsprecher" and r["price"] == {"value": "1133.67", "currency": "EUR"}
    assert r["pictures"] == ["https://m.media-amazon.com/1.jpg", "https://m.media-amazon.com/2.jpg"]
    assert r["specifics"] == [{"name": "Marke", "value": "JBL"}, {"name": "Farbe", "value": "Schwarz"}]
    assert r["description"] == "- Laut\n- Dicht"
    # each colour has its own page and price, so there is nothing to choose here
    assert r["options"] == [] and "Farbe: Blau, Schwarz" in r["notes"][0]


def test_amazon_without_its_own_price_does_not_take_another_products():
    page = AMAZON.replace('id="corePrice_feature_div"', 'id="x"')
    assert s.extract(page, "https://www.amazon.de/dp/B000000001")["price"] is None


def test_aliexpress_has_no_price():
    page = '<meta property="og:title" content="OTG - AliExpress 44"><script>{"imagePathList":["https://ae.example/A.jpg"]}</script>'
    r = s.extract(page, "https://de.aliexpress.com/item/1.html")
    assert (r["title"], r["price"], r["specifics"]) == ("OTG", None, [])


def test_hostile_pages_are_read_quickly():
    import time
    started = time.monotonic()
    for junk in ("<meta ", "<script", "<", '"subject":"', "<img alt='", '"mediaItems":[', "<title", '<link rel="canonical" ', "[" * 50):
        with pytest.raises(s.SupplierPageError):
            s.read_saved_page(io.BytesIO(("<html>" + junk * (1_000_000 // len(junk))).encode()), "https://www.alibaba.com/x")
    assert time.monotonic() - started < 20


# ---------------------------------------------------------------- eBay

def item(number, variation="0", price="9.99", **more):
    return {"itemId": f"v1|{number}|{variation}", "title": "Kabel", "price": {"value": price, "currency": "EUR"},
            "image": {"imageUrl": f"https://i.ebayimg.com/{variation}.jpg"}, **more}


@pytest.fixture
def browse(monkeypatch):
    """eBay's API; the test fills `answers` with path -> (status, json)."""
    answers, asked = {}, []
    monkeypatch.setattr(ebay_browse_service, "_get_app_token", lambda: "t")

    def get(url, headers, params, timeout):
        asked.append((url.rsplit("/", 1)[-1], params, headers["X-EBAY-C-MARKETPLACE-ID"]))
        status, data = answers[asked[-1][0]]
        return s.httpx.Response(status, json=data, request=s.httpx.Request("GET", url))
    monkeypatch.setattr(ebay_browse_service, "ebay_get", get)
    monkeypatch.setattr(s.httpx.Client, "stream", lambda *a, **k: pytest.fail("eBay pages must never be opened"))
    get.answers, get.asked = answers, asked
    return get


@pytest.mark.parametrize("url,found", [
    ("https://www.ebay.de/itm/920123322554", ("920123322554", None)),
    ("https://www.ebay.de/itm/usb-c-kabel/920123322554?hash=x&var=0", ("920123322554", None)),
    ("https://www.ebay.com/itm/920123322554?var=410112033255", ("920123322554", "410112033255")),
    ("https://www.ebay.de/sch/i.html?_nkw=920123322554", None)])
def test_item_number_of_a_link(url, found):
    assert ebay_item_service.item_number(url) == found


def test_only_ebay_itself_is_ebay():
    assert ebay_item_service.is_ebay("https://www.ebay.co.uk/itm/1") and ebay_item_service.is_ebay("https://ebay.us/m/Ab12")
    assert not ebay_item_service.is_ebay("https://ebay.de.example.com/itm/1")
    assert not ebay_item_service.is_ebay("https://myebay.de/itm/1")


def test_ebay_listing_is_read_through_the_api(browse):
    browse.answers["get_item_by_legacy_id"] = (200, item(
        920123322554, localizedAspects=[{"name": "Marke", "value": "Markenlos"}],
        additionalImages=[{"imageUrl": "https://i.ebayimg.com/b.jpg"}], description="<style>a{}</style><p>Gutes Kabel</p><p>1 m</p>",
        shippingOptions=[{"shippingCost": {"value": "4.9", "currency": "EUR"}}]))
    r = s.read_page("Schau: https://www.ebay.de/itm/920123322554?mkcid=1")
    assert browse.asked == [("get_item_by_legacy_id", {"legacy_item_id": "920123322554"}, "EBAY_DE")]
    assert (r["title"], r["price"], r["description"]) == ("Kabel", {"value": "9.99", "currency": "EUR"}, "Gutes Kabel\n1 m")
    assert r["pictures"] == ["https://i.ebayimg.com/0.jpg", "https://i.ebayimg.com/b.jpg"]
    assert r["specifics"] == [{"name": "Marke", "value": "Markenlos"}] and "4,90 EUR je Bestellung" in r["notes"][0]


def _variations(browse):
    def aspects(color):
        return [{"name": "Marke", "value": "X"}, {"name": "Farbe", "value": color}]
    browse.answers["get_item_by_legacy_id"] = (400, {"errors": [{"errorId": 11006}]})
    browse.answers["get_items_by_item_group"] = (200, {"commonDescriptions": [{"description": "Text"}], "items": [
        item(920123322554, "11", "5.00", localizedAspects=aspects("Rot")), item(920123322554, "22", "7.00", localizedAspects=aspects("Blau"))]})


def test_ebay_variations(browse):
    _variations(browse)
    r = s.read_page("https://www.ebay.de/itm/920123322554")
    assert r["options"] == [{"name": "Farbe", "values": ["Rot", "Blau"]}] and r["chosen"] == {}
    assert [(v["values"], v["price"]["value"]) for v in r["variants"]] == [({"Farbe": "Rot"}, "5.00"), ({"Farbe": "Blau"}, "7.00")]
    assert r["specifics"] == [{"name": "Marke", "value": "X"}] and "Variante" in r["notes"][0] and r["description"] == "Text"


def test_ebay_variation_of_the_link(browse):
    _variations(browse)
    r = s.read_page("https://www.ebay.de/itm/920123322554?var=22")
    assert r["chosen"] == {"Farbe": "Blau"} and r["price"]["value"] == "7.00" and r["pictures"][0].endswith("22.jpg")
    assert "Farbe: Blau" in r["text"] and r["notes"] == []


def test_ebay_converted_price_is_shown_in_the_listings_currency(browse):
    browse.answers["get_item_by_legacy_id"] = (200, {**item(920123322554), "price": {
        "value": "9.40", "currency": "EUR", "convertedFromValue": "10.00", "convertedFromCurrency": "USD"}})
    assert s.read_page("https://www.ebay.de/itm/920123322554")["price"] == {"value": "10.00", "currency": "USD"}


@pytest.mark.parametrize("status,message", [(404, "beendet"), (500, "HTTP 500")])
def test_ebay_problems_are_named(browse, status, message):
    browse.answers["get_item_by_legacy_id"] = (status, {"errors": [{"errorId": 1}]})
    with pytest.raises(s.SupplierPageError, match=message):
        s.read_page("https://www.ebay.de/itm/920123322554")


def test_ebay_link_without_a_listing(browse):
    with pytest.raises(s.SupplierPageError, match="keine Artikelnummer"):
        s.read_page("https://www.ebay.de/str/shop")
    assert browse.asked == []


# ---------------------------------------------------------------- what the server opens

class Net:
    """A faked internet: names -> addresses, "host/path" -> response. Remembers where it connected to."""

    def __init__(self, monkeypatch):
        self.names, self.pages, self.connected, self.requests = {}, {}, [], []

        def lookup(host, port, family=0, kind=0):
            if host not in self.names:
                raise OSError
            return [(family, kind, 6, "", (a, port)) for a in self.names[host]]
        monkeypatch.setattr(s.socket, "getaddrinfo", lookup)
        transport = s.httpx.MockTransport(self.answer)
        monkeypatch.setattr(s, "_client", lambda: s.httpx.Client(transport=transport))

    def answer(self, request):
        self.connected.append((request.url.host, request.headers["Host"], request.extensions["sni_hostname"]))
        self.requests.append(request.headers)
        status, headers, body = self.pages[request.headers["Host"] + request.url.path]
        return s.httpx.Response(status, headers=headers, stream=s.httpx.ByteStream(body))


@pytest.fixture
def net(monkeypatch):
    net = Net(monkeypatch)
    net.names["shop.example"] = ["93.184.216.34"]
    return net


HTML = {"Content-Type": "text/html; charset=utf-8"}


def test_connects_to_the_checked_address_and_says_who_it_is(net):
    net.pages["shop.example/p"] = (200, {**HTML, "Content-Encoding": "gzip"}, gzip.compress(ld(PRODUCT).encode()))
    assert s.read_page("https://shop.example/p")["title"] == "USB-C Kabel"
    assert net.connected == [("93.184.216.34", "shop.example", "shop.example")]
    assert "NettoDesk" in s.HEADERS["User-Agent"] and "Mozilla" not in s.HEADERS["User-Agent"]


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1"])
def test_names_of_internal_addresses_are_refused(net, address):
    net.names["evil.example"] = ["93.184.216.34", address]
    with pytest.raises(s.SupplierPageError, match="nicht erlaubt"):
        s.read_page("https://evil.example/p")
    assert net.connected == []


@pytest.mark.parametrize("target", ["http://169.254.169.254/latest", "http://intern.example/", "file:///etc/passwd", "http://shop.example:8080/"])
def test_redirects_to_internal_addresses_are_refused(net, target):
    net.names |= {"intern.example": ["10.1.2.3"], "169.254.169.254": ["169.254.169.254"]}
    net.pages["shop.example/p"] = (302, {"Location": target}, b"")
    with pytest.raises(s.SupplierPageError):
        s.read_page("https://shop.example/p")
    assert len(net.connected) == 1


@pytest.mark.parametrize("url", ["https://user:pw@shop.example/p", "https://shop.example:5432/p", "kein link", "https://", "https://[::1]/"])
def test_odd_links_are_refused(net, url):
    with pytest.raises(s.SupplierPageError):
        s.read_page(url)
    assert net.connected == []


def test_endless_redirects_stop(net):
    net.pages["shop.example/p"] = (302, {"Location": "/p"}, b"")
    with pytest.raises(s.SupplierPageError, match="Weiterleitungen"):
        s.read_page("https://shop.example/p")


def test_a_packed_bomb_is_cut_off(net):
    net.pages["shop.example/p"] = (200, {**HTML, "Content-Encoding": "gzip"}, gzip.compress(b"a" * (s.MAX_PAGE_BYTES * 3)))
    with pytest.raises(s.SupplierPageError, match="zu groß"):
        s.read_page("https://shop.example/p")


def test_other_files_are_not_read(net):
    net.pages["shop.example/p"] = (200, {"Content-Type": "application/zip"}, b"PK")
    with pytest.raises(s.SupplierPageError, match="keine Produktseite"):
        s.read_page("https://shop.example/p")
    net.pages["shop.example/i"] = (200, HTML, b"<html>")
    with pytest.raises(s.SupplierPageError, match=r"HTTP 200, text/html statt Bild.*Sicherheitsabfrage"):
        s.picture_bytes("https://shop.example/i")


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
WEBP = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 32


@pytest.mark.parametrize("headers,body", [
    ({"Content-Type": "text/plain"}, PNG),   # a real picture the server named wrongly
    ({}, PNG),                                # ... or did not name at all
    ({"Content-Type": "image/webp"}, WEBP),
    ({"Content-Type": "text/html"}, WEBP),
])
def test_a_picture_is_taken_by_its_signature_not_its_name(net, headers, body):
    net.pages["shop.example/i"] = (200, headers, body)
    assert s.picture_bytes("https://shop.example/i") == body


def test_a_picture_request_names_its_page_and_the_formats_it_reads(net):
    net.pages["shop.example/i"] = (200, {"Content-Type": "image/png"}, PNG)
    s.picture_bytes("https://shop.example/i", "https://www.alibaba.com/product-detail/x_1.html")
    assert net.requests[-1]["Referer"] == "https://www.alibaba.com/product-detail/x_1.html"
    assert net.requests[-1]["Accept"] == "image/jpeg,image/png,image/webp,image/gif"
    assert "NettoDesk" in net.requests[-1]["User-Agent"]


def test_a_failed_big_picture_falls_back_to_another_size(monkeypatch):
    asked = []

    def fetch(url, referer=""):
        asked.append((url, referer))
        if url.endswith("big.jpg"):
            raise s.SupplierPageError("HTTP 200, text/html statt Bild")
        return PNG
    monkeypatch.setattr(s, "picture_bytes", fetch)
    monkeypatch.setattr(s, "square_picture", lambda data: b"squared")
    monkeypatch.setattr(s.listing_pictures, "finish",
                        lambda *a: {"url": "https://i.ebayimg.com/1.jpg", "source": "s", "warning": ""})
    ready, for_ai, warnings, for_browser = s.prepare_pictures(
        "tenant", ["https://sc04.alicdn.com/kf/big.jpg"], "production", "t", "white",
        s.listing_pictures.DEFAULT_COLOR, "https://www.alibaba.com/product-detail/x_1.html",
        [["https://sc04.alicdn.com/kf/small.jpg"]])
    assert [url for url, _ in asked] == ["https://sc04.alicdn.com/kf/big.jpg", "https://sc04.alicdn.com/kf/small.jpg"]
    assert {referer for _, referer in asked} == {"https://www.alibaba.com/product-detail/x_1.html"}
    assert ready == [{"number": 1, "url": "https://i.ebayimg.com/1.jpg", "source": "s"}]
    assert for_ai == [b"squared"] and warnings == [] and for_browser == []


def test_a_picture_the_shop_refuses_the_server_goes_to_the_browser(monkeypatch):
    def fetch(url, referer=""):
        raise s.SupplierPageError("HTTP 200, text/html statt Bild (Sicherheitsabfrage)")
    monkeypatch.setattr(s, "picture_bytes", fetch)
    ready, for_ai, warnings, for_browser = s.prepare_pictures(
        "tenant", ["https://sc04.alicdn.com/kf/big.jpg"], "production", "t", "white",
        s.listing_pictures.DEFAULT_COLOR, "https://www.alibaba.com/product-detail/x_1.html",
        [["https://sc04.alicdn.com/kf/small.jpg"]])
    assert ready == [] and warnings == []
    assert for_browser == [{"number": 1, "urls": ["https://sc04.alicdn.com/kf/big.jpg",
                                                   "https://sc04.alicdn.com/kf/small.jpg"]}]


def test_a_slow_page_is_given_up(net, monkeypatch):
    net.pages["shop.example/p"] = (200, HTML, b"<html>")
    clock = iter(range(0, 1000, 30))
    monkeypatch.setattr(s.time, "monotonic", lambda: next(clock))
    with pytest.raises(s.SupplierPageError, match="zu langsam"):
        s.read_page("https://shop.example/p")


def test_a_refusal_is_accepted_and_the_other_way_named(net):
    net.pages["shop.example/p"] = (403, HTML, b"Just a moment")
    with pytest.raises(s.SupplierPageError, match="Sicherheitsabfrage.*Strg\\+S"):
        s.read_page("https://shop.example/p")
    assert len(net.connected) == 1  # asked once, not again in another way


def test_short_ebay_link_is_followed_without_opening_the_listing(net, monkeypatch):
    net.names["ebay.us"] = ["93.184.216.35"]
    net.pages["ebay.us/m/Ab12"] = (301, {"Location": "https://www.ebay.de/itm/920123322554?mkevt=1"}, b"")
    monkeypatch.setattr(ebay_item_service, "_fetch", lambda number, market: ([item(number)], ""))
    assert s.read_page("https://ebay.us/m/Ab12")["title"] == "Kabel"
    assert [c[1] for c in net.connected] == ["ebay.us"]


# ---------------------------------------------------------------- the two forms

def test_link_fills_the_form_and_saves_nothing(client, register, net):
    headers, _ = register()
    net.pages["shop.example/p"] = (200, HTML, ld(PRODUCT).encode())
    r = client.post("/products/from-link", headers=headers, json={"url": "https://shop.example/p"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["price"] == {"value": "4.99", "currency": "EUR"} and d["pictures"] == ["https://shop.example/1.jpg"]
    assert set(d) == {"title", "pictures", "description", "specifics", *page_details.SOURCE}
    assert client.get("/products", headers=headers).json() == []


def test_link_needs_a_login_and_names_problems(client, register, net):
    assert client.post("/products/from-link", json={"url": "https://shop.example/p"}).status_code in (401, 403)
    headers, _ = register()
    r = client.post("/products/from-link", headers=headers, json={"url": "http://gibtsnicht.example/"})
    assert r.status_code == 422 and "gibt es nicht" in r.json()["detail"]


def _send(client, headers, page, url=""):
    return client.post("/products/from-saved-page", headers=headers, data={"url": url}, files={"file": ("seite.html", page, "text/html")})


def test_saved_page(client, register, net):
    headers, _ = register()
    r = _send(client, headers, ld(PRODUCT).encode(), "https://shop.example/p")
    assert r.status_code == 200 and r.json()["title"] == "USB-C Kabel" and net.connected == []
    # the link may also come from the file itself
    saved = b"<!-- saved from url=(0022)https://shop.example/p -->" + ld(PRODUCT).encode()
    assert _send(client, headers, saved).json()["source_url"] == "https://shop.example/p"
    assert "Link der Produktseite" in _send(client, headers, ld(PRODUCT).encode()).json()["detail"]


@pytest.mark.parametrize("page,message", [(b"%PDF-1.7\x00", "keine gespeicherte Webseite"), (b"", "keine gespeicherte Webseite"),
                                          (b"<" * (s.MAX_SAVED_PAGE_BYTES + 1), "zu groß"), (b"<html>leer</html>", "kein Produkttitel")])
def test_wrong_files_are_refused(client, register, page, message):
    headers, _ = register()
    r = _send(client, headers, page, "https://shop.example/p")
    assert r.status_code == 422 and message in r.json()["detail"]


def test_new_listing_from_a_link_of_any_shop_lists_nothing(client, register, net, monkeypatch):
    from tests.test_ebay_create_listing import _seller
    headers, account_id = _seller(client, register)
    from app.routers import ebay_create_listing as router
    monkeypatch.setattr(router, "_token", lambda account, db: "t")
    monkeypatch.setattr(s, "prepare_pictures", lambda *a: ([{"url": "https://i.ebayimg.com/1.jpg", "source": "s"}], [], [], []))
    monkeypatch.setattr(s.invoice_ai_service, "providers", lambda: [])
    monkeypatch.setattr(s, "suggest_categories", lambda q, market: ([], "nichts"))
    net.pages["shop.example/p"] = (200, HTML, ld(PRODUCT).encode())
    by_link = client.post("/ebay/new-listing/from-supplier", headers=headers, json={"account_id": account_id, "url": "https://shop.example/p"})
    by_file = client.post("/ebay/new-listing/from-saved-page", headers=headers, data={"account_id": account_id, "url": "https://shop.example/p"},
                          files={"file": ("seite.html", ld(PRODUCT).encode(), "text/html")})
    for r in (by_link, by_file):
        assert r.status_code == 200, r.text
        assert r.json()["title"] == "USB-C Kabel" and r.json()["source"]["price"] == {"value": "4.99", "currency": "EUR"}
    assert client.get("/products", headers=headers).json() == []


def test_the_ai_is_told_to_write_anew_and_to_name_no_other_seller():
    assert "Formuliere alles neu" in s.PROMPT and "anderer eBay-Verkäufer" in s.PROMPT


def test_plain_frame_keeps_the_brand_of_the_page():
    from app.services import supplier_listing_service as service
    source = {"title": "Lautsprecher", "text": "- Wasserdicht", "specifics": [{"name": "Marke", "value": "JBL"}]}
    made = service.basic_listing(source)
    assert made["specifics"] == {"Marke": "JBL", "Herstellernummer": "Nicht zutreffend"}
    assert "- Wasserdicht" in made["description"] and "- - " not in made["description"]
    assert service.basic_listing({**source, "specifics": []})["specifics"]["Marke"] == "Markenlos"
