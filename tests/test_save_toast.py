"""Every app page shows the result of a save in the window (toast.js), not only in a box at the top."""
import re
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "frontend" / "app"


def test_every_app_page_loads_the_toast_after_its_own_scripts():
    for page in APP.glob("*.html"):
        html = page.read_text(encoding="utf-8")
        tags = re.findall(r'<script src="toast\.js(?:\?[^"]*)?"></script>', html)
        assert len(tags) == 1, page.name
        tag = tags[0]
        # After all scripts of the page itself, so its message helpers exist when toast.js wraps them.
        # What follows may only be script files that define none of those helpers.
        rest = html[html.find(tag) + len(tag):]
        files = re.findall(r'<script src="([^"?]+)[^"]*"[^>]*></script>', rest)
        assert rest.count("<script") == len(files), page.name
        for file in files:
            script = (APP / file).read_text(encoding="utf-8")
            assert not re.search(r"function (showBanner|banner|say|profileMessage|privacyMessage)\b", script), (page.name, file)


def test_the_toast_wraps_the_page_helpers():
    script = (APP / "toast.js").read_text(encoding="utf-8")
    for helper in ("showBanner", "banner", "say", "profileMessage", "privacyMessage"):
        assert f'"{helper}"' in script
    assert "position: fixed" in script


def test_saves_without_a_helper_call_the_toast():
    for page, needle in {"ustva": 'showToast("Gespeichert."', "accounting": 'showToast("Gespeichert."',
                         "admin": "showToast(successBox.innerText", "settings": "showToast(result.textContent",
                         "new-listing": "showToast(text"}.items():
        assert needle in (APP / f"{page}.html").read_text(encoding="utf-8"), page
