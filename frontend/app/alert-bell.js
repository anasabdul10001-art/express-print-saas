// The bell next to the language switch, on every page with that switch: what the
// seller should look at (GET /alerts). Every entry opens the page with exactly
// that order, product, listing or connection. Loaded by layout.js.
(function () {
    const token = localStorage.getItem("access_token");
    if (!token) return;
    const apiUrl = ["localhost", "127.0.0.1"].includes(location.hostname) ? location.origin : "https://express-print-saas.onrender.com";
    const SHOWN = 5;             // entries per alert before "show all"
    const REFRESH_AFTER = 60000; // opening the bell asks again when the list is older than this
    const STRIPE = { critical: "border-red-500 bg-red-50", warning: "border-amber-400 bg-amber-50", info: "border-sky-400 bg-sky-50" };

    let alerts = null;   // null until loaded
    let failed = false;
    let loadedAt = 0;
    const expanded = new Set();

    const tr = (de, en) => document.documentElement.lang === "en" ? en : de;
    const esc = value => String(value ?? "").replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);

    const panel = document.createElement("div");
    panel.id = "alert-panel";
    panel.className = "hidden fixed z-40 bg-white border border-slate-200 rounded-xl shadow-xl overflow-y-auto text-sm text-left";
    panel.style.cssText = "width:min(26rem, calc(100vw - 1rem)); max-height:min(75vh, 40rem); overscroll-behavior:contain;";
    panel.setAttribute("role", "dialog");
    let opener = null;
    const bells = [];

    function renderBells() {
        const count = (alerts || []).length;
        const urgent = (alerts || []).some(a => a.severity === "critical");
        bells.forEach(bell => {
            const label = count ? tr(`Hinweise: ${count}`, `Alerts: ${count}`) : tr("Hinweise", "Alerts");
            bell.title = label;
            bell.setAttribute("aria-label", label);
            bell.setAttribute("aria-expanded", String(opener === bell));
            const badge = bell.querySelector("span");
            badge.textContent = count > 9 ? "9+" : count;
            badge.classList.toggle("hidden", !count);
            badge.classList.toggle("bg-red-600", urgent);
            badge.classList.toggle("text-white", urgent);
            badge.classList.toggle("bg-brand", !urgent);
            badge.classList.toggle("text-ink", !urgent);
        });
    }

    function group(alert) {
        const open = expanded.has(alert.type);
        const texts = open ? alert.items : alert.items.slice(0, SHOWN);
        const rest = alert.count - alert.items.length;
        return `
            <li class="border-l-4 rounded p-3 ${STRIPE[alert.severity] || STRIPE.info}">
                <a href="${esc(alert.link)}" class="font-semibold text-slate-900 hover:underline">${esc(alert.title)} (${alert.count})</a>
                <ul class="mt-1">
                    ${texts.map((text, i) => `<li><a href="${esc(alert.links[i])}" class="flex items-center justify-between gap-2 -mx-1 px-1 py-1.5 rounded text-slate-600 hover:bg-white hover:text-brand-deep">
                        <span class="min-w-0 break-words">${esc(text)}</span><span aria-hidden="true" class="text-slate-400">›</span></a></li>`).join("")}
                </ul>
                ${alert.items.length > SHOWN ? `<button type="button" data-expand="${esc(alert.type)}" class="mt-1 text-xs font-semibold text-brand-deep hover:underline">${open
                    ? tr("Weniger anzeigen", "Show fewer") : tr(`Alle ${alert.items.length} anzeigen`, `Show all ${alert.items.length}`)}</button>` : ""}
                ${rest > 0 && (open || alert.items.length <= SHOWN) ? `<p class="mt-1 text-xs text-slate-500">${tr(`… und ${rest} weitere`, `… and ${rest} more`)}</p>` : ""}
            </li>`;
    }

    function renderPanel() {
        const title = tr("Hinweise", "Alerts");
        panel.setAttribute("aria-label", title);
        const note = text => `<p class="px-4 pb-4 text-slate-500">${text}</p>`;
        panel.innerHTML = `<h2 class="px-4 pt-4 pb-2 text-base font-bold">${title}</h2>`
            + (alerts && alerts.length ? `<ul data-numbered="list" class="space-y-2 px-3 pb-3">${alerts.map(group).join("")}</ul>`
                : failed ? note(tr("Die Hinweise konnten nicht geladen werden. Bitte später noch einmal öffnen.", "The alerts could not be loaded. Please open the bell again later."))
                : alerts ? note(tr("Alles in Ordnung, gerade gibt es nichts zu tun.", "All good, nothing needs your attention right now."))
                : note(tr("Wird geladen…", "Loading…")));
    }

    function place() {
        if (!opener) return;
        const box = opener.getBoundingClientRect();
        panel.style.top = `${Math.max(box.bottom + 8, 8)}px`;
        const width = document.documentElement.clientWidth;
        // Under the bell, but on a phone never beyond the left edge.
        panel.style.right = `${Math.max(Math.min(width - box.right, width - panel.offsetWidth - 8), 8)}px`;
    }

    function close(refocus) {
        if (!opener) return;
        const bell = opener;
        opener = null;
        panel.classList.add("hidden");
        renderBells();
        if (refocus) bell.focus();
    }

    function show(bell) {
        opener = bell;
        expanded.clear();
        renderPanel();
        panel.classList.remove("hidden");
        place();
        renderBells();
        if (Date.now() - loadedAt > REFRESH_AFTER) load();
    }

    async function load() {
        try {
            const response = await fetch(`${apiUrl}/alerts`, { headers: { Authorization: `Bearer ${token}` } });
            if (!response.ok) throw new Error(response.status);
            alerts = await response.json();
            failed = false;
            loadedAt = Date.now();
        } catch (err) { failed = true; }  // the last list stays, if there is one
        renderBells();
        if (opener) renderPanel();
    }

    function addBell(anchor) {
        const bell = document.createElement("button");
        bell.type = "button";
        bell.dataset.alertBell = "";
        bell.className = "relative p-2 mr-1 rounded-lg text-slate-600 hover:bg-slate-100 hover:text-brand-deep transition";
        bell.setAttribute("aria-haspopup", "dialog");
        bell.innerHTML = '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.7 21a2 2 0 0 1-3.4 0"/></svg>'
            + '<span class="hidden absolute top-0 right-0 min-w-[1.1rem] h-[1.1rem] px-1 rounded-full text-[0.65rem] leading-[1.1rem] font-bold text-center"></span>';
        bell.addEventListener("click", () => opener === bell ? close() : show(bell));
        anchor.before(bell);
        bells.push(bell);
    }

    function init() {
        document.querySelectorAll('[data-lang-btn="de"]').forEach(addBell);
        if (!bells.length) return;
        document.body.appendChild(panel);
        panel.addEventListener("click", event => {
            const more = event.target.closest("[data-expand]");
            if (more) {
                const type = more.dataset.expand;
                if (!expanded.delete(type)) expanded.add(type);
                renderPanel();
                const again = panel.querySelector(`[data-expand="${type}"]`);
                if (again) again.focus({ preventScroll: true });
            } else if (event.target.closest("a")) close();  // a link to a part of this same page
        });
        document.addEventListener("click", event => {
            // composedPath: "show all" has already replaced the button that was clicked
            const path = event.composedPath();
            if (opener && !path.includes(panel) && !path.includes(opener)) close();
        });
        document.addEventListener("keydown", event => { if (event.key === "Escape") close(true); });
        window.addEventListener("resize", place);
        window.addEventListener("scroll", place, { passive: true });
        new MutationObserver(() => { renderBells(); if (opener) renderPanel(); })
            .observe(document.documentElement, { attributes: true, attributeFilter: ["lang"] });
        document.addEventListener("datachanged", load);  // the dashboard after a sync
        renderBells();
        load();
    }

    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
    else init();
})();
