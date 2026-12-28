"""Profile picture, site logo and product images live in the database.

They used to go to the external file storage, whose quota running out
refused every upload ("Profilbild-Upload fehlgeschlagen."). Now NettoDesk
stores and serves them itself; addresses saved from the old storage are
left untouched.
"""

import base64
from urllib.parse import urlparse

from sqlalchemy import text

from app.database import SessionLocal, engine
from app.models.uploaded_image import UploadedImage

# A real 1x1 PNG.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII=")
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>'


def _path(url):
    return urlparse(url).path


def test_profile_picture_uploads_and_is_served_by_nettodesk(client, register):
    headers, _ = register()
    r = client.post("/auth/me/avatar", headers=headers,
                    files={"file": ("me.png", PNG, "image/png")})
    assert r.status_code == 200, r.text
    avatar_url = r.json()["avatar_url"]
    assert "/uploads/images/" in avatar_url and avatar_url.endswith(".png")
    assert "supabase" not in avatar_url

    # It stays on the account (a page reload reads it back) ...
    assert client.get("/auth/me", headers=headers).json()["avatar_url"] == avatar_url
    # ... and the picture itself loads without sign-in, byte for byte.
    served = client.get(_path(avatar_url))
    assert served.status_code == 200
    assert served.content == PNG
    assert served.headers["content-type"].startswith("image/png")
    assert served.headers["x-content-type-options"] == "nosniff"


def test_replacing_the_profile_picture_removes_the_old_one(client, register):
    headers, _ = register()
    first = client.post("/auth/me/avatar", headers=headers,
                        files={"file": ("a.png", PNG, "image/png")}).json()["avatar_url"]
    second = client.post("/auth/me/avatar", headers=headers,
                         files={"file": ("b.png", PNG, "image/png")}).json()["avatar_url"]
    assert second != first
    assert client.get(_path(first)).status_code == 404
    assert client.get(_path(second)).status_code == 200


def test_a_file_that_is_no_picture_is_refused(client, register):
    headers, _ = register()
    r = client.post("/auth/me/avatar", headers=headers,
                    files={"file": ("me.png", b"this is not a png", "image/png")})
    assert r.status_code == 400
    assert client.get("/auth/me", headers=headers).json()["avatar_url"] is None


def test_an_old_storage_address_is_left_untouched(client, register):
    headers, _ = register()
    me = client.get("/auth/me", headers=headers).json()
    old = "https://example.supabase.co/storage/v1/object/public/product-images/avatars/x.png"
    with engine.begin() as conn:
        conn.execute(text("UPDATE users SET avatar_url = :url WHERE id = :id"),
                     {"url": old, "id": me["id"]})
    assert client.get("/auth/me", headers=headers).json()["avatar_url"] == old
    # Uploading a new picture replaces the address without touching the old file.
    r = client.post("/auth/me/avatar", headers=headers,
                    files={"file": ("me.png", PNG, "image/png")})
    assert r.status_code == 200, r.text
    assert "/uploads/images/" in r.json()["avatar_url"]


def test_product_image_uploads_and_belongs_to_the_account(client, register):
    headers, _ = register()
    other_headers, _ = register()
    r = client.post("/uploads/product-image", headers=headers,
                    files={"file": ("hub.png", PNG, "image/png")})
    assert r.status_code == 200, r.text
    image_url = r.json()["image_url"]
    assert "/uploads/images/" in image_url and "supabase" not in image_url
    assert client.get(_path(image_url)).content == PNG

    me = client.get("/auth/me", headers=headers).json()
    other = client.get("/auth/me", headers=other_headers).json()
    with SessionLocal() as db:
        rows = db.query(UploadedImage).filter(UploadedImage.kind == "product").all()
        assert len(rows) == 1
        assert str(rows[0].tenant_id) == me["tenant_id"]
        assert str(rows[0].tenant_id) != other["tenant_id"]


def test_logo_uploads_as_svg_and_removing_it_deletes_it(client, register):
    headers, _ = register()
    me = client.get("/auth/me", headers=headers).json()
    with engine.begin() as conn:
        conn.execute(text("UPDATE users SET is_superadmin = true WHERE id = :id"),
                     {"id": me["id"]})

    r = client.post("/admin/logo", headers=headers,
                    files={"file": ("logo.svg", SVG, "image/svg+xml")})
    assert r.status_code == 200, r.text
    logo_url = r.json()["logo_url"]
    assert "/uploads/images/" in logo_url and logo_url.endswith(".svg")
    assert client.get("/site-settings").json()["logo_url"] == logo_url
    served = client.get(_path(logo_url))
    assert served.status_code == 200 and served.content == SVG
    assert "sandbox" in served.headers["content-security-policy"]

    # An SVG carrying a script is refused.
    bad = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    r = client.post("/admin/logo", headers=headers,
                    files={"file": ("logo.svg", bad, "image/svg+xml")})
    assert r.status_code == 400

    assert client.delete("/admin/logo", headers=headers).status_code == 200
    assert client.get("/site-settings").json()["logo_url"] is None
    assert client.get(_path(logo_url)).status_code == 404
