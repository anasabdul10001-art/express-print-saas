"""Turn a photo of a paper receipt into a clean scanned PDF.

No OpenCV on the server, so the paper detection is plain Pillow + arithmetic:
the background colour is sampled from the photo borders, pixels that differ
from it form a mask, the largest connected blob is the receipt, its convex
hull gives the four corners, and a perspective warp straightens it. The
result is cropped to the receipt only - no table, no fingers, no photo edges -
enhanced for readability and stored as PDF, never as the raw photo.

If no clear paper outline is found the whole photo is used (still as PDF) and
``detected`` is False, so the UI can tell the merchant to check the preview.
"""

import io
import math

from PIL import Image, ImageEnhance, ImageFilter, ImageOps

MAX_SIDE = 3000          # working size; phone photos are far larger than needed
DETECT_SIDE = 520        # detection runs on a small copy, corners are scaled back
MIN_AREA_RATIO = 0.12    # receipt must cover at least this much of the photo
MAX_AREA_RATIO = 0.96    # ... and not (nearly) all of it, or there is no outline
BACKGROUND_DISTANCE = 42  # colour distance from the border colour = "not background"


class ScanError(ValueError):
    """A message that can be shown to the user."""


def _border_colour(small: Image.Image) -> tuple[int, int, int]:
    """Median colour of the photo's border pixels (the table / background)."""
    w, h = small.size
    px = small.load()
    samples = []
    step = max(1, min(w, h) // 60)
    for x in range(0, w, step):
        samples += [px[x, 0], px[x, h - 1]]
    for y in range(0, h, step):
        samples += [px[0, y], px[w - 1, y]]
    return tuple(sorted(s[i] for s in samples)[len(samples) // 2] for i in range(3))


def _mask(small: Image.Image) -> bytearray:
    """1 where a pixel differs clearly from the background colour."""
    bg = _border_colour(small)
    w, h = small.size
    data = small.tobytes()
    mask = bytearray(w * h)
    limit = BACKGROUND_DISTANCE * BACKGROUND_DISTANCE
    for i in range(w * h):
        r, g, b = data[3 * i], data[3 * i + 1], data[3 * i + 2]
        if (r - bg[0]) ** 2 + (g - bg[1]) ** 2 + (b - bg[2]) ** 2 > limit:
            mask[i] = 1
    # Close small holes (text lines, logos) so the receipt is one solid blob.
    img = Image.frombytes("L", (w, h), bytes(v * 255 for v in mask))
    img = img.filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.MinFilter(13))  # close, then shrink a touch
    return bytearray(1 if v else 0 for v in img.tobytes())


def _largest_blob(mask: bytearray, w: int, h: int) -> list[tuple[int, int]]:
    """Boundary points of the largest connected component of the mask."""
    seen = bytearray(w * h)
    best: list[int] = []
    for start in range(w * h):
        if not mask[start] or seen[start]:
            continue
        stack, blob = [start], []
        seen[start] = 1
        while stack:
            i = stack.pop()
            blob.append(i)
            x, y = i % w, i // w
            for j in (i - 1 if x else -1, i + 1 if x < w - 1 else -1,
                      i - w if y else -1, i + w if y < h - 1 else -1):
                if j >= 0 and mask[j] and not seen[j]:
                    seen[j] = 1
                    stack.append(j)
        if len(blob) > len(best):
            best = blob
    inside = set(best)
    return [(i % w, i // w) for i in best
            if (i - 1) not in inside or (i + 1) not in inside
            or (i - w) not in inside or (i + w) not in inside]


def _hull(points: list[tuple[int, int]]) -> list[tuple[int, int]]:
    points = sorted(set(points))
    if len(points) < 4:
        return points

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower, upper = [], []
    for p in points:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(points):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _quad(hull: list[tuple[int, int]]):
    """The four corners (top-left, top-right, bottom-right, bottom-left)."""
    if len(hull) < 4:
        return None
    tl = min(hull, key=lambda p: p[0] + p[1])
    br = max(hull, key=lambda p: p[0] + p[1])
    tr = max(hull, key=lambda p: p[0] - p[1])
    bl = min(hull, key=lambda p: p[0] - p[1])
    quad = [tl, tr, br, bl]
    if len(set(quad)) < 4:
        return None
    area = abs(sum(quad[i][0] * quad[(i + 1) % 4][1] - quad[(i + 1) % 4][0] * quad[i][1]
                   for i in range(4))) / 2
    sides = [math.dist(quad[i], quad[(i + 1) % 4]) for i in range(4)]
    if min(sides) < 30 or area < 0.35 * sides[0] * sides[1]:
        return None  # a sliver, not a sheet of paper
    return quad


def _perspective_coeffs(target, source):
    """Coefficients mapping output (target) pixels back to source pixels."""
    matrix = []
    for (x, y), (u, v) in zip(target, source):
        matrix.append([x, y, 1, 0, 0, 0, -u * x, -u * y, u])
        matrix.append([0, 0, 0, x, y, 1, -v * x, -v * y, v])
    for col in range(8):  # Gauss-Jordan on the 8x9 system
        pivot = max(range(col, 8), key=lambda r: abs(matrix[r][col]))
        if abs(matrix[pivot][col]) < 1e-12:
            raise ScanError("Die Perspektive konnte nicht korrigiert werden.")
        matrix[col], matrix[pivot] = matrix[pivot], matrix[col]
        div = matrix[col][col]
        matrix[col] = [v / div for v in matrix[col]]
        for row in range(8):
            if row != col and matrix[row][col]:
                factor = matrix[row][col]
                matrix[row] = [a - factor * b for a, b in zip(matrix[row], matrix[col])]
    return tuple(matrix[i][8] for i in range(8))


def _warp(image: Image.Image, quad) -> Image.Image:
    width = int(max(math.dist(quad[0], quad[1]), math.dist(quad[3], quad[2])))
    height = int(max(math.dist(quad[0], quad[3]), math.dist(quad[1], quad[2])))
    scale = min(1.0, 2200 / max(width, height, 1))
    width, height = max(50, int(width * scale)), max(50, int(height * scale))
    target = [(0, 0), (width, 0), (width, height), (0, height)]
    coeffs = _perspective_coeffs(target, quad)
    return image.transform((width, height), Image.PERSPECTIVE, coeffs,
                           Image.BICUBIC, fillcolor=(255, 255, 255))


def _enhance(image: Image.Image) -> Image.Image:
    # Gentle only: strong autocontrast posterises a mostly-white receipt.
    image = ImageEnhance.Color(image).enhance(0.9)
    image = ImageEnhance.Contrast(image).enhance(1.06)
    image = ImageEnhance.Sharpness(image).enhance(1.35)
    return image


def scan_photo(content: bytes) -> dict:
    """Photo bytes -> {pdf, preview_jpeg, detected, width, height}.

    The PDF holds the cropped, straightened receipt only. Raises ScanError
    for a file that is not a readable picture.
    """
    try:
        image = Image.open(io.BytesIO(content))
        image = ImageOps.exif_transpose(image).convert("RGB")
    except Exception as exc:
        raise ScanError("Das Foto konnte nicht geöffnet werden.") from exc
    if min(image.size) < 200:
        raise ScanError("Das Foto ist zu klein. Bitte näher und schärfer fotografieren.")
    image.thumbnail((MAX_SIDE, MAX_SIDE))

    detected, result = False, image
    small = image.copy()
    small.thumbnail((DETECT_SIDE, DETECT_SIDE))
    mask = _mask(small)
    ratio = sum(mask) / len(mask)
    if MIN_AREA_RATIO <= ratio <= MAX_AREA_RATIO:
        boundary = _largest_blob(mask, small.width, small.height)
        quad = _quad(_hull(boundary))
        if quad:
            sx, sy = image.width / small.width, image.height / small.height
            quad = [(x * sx, y * sy) for x, y in quad]
            # A hair inside the outline, so no background rim survives the crop.
            cx = sum(p[0] for p in quad) / 4
            cy = sum(p[1] for p in quad) / 4
            quad = [(x + (cx - x) * 0.008, y + (cy - y) * 0.008) for x, y in quad]
            result, detected = _warp(image, quad), True

    result = _enhance(result)
    pdf = io.BytesIO()
    result.save(pdf, format="PDF", resolution=200.0)
    preview = result.copy()
    preview.thumbnail((900, 900))
    jpeg = io.BytesIO()
    preview.save(jpeg, format="JPEG", quality=82)
    return {"pdf": pdf.getvalue(), "preview_jpeg": jpeg.getvalue(),
            "detected": detected, "width": result.width, "height": result.height}
