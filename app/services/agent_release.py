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

# The repository also publishes other releases (e.g. the Flutter app), so
# "releases/latest" is NOT the print program: it once pointed at a Flutter
# release and every download button 404ed. Always pick the newest
# print-agent-v* release from the list, and pin static download links to a
# concrete print-agent tag.
RELEASES_API = "https://api.github.com/repos/anasabdul10001-art/express-print-saas/releases?per_page=30"
DOWNLOAD_URL = "https://github.com/anasabdul10001-art/express-print-saas/releases/download/print-agent-v1.4.0/NettoDesk-Print-Agent-Setup.exe"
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
    releases = response.json()
    if isinstance(releases, dict):
        releases = [releases]
    versions = []
    for release in releases if isinstance(releases, list) else []:
        tag = (release or {}).get("tag_name") or ""
        if tag.startswith(TAG_PREFIX):
            version = tag[len(TAG_PREFIX):]
            if parse_version(version):
                versions.append(version)
    return max(versions, key=parse_version) if versions else None


def download_url_for(version: str | None) -> str:
    """Windows installer of exactly that print-agent release (pinned tag,
    never releases/latest - see above)."""
    if version and parse_version(version):
        return ("https://github.com/anasabdul10001-art/express-print-saas"
                f"/releases/download/{TAG_PREFIX}{version}/NettoDesk-Print-Agent-Setup.exe")
    return DOWNLOAD_URL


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

