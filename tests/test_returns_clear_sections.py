"""Returns page: clear sections, time filter, secondary actions behind "Mehr" (23.12.2026).

Petar found the page messy: too many buttons, past returns hidden in a folded
list. Now open returns come first, then refunded / replacement sent / closed,
with a time filter on top. eBay only hands out the last 90 days, so the
"1 Jahr" chip must say that instead of pretending. The in-page confirmation
from PR #261 must still gate every execution.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "frontend" / "app" / "ebay-tools.html").read_text(encoding="utf-8")


def test_clear_sections_marker_and_filter_chips():
    assert "returns-clear-sections-v1" in HTML
    for needle in ["Offene Rückgaben", "Erstattet", "Ersatzartikel geschickt", "Abgeschlossen",
                   "Artikel nicht erhalten", "Stornierungen und Streitfälle",
                   '"Alle"', '"1 Woche"', '"1 Monat"', '"2 Monate"', '"1 Jahr"',
                   "eBay gibt hier nur die letzten 90 Tage heraus"]:
        assert needle in HTML, needle
    # The folded-away past returns are gone.
    assert 'id="closed-returns"' not in HTML
    assert 'id="closed-inquiries"' not in HTML
    # "Mehr" is a dropdown overlay menu (eBay-like), not an inline expanding row.
    assert "returns-mehr-dropdown-v1" in HTML
    assert 'aria-haspopup="menu"' in HTML
    assert 'class="nd-more-menu hidden"' in HTML
    assert "nd-more-row" not in HTML
    assert "nd-case-thumb" in HTML  # eBay-like row with thumbnail left


def test_replacement_data_comes_from_the_database():
    service = (ROOT / "app" / "services" / "ebay_return_service.py").read_text(encoding="utf-8")
    assert "ReplacementShipment" in service
    assert '"replacement_sent"' in service
    assert '"replacement_date"' in service
    assert '"image"' in service  # product thumbnail for the eBay-like row


HARNESS = r"""
const day = 86400000, ago = n => new Date(Date.now() - n * day).toISOString();
const ret = (id, extra) => Object.assign({
    id, account_id: "acc", account: "shop", open: true, status: "Rückgabe angefragt",
    buyer: "buyer" + id, reason: "Passt nicht", comment: null, date: ago(1), item_id: "1",
    quantity: 1, title: "Artikel " + id, order_ref: "01-1", order_id: "ord" + id,
    order_items: [], due: null, respond_by: null, estimated: "2.49", refunded: null,
    refund_sent: false, rma: false, actions: [], restockable: false, restocked: false,
    replacement_sent: false, replacement_count: 0, replacement_date: null, stage: "requested",
}, extra);
const BACK = { items: [
    ret("1", { actions: ["approve", "partial", "decline", "escalate"], due: "Anfrage beantworten",
               respond_by: new Date(Date.now() + day).toISOString() }),
    ret("2", { open: false, status: "Abgeschlossen", refunded: "7.44", date: ago(20) }),
    ret("3", { replacement_sent: true, replacement_count: 1, replacement_date: ago(2), date: ago(3) }),
    ret("4", { open: false, status: "Abgeschlossen", date: ago(80) }),
    ret("5", { actions: ["approve"], date: ago(50) }),
], errors: [], messages: [], stages: { requested: "Angefragt" }, escalate_reasons: {}, ai_configured: false };
const CASES = { items: [
    { type: "inquiry", id: "9", buyer: "inqopen", account_id: "acc", account: "shop", open: true,
      waiting: true, status: "Offen", date: ago(2), respond_by: null, amount: "2.89",
      order_ref: "02-2", order_id: "ord9", item_id: "2" },
    { type: "inquiry", id: "10", buyer: "inqclosed", account_id: "acc", account: "shop", open: false,
      waiting: false, status: "Abgeschlossen", date: ago(40), respond_by: null, amount: "2.89",
      order_ref: "02-3", order_id: null, item_id: "3" },
    { type: "cancellation", buyer: "cancelbuyer", detail: "BUYER_ASKED_CANCEL", status: "CLOSED", date: ago(10) },
], errors: [] };
let posts = [];
const el = id => ({ id, innerHTML: "", textContent: "", value: "", dataset: {}, style: {},
    classList: { _s: new Set(["hidden"]), add(...c) { c.forEach(x => this._s.add(x)); },
        remove(...c) { c.forEach(x => this._s.delete(x)); }, contains(c) { return this._s.has(c); },
        toggle(c, force) { force ? this._s.add(c) : this._s.delete(c); } },
    setAttribute() {}, getAttribute() { return null; }, removeAttribute() {}, hasAttribute() { return false; },
    addEventListener() {}, focus() {}, scrollIntoView() {}, closest() { return null; },
    getBoundingClientRect: () => ({ right: 200, bottom: 200, top: 100, height: 100, left: 0 }), parentElement: null,
    querySelectorAll() { return []; }, querySelector() { return null; } });
