// "Händler beobachten" on the market research page: watched eBay sellers,
// their daily sales (difference of eBay's sold numbers from one night to the
// next) and all their listings. Needs API_URL, authHeaders, logout, showBanner,
// t and tx from market-research.html.
(function () {
    const PAGE_ROWS = 200;
    let watches = [];
    const open = {};      // watchId -> { period, sort, dir, filter, shown, data, days }

    function esc(value) {
        return String(value ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
    }
    function num(value) {
        return value === null || value === undefined ? "—" : `<bdi dir="ltr">${value}</bdi>`;
    }
    function eur(value) {
        return value === null || value === undefined ? "—" : `<bdi dir="ltr">${Number(value).toFixed(2)} €</bdi>`;
    }
    function day(iso) {
        if (!iso) return "—";
        const [y, m, d] = iso.slice(0, 10).split("-");
        return `<bdi dir="ltr">${d}.${m}.${y}</bdi>`;
    }
    function time(iso) {
        if (!iso) return "";
        const d = new Date(iso);
        return isNaN(d) ? "" : d.toLocaleString("de-DE", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
    }

    async function api(path, options = {}) {
        const response = await fetch(`${API_URL}/market-research/sellers${path}`, {
            ...options,
            headers: { ...authHeaders(), ...(options.body ? { "Content-Type": "application/json" } : {}) },
        });
        if (response.status === 401) { logout(); throw new Error("401"); }
        const data = response.status === 204 ? null : await response.json().catch(() => null);
        if (!response.ok) throw new Error((data && data.detail) || tx("watch.failed", "Aktion fehlgeschlagen."));
        return data;
    }

    function statusText(w) {
        if (w.status === "waiting") return tx("watch.statusWaiting", "Erste Erfassung läuft… (einige Minuten)");
        if (w.status === "baseline") return tx("watch.statusBaseline", "Startwert erfasst. Verkaufszahlen ab der nächsten Nacht.");
        const capped = w.capped ? " · " + tx("watch.capped", "Sehr großer Händler: nur ein Teil der Angebote wird erfasst.") : "";
        return tx("watch.statusOk", "Stand") + " " + time(w.taken_at) + capped;
    }

    function renderList() {
        const list = document.getElementById("watch-list");
        const empty = document.getElementById("watch-empty");
        if (!list) return;
        empty.classList.toggle("hidden", watches.length > 0);
        list.innerHTML = watches.map(w => `
            <div class="bg-white border border-slate-200 rounded-xl overflow-hidden">
                <div class="p-3 flex flex-wrap items-center gap-x-6 gap-y-2">
                    <div class="min-w-[10rem]">
                        <a href="https://www.ebay.de/usr/${encodeURIComponent(w.seller)}" target="_blank" rel="noopener" class="font-semibold text-slate-900 hover:text-brand-deep">${esc(w.seller)}</a>
                        <span class="block text-xs text-slate-400">${esc(statusText(w))}</span>
                    </div>
                    <div class="text-xs text-slate-500">${tx("watch.lastDay", "Letzter Tag")} ${w.last_day && w.status === "ok" ? day(w.last_day) : ""}<span class="block text-lg font-bold ${w.sold_last_day ? "text-emerald-600" : "text-slate-700"}">${num(w.sold_last_day)}</span></div>
                    <div class="text-xs text-slate-500">${tx("watch.revenue", "Umsatz (geschätzt)")}<span class="block text-lg font-bold text-slate-700">${eur(w.revenue_last_day)}</span></div>
                    <div class="text-xs text-slate-500">${tx("watch.days7", "7 Tage")}<span class="block text-lg font-bold text-slate-700">${num(w.sold_7d)}</span></div>
                    <div class="text-xs text-slate-500">${tx("watch.days30", "30 Tage")}<span class="block text-lg font-bold text-slate-700">${num(w.sold_30d)}</span></div>
                    <div class="text-xs text-slate-500">${tx("watch.listings", "Angebote")}<span class="block text-lg font-bold text-slate-700">${num(w.listings_count)}</span></div>
                    <div class="ms-auto flex items-center gap-3">
                        <button onclick="sellerWatch.toggle('${w.id}')" class="text-blue-600 hover:text-blue-700 text-xs font-semibold">${open[w.id] ? tx("watch.hide", "Ausblenden") : tx("watch.details", "Produkte & Verlauf")}</button>
                        <button onclick="sellerWatch.remove('${w.id}')" class="text-red-600 hover:text-red-700 text-xs font-semibold">${tx("watch.unfollow", "Nicht mehr beobachten")}</button>
                    </div>
                </div>
                <div id="watch-panel-${w.id}" class="${open[w.id] ? "" : "hidden"} border-t border-slate-100 p-3 space-y-4"></div>
            </div>
        `).join("");
        Object.keys(open).forEach(id => renderPanel(id));
    }

    // Opened from an alert: ?seller=<name>&listing=<title> shows that listing of that seller.
    let alertParams = new URLSearchParams(location.search);
    async function showAlertSeller() {
        const params = alertParams;
        alertParams = null;
        const name = params && params.get("seller");
        const w = name && watches.find(x => x.seller.toLowerCase() === name.toLowerCase());
        if (!w) return;
        await toggle(w.id, params.get("listing") || "");
        const listings = document.getElementById(`watch-listings-${w.id}`);
        if (listings) listings.scrollIntoView({ block: "start" });
    }

    async function load() {
        try {
            watches = await api("");
            renderList();
            if (alertParams) {
                if (location.hash === "#watch-section") document.getElementById("watch-section").scrollIntoView({ block: "start" });
                showAlertSeller();
            }
            // Refresh while a first read is still running.
            if (watches.some(w => w.status === "waiting")) setTimeout(load, 30000);
        } catch (err) { /* not critical on page load */ }
    }

    async function add(name) {
        const input = document.getElementById("watch-input");
        const seller = (name || input.value || "").trim();
        if (!seller) return;
        const btn = document.getElementById("watch-add-btn");
        btn.disabled = true;
        try {
            const added = await api("", { method: "POST", body: JSON.stringify({ seller }) });
            input.value = "";
            showBanner(tx("watch.added", "„{seller}“ wird jetzt jede Nacht erfasst.").replace("{seller}", added.seller), false);
            await load();
            document.getElementById("watch-section").scrollIntoView({ behavior: "smooth", block: "start" });
        } catch (err) {
            if (err.message !== "401") showBanner(err.message, true);
        } finally {
            btn.disabled = false;
        }
    }

    async function remove(id) {
        const w = watches.find(x => x.id === id);
        if (!w || !(await askConfirm(tx("watch.confirmRemove", "„{seller}“ nicht mehr beobachten? Der gespeicherte Verlauf wird gelöscht.").replace("{seller}", w.seller)))) return;
        try {
            await api(`/${id}`, { method: "DELETE" });
            delete open[id];
            await load();
        } catch (err) {
            if (err.message !== "401") showBanner(err.message, true);
        }
    }

    async function toggle(id, filter = "") {
        if (open[id]) { delete open[id]; renderList(); return; }
        open[id] = { period: 1, sort: "sold_period", dir: -1, filter, shown: PAGE_ROWS, data: null, days: null, history: {} };
        renderList();
        await Promise.all([loadDays(id), loadListings(id)]);
    }

    async function loadDays(id) {
        try { open[id].days = await api(`/${id}/days?limit=90`); } catch (err) { open[id].days = []; }
        renderPanel(id);
    }

    async function loadListings(id) {
        const state = open[id];
        if (!state) return;
        state.data = null;
        renderPanel(id);
        try { state.data = await api(`/${id}/listings?period=${state.period}`); } catch (err) { state.data = { items: [], error: err.message }; }
        renderPanel(id);
    }

    function dayNote(d) {
        if (d.is_baseline) return tx("watch.noteBaseline", "Startwert (noch keine Verkäufe berechenbar)");
        const notes = [];
        if (d.is_partial) notes.push(tx("watch.notePartial", "nur ab Beobachtungsbeginn"));
        if (d.days_covered > 1) notes.push(tx("watch.noteDays", "umfasst {n} Tage").replace("{n}", d.days_covered));
        if (d.missing_numbers) notes.push(tx("watch.noteMissing", "{n} ohne eBay-Zahl").replace("{n}", d.missing_numbers));
        return notes.join(" · ");
    }

    function daysTable(days) {
        if (days === null) return `<p class="text-slate-400 text-xs">${t("market.loadingHistory")}</p>`;
        if (!days.length) return `<p class="text-slate-400 text-xs">${tx("watch.noDays", "Noch keine Daten. Die erste Erfassung läuft oder startet heute Nacht.")}</p>`;
        return `
            <div class="overflow-x-auto max-h-72 overflow-y-auto">
            <table class="w-full text-xs">
                <thead class="text-slate-400 border-b border-slate-100 sticky top-0 bg-white">
                    <tr>
                        <th class="py-2 text-start">${tx("watch.colDay", "Tag")}</th>
                        <th class="py-2 text-end">${tx("watch.colSold", "Verkauft")}</th>
                        <th class="py-2 text-end">${tx("watch.revenue", "Umsatz (geschätzt)")}</th>
                        <th class="py-2 text-end">${tx("watch.listings", "Angebote")}</th>
                        <th class="py-2 text-end">${tx("watch.colNew", "Neu")}</th>
                        <th class="py-2 text-end">${tx("watch.colEnded", "Beendet")}</th>
                        <th class="py-2 ps-3 text-start"></th>
                    </tr>
                </thead>
                <tbody>
                    ${days.map(d => `
                        <tr class="border-b border-slate-50">
                            <td class="py-1.5">${day(d.day)}</td>
                            <td class="py-1.5 text-end font-semibold ${d.sold ? "text-emerald-600" : "text-slate-500"}">${num(d.sold)}</td>
                            <td class="py-1.5 text-end">${eur(d.revenue)}</td>
                            <td class="py-1.5 text-end">${num(d.listings_count)}</td>
                            <td class="py-1.5 text-end">${d.is_baseline ? "—" : num(d.new_listings)}</td>
                            <td class="py-1.5 text-end">${d.is_baseline ? "—" : num(d.ended_listings)}</td>
                            <td class="py-1.5 ps-3 text-slate-400">${esc(dayNote(d))}</td>
                        </tr>`).join("")}
                </tbody>
            </table>
            </div>`;
    }

    function sortedItems(state) {
        const q = state.filter.trim().toLowerCase();
        const items = (state.data.items || []).filter(i => !q || (i.title || "").toLowerCase().includes(q));
        const key = state.sort;
        return items.sort((a, b) => {
            const va = a[key], vb = b[key];
            if (typeof va === "string" || typeof vb === "string") return state.dir * String(va || "").localeCompare(String(vb || ""));
            return state.dir * ((va ?? -1) - (vb ?? -1));
        });
    }

    // The Verlauf as a neat list under the product: one day per row,
    // newest first (API order), same columns as in item-watch.js. The
    // oldest row has no sold delta yet — that is the Start row.
    function historyList(hist) {
        return `
            <div class="overflow-x-auto">
            <table class="w-full max-w-xl text-xs">
                <thead class="text-slate-400 border-b border-slate-200">
                    <tr>
                        <th class="px-2 py-1.5 text-start font-semibold">${tx("watch.colDay", "Tag")}</th>
                        <th class="px-2 py-1.5 text-end font-semibold">${tx("watch.colSold", "Verkauft")}</th>
                        <th class="px-2 py-1.5 text-end font-semibold">${tx("watch.colTotal", "Gesamt")}</th>
                        <th class="px-2 py-1.5 text-end font-semibold">${tx("market.colPrice", "Preis")}</th>
                    </tr>
                </thead>
                <tbody>
                    ${hist.map((h, index) => `
                    <tr class="border-b border-slate-100">
                        <td class="px-2 py-1.5 whitespace-nowrap">${day(h.day)}</td>
                        <td class="px-2 py-1.5 text-end whitespace-nowrap font-semibold ${h.sold ? "text-emerald-600" : "text-slate-500"}">${index === hist.length - 1 && (h.sold === null || h.sold === undefined) ? esc(tx("watch.start", "Start")) : num(h.sold)}</td>
                        <td class="px-2 py-1.5 text-end whitespace-nowrap text-slate-700">${num(h.sold_total)}</td>
                        <td class="px-2 py-1.5 text-end whitespace-nowrap text-slate-700">${eur(h.price)}</td>
                    </tr>`).join("")}
                </tbody>
            </table>
            </div>`;
    }

    function historyRow(id, item) {
        const hist = open[id].history[item.id];
        if (!hist) return "";
        const body = hist === "loading"
            ? `<span class="text-slate-400">${t("market.loadingHistory")}</span>`
            : hist.length
                ? historyList(hist)
                : `<span class="text-slate-400">—</span>`;
        return `<tr class="bg-slate-50"><td></td><td colspan="7" class="px-2 py-2 text-xs">${body}</td></tr>`;
    }

    function listingsTable(id) {
        const state = open[id];
        if (!state.data) return `<p class="text-slate-400 text-xs">${tx("watch.loadingListings", "Produkte werden geladen…")}</p>`;
        if (state.data.error) return `<p class="text-red-600 text-xs">${esc(state.data.error)}</p>`;
        const items = sortedItems(state);
        const head = (key, label, align = "text-end") =>
            `<th class="px-2 py-2 ${align} cursor-pointer hover:text-brand-deep whitespace-nowrap" onclick="sellerWatch.sort('${id}','${key}')">${label}${state.sort === key ? (state.dir < 0 ? " ↓" : " ↑") : " ⇅"}</th>`;
        const periodLabel = { 1: tx("watch.periodDay", "Letzter Tag"), 7: tx("watch.days7", "7 Tage"), 30: tx("watch.days30", "30 Tage"), 0: tx("watch.periodAll", "Seit Beginn") }[state.period];
        return `
            <div class="flex flex-wrap items-end gap-3">
                <label class="text-xs text-slate-500">${tx("watch.soldIn", "Verkäufe im Zeitraum")}
                    <select onchange="sellerWatch.period('${id}', this.value)" class="block mt-1 px-3 py-2 rounded-lg bg-white border border-slate-300 text-sm text-slate-900">
                        ${[1, 7, 30, 0].map(p => `<option value="${p}" ${p === state.period ? "selected" : ""}>${{ 1: tx("watch.periodDay", "Letzter Tag"), 7: tx("watch.days7", "7 Tage"), 30: tx("watch.days30", "30 Tage"), 0: tx("watch.periodAll", "Seit Beginn") }[p]}</option>`).join("")}
                    </select>
                </label>
                <label class="text-xs text-slate-500">${tx("watch.filter", "Produkt suchen")}
                    <input type="text" value="${esc(state.filter)}" oninput="sellerWatch.filter('${id}', this.value)" class="block mt-1 px-3 py-2 rounded-lg bg-white border border-slate-300 text-sm text-slate-900">
                </label>
                <span class="text-xs text-slate-400 pb-2">${items.length} ${tx("watch.products", "Produkte")}${state.data.from ? ` · ${day(state.data.from)} – ${day(state.data.last_day)}` : ""}</span>
            </div>
            <div class="overflow-x-auto mt-2">
            <table class="w-full text-sm">
                <thead class="bg-slate-50 text-slate-500 text-xs uppercase">
                    <tr>
                        <th class="px-2 py-2"></th>
                        ${head("title", tx("watch.colProduct", "Produkt"), "text-start")}
                        ${head("price", t("market.colPrice"))}
                        ${head("sold_period", `${tx("watch.colSold", "Verkauft")} (${periodLabel})`)}
                        ${head("sold_total", tx("watch.colTotalEbay", "Gesamt laut eBay"))}
                        ${head("available", t("market.colAvailable"))}
                        ${head("first_seen", tx("watch.colSince", "Erfasst seit"))}
                        <th class="px-2 py-2"></th>
                    </tr>
                </thead>
                <tbody class="divide-y divide-slate-100">
                    ${items.slice(0, state.shown).map(i => `
                        <tr class="hover:bg-slate-50 ${i.active ? "" : "opacity-60"}">
                            <td class="px-2 py-2 w-14">${i.image_url ? `<img src="${esc(i.image_url)}" class="w-12 h-12 object-cover rounded" loading="lazy" onerror="this.style.display='none'">` : ""}</td>
                            <td class="px-2 py-2 min-w-[16rem]">
                                <a href="${esc(i.item_web_url || "#")}" target="_blank" rel="noopener" class="font-medium text-slate-900 hover:text-brand-deep line-clamp-2">${esc(i.title || t("market.noTitle"))}</a>
                                ${i.is_new ? `<span class="text-[10px] font-semibold text-blue-700 bg-blue-50 rounded px-1">${tx("watch.badgeNew", "NEU")}</span>` : ""}
                                ${i.active ? "" : `<span class="text-[10px] font-semibold text-slate-600 bg-slate-100 rounded px-1">${tx("watch.badgeEnded", "BEENDET")}</span>`}
                                ${i.is_variation_group ? `<span class="text-[10px] text-slate-400">${tx("watch.badgeVariants", "Varianten")}</span>` : ""}
                            </td>
                            <td class="px-2 py-2 text-end whitespace-nowrap font-bold text-brand-deep">${eur(i.price)}</td>
                            <td class="px-2 py-2 text-end whitespace-nowrap font-semibold ${i.sold_period ? "text-emerald-600" : "text-slate-400"}">${num(i.sold_period)}</td>
                            <td class="px-2 py-2 text-end whitespace-nowrap text-slate-700">${num(i.sold_total)}</td>
                            <td class="px-2 py-2 text-end whitespace-nowrap text-slate-700">${num(i.available)}</td>
                            <td class="px-2 py-2 text-end whitespace-nowrap text-slate-700">${day(i.first_seen)}</td>
                            <td class="px-2 py-2 text-end"><button onclick="sellerWatch.history('${id}','${i.id}')" class="text-blue-600 hover:text-blue-700 text-xs font-semibold">${tx("watch.history", "Verlauf")}</button></td>
                        </tr>${historyRow(id, i)}`).join("")}
                </tbody>
            </table>
            </div>
            ${items.length > state.shown ? `<div class="text-center mt-2"><button onclick="sellerWatch.more('${id}')" class="bg-slate-100 hover:bg-slate-200 text-slate-700 text-sm font-semibold py-2 px-6 rounded-lg">${t("market.loadMore")}</button></div>` : ""}`;
    }

    function renderPanel(id) {
        const panel = document.getElementById(`watch-panel-${id}`);
        if (!panel || !open[id]) return;
        panel.innerHTML = `
            <div>
                <h4 class="text-sm font-bold text-slate-700 mb-2">${tx("watch.daysTitle", "Verkäufe pro Tag")}</h4>
                ${daysTable(open[id].days)}
            </div>
            <div id="watch-listings-${id}" class="scroll-mt-20">
                <h4 class="text-sm font-bold text-slate-700 mb-2">${tx("watch.listingsTitle", "Alle Produkte des Händlers")}</h4>
                ${listingsTable(id)}
            </div>`;
    }

    window.sellerWatch = {
        load, add, remove, toggle,
        period(id, value) { open[id].period = Number(value); open[id].shown = PAGE_ROWS; loadListings(id); },
        filter(id, value) {
            open[id].filter = value;
            renderPanel(id);
            const input = document.querySelector(`#watch-panel-${id} input[type=text]`);
            if (input) { input.focus(); input.setSelectionRange(value.length, value.length); }
        },
        sort(id, key) {
            const s = open[id];
            s.dir = s.sort === key ? -s.dir : (key === "title" ? 1 : -1);
            s.sort = key;
            renderPanel(id);
        },
        more(id) { open[id].shown += PAGE_ROWS; renderPanel(id); },
        async history(id, listingId) {
            const s = open[id];
            if (s.history[listingId]) { delete s.history[listingId]; renderPanel(id); return; }
            s.history[listingId] = "loading";
            renderPanel(id);
            try { s.history[listingId] = await api(`/${id}/listings/${listingId}/days`); } catch (err) { s.history[listingId] = []; }
            renderPanel(id);
        },
    };

    document.addEventListener("langchange", renderList);
    load();
})();
