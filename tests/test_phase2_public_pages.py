"""Phase 2: honest, complete public pages (22.12.2026)."""
import re
from pathlib import Path

from app.routers.plans import DEFAULT_SITE_PAGES
from app.services import legal_texts, public_texts, site_page_fixes

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"


def test_every_default_page_has_real_content():
    for slug, page in DEFAULT_SITE_PAGES.items():
        assert len(page["content"]) > 200, slug
        assert "[PLATZHALTER" not in page["content"], slug


def test_no_trial_or_old_plans_on_public_pages():
    texts = [p["content"] for p in DEFAULT_SITE_PAGES.values()]
    texts += [(FRONTEND / n).read_text(encoding="utf-8")
              for n in ("index.html", "pricing.html", "register.html")]
    for text in texts:
        assert "14 Tage kostenlos" not in text
        assert "kostenlose Testphase" not in text
        assert "39,99" not in text


def test_pricing_is_the_unified_model_everywhere_it_is_named():
    faq = public_texts.FAQ
    assert "30 Bestellungen pro Monat" in faq
    assert "9,99 €" in faq and "19,99 €" in faq and "ersten" in faq
    policies = legal_texts.policies()
    assert "Einführungspreis 9,99 €" in policies
    assert "ersten 100 Abonnenten behalten den Einführungspreis" in policies
    assert "keine Gebühr pro Bestellung" in policies


def test_partners_programme_is_not_sold_as_open():
    assert "in Vorbereitung" in public_texts.PARTNERS
    assert "noch nicht möglich" in public_texts.PARTNERS
    assert "profitierst davon" not in public_texts.PARTNERS


def test_only_ebay_is_presented_as_available():
    assert "Heute eBay" in public_texts.FAQ
    assert "noch <strong>nicht verfügbar</strong>" in public_texts.INTEGRATIONS
    home = (FRONTEND / "index.html").read_text(encoding="utf-8")
    assert "eBay ist verfügbar – weitere Plattformen sind in Vorbereitung" in home
    assert "auf allen 5 Plattformen" not in home
    assert home.count("in Vorbereitung") >= 5  # hero note, store heads, step chips


def test_status_page_checks_health_live():
    page = (FRONTEND / "status.html").read_text(encoding="utf-8")
    assert "Live-Prüfung" in page and "fetch('/health'" in page
    assert "antwortet gerade nicht" in page  # honest failure state
    assert "Live-Prüfung" in public_texts.STATUS


def test_changelog_names_the_real_december_changes():
    for marker in ("Dezember 2026", "Ersatzlieferungen", "Safari", "Print-Agent",
                   "9,99 €"):
        assert marker in public_texts.CHANGELOG, marker


def test_old_placeholder_pages_are_replaced_but_admin_text_is_kept():
    old_about = ("NettoDesk hilft eBay-Verkäufern, Bestellungen, Produkte und den "
                 "Versand an einem Ort zu verwalten.")
    assert site_page_fixes.corrected("about", old_about) == public_texts.ABOUT
    own = "Wir sind ein kleines Team aus Sachsen und schreiben das selbst."
    assert site_page_fixes.corrected("about", own) == own
    old_partners = "Du empfiehlst unseren Dienst weiter und profitierst davon."
    assert site_page_fixes.corrected("partners", old_partners) == public_texts.PARTNERS


def test_phase1_policies_gain_the_launch_price():
    phase1 = "<p>Der kostenlose Plan umfasst 30 Bestellungen pro Monat.</p>"
    fixed = site_page_fixes.corrected("policies", phase1)
    assert "Einführungspreis 9,99 €" in fixed
    assert site_page_fixes.corrected("policies", fixed) == fixed  # idempotent


def test_internal_links_in_public_texts_open():
    texts = [public_texts.ABOUT, public_texts.CONTACT, public_texts.FAQ,
             public_texts.HELP, public_texts.PARTNERS, public_texts.STATUS,
             public_texts.CHANGELOG, public_texts.INTEGRATIONS,
             public_texts.BLOG, public_texts.CAREERS, legal_texts.policies()]
    for text in texts:
        for link in re.findall(r'href="([^"]+)"', text):
            assert (FRONTEND / link).is_file(), link
