"""The public pages as they leave the server: one footer, legal links, operator identity, both languages."""
import html
import json
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError

from app.config import Settings, settings
from app.database import SessionLocal
from app.models.site_page import SitePage
from app.services import operator_service, page_content, public_pages
from scripts import check_legal_identity

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
# offline.html is shown by the service worker without a connection: it stands alone, without footer and scripts.
PAGES = sorted(p.name for p in FRONTEND.glob("*.html") if p.name != "offline.html")
GERMAN_ONLY = [name for name in PAGES if 'data-content-lang="de"' in (FRONTEND / name).read_text(encoding="utf-8")]
LEGAL = ("impressum.html", "privacy.html", "policies.html", "avv.html", "contact.html")
OLD_MARKER = "[wird noch " + "ergänzt]"


@pytest.fixture
def operator(monkeypatch):
    for key, value in (("name", "Max <Muster>"), ("street", "Weg 1"), ("city", "01234 Ort"), ("email", "hallo@muster.de")):
        monkeypatch.setattr(settings, f"operator_{key}", value)


@pytest.fixture
def no_operator(monkeypatch):
    for key in operator_service.REQUIRED:
        monkeypatch.setattr(settings, f"operator_{key}", Settings.model_fields[f"operator_{key}"].default)


@pytest.mark.parametrize("name", PAGES)
def test_every_public_page_has_the_shared_footer(client, operator, name):
    source = (FRONTEND / name).read_text(encoding="utf-8")
    assert source.count("<!-- include:footer -->") == 1 and "<footer" not in source
    answer = client.get(f"/{name}")
    page = answer.text
    assert answer.status_code == 200 and answer.headers["content-type"].startswith("text/html")
    assert page.count("<footer") == 1
    footer = page[page.index("<footer"):page.index("</footer>")]
    for link in LEGAL:
        assert f'href="{link}"' in footer
    assert f"© {datetime.now().year} NettoDesk" in footer
    assert "{{" not in page and "<!-- include" not in page and "TODO:" not in page


def test_all_footer_links_open(client, operator):
    footer = (FRONTEND / "partials" / "footer.html").read_text(encoding="utf-8")
    links = set(re.findall(r'href="([^"]+)"', footer))
    assert len(links) > 10
    for link in links:
        assert client.get(f"/{link}").status_code == 200, link


def test_the_start_address_is_the_completed_homepage(client, operator):
    assert client.get("/").text == client.get("/index.html").text
    assert "<footer" in client.get("/").text


def test_the_legal_pages_are_complete_without_javascript(client, operator):
    for name in ("impressum.html", "privacy.html", "avv.html", "policies.html"):
        page = client.get(f"/{name}").text
        assert "Max &lt;Muster&gt;" in page and "Weg 1" in page and "01234 Ort" in page, name
        assert "<script>" not in page, name  # nothing is loaded afterwards
    assert "hallo@muster.de" in client.get("/privacy.html").text
    impressum = client.get("/impressum.html").text
    assert "§ 5 DDG" in impressum and impressum.count("<h1") == 1
    assert "<title>Impressum — NettoDesk</title>" in impressum


def test_missing_details_show_the_marker_of_the_one_config(client, no_operator):
    for name in ("impressum.html", "privacy.html", "avv.html", "policies.html"):
        page = client.get(f"/{name}").text
        assert "TODO: operator" in page and "{{" not in page, name
    assert client.get("/legal/operator").json() == {
        "name": "", "street": "", "city": "", "country": "Deutschland", "email": "", "phone": "", "vat_id": ""}


def test_the_old_placeholder_is_nowhere_but_in_the_guard():
    found = []
    for folder in ("app", "frontend", "scripts", "print-agent", "tests"):
        for path in (ROOT / folder).rglob("*"):
            if path.suffix in (".py", ".html", ".js", ".md", ".txt") and OLD_MARKER in path.read_text(encoding="utf-8", errors="ignore"):
                found.append(path.name)
    assert found == ["check_legal_identity.py"]


def test_the_guard_fails_until_the_identity_is_complete(client, no_operator, monkeypatch, capsys):
    assert check_legal_identity.main([]) == 1
    out = capsys.readouterr().out
    assert all(f"OPERATOR_{key}" in out for key in ("NAME", "STREET", "CITY", "EMAIL"))
    for key, value in (("name", "Max"), ("street", "Weg 1"), ("city", "01234 Ort")):
        monkeypatch.setattr(settings, f"operator_{key}", value)
    assert check_legal_identity.main([]) == 1
    assert "OPERATOR_EMAIL" in capsys.readouterr().out
    monkeypatch.setattr(settings, "operator_email", "hallo@muster.de")
    assert check_legal_identity.main([]) == 0


