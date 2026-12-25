// One stock for all sales channels: the panel above the product table and the small
// channel numbers below each quantity. Rules: app/services/channel_stock_service.py
(function () {
    const NAMES = { ebay: "eBay", shopify: "Shopify", amazon: "Amazon" };
    let state = null, byProduct = {}, plan = null, busy = false;
    const el = id => document.getElementById(id);
    const esc = text => String(text ?? "").replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);

    async function ask(path, method, body) {
        const r = await fetch(`${API_URL}/stock-sync${path}`, {
            method, headers: authHeaders(true), body: body ? JSON.stringify(body) : undefined });
        if (r.status === 401) { logout(); throw new Error("Bitte neu anmelden."); }
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Fehlgeschlagen.");
        return data;
    }

    function chip(row) {
        let colour = "bg-slate-100 text-slate-600", note = `${NAMES[row.channel]}: ${row.quantity} Stück`, sign = "";
        if (row.status === "failed") { colour = "bg-red-100 text-red-700"; sign = " !"; note += `. Nicht angenommen: ${row.message || ""}`; }
        else if (row.status === "unsupported") { colour = "bg-amber-100 text-amber-800"; sign = " –"; note += `. Wird nicht abgeglichen: ${row.message || ""}`; }
        else if (row.pending) { colour = "bg-sky-100 text-sky-800"; sign = ` (${row.pending} reserviert)`; note += `. ${row.pending} Stück fehlen dort, die Bestellung ist noch nicht da (z. B. unbezahlt).`; }
        return `<span class="block w-max text-[11px] leading-4 px-1.5 rounded mt-0.5 ${colour}" title="${esc(note)}">${NAMES[row.channel]} ${row.quantity}${sign}</span>`;
    }

    window.stockChips = id => state && state.enabled ? (byProduct[id] || []).map(chip).join("") : "";

    function show() {
        const enough = state.accounts >= 2;
        el("stock-sync").classList.toggle("hidden", !enough && !state.enabled);
        const on = state.enabled && enough;
        el("ss-badge").textContent = on ? "An" : "Aus";
        el("ss-badge").className = `text-xs font-semibold px-2 py-0.5 rounded ${on ? "bg-emerald-100 text-emerald-800" : "bg-slate-200 text-slate-700"}`;
        el("ss-off").classList.toggle("hidden", state.enabled);
        el("ss-on").classList.toggle("hidden", !state.enabled);
        el("ss-channels").textContent = state.channels.join(", ");
        const failed = state.rows.filter(r => r.status === "failed").length;
        const pending = state.rows.some(r => r.pending);
        el("ss-release").classList.toggle("hidden", !pending);
        const parts = [!enough ? "Pausiert: Es ist nur noch ein Verkaufskonto verbunden."
            : state.last_run ? `Letzter Abgleich: ${new Date(state.last_run).toLocaleString("de-DE")}` : "Noch kein Abgleich."];
        if (failed) parts.push(`${failed} Menge(n) wurden nicht angenommen, in der Tabelle rot.`);
        if (state.error) parts.push(state.error);
        el("ss-state").textContent = parts.join("\n");
        el("ss-state").classList.toggle("text-red-700", Boolean(failed || state.error));
        el("ss-state").classList.toggle("text-slate-600", !(failed || state.error));
    }

    window.loadStockSync = async function () {
        try { state = await ask("", "GET"); } catch (e) { return; }
        byProduct = {};
        state.rows.forEach(row => (byProduct[row.product_id] = byProduct[row.product_id] || []).push(row));
        show();
        document.querySelectorAll("[data-stock-chips]").forEach(box => { box.innerHTML = window.stockChips(box.dataset.stockChips); });
    };

    async function work(text, action) {
        if (busy) return;
        busy = true;
        const box = el("ss-result");
        box.textContent = text;
        document.querySelectorAll("#stock-sync button").forEach(b => { b.disabled = true; });
        try { await action(box); } catch (e) { box.textContent = e instanceof TypeError ? "Keine Verbindung. Bitte Seite neu laden und den Stand prüfen." : e.message; }
        busy = false;
        document.querySelectorAll("#stock-sync button").forEach(b => { b.disabled = false; });
    }

    const summary = r => [`${r.changed} Menge(n) geändert, ${r.failed} nicht angenommen.`, ...r.errors].join("\n");
    async function refresh() { await window.loadStockSync(); await loadProducts(); }

    window.stockSyncPreview = () => work("Vergleiche alle Kanäle…", async box => {
        plan = await ask("/preview", "POST");
        const line = i => i.unsupported ? `${i.title} – ${NAMES[i.channel]}: bleibt bei ${i.quantity}. ${i.unsupported}`
            : `${i.title} – ${NAMES[i.channel]}: ${i.quantity} → ${i.stock}`;
        const changes = plan.items.filter(i => !i.unsupported);
        plan.changes = changes.length;
        box.textContent = [...plan.errors, changes.length ? `${changes.length} Menge(n) würden sich ändern:` : "Alle Mengen stimmen schon überein.",
            ...plan.items.map(line)].join("\n");
        el("ss-enable").classList.toggle("hidden", plan.errors.length > 0);
    });

    window.stockSyncEnable = async () => {
        if (!(await askConfirm(`Gemeinsamen Bestand einschalten?\n\n${plan.changes} Menge(n) werden jetzt bei deinen Angeboten geändert, danach hält NettoDesk alle Kanäle automatisch gleich.`))) return;
        work("Schalte ein…", async box => {
            box.textContent = summary(await ask("", "PUT", { enabled: true, confirm: true }));
            el("ss-enable").classList.add("hidden");
            await refresh();
        });
    };
    window.stockSyncDisable = async () => {
        if (!(await askConfirm("Gemeinsamen Bestand ausschalten? Verkäufe verringern dann nicht mehr die Mengen der anderen Kanäle."))) return;
        work("Schalte aus…", async box => { await ask("", "PUT", { enabled: false }); box.textContent = "Ausgeschaltet."; await refresh(); });
    };
    window.stockSyncRun = async release => {
        if (release && !(await askConfirm("Reservierte Stücke freigeben? Nur wenn dort wirklich keine Bestellung mehr offen ist, sonst wird ein Stück doppelt verkauft."))) return;
        work("Gleiche ab…", async box => { box.textContent = summary(await ask("/run", "POST", { release_pending: release })); await refresh(); });
    };
})();