const elements = {};
const listeners = {};
globalThis.document = { activeElement: null, addEventListener: (t, f) => { listeners[t] = f; },
    querySelectorAll: () => [], querySelector: () => null,
    getElementById: id => elements[id] || (elements[id] = el(id)) };
globalThis.addEventListener = () => {}; globalThis.innerWidth = 1200; globalThis.innerHeight = 900;
globalThis.localStorage = { getItem: () => "tok", setItem() {} };
globalThis.sessionStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.location = { hostname: "localhost", origin: "http://x", search: "?tab=cases", href: "" };
globalThis.window = globalThis; globalThis.scrollTo = () => {}; globalThis.navigator = {};
globalThis.fetch = async (url, options) => {
    if (options && options.method === "POST") { posts.push(url); return { status: 200, ok: true, json: async () => ({ message: "ok" }) }; }
    const data = url.includes("/ebay/cases") ? CASES : BACK;
    return { status: 200, ok: true, json: async () => JSON.parse(JSON.stringify(data)) };
};
"""

CHECKS = r"""
setTimeout(async () => {
    const fail = m => { console.error("FAIL: " + m); process.exit(1); };
    const html = () => elements["panel"].innerHTML;
    const section = key => { const parts = html().split('id="section-'); const hit = parts.find(p => p.startsWith(key + '"')); if (!hit) fail("section " + key); return hit; };
    const count = key => { const m = section(key).match(/nd-count">(\d+)</); return m && Number(m[1]); };
    // Section order and counts: every return in exactly one section.
    const order = ["Offene Rückgaben", "Erstattet", "Ersatzartikel geschickt", "Abgeschlossen",
                   "Artikel nicht erhalten", "Stornierungen und Streitfälle"].map(t => html().indexOf("<h2>" + t + "</h2>"));
    if (order.some((v, i) => v < 0 || (i && v < order[i - 1]))) fail("section order " + order);
    if (count("open") !== 2 || count("refunded") !== 1 || count("replacement") !== 1 || count("closed") !== 1)
        fail("counts " + [count("open"), count("refunded"), count("replacement"), count("closed")]);
    if (!section("refunded").includes("buyer2") || !section("replacement").includes("buyer3")
        || !section("closed").includes("buyer4") || section("open").includes("buyer3")) fail("partition");
    if (!section("replacement").includes("Ersatzartikel geschickt am")) fail("replacement date line");
    if (!section("inquiries").includes("Offen (1)") || !section("inquiries").includes("Abgeschlossen (1)")) fail("inquiry subheads");
    // Declutter: primary row has the next step + message + Mehr, secondary actions sit in the hidden box.
    const card = section("open").split('id="return-1"')[1].split('id="return-5"')[0];
    const [primary, more] = card.split('id="more-box-return-0"');
    if (!primary.includes("Rückgabe annehmen") || !primary.includes("Nachricht an Käufer") || !primary.includes("Mehr ▾")) fail("primary row");
    if (primary.includes("Verlauf") || primary.includes("Käufer blockieren")) fail("secondary leaked into primary");
    if (!more.includes("nd-more-menu hidden") || !more.includes("Teilerstattung anbieten")
        || !more.includes("Verlauf") || !more.includes("Käufer blockieren")
        || !more.includes("Ersatzartikel verschicken") || !more.includes("Bei eBay ansehen")) fail("more box");
    // The block button reaches its function with the buyer's name (the quotes are escaped in the attribute).
    const blocked = [];
    for (const [, code] of html().matchAll(/onclick="(blockBuyer[^"]*)"/g))
        new Function("blockBuyer", code.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, "&"))(name => blocked.push(name));
    if (blocked.sort().join() !== "buyer1,buyer2,buyer3,buyer4,buyer5,inqclosed,inqopen") fail("block buttons " + blocked);
    // Time filter: 1 week keeps the fresh open return, hides the 50-day-old one and says so.
    setCaseFilter("7");
    if (count("open") !== 1 || count("refunded") !== 0 || count("replacement") !== 1) fail("week counts");
    if (!html().includes("durch den Zeitfilter ausgeblendet")) fail("hidden open hint");
    if (!section("refunded").includes("In diesem Zeitraum")) fail("period empty state");
    // 1 year: everything eBay gives, with the honest 90-day note.
    setCaseFilter("365");
    if (count("open") !== 2 || count("closed") !== 1) fail("year counts");
    if (!html().includes("nur die letzten 90 Tage heraus")) fail("90-day note");
    setCaseFilter("all");
    // Mehr opens a dropdown overlay menu and closes on toggle, outside click,
    // Escape and item click; only one menu at a time.
    const box = el("more-box-return-0"); elements["more-box-return-0"] = box;
    const toggle = el("t"); toggle.setAttribute = (k, v) => { toggle[k] = v; };
    box.parentElement = { querySelector: () => toggle };
    document.querySelectorAll = () => box.classList.contains("hidden") ? [] : [box];
    document.querySelector = () => box.classList.contains("hidden") ? null : box;
    toggleMore("return", 0, toggle);
    if (box.classList.contains("hidden") || toggle.textContent !== "Mehr ▴" || toggle["aria-expanded"] !== "true") fail("mehr opens");
    listeners.click({ target: { closest: () => null } });  // outside click
    if (!box.classList.contains("hidden") || toggle["aria-expanded"] !== "false") fail("outside click closes");
    toggleMore("return", 0, toggle);
    listeners.keydown({ key: "Escape" });
    if (!box.classList.contains("hidden")) fail("escape closes");
    toggleMore("return", 0, toggle);
    listeners.click({ target: { closest: sel => sel === ".nd-more-menu" ? box : {} } });  // item click
    if (!box.classList.contains("hidden")) fail("item click closes");
    toggleMore("return", 0, toggle);
    toggleMore("return", 0, toggle);
    if (!box.classList.contains("hidden") || toggle.textContent !== "Mehr ▾") fail("mehr toggle closes");
    // Confirmation still gates execution: nothing posts before OK, exactly once after.
    posts = [];
    const button = el("b"); button.closest = () => null; button.parentElement = null;
    const pending = answerReturn(0, "approve", button);
    await new Promise(r => setTimeout(r, 20));
    if (posts.length) fail("posted before OK");
    if (elements["nd-confirm"].classList.contains("hidden")) fail("confirm dialog not shown");
    elements["nd-confirm-ok"].onclick();
    await pending;
    if (posts.length !== 1 || !posts[0].includes("/ebay/returns/acc/1")) fail("posts " + posts);
    console.log("ALL_CHECKS_OK");
}, 60);
"""


@pytest.mark.skipif(not shutil.which("node"), reason="node not available")
def test_rendered_sections_filters_and_confirmation(tmp_path):
    script = re.findall(r"<script>(.*?)</script>", HTML, re.S)
    main = max(script, key=len)
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS + main + CHECKS, encoding="utf-8")
    result = subprocess.run(["node", str(harness)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ALL_CHECKS_OK" in result.stdout
