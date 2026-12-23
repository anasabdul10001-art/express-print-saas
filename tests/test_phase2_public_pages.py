"""Phase 2: honest, complete public pages (22.12.2026)."""
import re
from pathlib import Path

from app.database import SessionLocal
from app.models.site_page import SitePage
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


def test_live_seed_pages_are_replaced():
    """The stored texts the live check found after the phase 2 deploy.

    The database was seeded with an earlier generation of defaults than the
    ones the first markers were taken from, so faq, changelog and
    integrations kept showing the old text live. These are the exact old
    sentences seen live; each must now become the phase 2 text.
    """
    live_faq = ("<h2>Unterstützt ihr andere Marktplätze außer eBay?</h2>"
                "<p>Aktuell liegt unser Fokus auf eBay. Weitere Marktplätze sind geplant.</p>")
    fixed = site_page_fixes.corrected("faq", live_faq)
    assert fixed == public_texts.FAQ
    assert "Welche Plattformen kann ich verbinden?" in fixed and "Heute eBay" in fixed

    live_changelog = ("<h2>2026-09 — Erste öffentliche Version</h2>"
                      "<p>Diese Seite wird laufend über die Seitenverwaltung im "
                      "Super-Admin-Bereich aktualisiert.</p>")
    fixed = site_page_fixes.corrected("changelog", live_changelog)
    assert fixed == public_texts.CHANGELOG
    assert "Dezember 2026" in fixed and "Ersatzlieferungen" in fixed

    live_integrations = ("<h2>Geplant</h2><p>Weitere Marktplatz- und "
                         "Buchhaltungs-Integrationen sind in Planung.</p>")
    fixed = site_page_fixes.corrected("integrations", live_integrations)
    assert fixed == public_texts.INTEGRATIONS
    assert "noch <strong>nicht verfügbar</strong>" in fixed


def test_seed_generation_of_the_other_pages_is_replaced_too():
    """about, careers and contact carried the same seed generation."""
    seed_about = ("<p>Express Print wurde aus einem ganz konkreten Problem heraus "
                  "gebaut: Als eBay-Verkäufer verbringt man zu viel Zeit.</p>")
    assert site_page_fixes.corrected("about", seed_about) == public_texts.ABOUT
    seed_careers = "<p>Express Print wächst - aktuell haben wir keine offenen Stellen.</p>"
    assert site_page_fixes.corrected("careers", seed_careers) == public_texts.CAREERS
    seed_contact = ("<p>Wir sind für dich da - schreib uns einfach.</p>"
                    "<p>[PLATZHALTER: Firmenname]</p>")
    assert site_page_fixes.corrected("contact", seed_contact) == public_texts.CONTACT
    # the short legal contact text an earlier correction stored also upgrades
    assert site_page_fixes.corrected("contact", legal_texts.CONTACT) == public_texts.CONTACT


def test_an_edited_contact_page_is_not_reset_at_the_next_start():
    edited = public_texts.CONTACT.replace("<h2>Damit", "<p>Montag bis Freitag, 9 bis 17 Uhr.</p>\n<h2>Damit")
    assert edited != public_texts.CONTACT
    assert site_page_fixes.corrected("contact", edited) == edited
    seed_help = "<h2>Print-Agent-Probleme</h2><p>Prüfe zuerst, ob dein Print-Agent online ist.</p>"
    assert site_page_fixes.corrected("help", seed_help) == public_texts.HELP
    seed_status = "<p>Diese Seite wird manuell durch das Express-Print-Team aktualisiert.</p>"
    assert site_page_fixes.corrected("status", seed_status) == public_texts.STATUS
    seed_blog = "<p>Der Blog startet in Kürze.</p>"
    assert site_page_fixes.corrected("blog", seed_blog) == public_texts.BLOG
    seed_customers = "<p>Platzhalter-Inhalt - hier können echte Kundenstimmen ergänzt werden.</p>"
    assert site_page_fixes.corrected("customers", seed_customers) == site_page_fixes.CUSTOMERS_PAGE


def test_admin_written_pages_are_not_touched_by_the_new_markers():
    own = {
        "faq": "<h2>Wie erreiche ich euch?</h2><p>Am schnellsten per E-Mail, wir antworten selbst.</p>",
        "changelog": "<h2>Januar 2027</h2><p>Unser eigener Eintrag, von Hand geschrieben.</p>",
        "integrations": "<p>Wir binden an, was unsere Kunden wirklich nutzen - mehr dazu bald hier.</p>",
        "about": "Wir sind ein kleines Team aus Sachsen und schreiben das selbst.",
        "careers": "<p>Gerade suchen wir niemanden, aber schreib uns gern trotzdem.</p>",
        "contact": "<p>Ruf uns einfach an, die Nummer steht im Impressum.</p>",
    }
    for slug, text in own.items():
        assert site_page_fixes.corrected(slug, text) == text, slug


def test_published_phase2_texts_are_idempotent():
    for slug, (_markers, published) in site_page_fixes.OLD_PLACEHOLDERS.items():
        assert site_page_fixes.corrected(slug, published) == published, slug


def test_phase1_policies_gain_the_launch_price():
    phase1 = "<p>Der kostenlose Plan umfasst 30 Bestellungen pro Monat.</p>"
    fixed = site_page_fixes.corrected("policies", phase1)
    assert "Einführungspreis 9,99 €" in fixed
    assert site_page_fixes.corrected("policies", fixed) == fixed  # idempotent


def test_apply_replaces_the_stored_live_pages_once(client):
    stored = {
        "faq": "<h2>Unterstützt ihr andere Marktplätze außer eBay?</h2>"
               "<p>Aktuell liegt unser Fokus auf eBay.</p>",
        "changelog": "<h2>2026-09 — Erste öffentliche Version</h2>",
        "integrations": "<p>Weitere Marktplatz- und Buchhaltungs-Integrationen "
                        "sind in Planung.</p>",
        "about": "<p>Express Print wurde aus einem ganz konkreten Problem "
                 "heraus gebaut.</p>",
        "careers": "<p>Express Print wächst.</p>",
        "blog": "Unser eigener Blog-Text, von Hand geschrieben.",
    }
    with SessionLocal() as db:
        for slug, content in stored.items():
            db.add(SitePage(slug=slug, title=slug, content=content))
        db.commit()
        assert site_page_fixes.apply(db) == 5
        assert site_page_fixes.apply(db) == 0  # idempotent
        pages = {p.slug: p.content for p in db.query(SitePage).all()}
    assert "Heute eBay" in pages["faq"]
    assert "Dezember 2026" in pages["changelog"] and "Ersatzlieferungen" in pages["changelog"]
    assert "nicht verfügbar" in pages["integrations"]
    assert pages["about"] == public_texts.ABOUT
    assert pages["careers"] == public_texts.CAREERS
    assert pages["blog"] == stored["blog"]  # admin text untouched


def test_internal_links_in_public_texts_open():
    texts = [public_texts.ABOUT, public_texts.CONTACT, public_texts.FAQ,
             public_texts.HELP, public_texts.PARTNERS, public_texts.STATUS,
             public_texts.CHANGELOG, public_texts.INTEGRATIONS,
             public_texts.BLOG, public_texts.CAREERS, legal_texts.policies()]
    for text in texts:
        for link in re.findall(r'href="([^"]+)"', text):
            assert (FRONTEND / link).is_file(), link
