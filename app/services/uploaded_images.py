"""Uploaded images (profile picture, site logo, product images) in the database.

Same pattern as the listing pictures: the bytes stay in our own database and
NettoDesk serves them under an unguessable id, so no upload depends on the
external file storage whose quota running out used to refuse them all.
Addresses already saved from that storage are left untouched and keep working
whenever it is reachable again.
"""

import re
import uuid

from sqlalchemy.orm import Session

from app.config import settings
from app.models.uploaded_image import UploadedImage

EXTENSIONS = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/svg+xml": "svg",
}

_OWN = re.compile(r"/uploads/images/([0-9a-f-]{36})\.(?:jpg|png|webp|gif|svg)$")
_SVG_FORBIDDEN = re.compile(
    r"<\s*(script|foreignobject|iframe|object|embed)\b|javascript:|\son\w+\s*=",
    re.IGNORECASE,
)


def check(data: bytes, content_type: str) -> None:
    """Raises ValueError unless the bytes really are a picture of the named type.

    The declared type alone is not trusted: the file signature has to match,
    so a renamed non-image (or a script dressed as one) is refused.
    """
    ok = {
        "image/jpeg": data.startswith(b"\xff\xd8\xff"),
        "image/png": data.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/webp": len(data) > 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP",
        "image/gif": data.startswith((b"GIF87a", b"GIF89a")),
    }.get(content_type)
    if content_type == "image/svg+xml":
        text = data.decode("utf-8", errors="ignore")
        ok = "<svg" in text.lower() and not _SVG_FORBIDDEN.search(text)
    if not ok:
        raise ValueError("Die Datei ist kein gültiges Bild.")


def store(db: Session, tenant_id, kind: str, data: bytes, content_type: str) -> str:
    """Adds the picture and returns its NettoDesk address.

    Only flushed, not committed: the caller commits it together with the row
    that will point at the address (the user's avatar_url, the site logo),
    so the two can never disagree.
    """
    picture = UploadedImage(tenant_id=tenant_id, kind=kind, data=data,
                            content_type=content_type)
    db.add(picture)
    db.flush()
    base = settings.public_base_url.rstrip("/")
    return f"{base}/uploads/images/{picture.id}.{EXTENSIONS[content_type]}"


def discard(db: Session, url: str | None, kind: str, tenant_id=None) -> None:
    """Deletes the picture behind one of our own addresses, if it is one.

    Used when a profile picture or logo is replaced or removed, so old files
    do not pile up. An address from the old external storage names nothing
    here and is simply left alone. Only flushed; the caller commits.
    """
    found = _OWN.search(url or "")
    if not found:
        return
    try:
        picture_id = uuid.UUID(found.group(1))
    except ValueError:
        return
    query = db.query(UploadedImage).filter(
        UploadedImage.id == picture_id, UploadedImage.kind == kind)
    if tenant_id is not None:
        query = query.filter(UploadedImage.tenant_id == tenant_id)
    query.delete(synchronize_session=False)


def serve(db: Session, picture_id: uuid.UUID) -> tuple[bytes, str] | None:
    """A picture by its unguessable id, for the page to load without sign-in
    (profile pictures, logos and product images are shown publicly anyway)."""
    picture = db.query(UploadedImage).filter(UploadedImage.id == picture_id).first()
    return (picture.data, picture.content_type) if picture else None
