"""
Corrections to public pages whose text lives in the database (SitePage), so a
change of the defaults in routers/plans.py would never reach them.

A legal page is replaced only while it is still the unfinished draft or still
carries the known wrong passage; a page the admin has completed in their own
words is left alone. Running it again changes nothing.
"""

import re

from sqlalchemy.orm import Session

from app.models.site_page import SitePage
from app.services import legal_texts, public_texts

# Phase 2 (22.12.2026): pages still carrying their old placeholder text are
# replaced by the published text in public_texts.py. The markers are sentences
# only the old texts had; a page rewritten by the admin in their own words
# does not carry them and is left alone.
#
# There are two generations of old text: the defaults that used to live in
# routers/plans.py, and the earlier seed texts the live database was actually
# filled with (found by the live check after the phase 2 deploy: faq,
# changelog and integrations still showed the seed generation, and about,
# careers and contact carried the same generation). Every slug therefore
# lists markers from both generations, including the exact sentences seen
# live, so either stored version is recognised.
OLD_PLACEHOLDERS = {
    "about": (("hilft eBay-Verkäufern, Bestellungen, Produkte und den Versand an einem Ort",
               "wurde aus einem ganz konkreten Problem heraus gebaut",
               "Fokus auf die Kernprobleme von eBay-Verkäufern"), public_texts.ABOUT),
    # with the full stop: the published text goes on after "weiter", and must not be replaced again
    "contact": (("Wir helfen dir gerne weiter.",
                 "Wir sind für dich da"), public_texts.CONTACT),
    "faq": (("Frage: Wie verbinde ich mein eBay-Konto?",
             "Unterstützt ihr andere Marktplätze außer eBay?",
             "Aktuell liegt unser Fokus auf eBay"), public_texts.FAQ),
    "help": (("Hier findest du die schnellsten Wege zu Antworten",
              "Print-Agent-Probleme"), public_texts.HELP),
    "partners": (("profitierst davon",
                  "Konditionen individuell mit dir ab"), public_texts.PARTNERS),
    "changelog": (("Bald verfügbar: weitere Marktplatz-Integrationen",
                   "Erste öffentliche Version",
                   "Neue Preisseite mit live geladenen Plänen",
                   "wird laufend über die Seitenverwaltung"), public_texts.CHANGELOG),
    "integrations": (("Geplant: weitere Marktplatz- und Buchhaltungs-Integrationen",
                      "Weitere Marktplatz- und Buchhaltungs-Integrationen sind in Planung",
                      "verbindet sich direkt mit den Werkzeugen, die du als eBay-Verkäufer"),
                     public_texts.INTEGRATIONS),
    "careers": (("NettoDesk wächst",
                 "Express Print wächst",
                 "Direkter Einfluss auf ein Produkt, das echten eBay-Verkäufern täglich Zeit spart"),
                public_texts.CAREERS),
    "blog": (("Hier werden künftig Tipps",
              "Der Blog startet in Kürze"), public_texts.BLOG),
    "status": (("wird nicht automatisch aktualisiert",
                "wird manuell durch das",
                "per E-Mail an betroffene"), public_texts.STATUS),
}

DRAFT = "[PLATZHALTER"

# a made-up customer quote that was published as a placeholder
INVENTED_QUOTE = re.compile(r"mehrere\s+Stunden\s+manuellen\s+Etikettendruck\s+erspart")

CUSTOMERS_PAGE = (
    "<h1>Erfolgsgeschichten</h1>\n"
    "<p>Hier veröffentlichen wir Erfahrungsberichte, sobald es echte gibt. Erfundene "
    "Zitate oder Zahlen von Kunden, die es nicht gibt, wirst du hier nicht finden.</p>\n"
    "<p>Du nutzt NettoDesk und möchtest berichten, was es dir im Alltag bringt – zum "
    "Beispiel beim Etikettendruck oder beim Gewinn pro Artikel? "
    '<a href="contact.html">Schreib uns</a>, wir freuen uns über jede echte Rückmeldung.</p>'
)

# the withdrawal page no longer applies, so the FAQ must not point to it
# our own earlier cookie text, which did not list everything the browser keeps
OLD_COOKIE_ITEM = "<li>deine Einstellungen für den Etikettendruck,</li>"

FAQ_WITHDRAWAL = re.compile(r"(AGB\s*(?:</a>)?)\s+und\s+im\s+(?:<a[^>]*>)?\s*Widerrufsrecht\s*(?:</a>)?")


def _replacement(slug: str, content: str) -> str | None:
    """The new full text for a page that must be rewritten, or None."""
    draft = DRAFT in content
    if slug == "impressum" and (draft or "consumers/odr" in content):
        return legal_texts.IMPRESSUM
    if slug in OLD_PLACEHOLDERS:
        # before the contact draft rule, so the stored seed contact page
        # (placeholder address, old wording) becomes the phase 2 text in
        # one pass instead of the short legal text first
        markers, published = OLD_PLACEHOLDERS[slug]
        flat = " ".join(content.split())
        if any(marker in flat for marker in markers):
            return published
    if slug == "contact" and draft:
        return legal_texts.CONTACT
    if slug == "policies" and (draft or "kostenlose Testphase" in " ".join(content.split())
                               or ("30 Bestellungen pro Monat" in content and "Einführungspreis" not in content)):
        # pricing model changed 22.12.2026: free plan instead of a trial,
        # then the launch price was written into § 4 (phase 2)
        return legal_texts.policies()
    if slug == "withdrawal" and (draft or "Muster-Widerrufsformular" in content):
        return legal_texts.WITHDRAWAL
    if slug == "cookies" and ("Sitzungs-Token" in content or "insbesondere" in content or OLD_COOKIE_ITEM in content):
        return legal_texts.COOKIES
    if slug == "customers" and (INVENTED_QUOTE.search(content)
                                or "Platzhalter-Inhalt - hier können echte Kundenstimmen" in content
                                or ("sobald es echte gibt" in content and "Erfundene" not in content)):
        return CUSTOMERS_PAGE
    return None


def corrected(slug: str, content: str) -> str:
    replaced = _replacement(slug, content)
    if replaced is not None:
        return replaced
    # the product's former names
    content = content.replace("Express-Print-", "NettoDesk-").replace("Express Print", "NettoDesk")
    content = content.replace("ShipSync", "NettoDesk")
    if slug == "faq":
        content = FAQ_WITHDRAWAL.sub(r"\1", content)
    return content


def apply(db: Session) -> int:
    pages = db.query(SitePage).all()
    # The contact address already published stays usable after the Impressum is rewritten.
    old_email = next((re.search(r"mailto:([^\"'?\s<>]+@[^\"'?\s<>]+)", p.content or "")
                      for p in pages if p.slug == "impressum"), None)
    changed = 0
    for page in pages:
        new = corrected(page.slug, page.content or "")
        if new != page.content:
            if page.slug == "impressum" and old_email:
                address = old_email.group(1)
                new = new.replace("E-Mail: {{operator_email}}",
                                  f'E-Mail: <a href="mailto:{address}">{address}</a>')
            page.content = new
            changed += 1
    if changed:
        db.commit()
    return changed
