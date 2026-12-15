"""Every app page shows the result of a save in the window (toast.js), not only in a box at the top."""
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "frontend" / "app"


def test_every_app_page_loads_the_toast_after_its_own_scripts():
    for page in APP.glob("*.html"):
        html = page.read_text(encoding="utf-8")
        tag = '<script src="toast.js"></script>'
        assert html.count(tag) == 1, page.name
        # Last script of the page, so the page's own message helpers exist when it wraps them.
        assert html.rfind("<script") == html.find(tag), page.name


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
