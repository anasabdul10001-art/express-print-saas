"""Pictures for a new listing: the seller's own photos (or a supplier's), in the look they choose.

Every picture is kept twice: a reduced copy of the original ("source"), so the look can be
changed later without stacking one look on the other, and the finished 1600 x 1600 square.
The finished square is uploaded to eBay Picture Services as a file; the source copy stays
in our own database. Neither step needs the external file storage, whose quota running
out used to refuse every picture. Nothing is cut off the product, and no AI touches them.
"""

import io
import re
import threading
import uuid

import httpx
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

from app.config import settings
from app.database import SessionLocal
from app.models.listing_picture import ListingPicture
from app.services import ebay_listing_editor

BUCKET = "product-images"  # where sources of older drafts still live
SIDE = 1600
SOURCE_SIDE = 2000
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
MAX_JPEG_PIXELS = 120_000_000  # phone photos: a JPEG is decoded at a reduced size
MAX_OTHER_PIXELS = 30_000_000  # other formats have to be decoded in full
STYLES = ("white", "gradient", "card", "original")
DEFAULT_COLOR = "#DCE6F2"
WHITE = (255, 255, 255)
NEAR_WHITE = 232

# one picture at a time: the server has little memory
_one_at_a_time = threading.Semaphore(1)


def _open(data: bytes) -> Image.Image:
    """The picture upright, at most SOURCE_SIDE wide or high, as RGB or RGBA."""
    try:
        img = Image.open(io.BytesIO(data))
        jpeg = img.format == "JPEG"
        if img.width * img.height > (MAX_JPEG_PIXELS if jpeg else MAX_OTHER_PIXELS):
            raise ValueError("Das Bild hat zu viele Bildpunkte, bitte kleiner speichern.")
        if jpeg:
            img.draft("RGB", (SOURCE_SIDE, SOURCE_SIDE))
        img.load()
        img = ImageOps.exif_transpose(img)
    except ValueError as exc:
        raise ValueError(str(exc) if "Bildpunkte" in str(exc) else "kein lesbares Bild") from exc
    except Exception as exc:  # Pillow raises many kinds for broken files
        raise ValueError("kein lesbares Bild") from exc
    transparent = img.mode in ("RGBA", "LA") or "transparency" in img.info
    img = img.convert("RGBA" if transparent else "RGB")
    img.thumbnail((SOURCE_SIDE, SOURCE_SIDE), Image.LANCZOS)
    return img


def _flat(img: Image.Image) -> Image.Image:
    """Transparent parts become white."""
    if img.mode != "RGBA":
        return img
    return Image.alpha_composite(Image.new("RGBA", img.size, WHITE + (255,)), img).convert("RGB")


def _jpeg(img: Image.Image, quality: int = 90) -> bytes:
    out = io.BytesIO()
    img.save(out, "JPEG", quality=quality, optimize=True)
    return out.getvalue()


def _on_white(img: Image.Image) -> bool:
    """True if the photo already has a white background (nearly all of its edge is white)."""
    small = img.resize((120, 120), Image.BILINEAR)
    darkest = ImageChops.darker(ImageChops.darker(*small.split()[:2]), small.split()[2])
    edge = [darkest.getpixel(p) for i in range(120) for p in ((i, 1), (i, 118), (1, i), (118, i))]
    return sum(v >= NEAR_WHITE for v in edge) >= 0.85 * len(edge)


def _trim(img: Image.Image) -> Image.Image:
    """Takes away the empty white margin, so the product fills the picture."""
    gray = ImageOps.grayscale(img).filter(ImageFilter.MedianFilter(3))
    box = gray.point(lambda v: 255 if v < 244 else 0).getbbox()
    if not box or (box[2] - box[0]) < 20 or (box[3] - box[1]) < 20:
        return img
    pad = round(max(img.size) * 0.01)
    return img.crop((max(0, box[0] - pad), max(0, box[1] - pad),
                     min(img.width, box[2] + pad), min(img.height, box[3] + pad)))


def _fit(img: Image.Image, side: int) -> Image.Image:
    scale = side / max(img.size)
    return img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)


def _background(color: str) -> Image.Image:
    """White in the middle, the chosen colour towards the edges."""
    mask = Image.radial_gradient("L").resize((SIDE, SIDE), Image.BICUBIC)
    return Image.composite(Image.new("RGB", (SIDE, SIDE), color), Image.new("RGB", (SIDE, SIDE), WHITE), mask)


def _with_shadow(canvas: Image.Image, draw_shape, blur: int, strength: int) -> Image.Image:
    shadow = Image.new("L", canvas.size, 0)
    draw_shape(ImageDraw.Draw(shadow), strength)
    shadow = shadow.filter(ImageFilter.GaussianBlur(blur))
    return Image.composite(Image.new("RGB", canvas.size, (28, 40, 60)), canvas, shadow)


def _rounded(size: tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius, fill=255)
    return mask


