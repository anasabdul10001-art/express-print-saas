"""Returns buttons must show what was clicked and ask in-page before executing (23.12.2026).

Petar could not tell which button he had pressed: the marking stayed on the
first (dark) button, and the native confirm() dialogs did not appear under
browser automation, so a real return could not be accepted through NettoDesk.
Execution actions now mark the clicked button, show a busy state, and ask
"Sind Sie sicher?" in an in-page dialog; only OK executes.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "frontend" / "app" / "ebay-tools.html").read_text(encoding="utf-8")
CODE = re.sub(r"/\*.*?\*/", "", HTML, flags=re.S)
CODE = re.sub(r"^\s*//.*$", "", CODE, flags=re.M)


def test_no_native_confirm_dialogs_left_on_the_page():
    assert not re.search(r"(?<![A-Za-z])confirm\s*\(", CODE)


def test_inpage_confirmation_dialog_exists():
    assert 'id="nd-confirm"' in HTML
    assert 'role="alertdialog"' in HTML
    assert "Sind Sie sicher?" in HTML
    assert 'id="nd-confirm-ok"' in HTML and ">OK</button>" in HTML
    assert 'id="nd-confirm-cancel"' in HTML and ">Abbrechen</button>" in HTML
    assert "returns-inpage-confirm-v1" in HTML  # live marker


def test_execution_actions_ask_before_running():
    for needle in [
        'askConfirm(action === "approve" ? `Rückgabe von ${r.buyer} annehmen?',
        "askConfirm(`Diese Nachricht an ${r.buyer} senden?",
        "askConfirm(question)",
        "askConfirm(`Ersatzartikel für ${r.buyer} eintragen?",
        "askConfirm(`Käufer „${name}“ blockieren?",
    ]:
        assert needle in HTML, needle


def test_clicked_button_is_marked_and_previous_unmarks():
    assert "function markSelected(button)" in HTML
    assert '.nd-btn.nd-selected, .nd-btn[aria-pressed="true"]' in HTML
    assert 'aria-pressed="false"' in HTML
    # Tabs move aria-selected with the marking.
    assert 'role="tablist"' in HTML
    assert 'b.setAttribute("aria-selected", on)' in HTML
    assert '.nd-tabs .tab[aria-selected="true"]' in HTML


def test_running_action_is_busy_and_not_double_clickable():
    assert "function setBusy(button, busy, label)" in HTML
    assert 'setBusy(button, true, "Wird ausgeführt …")' in HTML
    assert 'setBusy(button, true, "Wird gesendet …")' in HTML
    assert "button.disabled = true" in HTML
