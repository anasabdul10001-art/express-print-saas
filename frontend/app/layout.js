// What happened at eBay after a quantity change, as {text, isError}, or null.
window.ebayQuantityNote = function (results) {
    if (!results || !results.length) return null;
    const reason = {
        failed: r => `eBay hat die Menge NICHT übernommen: ${r.error || "unbekannter Fehler"}`,
        ambiguous: () => "mehrere eBay-Angebote gehören dazu, bitte die Menge bei eBay ändern",
        no_listing: () => "kein aktives eBay-Angebot, nur in NettoDesk gespeichert",
    };
    const done = results.filter(r => r.status === "ok").map(r => `bei eBay jetzt ${r.quantity}: ${r.title}`);
    const open = results.filter(r => reason[r.status]).map(r => `${r.title}: ${reason[r.status](r)}`);
    if (results.some(r => r.status === "failed"))
        open.push("Ohne Änderung bei eBay setzt die Synchronisierung wieder die eBay-Menge ein.");
    const text = done.concat(open).join(" | ");
    return text ? { text, isError: results.some(r => r.status === "failed" || r.status === "ambiguous") } : null;
};

// Opened from the bell (alert-bell.js): ...?order=<id>,<id> or ?product=<id> shows only those.
// Returns {has(id), clear()} or null. clear() drops the selection, its bar and the address part.
window.alertTarget = function (name, list, onClear) {
    const ids = (new URLSearchParams(location.search).get(name) || "").split(",").filter(Boolean);
    if (!ids.length) return null;
    const english = document.documentElement.lang === "en";
    const bar = document.createElement("div");
    bar.id = "alert-target";
    bar.className = "flex flex-wrap items-center justify-between gap-2 bg-sky-50 border border-sky-200 rounded-xl px-4 py-3 text-sm";
    bar.innerHTML = `<span>${english ? "Opened from an alert: only the affected entries are shown."
        : "Aus einem Hinweis geöffnet: Es werden nur die betroffenen Einträge angezeigt."}</span>
        <button type="button" class="font-semibold text-brand-deep hover:underline">${english ? "Show all" : "Alle anzeigen"}</button>`;
    bar.querySelector("button").addEventListener("click", onClear);
    list.before(bar);
    return {
        has: id => ids.includes(id),
        clear() {
            bar.remove();
            const url = new URL(location.href);
            url.searchParams.delete(name);
            history.replaceState(null, "", url);
        },
    };
};

// The bell with the alerts (pages that have the language switch).
(function () {
    const script = document.createElement("script");
    script.src = "alert-bell.js";
    document.head.appendChild(script);
})();