def _card(img: Image.Image, color: str, white: bool) -> Image.Image:
    """The photo on a white card with round corners, on the coloured background."""
    canvas, card = _background(color), 1360
    left = (SIDE - card) // 2
    canvas = _with_shadow(canvas, lambda d, s: d.rounded_rectangle(
        (left, left + 18, left + card, left + card + 18), 70, fill=s), 28, 80)
    canvas.paste(WHITE, (left, left), _rounded((card, card), 70))
    photo = _fit(img, 1220 if white else 1280)
    canvas.paste(photo, ((SIDE - photo.width) // 2, (SIDE - photo.height) // 2), _rounded(photo.size, 1 if white else 40))
    return canvas


def render(data: bytes, style: str = "white", color: str = DEFAULT_COLOR) -> bytes:
    """The finished square as JPEG. Raises ValueError if the file is no readable picture."""
    if style not in STYLES:
        raise ValueError("Diesen Bildstil gibt es nicht.")
    img = _flat(_open(data))
    if style == "original":  # as it is, only made square with white bars
        photo = _fit(img, SIDE)
        canvas = Image.new("RGB", (SIDE, SIDE), WHITE)
        canvas.paste(photo, ((SIDE - photo.width) // 2, (SIDE - photo.height) // 2))
        return _jpeg(canvas)
    white = _on_white(img)
    if white:
        img = _trim(img)
    if style == "card" or (style == "gradient" and not white):
        # a photo with a background of its own cannot be blended into the colour
        return _jpeg(_card(img, color, white))
    photo = _fit(img, int(SIDE * (0.94 if style == "white" else 0.82)))
    left, top = (SIDE - photo.width) // 2, (SIDE - photo.height) // 2
    if style == "white":
        canvas = Image.new("RGB", (SIDE, SIDE), WHITE)
        canvas.paste(photo, (left, top))
        return _jpeg(canvas)
    bottom = top + photo.height
    canvas = _with_shadow(_background(color), lambda d, s: d.ellipse(
        (left + photo.width * 0.08, bottom - 26, left + photo.width * 0.92, bottom + 30), fill=s), 24, 110)
    layer = Image.new("RGB", (SIDE, SIDE), WHITE)
    layer.paste(photo.point(lambda v: min(255, round(v * 255 / 246))), (left, top))  # nearly white becomes white
    return _jpeg(ImageChops.multiply(canvas, layer))


# ---------------------------------------------------------------- storing

def _folder(tenant_id) -> str:
    return f"{settings.supabase_url}/storage/v1/object/public/{BUCKET}/{tenant_id}/"


_OWN = re.compile(r"/ebay/new-listing/pictures/(source|listing)/([0-9a-f-]{36})\.(jpg|png)$")


def own_picture(url: str) -> tuple[str, uuid.UUID] | None:
    """(kind, id) if this address names a picture in our database, else None."""
    found = _OWN.search(url or "")
    if not found:
        return None
    try:
        return found.group(1), uuid.UUID(found.group(2))
    except ValueError:
        return None


def is_source(tenant_id, url: str) -> bool:
    """True for a source picture this account stored itself (in the database now,
    in the external file storage for older drafts). The database kind is only
    named here; that it belongs to this account is checked when it is loaded."""
    own = own_picture(url)
    if own:
        return own[0] == "source"
    return url.startswith(_folder(tenant_id)) and bool(
        re.fullmatch(r"source-[0-9a-f-]{36}\.(jpg|png)", url[len(_folder(tenant_id)):]))


def store(tenant_id, data: bytes, kind: str = "listing") -> str:
    """Keeps the bytes in the database and returns their NettoDesk address."""
    png = data.startswith(b"\x89PNG")
    picture = ListingPicture(tenant_id=tenant_id, kind=kind, data=data,
                             content_type="image/png" if png else "image/jpeg")
    with SessionLocal() as db:
        db.add(picture)
        db.commit()
        picture_id = picture.id
    base = settings.public_base_url.rstrip("/")
    return f"{base}/ebay/new-listing/pictures/{kind}/{picture_id}.{'png' if png else 'jpg'}"


def load(tenant_id, url: str) -> bytes | None:
    """The bytes of a database picture of this account, or None if it is not one."""
    own = own_picture(url)
    if not own:
        return None
    with SessionLocal() as db:
        picture = db.query(ListingPicture).filter(
            ListingPicture.id == own[1], ListingPicture.tenant_id == tenant_id,
            ListingPicture.kind == own[0]).first()
        return picture.data if picture else None


def serve(picture_id: uuid.UUID) -> tuple[bytes, str] | None:
    """A finished picture by its unguessable id, for eBay and the page to load."""
    with SessionLocal() as db:
        picture = db.query(ListingPicture).filter(
            ListingPicture.id == picture_id, ListingPicture.kind == "listing").first()
        return (picture.data, picture.content_type) if picture else None


def _source_copy(data: bytes) -> bytes:
    img = _open(data)
    if img.mode == "RGBA":
        out = io.BytesIO()
        img.save(out, "PNG", optimize=True)
        return out.getvalue()
    return _jpeg(img, 92)


def finish(tenant_id, data: bytes, style: str, color: str, environment: str, token: str,
           source: str | None = None) -> dict:
    """Stores one picture in the chosen look: {"url", "source", "warning"}."""
    with _one_at_a_time:
        done = render(data, style, color)
        copy = None if source else _source_copy(data)
    source = source or store(tenant_id, copy, "source")
    try:
        return {"url": ebay_listing_editor.host_bytes_on_ebay(environment, token, done),
                "source": source, "warning": None}
    except (ValueError, httpx.HTTPError):
        # eBay would not take the file: NettoDesk serves the finished picture
        # itself, so the draft and the publish still have a working address.
        return {"url": store(tenant_id, done), "source": source,
                "warning": "eBay hat das Bild nicht selbst gespeichert, es wird von NettoDesk geladen."}
