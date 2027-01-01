"""eBay-Zentrale belongs in the left menu, not under the eBay connect button.

Petar asked for it with the other menus on the left (01.01.2027): messages,
returns and statistics are daily work, but the only link sat under
"Mit eBay verbinden" on the dashboard, where it read as part of connecting
the account. layout.js now puts the entry directly after "Bestellungen" in
the sidebar and the mobile menu of every page that has them, copying an
inactive neighbour's classes so it matches the dashboard's class-less links
and the Tailwind menus alike. ebay-tools.html itself carries the same
sidebar and mobile menu as orders.html, with eBay-Zentrale marked active.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "frontend" / "app"
LAYOUT = (APP / "layout.js").read_text(encoding="utf-8")
DASHBOARD = (APP / "dashboard.html").read_text(encoding="utf-8")
EBAY = (APP / "ebay-tools.html").read_text(encoding="utf-8")
TRANSLATIONS = (ROOT / "frontend" / "translations.js").read_text(encoding="utf-8")

ACTIVE = ("flex items-center gap-3 px-3 py-2.5 rounded-lg text-sm "
          "font-semibold bg-brand-soft text-brand-deep")


def _menu_links(html, start_marker, end_marker):
    chunk = html[html.index(start_marker):html.index(end_marker, html.index(start_marker))]
    return re.findall(r'<a href="([^"]+)"(?: class="([^"]*)")?>', chunk)


def test_layout_puts_ebay_zentrale_after_bestellungen_in_both_menus():
    assert "function addEbayCenterLink()" in LAYOUT
    assert "addEbayCenterLink();" in LAYOUT
    body = LAYOUT[LAYOUT.index("function addEbayCenterLink()"):]
    body = body[:body.index("\n    }\n")]
    assert '"body aside nav"' in body
    assert '"#mobile-menu"' in body
    # Directly after Bestellungen, and never twice in one menu.
    assert "orders.after(link);" in body
    assert """menu.querySelector('a[href="ebay-tools.html"]')""" in body
    assert """menu.querySelector('a[href="orders.html"]')""" in body
    # Same look as the neighbours: classes copied from an inactive entry,
    # so the dashboard (no classes) and Tailwind pages both match.
    assert "neighbour.className" in body
    assert 'data-i18n="nav.ebayCenter">eBay-Zentrale</span>' in body


def test_dashboard_no_longer_links_ebay_zentrale_under_connect_button():
    assert "ebay-tools.html" not in DASHBOARD
    assert 'id="ebay-connect-btn"' in DASHBOARD
    assert 'data-i18n="dashboard.ebayConnect">Mit eBay verbinden</span>' in DASHBOARD


def test_ebay_center_is_translated():
    assert '"nav.ebayCenter": "eBay-Zentrale",' in TRANSLATIONS
    assert '"nav.ebayCenter": "eBay Center",' in TRANSLATIONS


def test_ebay_tools_has_the_same_sidebar_and_mobile_menu_as_orders():
    sidebar = _menu_links(EBAY, '<nav class="flex-1 p-3 space-y-1 overflow-y-auto">', "</nav>")
    mobile = _menu_links(EBAY, 'id="mobile-menu"', "<main ")
    for links in (sidebar, mobile):
        hrefs = [href for href, _ in links]
        assert hrefs.count("ebay-tools.html") == 1
        # Directly after Bestellungen, marked active; Bestellungen is not.
        assert hrefs[hrefs.index("orders.html") + 1] == "ebay-tools.html"
        classes = dict(links)
        assert classes["ebay-tools.html"] == ACTIVE
        assert "bg-brand-soft" not in classes["orders.html"]
    # User card, log out and the language switch, as on the other pages.
    assert 'id="sidebar-user-name"' in EBAY
    assert 'id="sidebar-user-email"' in EBAY
    assert EBAY.count('<button onclick="logout(true)"') == 2
    assert 'data-lang-btn="de"' in EBAY and 'data-lang-btn="en"' in EBAY
    assert 'src="../translations.js"' in EBAY
    assert 'src="../i18n.js"' in EBAY
    assert 'src="../site-logo.js"' in EBAY
    # The menu behaviour copied from orders.html, Admin entry included.
    assert "function toggleMobileMenu()" in EBAY
    assert "function logout(toHome)" in EBAY
    assert "loadSidebarProfile" in EBAY
    assert "admin.html" in EBAY
    # The lone back link is gone; the sidebar is the way back now.
    assert "← Dashboard" not in EBAY


def test_ebay_tools_content_and_tabs_are_unchanged():
    # layout.js stretches main to full width, so the content keeps its
    # readable width in a centred wrap.
    assert 'class="nd-ebay-wrap"' in EBAY
    assert "main > .nd-ebay-wrap { max-width: 56rem; margin: 0 auto; }" in EBAY
    for tab in ("messages", "cases", "traffic", "policies", "offers"):
        assert f'data-tab="{tab}"' in EBAY
    for label in ("Nachrichten", "Rückgaben &amp; Streitfälle", "Statistik",
                  "Versandrichtlinien", "Angebote an Interessenten"):
        assert label in EBAY
