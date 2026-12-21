"""App icons for the installable NettoDesk app, drawn from the existing logo
mark (frontend/assets/nettodesk-icon.svg) so no binary files live in the repo.
Identity unchanged: cream #FCF4EC, black square, white/orange cubes."""

import io
from functools import lru_cache

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from PIL import Image, ImageDraw

router = APIRouter(prefix="/pwa", tags=["pwa"])

_SIZES = {"icon-192.png": (192, False), "icon-512.png": (512, False),
          "icon-maskable-512.png": (512, True)}


@lru_cache(maxsize=3)
def _icon_png(size: int, maskable: bool) -> bytes:
    img = Image.new("RGB", (size, size), "#FCF4EC")
    draw = ImageDraw.Draw(img)
    pad = size * 0.14 if maskable else size * 0.06
    draw.rounded_rectangle([pad, pad, size - pad, size - pad],
                           radius=size * 0.20, fill="#010101")
    scale = (size - 2 * pad) / 100  # the SVG mark's viewBox is 100x100

    def rect(x, y, w, h, r, fill):
        draw.rounded_rectangle(
            [pad + x * scale, pad + y * scale, pad + (x + w) * scale, pad + (y + h) * scale],
            radius=r * scale, fill=fill)

    for x, y in [(19, 56), (41, 56), (41, 34), (63, 56), (63, 34)]:
        rect(x, y, 18, 18, 4, "#FFFFFF")
    rect(63, 12, 18, 18, 4, "#F48050")
    rect(15, 80, 70, 7, 3.5, "#F48050")
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


@router.get("/{name}")
def app_icon(name: str):
    if name not in _SIZES:
        raise HTTPException(status_code=404, detail="icon not found")
    size, maskable = _SIZES[name]
    return Response(content=_icon_png(size, maskable), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=604800"})
