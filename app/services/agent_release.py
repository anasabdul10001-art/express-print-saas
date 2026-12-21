"""
The newest published print program (GitHub release "print-agent-vX.Y.Z").

The Print-Agents page compares it with the version each program reports, so a
customer sees when their program is old. Asked at most once an hour; when
GitHub can't be reached the answer is "unknown" and the page simply shows no
warning.
"""

import re
import threading
import time

import httpx

RELEASES_API = "https://api.github.com/repos/anasabdul10001-art/express-print-saas/releases/latest"
DOWNLOAD_URL = "https://github.com/anasabdul10001-art/express-print-saas/releases/latest/download/NettoDesk-Print-Agent-Setup.exe"
TAG_PREFIX = "print-agent-v"

CACHE_SECONDS = 3600
RETRY_SECONDS = 300  # after a failed lookup

_lock = threading.Lock()
_cached: tuple[float, str | None] | None = None  # (valid until, version)


def parse_version(value: str | None) -> tuple[int, ...] | None:
    """'1.2.0' -> (1, 2, 0); anything else -> None."""
    if not value or not re.fullmatch(r"\d+(\.\d+){0,3}", value.strip()):
        return None
    return tuple(int(part) for part in value.strip().split("."))


def _fetch() -> str | None:
    response = httpx.get(RELEASES_API, timeout=5, headers={"Accept": "application/vnd.github+json"})
    response.raise_for_status()
    tag = response.json().get("tag_name") or ""
    version = tag[len(TAG_PREFIX):] if tag.startswith(TAG_PREFIX) else None
    return version if parse_version(version) else None


def latest_version() -> str | None:
    global _cached
    with _lock:
        now = time.monotonic()
        if _cached and _cached[0] > now:
            return _cached[1]
        try:
            version = _fetch()
            _cached = (now + CACHE_SECONDS, version)
        except Exception:  # noqa: BLE001 - GitHub down must never break the page
            version = _cached[1] if _cached else None
            _cached = (now + RETRY_SECONDS, version)
        return version