def test_the_guard_reads_a_running_site(client, no_operator, monkeypatch):
    class Answer:
        def __init__(self, url, timeout):
            self.page = client.get(url.removeprefix("http://site")).content

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return self.page

    monkeypatch.setattr(check_legal_identity.urllib.request, "urlopen", Answer)
    assert check_legal_identity.main(["--url", "http://site/"]) == 1
    for key, value in (("name", "Max"), ("street", "Weg 1"), ("city", "01234 Ort"), ("email", "hallo@muster.de")):
        monkeypatch.setattr(settings, f"operator_{key}", value)
    assert check_legal_identity.main(["--url", "http://site/"]) == 0


def test_an_unchanged_page_is_not_sent_again_but_a_changed_one_is(client, operator, monkeypatch):
    first = client.get("/impressum.html")
    tag = first.headers["etag"]
    assert first.headers["cache-control"] == "no-cache"
    again = client.get("/impressum.html", headers={"If-None-Match": f"W/{tag}"})
    assert again.status_code == 304 and not again.content
    monkeypatch.setattr(settings, "operator_street", "Weg 2")
    assert client.get("/impressum.html", headers={"If-None-Match": tag}).status_code == 200


def test_a_database_failure_gives_a_readable_503(client, operator, monkeypatch):
    def broken(*_):
        raise OperationalError("select", {}, Exception("down"))

    monkeypatch.setattr(public_pages, "get_site_page", broken)
    answer = client.get("/impressum.html")
    assert answer.status_code == 503 and "später erneut" in answer.text
    assert client.get("/index.html").status_code == 200  # needs no database


def test_other_files_are_served_as_before(client):
    assert "javascript" in client.get("/i18n.js").headers["content-type"]
    assert client.get("/app/plans.html").status_code == 200
    assert client.get("/no-such-page.html").status_code == 404


def test_stored_text_cannot_bring_scripts_or_markers_into_the_page(client, operator):
    with SessionLocal() as db:
        db.add(SitePage(slug="about", title="Über <uns>", content=(
            "<h1>Über</h1></div></main><p onclick=\"x()\">Hallo {{page_title}} <script>alert(1)</script>"
            '<a href="java\nscript:alert(1)">a</a><a class="c" href="faq.html">b</a><img src=x onerror=y>')))
        db.commit()
    page = client.get("/about.html").text
    assert "<title>Über &lt;uns&gt; — NettoDesk</title>" in page
    assert '<p>Hallo {{page_title}} <a>a</a><a class="c underline" href="faq.html">b</a></p></div>' in page
    assert "alert" not in page and "onerror" not in page and "onclick" not in page


@pytest.mark.parametrize("text, expected", [
    ("Eins < zwei\nneu\n\nDrei", "<p>Eins &lt; zwei<br>neu</p>\n<p>Drei</p>"),
    ("<ul><li>A<li>B</ul>", "<ul><li>A<li>B</li></li></ul>"),
    ("<p>a<br/>b &amp; c</p>", "<p>a<br>b &amp; c</p>"),
    ("<p>x<svg><a href='y'>z</a></svg>!</p>", "<p>x!</p>"),
    ('<p><a href="mailto:a@b.de">m</a></p>', '<p><a href="mailto:a@b.de" class="underline">m</a></p>'),
])
def test_page_text_becomes_safe_html(text, expected):
    assert page_content.to_html(text) == expected


# --- languages ---

def _node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    out = subprocess.run([node, "-e", script], capture_output=True, timeout=60, cwd=ROOT)
    assert out.returncode == 0, out.stderr.decode("utf-8")
    return json.loads(out.stdout.decode("utf-8"))


# a page just big enough for i18n.js: a title, a description, <html lang>
PAGE = """
const fs = require("fs");
function open(saved, contentLang, deOnly) {
    const el = attrs => ({ attrs, textContent: "x", getAttribute: k => attrs[k] ?? null, hasAttribute: k => k in attrs, setAttribute(k, v) { attrs[k] = v; }, classList: { toggle() {} } });
    const title = el({ "data-i18n": "title.pricing" }), meta = el({ "data-i18n-content": "pricing.subtitle" }), footer = el({});
    const root = el({ "data-content-lang": contentLang, ...(deOnly ? { "data-de-only": "" } : {}) });
    const found = { "[data-i18n]": contentLang ? [] : [title], "[data-i18n-content]": [meta], "[data-ui-lang]": [footer] };
    const store = { lang: saved };
    const window = {};
    const document = { readyState: "complete", documentElement: root, querySelectorAll: s => found[s] || [], dispatchEvent() {}, addEventListener() {} };
    const run = new Function("window", "document", "localStorage", "navigator", "CustomEvent",
        fs.readFileSync("frontend/translations.js", "utf8") + fs.readFileSync("frontend/i18n.js", "utf8"));
    run(window, document, { getItem: k => store[k] ?? null, setItem(k, v) { store[k] = v; } }, { language: "en-US" }, class {});
    window.state = () => [title.textContent, meta.attrs.content, root.lang, footer.lang];
    return window;
}
"""


