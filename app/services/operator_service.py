"""
Who runs this installation. The name and address are typed once (OPERATOR_*
settings on the server, not in this public repository) and appear on the
Impressum, the privacy page, the terms and the processing agreement.

The marked defaults in app/config.py are the only placeholders. A value that is
empty or still starts with the marker counts as missing: the pages then show the
default, the API returns "", and scripts/check_legal_identity.py reports it.
"""

import html
import re

from sqlalchemy.orm import Session

from app.config import OPERATOR_TODO, Settings, settings
from app.models.site_page import SitePage

REQUIRED = ("name", "street", "city", "email")


def _value(key: str) -> str:
    value = getattr(settings, f"operator_{key}").strip()
    return "" if value.startswith(OPERATOR_TODO) else value


def _placeholder(key: str) -> str:
    return Settings.model_fields[f"operator_{key}"].default


def details(db: Session) -> dict:
    email = _value("email")
    if not email:  # the address the admin already published on the Impressum
        page = db.query(SitePage.content).filter(SitePage.slug == "impressum").scalar() or ""
        found = re.search(r"mailto:([^\"'?\s<>]+@[^\"'?\s<>]+)", page)
        email = found.group(1) if found else ""
    return {
        "name": _value("name"),
        "street": _value("street"),
        "city": _value("city"),
        "country": _value("country"),
        "email": email,
        "phone": _value("phone"),
        "vat_id": _value("vat_id"),
    }


def missing(values: dict) -> list[str]:
    """The settings that still have to be filled in before the site may take customers."""
    return [f"OPERATOR_{key.upper()}" for key in REQUIRED if not values[key]]


def render(content: str, values: dict) -> str:
    """Fills {{operator_*}} in a page. Lines marked as optional disappear when empty."""
    for key in ("phone", "vat_id"):
        block = re.compile(r"\{\{#%s\}\}(.*?)\{\{/%s\}\}" % (key, key), re.S)
        content = block.sub(lambda m: m.group(1) if values[key] else "", content)
    for key, value in values.items():
        content = content.replace("{{operator_%s}}" % key, html.escape(value or _placeholder(key)))
    return content
