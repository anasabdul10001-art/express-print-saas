"""Product-image uploads and serving every uploaded image.

The bytes are kept in the database (app/services/uploaded_images.py) and
served from NettoDesk itself; the external file storage whose quota ran out
is no longer involved in any upload.
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Response, UploadFile
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.user import User
from app.services import uploaded_images

router = APIRouter(prefix="/uploads", tags=["uploads"])

ALLOWED_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}


@router.post("/product-image")
async def upload_product_image(
    file: UploadFile,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Stores a product image in the database, owned by the seller's account,
    and returns its NettoDesk address, ready to save as a product's image_url."""
    if file.content_type not in ALLOWED_TYPES:
        raise HTTPException(status_code=400, detail="Nur JPEG, PNG, WEBP oder GIF erlaubt.")

    contents = await file.read()
    if len(contents) > 5 * 1024 * 1024:  # 5 MB limit
        raise HTTPException(status_code=400, detail="Datei zu groß (max. 5 MB).")
    try:
        uploaded_images.check(contents, file.content_type)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    image_url = uploaded_images.store(
        db, current_user.tenant_id, "product", contents, file.content_type)
    db.commit()
    return {"image_url": image_url}


@router.get("/images/{picture_id}.jpg")
@router.get("/images/{picture_id}.png")
@router.get("/images/{picture_id}.webp")
@router.get("/images/{picture_id}.gif")
@router.get("/images/{picture_id}.svg")
def serve_image(picture_id: uuid.UUID, db: Session = Depends(get_db)):
    """An uploaded picture (profile picture, logo, product image) by its
    unguessable id. These are shown publicly, so no sign-in; the sandbox
    header keeps even an SVG logo from running anything on this origin."""
    found = uploaded_images.serve(db, picture_id)
    if not found:
        raise HTTPException(status_code=404, detail="Bild nicht gefunden.")
    data, content_type = found
    return Response(content=data, media_type=content_type, headers={
        # The id is unique per upload, so the bytes at this address never change.
        "Cache-Control": "public, max-age=31536000, immutable",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    })
