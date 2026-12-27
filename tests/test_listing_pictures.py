"""Own photos and cost fields of the new-listing page. Storage, eBay and AI are always faked."""
import io
import uuid

import pytest
from PIL import Image, ImageDraw

from app.services import listing_pictures as lp
from app.services import supplier_listing_service as s
from tests.test_ebay_create_listing import _body, _seller, ebay  # noqa: F401  (fixture)


def _photo(background=(255, 255, 255), size=(800, 500), fmt="JPEG", exif=None):
    img = Image.new("RGB", size, background)
    ImageDraw.Draw(img).rectangle((250, 150, 550, 350), fill=(20, 20, 20))
    out = io.BytesIO()
    img.save(out, fmt, **({"exif": exif} if exif else {}))
    return out.getvalue()


def _open(data):
    return Image.open(io.BytesIO(data)).convert("RGB")


@pytest.mark.parametrize("style", lp.STYLES)
@pytest.mark.parametrize("background", [(255, 255, 255), (60, 120, 60)])
def test_every_style_gives_a_square_with_the_product_in_the_middle(style, background):
    out = _open(lp.render(_photo(background), style, "#FF0000"))
    assert out.size == (1600, 1600) and max(out.getpixel((800, 800))) < 60
    corner = out.getpixel((4, 4))
    if style in ("gradient", "card"):
        assert corner[0] > 200 and corner[1] < 80  # the chosen colour
    else:
        assert min(corner) > 250


def test_photo_with_its_own_background_goes_on_a_card_instead_of_being_tinted():
    out = _open(lp.render(_photo((60, 120, 60)), "gradient", "#FF0000"))
    assert abs(out.getpixel((800, 520))[1] - 120) < 12


def test_phone_photo_is_turned_upright():
    exif = Image.Exif()
    exif[0x0112] = 6
    assert lp._open(_photo(size=(900, 600), exif=exif)).size == (600, 900)


def test_broken_and_huge_files_are_refused(monkeypatch):
    with pytest.raises(ValueError):
        lp.render(b"no picture")
    monkeypatch.setattr(lp, "MAX_OTHER_PIXELS", 1000)
    with pytest.raises(ValueError, match="Bildpunkte"):
        lp.render(_photo(fmt="PNG"))


@pytest.fixture
def storage(monkeypatch):
    """The finished pictures eBay was handed as files; sources stay in the test database."""
    files = {}

    def host(env, token, data):
        url = f"https://i.ebayimg.com/{uuid.uuid4()}.jpg"
        files[url] = data
        return url
    monkeypatch.setattr(lp.ebay_listing_editor, "host_bytes_on_ebay", host)
    return files


def _upload(client, headers, account_id, data, style="white"):
    return client.post("/ebay/new-listing/pictures", headers=headers, data={"account_id": account_id, "style": style},
                       files={"file": ("a.jpg", data, "image/jpeg")})


def test_upload_then_another_style_starts_from_the_original(client, register, ebay, storage):  # noqa: F811
    headers, account_id = _seller(client, register)
    first = _upload(client, headers, account_id, _photo(), "gradient")
    assert first.status_code == 200, first.text
    d = first.json()
    assert d["url"].startswith("https://i.ebayimg.com/")
    assert "/ebay/new-listing/pictures/source/" in d["source"]  # the original, in our database
    assert _open(storage[d["url"]]).size == (1600, 1600)
    r = client.post("/ebay/new-listing/pictures/restyle", headers=headers,
                    json={"account_id": account_id, "url": d["source"], "style": "card"})
    assert r.status_code == 200 and r.json()["source"] == d["source"] and r.json()["url"] != d["url"]
    assert len(storage) == 2  # two finished pictures went to eBay as files
    assert ebay.calls == []


def test_upload_refuses_junk_wrong_style_and_other_accounts(client, register, ebay, storage, monkeypatch):  # noqa: F811
    headers, account_id = _seller(client, register)
    assert _upload(client, headers, account_id, b"junk").status_code == 422
    assert _upload(client, headers, account_id, _photo(), "neon").status_code == 422
    other, _ = register()
    assert _upload(client, other, account_id, _photo()).status_code == 404
    monkeypatch.setattr(lp, "MAX_UPLOAD_BYTES", 100)
    assert _upload(client, headers, account_id, _photo()).status_code == 413
    assert storage == {}


def test_texts_from_own_photos_and_pasted_text(client, register, ebay, storage, monkeypatch):  # noqa: F811
    headers, account_id = _seller(client, register)
    source = _upload(client, headers, account_id, _photo()).json()["source"]
    seen = {}

    def write(material, language, pictures):
        seen.update(material, pictures=len(pictures))
        return {"title": "AUX Kabel", "description": "Beschreibung", "specifics": {}, "category_query": "AUX", "provider": "Groq"}
    monkeypatch.setattr(s, "write_listing", write)
    monkeypatch.setattr(s, "suggest_categories", lambda q, m: ([{"id": "1", "name": "Kabel"}], ""))
    r = client.post("/ebay/new-listing/from-photos", headers=headers,
                    json={"account_id": account_id, "text": "\nUSB-C Kabel 1m\nNylon", "sources": [source]})
    assert r.status_code == 200 and r.json()["title"] == "AUX Kabel" and "pictures" not in r.json()
    assert seen == {"title": "USB-C Kabel 1m", "text": "USB-C Kabel 1m\nNylon", "pictures": 1}