def test_title_description_and_lang_follow_the_language_at_once():
    first, switched, unsaved = _node(PAGE + """
        const w = open("de"); const a = w.state(); w.setLang("en");
        console.log(JSON.stringify([a, w.state(), open(undefined).state()]))""")
    assert first[0] == "Preise — NettoDesk" and first[2:] == ["de", "de"] and first[1].startswith("Starte kostenlos")
    assert switched[0] == "Pricing — NettoDesk" and switched[2:] == ["en", "en"] and switched[1].startswith("Choose the plan")
    assert unsaved == switched


def test_german_texts_stay_marked_as_german_while_the_footer_follows():
    assert _node(PAGE + 'console.log(JSON.stringify(open("en", "de").state().slice(2)))') == ["de", "en"]


def test_a_page_with_a_german_body_only_stays_german_for_everyone():
    title, _, page_lang, footer_lang = _node(PAGE + 'console.log(JSON.stringify(open("en", undefined, true).state()))')
    assert (title, page_lang, footer_lang) == ("Preise — NettoDesk", "de", "de")


def test_the_offline_page_needs_nothing_from_the_network(client):
    page = client.get("/offline.html")
    assert page.status_code == 200 and '<html lang="de">' in page.text
    assert "<script" not in page.text and "<link" not in page.text and "{{" not in page.text


def test_counts_names_and_prices_in_both_languages():
    script = PAGE + """
        const all = w => [w.tn("pricing.limitSellers", 1), w.tn("pricing.limitSellers", 2), w.tn("pricing.limitItems", 1), w.tn("pricing.limitItems", 5),
            w.tn("pricing.limitSearches", 1), w.tn("pricing.limitOrders", 1), w.tn("pricing.limitOrders", 3000), w.tn("pricing.limitOrders", null),
            w.tn("pricing.trialDays", 1), w.tn("pricing.trialDays", 14), w.planName("Unbegrenzt"), w.planName("Plus"), w.formatMoney(59, "EUR").replace(/\\s/g, " ")];
        console.log(JSON.stringify([all(open("de")), all(open("en"))]))"""
    german, english = _node(script)
    assert german == ["1 beobachteter Händler", "2 beobachtete Händler", "1 beobachtetes Produkt", "5 beobachtete Produkte",
                      "1 täglich verfolgte Suche", "1 Bestellung / Monat", "3.000 Bestellungen / Monat", "Unbegrenzte Bestellungen / Monat",
                      "1 Tag kostenlos testen", "14 Tage kostenlos testen", "Unbegrenzt", "Plus", "59,00 €"]
    assert english == ["1 watched seller", "2 watched sellers", "1 watched product", "5 watched products",
                       "1 search tracked daily", "1 order / month", "3,000 orders / month", "Unlimited orders / month",
                       "1-day free trial", "14-day free trial", "Unlimited", "Plus", "€59.00"]


def test_every_text_used_on_a_public_page_exists_in_both_languages():
    tables = _node("""global.window = {}; require("./frontend/translations.js");
        console.log(JSON.stringify(Object.fromEntries(Object.entries(window.TRANSLATIONS).map(([k, v]) => [k, Object.keys(v)]))))""")
    german, english = set(tables["de"]), set(tables["en"])
    for name in PAGES + ["partials/footer.html", "partials/german-only.html", "app/plans.html"]:
        source = (FRONTEND / name).read_text(encoding="utf-8")
        used = set(re.findall(r'data-i18n(?:-html|-placeholder|-content)?="([^"]+)"', source)) | set(re.findall(r'\bt\("([^"]+)"\)', source))
        used |= {f"{key}.{form}" for key in re.findall(r'\btn\("([^"]+)"', source) for form in ("one", "other")}
        assert not used - german and not used - english, (name, used - (german & english))


@pytest.mark.parametrize("name", PAGES)
def test_the_title_matches_the_language_of_the_page(name):
    source = (FRONTEND / name).read_text(encoding="utf-8")
    assert "translations.js" in source and "i18n.js" in source
    assert (name in GERMAN_ONLY) != ('<title data-i18n="title.' in source)
    assert ("<!-- include:german-only -->" in source) == (name in GERMAN_ONLY)


def test_the_home_page_is_written_like_its_german_texts():
    """Search engines and visitors without JavaScript read the page as it is written."""
    german = _node("""global.window = {}; require("./frontend/translations.js");
        console.log(JSON.stringify(window.TRANSLATIONS.de))""")
    source = html.unescape((FRONTEND / "index.html").read_text(encoding="utf-8"))
    written = re.findall(r'data-i18n="([^"]+)"[^>]*>([^<]*)<', source)
    written += [(key, text) for text, key in re.findall(r'content="([^"]*)" data-i18n-content="([^"]+)"', source)]
    # Since the redesign (PR 231) the body is written in German only; what is left with a key is
    # the title, the navigation and the sign-up notice.
    assert '<html lang="de" data-de-only>' in source
    assert {"title.home", "home.navFeatures", "home.navPlans", "home.ctaLogin", "home.ctaStart"} <= {key for key, _ in written}
    assert [(key, text) for key, text in written if german[key] != text] == []
