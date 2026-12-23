"""Dashboard "Abmelden" must stay visible (22.12.2026).

On short laptop windows the sticky 100vh sidebar content (~830px) was taller
than the viewport and the nav could neither shrink nor scroll, so the foot
with the logout button sat below the fold with no way to reach it. In the
collapsed icon rail the label is hidden and the icon was display:none
everywhere, leaving a 0px-wide invisible button. For superadmins the injected
Admin link also squeezed the button past the sidebar edge.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CSS = re.sub(r"/\*.*?\*/", "",
             (ROOT / "frontend" / "app" / "dashboard-design.css").read_text(encoding="utf-8"),
             flags=re.S)
HTML = (ROOT / "frontend" / "app" / "dashboard.html").read_text(encoding="utf-8")


def _rule(selector):
    # All declarations for this selector, including grouped rules.
    bodies = [m.group(2) for m in re.finditer(r"([^{}]+)\{([^}]*)\}", CSS)
              if selector in [s.strip() for s in m.group(1).split(",")]]
    assert bodies, selector
    return ";".join(bodies)


def test_nav_shrinks_and_scrolls_so_the_foot_stays_visible():
    nav = _rule("body.nd-dash .sidebar .nav")
    assert "flex:1 1 auto" in nav
    assert "min-height:0" in nav
    assert "overflow-y:auto" in nav


def test_sidebar_foot_is_pinned_not_shrunk_away():
    foot = _rule("body.nd-dash .side-foot")
    assert "flex:0 0 auto" in foot


def test_collapsed_rail_shows_the_logout_icon():
    icon = _rule("html.nav-collapsed body.nd-dash .logout svg")
    assert "display:block" in icon
    button = _rule("html.nav-collapsed body.nd-dash .logout")
    assert "min-width:38px" in button


def test_admin_link_wraps_instead_of_pushing_logout_out():
    actions = _rule("body.nd-dash .side-actions")
    assert "flex-wrap:wrap" in actions
    admin = _rule('body.nd-dash .side-actions a[href="admin.html"]')
    assert "white-space:nowrap" in admin


def test_logout_button_keeps_its_action_and_label():
    assert '<button onclick="logout(true)" class="logout" aria-label="Abmelden">' in HTML
    assert '<span data-i18n="nav.logout">Abmelden</span>' in HTML
    # Cache-bust so browsers pick up the fixed stylesheet.
    assert "dashboard-design.css?v=fidelity3" in HTML


def test_logout_looks_like_a_button_not_plain_text():
    # 23.12.2026: Petar confirmed the button shows, but asked for it to look
    # like a real button — background, border, rounded corners, icon, hover.
    button = _rule("body.nd-dash .logout")
    assert "display:inline-flex" in button
    assert "background:var(--peach-soft)" in button
    assert "border:1px solid var(--line)" in button
    assert "border-radius:11px" in button
    assert "padding:8px 14px" in button
    hover = _rule("body.nd-dash .logout:hover")
    assert "background:var(--peach)" in hover
    assert "border-color:var(--orange)" in hover
    icon = _rule("body.nd-dash .logout svg")
    assert "display:block" in icon


def test_mobile_menu_logout_is_a_distinct_button():
    button = _rule('body.nd-dash .nd-mobile-menu button[onclick="logout(true)"]')
    assert "background:var(--peach-soft)" in button
    assert "border-color:var(--orange)" in button
    assert "color:var(--orange-dark)" in button
