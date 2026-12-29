"""Sidebar "Hinweise" must open the alerts panel and keep it open (29.12.2026).

The sidebar link opened the panel by clicking the top bell programmatically,
but the original click then kept bubbling to alert-bell's document handler,
which saw a click outside panel and bell and closed the panel in the same
instant — so pressing "Hinweise" appeared to do nothing. The link handler
must stop the click from propagating after delegating to the bell.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "frontend" / "app" / "dashboard-design.js").read_text(encoding="utf-8")
HTML = (ROOT / "frontend" / "app" / "dashboard.html").read_text(encoding="utf-8")


def _wire_hints():
    match = re.search(r"function wireHints\(\) \{(.*?)\n    \}", JS, flags=re.S)
    assert match, "wireHints not found"
    return match.group(1)


def test_sidebar_hinweise_click_does_not_bubble_to_document_close():
    body = _wire_hints()
    assert "event.preventDefault();" in body
    assert "event.stopPropagation();" in body
    assert "bell.click();" in body
    # Propagation must be stopped before the bell opens the panel.
    assert body.index("event.stopPropagation();") < body.index("bell.click();")


def test_sidebar_hinweise_link_and_dot_stay_in_dashboard():
    assert '<a href="#" id="nd-nav-hints">' in HTML
    assert 'id="nd-nav-hint-dot"' in HTML
    # Cache-bust so browsers pick up the fixed script.
    assert "dashboard-design.js?v=hinweise1" in HTML