def test_texts_need_material_and_only_own_pictures(client, register, ebay, storage):  # noqa: F811
    headers, account_id = _seller(client, register)
    ask = lambda **body: client.post("/ebay/new-listing/from-photos", headers=headers, json={"account_id": account_id, **body})
    assert ask().status_code == 422
    foreign = f"{lp._folder(uuid.uuid4())}source-{uuid.uuid4()}.jpg"
    assert ask(sources=[foreign]).status_code == 422
    invented = f"https://express-print-saas.onrender.com/ebay/new-listing/pictures/source/{uuid.uuid4()}.jpg"
    assert ask(sources=[invented]).status_code == 422  # named like ours, but not this account's
    assert ask(sources=["https://evil.example/a.jpg"]).status_code == 422


FACTS = {"purchase_price": "1.20", "supplier_shipping_cost": "0.35", "packaging_cost": "0.10", "ebay_fee_percent": "12",
         "shelf_location": "A3-14", "weight_kg": "0.050", "length_cm": 10, "width_cm": 5, "height_cm": 2}


def test_costs_are_stored_with_the_product_and_never_sent_to_ebay(client, register, ebay):  # noqa: F811
    headers, account_id = _seller(client, register)
    r = client.post("/ebay/new-listing/publish", headers=headers, json=_body(account_id, confirm=True, sku="K1", product=FACTS))
    assert r.status_code == 200, r.text
    p = client.get("/products", headers=headers).json()[0]
    assert {k: float(p[k]) if k != "shelf_location" else p[k] for k in FACTS} == \
        {k: float(v) if k != "shelf_location" else v for k, v in FACTS.items()}
    assert "A3-14" not in ebay.calls[0][1] and "0.35" not in ebay.calls[0][1]


def test_relisting_fills_costs_but_keeps_what_was_left_empty(client, register, ebay):  # noqa: F811
    headers, account_id = _seller(client, register)
    client.post("/products", headers=headers, json={"sku": "K1", "title": "Alt", "stock_quantity": 9, "shelf_location": "B1"})
    client.post("/ebay/new-listing/publish", headers=headers,
                json=_body(account_id, confirm=True, sku="K1", product={"purchase_price": "2.50"}))
    p = client.get("/products", headers=headers).json()[0]
    assert float(p["purchase_price"]) == 2.5 and (p["title"], p["stock_quantity"], p["shelf_location"]) == ("Alt", 9, "B1")


def test_robot_check_is_named_and_never_solved(monkeypatch):
    page = '<script src="//g.alicdn.com/sd/punish/0.0.1/qrcode.min.js"></script><div id="nocaptcha"></div>'
    fetched = []

    def get(url, limit, kinds=None):
        fetched.append(url)
        return s.httpx.Response(200, text=page, request=s.httpx.Request("GET", url))
    monkeypatch.setattr(s, "safe_get", get)
    with pytest.raises(s.SupplierPageError, match="alibaba.com zeigt NettoDesk .*Sicherheitsabfrage.*Fotos"):
        s.read_page("Schau mal: https://www.alibaba.com/product-detail/x_1.html toll")
    assert fetched == ["https://www.alibaba.com/product-detail/x_1.html"]


def _browser_upload(client, headers, account_id, files, numbers=""):
    return client.post("/ebay/new-listing/pictures/browser", headers=headers,
                       data={"account_id": account_id, "style": "white", "numbers": numbers},
                       files=[("files", (f"bild-{i}", data, "image/jpeg")) for i, data in enumerate(files, 1)])


def test_browser_pictures_are_checked_and_finished_like_own_photos(client, register, ebay, storage):  # noqa: F811
    headers, account_id = _seller(client, register)
    r = _browser_upload(client, headers, account_id, [_photo(), b"<html>robot check</html>"], "2,3")
    assert r.status_code == 200, r.text
    d = r.json()
    assert [p["number"] for p in d["pictures"]] == [2]
    assert d["pictures"][0]["url"].startswith("https://i.ebayimg.com/")
    assert d["warnings"] == ["Bild 3 wurde übersprungen (kein Bild)."]
    assert ebay.calls == []


def test_browser_pictures_refuse_too_many_and_too_big(client, register, ebay, storage, monkeypatch):  # noqa: F811
    headers, account_id = _seller(client, register)
    r = _browser_upload(client, headers, account_id, [_photo()] * 13)
    assert r.status_code == 422 and "12 Bilder" in r.json()["detail"]
    monkeypatch.setattr(s, "MAX_IMAGE_BYTES", 100)
    d = _browser_upload(client, headers, account_id, [_photo()], "1").json()
    assert d["pictures"] == [] and "größer als 8 MB" in d["warnings"][0]
    assert storage == {}


def test_when_ebay_refuses_the_file_nettodesk_serves_the_picture_itself(client, register, ebay, storage, monkeypatch):  # noqa: F811
    headers, account_id = _seller(client, register)

    def refuse(env, token, data):
        raise ValueError("eBay hat ein Bild nicht angenommen (HTTP 402)")
    monkeypatch.setattr(lp.ebay_listing_editor, "host_bytes_on_ebay", refuse)
    d = _upload(client, headers, account_id, _photo()).json()
    assert "/ebay/new-listing/pictures/listing/" in d["url"] and "NettoDesk geladen" in d["warning"]
    served = client.get(d["url"].split("onrender.com")[-1])  # no sign-in: eBay fetches this address
    assert served.status_code == 200 and served.headers["content-type"] == "image/jpeg"
    assert _open(served.content).size == (1600, 1600)
    # the original is still there for another look, without any external storage
    r = client.post("/ebay/new-listing/pictures/restyle", headers=headers,
                    json={"account_id": account_id, "url": d["source"], "style": "card"})
    assert r.status_code == 200 and r.json()["source"] == d["source"]
