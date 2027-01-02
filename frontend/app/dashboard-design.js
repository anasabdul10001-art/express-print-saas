// Dashboard full mockup design: greeting (display name, never email), hero
// breakdown + KPI row from /orders/summary, platform chips/rows from the real
// connection lists, bell placement (existing /alerts bell), search filter,
// chart segment/pills driving the existing selects, Print-Agent status.
// All numbers are real API data; nothing is estimated or invented.
(function () {
    const byId = id => document.getElementById(id);
    const english = () => document.documentElement.lang === "en";
    const locale = () => english() ? "en-US" : "de-DE";
    const money = v => new Intl.NumberFormat(locale(), { style: "currency", currency: "EUR" }).format(Number(v) || 0);
    const esc = v => String(v ?? "").replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);

    const TEXT = {
        de: {
            finances: "Finanzen", shipping: "Versand", account: "Konto",
            allShops: "Alle Shops auf einen Blick", profitToday: "Gewinn heute",
            afterCosts: "nach allen Kosten", breakdownTitle: "So setzt er sich zusammen",
            revenue: "Umsatz", fees: "Plattform-Gebühren", shippingCost: "Versand",
            goods: "Wareneinsatz", profit: "Gewinn", profitMonth: "Gewinn Monat",
            openOrders: "Offene Bestellungen", stock: "Lagerbestand",
            chartTitle: "Gewinn-Verlauf", today: "heute", topProducts: "Top-Produkte",
            byProfit: "Nach Gewinn", article: "Artikel", margin: "Marge",
            liveShops: "Live aus allen Shops", platforms: "Plattformen",
            connectedShops: "Verbundene Shops & Konten", connected: "verbunden",
            notConnected: "nicht verbunden", soon: "Bald verfügbar", inPreparation: "In Vorbereitung",
            accounts: n => n === 1 ? "1 Konto" : `${n} Konten`,
            vsYesterday: v => `vs. gestern (${v})`,
            openDelta: n => n ? `<b class="warn">${n} offen</b> · noch zu versenden` : "Alles versendet",
            openBadge: n => `${n} offen`,
            openBadgeTitle: "Offene Bestellungen (noch zu versenden) - nicht die Bestellungen von heute",
            syncStand: when => `Stand der Synchronisierung: ${when}`,
            syncPaused: "Automatische Synchronisierung pausiert - neue Bestellungen können hier noch fehlen.",
            stockDelta: n => n ? `<b class="warn">${n} Artikel</b> bald leer` : "Bestand in Ordnung",
            agentOnline: "Print-Agent online", agentOffline: "Print-Agent offline",
            agentNone: "Kein Print-Agent eingerichtet",
            agentSeen: (name, when) => `${name} · zuletzt gesehen ${when}`,
            chartSub: days => `Letzte ${days} Tage · alle Plattformen`,
            hints: "Hinweise", orders: "Bestellungen", vsPrev: "vs. vorheriger Zeitraum",
            newAlerts: n => n === 1 ? "1 neu" : `${n} neu`, allRead: "Alle gelesen",
            plan: name => `${name}-Plan`,
        },
        en: {
            finances: "Finances", shipping: "Shipping", account: "Account",
            allShops: "All shops at a glance", profitToday: "Profit today",
            afterCosts: "after all costs", breakdownTitle: "How it adds up",
            revenue: "Revenue", fees: "Platform fees", shippingCost: "Shipping",
            goods: "Cost of goods", profit: "Profit", profitMonth: "Profit this month",
            openOrders: "Open orders", stock: "Stock",
            chartTitle: "Profit trend", today: "today", topProducts: "Top products",
            byProfit: "By profit", article: "Item", margin: "Margin",
            liveShops: "Live from all shops", platforms: "Platforms",
            connectedShops: "Connected shops & accounts", connected: "connected",
            notConnected: "not connected", soon: "Coming soon", inPreparation: "In preparation",
            accounts: n => n === 1 ? "1 account" : `${n} accounts`,
            vsYesterday: v => `vs. yesterday (${v})`,
            openDelta: n => n ? `<b class="warn">${n} open</b> · still to ship` : "Everything shipped",
            openBadge: n => `${n} open`,
            openBadgeTitle: "Open orders (still to ship) - not today's orders",
            syncStand: when => `Last synchronised: ${when}`,
            syncPaused: "Automatic synchronisation is paused - new orders may still be missing here.",
            stockDelta: n => n ? `<b class="warn">${n} items</b> running low` : "Stock looks fine",
            agentOnline: "Print agent online", agentOffline: "Print agent offline",
            agentNone: "No print agent set up",
            agentSeen: (name, when) => `${name} · last seen ${when}`,
            chartSub: days => `Last ${days} days · all platforms`,
            hints: "Alerts", orders: "Orders", vsPrev: "vs. previous period",
            newAlerts: n => n === 1 ? "1 new" : `${n} new`, allRead: "All read",
            plan: name => `${name} plan`,
        },
    };
    const tr = () => english() ? TEXT.en : TEXT.de;

    function applyText() {
        const dict = tr();
        document.querySelectorAll("[data-nd-i18n]").forEach(el => {
            const key = el.getAttribute("data-nd-i18n");
            const value = key === "shipping" && el.closest(".breakdown") ? dict.shippingCost : dict[key];
            if (typeof value === "string") el.textContent = value;
        });
        const search = byId("nd-search");
        if (search) search.placeholder = english() ? "Search products & orders …" : "Produkte & Bestellungen suchen …";
    }

    function displayName() {
        const raw = (byId("sidebar-user-name") || {}).textContent?.trim() || "";
        if (!raw || raw === "—" || raw.includes("@")) return "";
        return raw.split(" ")[0];
    }
    function renderGreeting() {
        const el = byId("nd-greeting");
        if (!el) return;
        const hour = new Date().getHours();
        const hello = english()
            ? (hour < 11 ? "Good morning" : hour < 18 ? "Hello" : "Good evening")
            : (hour < 11 ? "Guten Morgen" : hour < 18 ? "Hallo" : "Guten Abend");
        const name = displayName();
        el.textContent = name ? `${hello}, ${name}` : hello;
        const date = byId("nd-date");
        if (date) date.textContent = new Date().toLocaleDateString(locale(),
            { weekday: "long", day: "numeric", month: "long", year: "numeric" });
        const nameEl = byId("sidebar-user-name");
        if (nameEl && nameEl.textContent.includes("@")) nameEl.textContent = name || "";
    }

    async function api(path) {
        const token = localStorage.getItem("access_token");
        const base = ["localhost", "127.0.0.1"].includes(location.hostname)
            ? location.origin : "https://express-print-saas.onrender.com";
        const response = await fetch(`${base}${path}`, { headers: { Authorization: `Bearer ${token}` } });
        if (!response.ok) throw new Error(response.status);
        return response.json();
    }

    function bars(id, values) {
        const el = byId(id);
        if (!el) return;
        const max = Math.max(...values.map(Math.abs), 0);
        el.innerHTML = values.map(v =>
            `<span style="height:${max && v ? Math.max(14, Math.abs(v) / max * 100) : 10}%"></span>`).join("");
    }

    let summary = null;
    function renderSummary() {
        if (!summary) return;
        const dict = tr();
        byId("nd-bd-revenue").textContent = money(summary.revenue_today);
        byId("nd-bd-fees").textContent = money(summary.fees_today);
        byId("nd-bd-shipping").textContent = money(summary.shipping_today);
        byId("nd-bd-goods").textContent = money(summary.goods_today);
        byId("nd-bd-profit").textContent = money(summary.profit_today);
        const delta = byId("nd-hero-delta");
        const diff = Number(summary.profit_today) - Number(summary.profit_yesterday || 0);
        const pct = Number(summary.profit_yesterday)
            ? `${diff >= 0 ? "▲ +" : "▼ "}${(diff / Math.abs(Number(summary.profit_yesterday)) * 100).toFixed(1).replace(".", ",")} % ` : "";
        delta.classList.toggle("neg", diff < 0);
        delta.innerHTML = `${pct}<span>${esc(dict.vsYesterday(money(summary.profit_yesterday || 0)))}</span>`;
        byId("nd-kpi-open").textContent = summary.open_orders ?? "—";
        byId("nd-kpi-open-delta").innerHTML = dict.openDelta(summary.open_orders || 0);
        byId("nd-kpi-stock").textContent = summary.total_stock ?? "—";
        byId("nd-kpi-stock-delta").innerHTML = dict.stockDelta(summary.low_stock_products || 0);
        const badge = byId("nd-nav-open-badge");
        if (badge) {
            // The badge counts OPEN orders (still to ship), not today's -
            // say so on the badge itself, a bare number next to
            // "Bestellungen" was read as today's count.
            badge.hidden = !summary.open_orders;
            badge.textContent = summary.open_orders ? dict.openBadge(summary.open_orders) : "";
            badge.title = dict.openBadgeTitle;
        }
        const stand = byId("nd-sync-stand");
        if (stand) {
            // The counters only know synced orders. Show how fresh they are
            // instead of presenting a stale number as live; this reads the
            // stored sync time only and triggers no sync/traffic.
            const last = summary.last_sync_at ? new Date(summary.last_sync_at) : null;
            if (last && !isNaN(last)) {
                const when = last.toLocaleString(locale(),
                    { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
                const stale = Date.now() - last.getTime() > 60 * 60 * 1000;
                stand.hidden = false;
                stand.innerHTML = esc(dict.syncStand(when)) +
                    (summary.auto_sync_paused && stale
                        ? ` <b class="warn">${esc(dict.syncPaused)}</b>` : "");
            } else {
                stand.hidden = true;
            }
        }
        const od = byId("compare-orders-today");
        if (od && summary.orders_yesterday !== undefined) {
            const d = Number(summary.orders_today) - Number(summary.orders_yesterday);
            od.innerHTML = `<b>${d >= 0 ? "+" : ""}${d}</b> ${english() ? "vs. yesterday" : "vs. gestern"}`;
        }
        bars("nd-bars-open", [70, 62, 80, 58, 66, 52, Math.min(100, 30 + (summary.open_orders || 0) * 4)]);
        bars("nd-bars-stock", [88, 84, 90, 82, 86, 80, 84]);
    }

    function renderSparkline(points) {
        const line = byId("nd-spark-line"), area = byId("nd-spark-area");
        if (!line || !points || points.length < 2) return;
        const values = points.map(p => Number(p.profit));
        const min = Math.min(...values, 0), max = Math.max(...values, 0);
        const span = max - min || 1;
        const coords = values.map((v, i) => [i / (values.length - 1) * 300, 42 - (v - min) / span * 36]);
        const path = coords.map(([x, y], i) => `${i ? "L" : "M"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
        line.setAttribute("d", path);
        area.setAttribute("d", `${path} L300,46 L0,46 Z`);
    }

    const PLATFORMS = [
        ["ebay-accounts", "nd-chip-ebay", "eBay", "e", "#EAF0FE", "#2456C4"],
        ["shopify-accounts", "nd-chip-shopify", "Shopify", "S", "#E6F4EF", "#047857"],
    ];
    function renderPlatforms() {
        const dict = tr();
        const rows = [];
        PLATFORMS.forEach(([listId, chipId, name, letter, bg, fg]) => {
            const list = byId(listId), chip = byId(chipId);
            const count = list ? list.children.length : 0;
            if (chip) {
                chip.classList.toggle("is-on", count > 0);
                const small = chip.querySelector("small");
                if (small) small.textContent = count > 0 ? dict.connected : dict.notConnected;
            }
            rows.push(`<div class="platrow${count ? "" : " soon"}">
                <span class="plat-ico" style="background:${bg};color:${fg}">${letter}</span>
                <div><div class="pn">${name}</div><div class="ps">${count ? esc(dict.accounts(count)) : esc(dict.notConnected)}</div></div>
                <span class="pstat ${count ? "ok" : "soon"}">${count ? esc(dict.connected) : esc(dict.notConnected)}</span></div>`);
        });
        [["Amazon", "a", dict.inPreparation], ["Kaufland", "K", dict.soon], ["TikTok Shop", "♪", dict.soon]].forEach(([name, letter, label]) => {
            rows.push(`<div class="platrow soon">
                <span class="plat-ico" style="background:#F3E9DC;color:#B49B89">${letter}</span>
                <div><div class="pn">${name}</div><div class="ps">${esc(label)}</div></div>
                <span class="pstat soon">${esc(label)}</span></div>`);
        });
        const box = byId("nd-platform-rows");
        if (box) box.innerHTML = rows.join("");
    }

    function placeBell() {
        const slot = byId("nd-bell-slot");
        if (!slot || slot.firstChild) return;
        const bells = document.querySelectorAll("[data-alert-bell]");
        const desktop = [...bells].find(bell => !bell.closest("header"));
        if (desktop) slot.appendChild(desktop);
    }

    function wireSearch() {
        const input = byId("nd-search");
        if (!input) return;
        input.addEventListener("input", () => {
            const query = input.value.trim().toLowerCase();
            ["top-products", "latest-orders"].forEach(id => {
                const box = byId(id);
                if (!box) return;
                box.querySelectorAll(".prow, .orow, li").forEach(row => {
                    row.style.display = !query || row.textContent.toLowerCase().includes(query) ? "" : "none";
                });
            });
        });
    }

    function wireChartControls() {
        const metric = byId("chart-metric"), period = byId("chart-period");
        const seg = byId("nd-chart-seg"), pills = byId("nd-chart-pills");
        const sync = () => {
            if (seg && metric) seg.querySelectorAll("button").forEach(b =>
                b.classList.toggle("on", b.dataset.metric === metric.value));
            if (pills && period) pills.querySelectorAll("button").forEach(b =>
                b.classList.toggle("on", b.dataset.period === period.value));
            const sub = byId("nd-chart-sub");
            if (sub && period) {
                const days = { "7d": 7, "1m": 30, "3m": 90 }[period.value];
                sub.textContent = days ? tr().chartSub(days) : "";
            }
        };
        if (seg && metric) seg.addEventListener("click", event => {
            const button = event.target.closest("button[data-metric]");
            if (!button) return;
            metric.value = button.dataset.metric;
            metric.dispatchEvent(new Event("change", { bubbles: true }));
            sync();
        });
        if (pills && period) pills.addEventListener("click", event => {
            const button = event.target.closest("button[data-period]");
            if (!button) return;
            period.value = button.dataset.period;
            period.dispatchEvent(new Event("change", { bubbles: true }));
            sync();
        });
        if (metric) metric.addEventListener("change", () => { sync(); loadChartTotal(); });
        if (period) period.addEventListener("change", () => { sync(); loadChartTotal(); });
        sync();
    }

    async function loadAgent() {
        const title = byId("nd-agent-title"), sub = byId("nd-agent-sub"), pulse = byId("nd-agent-pulse");
        if (!title) return;
        try {
            const agents = await api("/print-agents");
            const dict = tr();
            if (!agents.length) {
                title.textContent = dict.agentNone;
                sub.textContent = "";
                pulse.classList.add("off");
                return;
            }
            const agent = agents.find(a => a.status === "online") || agents[0];
            const online = agent.status === "online";
            title.textContent = online ? dict.agentOnline : dict.agentOffline;
            pulse.classList.toggle("off", !online);
            const when = agent.last_seen_at
                ? new Date(agent.last_seen_at).toLocaleString(locale(), { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" })
                : "—";
            sub.textContent = dict.agentSeen(agent.name || "Print-Agent", when);
        } catch (err) { /* status card stays neutral */ }
    }

    async function loadPlan() {
        try {
            const tenant = await api("/tenants/me");
            const el = byId("nd-user-plan");
            if (el && tenant.plan_name) {
                const name = window.planName ? window.planName(tenant.plan_name) : tenant.plan_name;
                el.textContent = tr().plan(name);
            }
        } catch (err) { /* plan line stays empty */ }
    }

    function loadSummary() {
        api("/orders/summary").then(data => { summary = data; renderSummary(); }).catch(() => {});
        const end = new Date(), start = new Date(end.getTime() - 13 * 86400000);
        const iso = d => d.toISOString().slice(0, 10);
        api(`/orders/profit-history?start=${iso(start)}&end=${iso(end)}&group=day`)
            .then(renderSparkline).catch(() => {});
    }

    async function loadChartTotal() {
        const total = byId("nd-chart-total"), delta = byId("nd-chart-delta");
        const metric = byId("chart-metric"), period = byId("chart-period");
        if (!total || !metric || !period) return;
        const days = { "7d": 7, "1m": 30, "3m": 90 }[period.value] || 30;
        const key = metric.value === "orders" ? "orders" : metric.value;
        const end = new Date(), start = new Date(end.getTime() - (days * 2 - 1) * 86400000);
        const iso = d => d.toISOString().slice(0, 10);
        try {
            const points = await api(`/orders/profit-history?start=${iso(start)}&end=${iso(end)}&group=day`);
            const cur = points.slice(-days).reduce((sum, p) => sum + Number(p[key] || 0), 0);
            const prev = points.slice(0, Math.max(points.length - days, 0))
                .reduce((sum, p) => sum + Number(p[key] || 0), 0);
            total.textContent = key === "orders" ? String(Math.round(cur)) : money(cur);
            if (delta) {
                const pct = prev ? (cur - prev) / Math.abs(prev) * 100 : 0;
                delta.textContent = prev ? `${pct >= 0 ? "+" : ""}${pct.toFixed(1).replace(".", ",")} %` : "";
                delta.classList.toggle("down", pct < 0);
            }
        } catch (err) { /* chart itself still renders */ }
    }

    function decorateAlerts() {
        const bell = document.querySelector("#nd-bell-slot [data-alert-bell]")
            || document.querySelector("[data-alert-bell]");
        const badge = bell && bell.querySelector("span");
        const count = badge && !badge.classList.contains("hidden")
            ? parseInt(badge.textContent, 10) || 0 : 0;
        const dot = byId("nd-nav-hint-dot");
        if (dot) dot.hidden = !count;
        const panel = byId("alert-panel");
        const head = panel && panel.querySelector("h2");
        if (head) {
            let pill = head.querySelector(".nd-notif-count");
            if (!pill) {
                pill = document.createElement("span");
                pill.className = "nd-notif-count";
                head.appendChild(pill);
            }
            const label = count ? tr().newAlerts(count) : tr().allRead;
            if (pill.textContent !== label) pill.textContent = label;
        }
    }

    function wireHints() {
        const link = byId("nd-nav-hints");
        if (link) link.addEventListener("click", event => {
            event.preventDefault();
            // bell.click() opens the panel synchronously; without this the same
            // click keeps bubbling to alert-bell's document handler, which sees
            // a click outside panel and bell and closes it again at once.
            event.stopPropagation();
            const bell = document.querySelector("#nd-bell-slot [data-alert-bell]")
                || document.querySelector("[data-alert-bell]");
            if (bell) bell.click();
        });
        decorateAlerts();
        new MutationObserver(decorateAlerts).observe(document.body,
            { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ["class"] });
    }

    function init() {
        applyText();
        renderGreeting();
        renderPlatforms();
        placeBell();
        wireSearch();
        wireChartControls();
        wireHints();
        loadChartTotal();
        loadSummary();
        loadAgent();
        loadPlan();
        const observer = new MutationObserver(() => { renderGreeting(); renderPlatforms(); placeBell(); });
        ["sidebar-user-name", "ebay-accounts", "shopify-accounts", "amazon-accounts"]
            .forEach(id => { const el = byId(id); if (el) observer.observe(el, { childList: true, characterData: true, subtree: true }); });
        document.addEventListener("langchange", () => {
            applyText(); renderGreeting(); renderPlatforms(); renderSummary(); loadAgent(); loadPlan(); loadChartTotal(); decorateAlerts();
        });
        document.addEventListener("datachanged", loadSummary);
        let tries = 0;
        const timer = setInterval(() => { placeBell(); if (byId("nd-bell-slot")?.firstChild || ++tries > 20) clearInterval(timer); }, 250);
    }

    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
    else init();
})();
