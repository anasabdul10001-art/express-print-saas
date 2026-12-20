"""
The public pages (frontend/*.html), completed on the server before they are sent:

- <!-- include:name --> is replaced by frontend/partials/name.html (the one footer),
- {{operator_*}} by the operator's details (operator_service),
- {{page_title}} and {{page_content}} by the stored text of the page (SitePage),
- {{year}} by the current year.

So the legal texts, the operator's identity and the legal links are in the page
itself and need neither JavaScript nor a second request.
"""

import hashlib
import html
import logging
import re
from datetime import datetime
from pathlib import Path

from fastapi.responses import HTMLResponse, Response
from sqlalchemy.exc import SQLAlchemyError

from app.database import SessionLocal
from app.routers.plans import get_site_page
from app.services import operator_service, page_content

logger = logging.getLogger(__name__)

FRONTEND = Path("frontend")
PAGE_NAME = re.compile(r"[a-z][a-z-]*\.html")
INCLUDE = re.compile(r"<!-- include:([a-z-]+) -->")
UNAVAILABLE = (
    '<!DOCTYPE html><html lang="de"><head><meta charset="UTF-8"><title>NettoDesk</title></head>'
    "<body><p>Seite konnte nicht geladen werden. Bitte später erneut versuchen.</p>"
    '<p><a href="index.html">NettoDesk</a></p></body></html>'
)


def is_public_page(path: str) -> bool:
    return bool(PAGE_NAME.fullmatch(path)) and (FRONTEND / path).is_file()


def render(path: str) -> str:
    page = (FRONTEND / path).read_text(encoding="utf-8")
    page = INCLUDE.sub(lambda m: (FRONTEND / "partials" / f"{m.group(1)}.html").read_text(encoding="utf-8").strip(), page)
    page = page.replace("{{year}}", str(datetime.now().year))
    if "{{operator_" in page:
        with SessionLocal() as db:
            page = operator_service.render(page, operator_service.details(db))
    if "{{page_content}}" in page:
        with SessionLocal() as db:
            stored = get_site_page(Path(path).stem, db)
        # last, so that nothing inside the stored text is taken for a marker
        values = {"title": html.escape(stored.title), "content": page_content.to_html(stored.content)}
        page = re.sub(r"\{\{page_(title|content)\}\}", lambda m: values[m.group(1)], page)
    return page


def response(path: str, if_none_match: str | None) -> Response:
    try:
        page = render(path)
    except SQLAlchemyError:
        logger.exception("Public page %s could not be completed", path)
        return HTMLResponse(UNAVAILABLE, status_code=503)
    etag = f'"{hashlib.sha256(page.encode()).hexdigest()[:32]}"'
    known = [tag.strip().removeprefix("W/") for tag in (if_none_match or "").split(",")]
    if etag in known:
        return Response(status_code=304, headers={"ETag": etag})
    return HTMLResponse(page, headers={"ETag": etag})
