// "Produkte beobachten" on the market research page: single eBay listings,
// read every night like watched sellers. Needs API_URL, authHeaders, logout,
// showBanner, t and tx from market-research.html.
(function () {
    let items = [];
    const openHistory = {};  // watchId -> rows | "loading"
    let marked = null;       // the product an alert pointed to
    let loaded = false;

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

    async function api(path, options = {}) {
        const response = await fetch(`${API_URL}/market-research/items${path}`, {
            ...options,
            headers: { ...authHeaders(), ...(options.body ? { "Content-Type": "application/json" } : {}) },
        });
        if (response.status === 401) { logout(); throw new Error("401"); }
        const data = response.status === 204 ? null : await response.json().catch(() => null);
        if (!response.ok) throw new Error((data && data.detail) || tx("watch.failed", "Aktion fehlgeschlagen."));
        return data;
    }

    function statusText(i) {
        if (i.status === "ended") return tx("itemWatch.ended", "Angebot beendet – Verlauf bleibt gespeichert.");
        if (i.status === "waiting") return tx("watch.statusWaiting", "Erste Erfassung läuft… (einige Minuten)");
        if (i.status === "baseline") return tx("watch.statusBaseline", "Startwert erfasst. Verkaufszahlen ab der nächsten Nacht.");
        return "";
    }

    // The Verlauf as a neat list under the product: one day per row,
    // newest first (API order), aligned columns instead of inline spans.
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
                    ${hist.map(h => `
                    <tr class="border-b border-slate-100">
                        <td class="px-2 py-1.5 whitespace-nowrap">${day(h.day)}</td>
                        <td class="px-2 py-1.5 text-end whitespace-nowrap font-semibold ${h.sold ? "text-emerald-600" : "text-slate-500"}">${h.is_baseline ? esc(tx("watch.start", "Start")) : num(h.sold)}</td>
                        <td class="px-2 py-1.5 text-end whitespace-nowrap text-slate-700">${num(h.sold_total)}</td>
                        <td class="px-2 py-1.5 text-end whitespace-nowrap text-slate-700">${eur(h.price)}</td>
                    </tr>`).join("")}
                </tbody>
            </table>
            </div>`;
    }

    function historyRow(i) {
        const hist = openHistory[i.id];
        if (!hist) return "";
        const body = hist === "loading"
            ? `<span class="text-slate-400">${t("market.loadingHistory")}</span>`
            : hist.length
                ? historyList(hist)
                : `<span class="text-slate-400">${tx("watch.noDays", "Noch keine Daten. Die erste Erfassung läuft oder startet heute Nacht.")}</span>`;
        return `<tr class="bg-slate-50"><td></td><td colspan="8" class="px-2 py-2 text-xs">${body}</td></tr>`;
    }

    function render() {
        const body = document.getElementById("item-watch-body");
        const table = document.getElementById("item-watch-table");
        const empty = document.getElementById("item-watch-empty");
        if (!body) return;
        empty.classList.toggle("hidden", items.length > 0);
        table.classList.toggle("hidden", items.length === 0);
        body.innerHTML = items.map(i => `
            <tr id="item-watch-${i.id}" class="${i.id === marked ? "bg-sky-50" : "hover:bg-slate-50"} ${i.status === "ended" ? "opacity-60" : ""}">
                <td class="px-2 py-2 w-14">${i.image_url ? `<img src="${esc(i.image_url)}" class="w-12 h-12 object-cover rounded" loading="lazy" onerror="this.style.display='none'">` : ""}</td>
                <td class="px-2 py-2 min-w-[16rem]">
                    <a href="${esc(i.item_web_url)}" target="_blank" rel="noopener" class="font-medium text-slate-900 hover:text-brand-deep line-clamp-2">${esc(i.title || ("eBay " + i.item_id))}</a>
                    <span class="block text-xs text-slate-400">${esc(i.seller || "")}${i.seller && statusText(i) ? " · " : ""}${esc(statusText(i))}</span>
                </td>
                <td class="px-2 py-2 text-end whitespace-nowrap font-bold text-brand-deep">${eur(i.price)}</td>
                <td class="px-2 py-2 text-end whitespace-nowrap font-semibold ${i.sold_last_day ? "text-emerald-600" : "text-slate-500"}">${i.status === "ok" ? num(i.sold_last_day) : "—"}</td>
                <td class="px-2 py-2 text-end whitespace-nowrap">${num(i.sold_7d)}</td>
                <td class="px-2 py-2 text-end whitespace-nowrap">${num(i.sold_30d)}</td>
                <td class="px-2 py-2 text-end whitespace-nowrap text-slate-700">${num(i.sold_total)}</td>
                <td class="px-2 py-2 text-end whitespace-nowrap text-slate-700">${num(i.available)}</td>
                <td class="px-2 py-2 text-end whitespace-nowrap">
                    <button onclick="itemWatch.history('${i.id}')" class="text-blue-600 hover:text-blue-700 text-xs font-semibold">${tx("watch.history", "Verlauf")}</button>
                    <button onclick="itemWatch.remove('${i.id}')" class="ms-3 text-red-600 hover:text-red-700 text-xs font-semibold">${tx("watch.unfollow", "Nicht mehr beobachten")}</button>
                </td>
            </tr>${historyRow(i)}`).join("");
    }

    // Opened from an alert: ?item=<eBay number> opens the history of that product.
    let alertItem = new URLSearchParams(location.search).get("item");
    async function showAlertItem() {
        const item = items.find(i => i.item_id === alertItem);
        alertItem = null;
        if (!item) return;
        marked = item.id;
        await history(item.id);
        const row = document.getElementById(`item-watch-${item.id}`);
        if (row) row.scrollIntoView({ block: "center" });
    }

    async function load() {
        try {
            items = await api("");
            render();
            if (alertItem) showAlertItem();
            // This table sits above the sellers and pushes them down when it appears.
            else if (/^#(item-)?watch-section$/.test(location.hash) && !loaded) document.querySelector(location.hash).scrollIntoView({ block: "start" });
            loaded = true;
            if (items.some(i => i.status === "waiting")) setTimeout(load, 20000);
        } catch (err) { /* not critical on page load */ }
    }

    async function add(value) {
        const input = document.getElementById("item-watch-input");
        const item = (value || input.value || "").trim();
        if (!item) return;
        const btn = document.getElementById("item-watch-btn");
        if (btn) btn.disabled = true;
        try {
            await api("", { method: "POST", body: JSON.stringify({ item }) });
            if (!value) input.value = "";
            showBanner(tx("itemWatch.added", "Das Produkt wird jetzt jede Nacht erfasst."), false);
            await load();
        } catch (err) {
            if (err.message !== "401") showBanner(err.message, true);
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    async function remove(id) {
        const i = items.find(x => x.id === id);
        if (!i || !(await askConfirm(tx("itemWatch.confirmRemove", "Dieses Produkt nicht mehr beobachten? Der gespeicherte Verlauf wird gelöscht.")))) return;
        try {
            await api(`/${id}`, { method: "DELETE" });
            delete openHistory[id];
            await load();
        } catch (err) {
            if (err.message !== "401") showBanner(err.message, true);
        }
    }

    async function history(id) {
        if (openHistory[id]) { delete openHistory[id]; render(); return; }
        openHistory[id] = "loading";
        render();
        try { openHistory[id] = await api(`/${id}/days`); } catch (err) { openHistory[id] = []; }
        render();
    }

    window.itemWatch = { load, add, remove, history };
    document.addEventListener("langchange", render);
    load();
})();