// Included on every page under app/. Lets the page content use the whole
// browser width and makes the desktop sidebar collapsible to an icon rail.
// The choice is remembered in this browser.
(function () {
    const KEY = "nav_collapsed";
    const root = document.documentElement;

    function stored() {
        try { return localStorage.getItem(KEY) === "1"; } catch (err) { return false; }
    }

    // Set before the body is painted, so the sidebar does not jump on load.
    root.classList.toggle("nav-collapsed", stored());

    const style = document.createElement("style");
    style.textContent = `
        body main { max-width: none !important; }

        .nav-toggle { display: flex; align-items: center; gap: .75rem; margin: .75rem .75rem 0; padding: .5rem .75rem;
            border-radius: .5rem; font-size: .75rem; font-weight: 600; color: #94a3b8; }
        .nav-toggle:hover { background: #f8fafc; color: #0f172a; }
        .nav-toggle svg { flex-shrink: 0; transition: transform .15s; }

        @media (min-width: 768px) {
            body aside { position: sticky; top: 0; height: 100vh; align-self: flex-start; }

            .nav-collapsed body aside { width: 4rem; }
            .nav-collapsed aside > a:first-of-type { justify-content: center; padding: .75rem .25rem; }
            .nav-collapsed aside > a:first-of-type > * { max-width: 3rem; max-height: 3rem; object-fit: contain; }
            .nav-collapsed aside > a:first-of-type > img[src$="nettodesk-logo.svg"] { content: url("../assets/nettodesk-icon.svg"); height: 2rem !important; width: 2rem !important; }
            .nav-collapsed aside nav { padding-left: .5rem; padding-right: .5rem; overflow-x: hidden; }
            .nav-collapsed aside nav a { justify-content: center; padding-left: 0; padding-right: 0; }
            .nav-collapsed aside nav a > span,
            .nav-collapsed aside .nav-toggle > span,
            .nav-collapsed aside #sidebar-user-name,
            .nav-collapsed aside [data-i18n="nav.admin"],
            .nav-collapsed aside #sidebar-user-email,
            .nav-collapsed aside button[onclick="logout(true)"] > span { display: none; }
            .nav-collapsed aside > a:not(:first-of-type) { justify-content: center; margin-left: .25rem; margin-right: .25rem; padding-left: 0; padding-right: 0; gap: 0; }
            .nav-collapsed aside > a:not(:first-of-type) > span.min-w-0 { display: none; }
            .nav-collapsed aside button[onclick="logout(true)"] { justify-content: center; padding-left: 0; padding-right: 0; }
            .nav-collapsed aside .nav-toggle { justify-content: center; margin-left: .5rem; margin-right: .5rem; padding-left: 0; padding-right: 0; }
            .nav-collapsed aside .nav-toggle svg { transform: rotate(180deg); }
        }
    `;
    document.head.appendChild(style);

    // "eBay-Zentrale" entry (ebay-tools.html: Nachrichten, Rückgaben, Statistik),
    // directly after "Bestellungen" in the sidebar and the mobile menu, because
    // it is daily work like the orders. It used to sit as a plain link under
    // the "Mit eBay verbinden" button on the dashboard, where it read as part
    // of connecting the account instead of a place of its own in the menu.
    // The entry copies the classes of an inactive neighbour in the same menu,
    // so it matches the dashboard's class-less links and the Tailwind menus of
    // the other pages alike. ebay-tools.html lists it itself (marked active),
    // so a menu that already has it is left alone. Runs before i18n.js
    // applies the language, so data-i18n translates it.
    function addEbayCenterLink() {
        const icon = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="flex-shrink-0"><rect x="2" y="4" width="20" height="16" rx="2"/><path d="m22 7-10 6L2 7"/></svg>';
        for (const selector of ["body aside nav", "#mobile-menu"]) {
            const menu = document.querySelector(selector);
            if (!menu || menu.querySelector('a[href="ebay-tools.html"]')) continue;
            const orders = menu.querySelector('a[href="orders.html"]');
            if (!orders) continue;
            const neighbour = [...menu.querySelectorAll('a[href$=".html"]')]
                .find(a => !a.classList.contains("active") && !a.classList.contains("bg-brand-soft"));
            const link = document.createElement("a");
            link.href = "ebay-tools.html";
            link.className = neighbour ? neighbour.className : "";
            link.innerHTML = icon + '<span data-i18n="nav.ebayCenter">eBay-Zentrale</span>';
            orders.after(link);
        }
    }

    // "Preise" entry (plans.html: see the plans and pay for one without leaving
    // the account), put just above "Einstellungen" in the sidebar and the
    // mobile menu. Pages that already list it (plans.html itself) are left alone.
    // Runs before i18n.js applies the language, so data-i18n translates it.
    function addPlansLink() {
        const icon = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="flex-shrink-0"><path d="M20.59 13.41 13.42 20.58a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/><line x1="7" y1="7" x2="7.01" y2="7"/></svg>';
        const menus = [
            ["body aside nav", "flex items-center gap-3 px-3 py-2.5 rounded-lg text-sm font-semibold text-slate-600 hover:bg-slate-50 hover:text-brand-deep transition"],
            ["#mobile-menu", "flex items-center gap-3 px-3 py-2.5 rounded-lg text-sm font-semibold text-slate-600 hover:bg-slate-50 transition"],
        ];
        for (const [selector, className] of menus) {
            const menu = document.querySelector(selector);
            if (!menu || menu.querySelector('a[href="plans.html"]')) continue;
            const settings = menu.querySelector('a[href="settings.html"]');
            if (!settings) continue;
            const link = document.createElement("a");
            link.href = "plans.html";
            link.className = className;
            link.innerHTML = icon + '<span data-i18n="nav.pricing">Preise</span>';
            settings.before(link);
        }
    }

    // The accounting pages when the plan does not include accounting (Plan.accounting_enabled):
    // the server refuses their data anyway, this shows why and where to change the plan.
    const ACCOUNTING_PAGES = ["accounting.html", "euer.html", "eks.html", "ustva.html", "expenses.html"];
    async function guardAccounting() {
        const page = location.pathname.split("/").pop();
        if (!ACCOUNTING_PAGES.includes(page)) return;
        const token = localStorage.getItem("access_token");
        if (!token) return;
        const api = ["localhost", "127.0.0.1"].includes(location.hostname) ? location.origin : "https://express-print-saas.onrender.com";
        try {
            const response = await fetch(`${api}/tenants/me`, { headers: { Authorization: `Bearer ${token}` } });
            if (!response.ok) return;
            const tenant = await response.json();
            if (tenant.accounting_enabled !== false) return;
            const main = document.querySelector("main");
            if (!main) return;
            const english = root.lang === "en";
            const plan = String((window.planName || String)(tenant.plan_name || "")).replace(/[&<>"']/g, "");
            main.innerHTML = `
                <div class="max-w-xl mx-auto mt-10 bg-white border border-slate-200 rounded-xl p-8 text-center space-y-4">
                    <h2 class="text-xl font-bold">${english ? "Accounting is not part of your plan" : "Buchhaltung ist in deinem Plan nicht enthalten"}</h2>
                    <p class="text-slate-600">${english
                        ? `Your plan „${plan}“ does not include the profit report, VAT return, EKS and expenses.`
                        : `Dein Plan „${plan}“ enthält keine EÜR, UStVA, EKS und Ausgaben.`}</p>
                    <a href="plans.html" class="inline-block bg-brand text-ink font-bold px-5 py-2.5 rounded-lg">${english ? "See plans" : "Pläne ansehen"}</a>
                </div>`;
        } catch (err) { /* offline: the page shows its own error */ }
    }

    document.addEventListener("DOMContentLoaded", () => {
        addEbayCenterLink();
        addPlansLink();
        guardAccounting();

        const aside = document.querySelector("body aside");
        const nav = aside && aside.querySelector("nav");
        if (!nav) return;

        const button = document.createElement("button");
        button.type = "button";
        button.className = "nav-toggle";
        button.innerHTML = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m11 17-5-5 5-5"/><path d="m18 17-5-5 5-5"/></svg><span></span>';
        aside.insertBefore(button, nav);

        function render() {
            const collapsed = root.classList.contains("nav-collapsed");
            const english = root.lang === "en";
            const label = collapsed
                ? (english ? "Expand menu" : "Menü ausklappen")
                : (english ? "Collapse menu" : "Menü einklappen");
            button.querySelector("span").textContent = label;
            button.title = label;
            button.setAttribute("aria-label", label);
            button.setAttribute("aria-expanded", String(!collapsed));
        }

        button.addEventListener("click", () => {
            const collapsed = root.classList.toggle("nav-collapsed");
            try { localStorage.setItem(KEY, collapsed ? "1" : "0"); } catch (err) { /* private mode */ }
            render();
        });

        // Icon-only entries show their name as a tooltip. Read at hover time,
        // so it follows the language switch and entries added later (Admin).
        aside.addEventListener("mouseover", (event) => {
            const item = event.target.closest('nav a, a[href="settings.html"], a[href="admin.html"], button[onclick="logout(true)"]');
            if (!item) return;
            if (root.classList.contains("nav-collapsed")) item.title = item.textContent.replace(/\s+/g, " ").trim();
            else item.removeAttribute("title");
        });

        new MutationObserver(render).observe(root, { attributes: true, attributeFilter: ["lang"] });
        render();
    });
})();
