// Dashboard boxes around the sales chart: comparison and small bars in the four figures on
// top, shipping status ring, best selling products and latest orders. Everything is worked
// out from /orders and /orders/profit-history, nothing is estimated.
// Needs API_URL, authHeaders(), logout() (dashboard.html) and t()/getLang() (i18n.js).
(function () {
    const DAYS = 30;        // period of the ring and the best sellers
    const TOP_COUNT = 5;
    const LATEST_COUNT = 5;

    let orders = null;      // null until loaded
    let ordersFailed = false;
    let history = null;     // one point per day, from the first day of last month until today

    const byId = id => document.getElementById(id);
    const esc = value => String(value ?? "").replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
    const locale = () => getLang() === "de" ? "de-DE" : "en-US";
    const money = value => new Intl.NumberFormat(locale(), { style: "currency", currency: "EUR" }).format(value);
    const fill = (key, values) => Object.entries(values).reduce((text, [name, value]) => text.replace(`{${name}}`, value), t(key));

    const pad = n => String(n).padStart(2, "0");
    const iso = d => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
    const berlinDay = date => new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Berlin" }).format(date);
    // "Today" as the server counts it (sales are grouped by the Berlin calendar day).
    const today = () => new Date(berlinDay(new Date()) + "T00:00:00");

    // Same meaning as on the orders page.
    const isPrinted = order => order.status === "printed" || order.status === "shipped";
    const isClosed = order => order.status === "canceled" || order.fully_refunded;

    // ---- The four figures on top ----

    function bars(id, values, future) {
        const max = Math.max(...values.map(Math.abs), 0);
        byId(id).innerHTML = values.map((value, i) => {
            const height = max && value ? Math.max(12, Math.abs(value) / max * 100) : 6;
            const last = i === values.length - 1;
            const strength = !value ? "opacity-25" : last ? "" : "opacity-50";
            return `<span class="flex-1 rounded-sm ${value < 0 ? "bg-red-500" : "bg-current"} ${strength}" style="height:${height}%"></span>`;
        }).join("") + '<span class="flex-1 rounded-sm bg-current opacity-10" style="height:6%"></span>'.repeat(future || 0);
    }

    function renderFigures() {
        if (!history) return;
        const now = today();
        const monthStart = iso(new Date(now.getFullYear(), now.getMonth(), 1));
        const thisMonth = history.filter(p => p.date >= monthStart);
        // Last month only up to the same day, otherwise a running month always looks weak.
        const lastMonth = history.filter(p => p.date < monthStart && Number(p.date.slice(8)) <= now.getDate());
        const week = history.slice(-7);
        const yesterday = history[history.length - 2];
        const daysLeft = new Date(now.getFullYear(), now.getMonth() + 1, 0).getDate() - now.getDate();
        const sum = (points, key) => points.reduce((total, p) => total + Number(p[key]), 0);

        [["orders", "orders", value => value], ["profit", "profit", money]].forEach(([name, key, show]) => {
            bars(`bars-${name}-today`, week.map(p => Number(p[key])));
            bars(`bars-${name}-month`, thisMonth.map(p => Number(p[key])), daysLeft);
            byId(`compare-${name}-today`).textContent = fill("dashboard.yesterday", { value: show(Number(yesterday[key])) });
            byId(`compare-${name}-month`).textContent = fill("dashboard.lastMonthUntil", { day: now.getDate(), value: show(sum(lastMonth, key)) });
        });
    }

    // ---- Boxes made from the orders ----

    const note = text => `<p class="text-sm text-slate-500 py-6 text-center">${text}</p>`;

    function recent() {
        const first = today();
        first.setDate(first.getDate() - DAYS + 1);
        const from = iso(first);
        return orders.filter(o => o.ordered_at && berlinDay(new Date(o.ordered_at)) >= from);
    }

    function renderRing() {
        const list = recent();
        if (!list.length) { byId("ship-ring").innerHTML = note(t("dashboard.noOrdersPeriod")); return; }
        const closed = list.filter(isClosed).length;
        const shipped = list.filter(o => !isClosed(o) && o.status === "shipped").length;
        const printed = list.filter(o => !isClosed(o) && o.status === "printed").length;
        const done = printed + shipped;
        const open = list.length - closed - done;
        const share = done + open ? Math.round(done / (done + open) * 100) : 0;
        const circumference = 326.7;
        byId("ship-ring").innerHTML = `
            <div class="ring-flex">
                <div class="ring-box">
                    <svg width="124" height="124" viewBox="0 0 124 124" aria-hidden="true">
                        <circle cx="62" cy="62" r="52" fill="none" stroke="#FBE3D3" stroke-width="13"/>
                        <circle cx="62" cy="62" r="52" fill="none" stroke="#F48050" stroke-width="13" stroke-linecap="round"
                            stroke-dasharray="${circumference}" stroke-dashoffset="${circumference * (1 - share / 100)}"/>
                    </svg>
                    <div class="ring-center"><span class="rp">${done + open ? `${share} %` : "—"}</span><span class="rl">${t("dashboard.ringCenter")}</span></div>
                </div>
                <div class="legend">
                    <span class="li"><span class="sw" style="background:#F48050"></span>${t("dashboard.ringDone")}<b>${done}</b></span>
                    <span class="li"><span class="sw" style="background:#FBE3D3"></span>${t("dashboard.ringOpen")}<b>${open}</b></span>
                    <span class="li"><span class="sw" style="background:#059669"></span>${t("orders.statusShipped")}<b>${shipped}</b></span>
                </div>
            </div>`;
    }

    const picture = (url) => `
        <span class="flex-shrink-0 w-11 h-11 rounded-lg bg-slate-100 overflow-hidden">
            ${url ? `<img src="${esc(url)}" alt="" loading="lazy" class="w-full h-full object-cover" onerror="this.remove()">` : ""}
        </span>`;

    function renderTop() {
        const source = { ebay: "eBay", shopify: "Shopify", amazon: "Amazon", manual: "Manuell" };
        const products = new Map();
        recent().filter(o => !isClosed(o)).forEach(o => o.items.forEach(item => {
            const key = item.product_id || item.product_title;
            const entry = products.get(key) || { title: item.product_title, sold: 0, gain: 0, known: true, source: o.source };
            entry.sold += item.quantity;
            if (item.profit === null || item.profit === undefined) entry.known = false;
            else entry.gain += Number(item.profit);
            products.set(key, entry);
        }));
        const ranked = [...products.values()].filter(p => p.known).sort((a, b) => b.gain - a.gain);
        let top = ranked.slice(0, TOP_COUNT);
        const worst = ranked[ranked.length - 1];
        if (worst && worst.gain < 0 && !top.includes(worst)) top = [...top.slice(0, TOP_COUNT - 1), worst];
        const maxGain = Math.max(...top.map(p => Math.abs(p.gain)), 0);
        byId("top-products").innerHTML = top.length ? top.map(p => `
            <div class="prow">
                <div><div class="pname" title="${esc(p.title)}">${esc(p.title)}</div>
                    <div class="pmeta"><span class="plat ${esc(p.source || "manual")}">${esc(source[p.source] || p.source || "")}</span>
                    <span class="psold">${p.sold} ${t("dashboard.sold")}</span>
                    ${p.gain < 0 ? `<span class="loss-tag">VERLUST</span>` : ""}</div></div>
                <div class="pgain"><span class="gv ${p.gain < 0 ? "neg" : ""}">${p.gain > 0 ? "+" : ""}${money(p.gain)}</span>
                    <div class="marginbar"><i class="${p.gain < 0 ? "neg" : ""}" style="width:${maxGain ? Math.max(6, Math.abs(p.gain) / maxGain * 100) : 0}%"></i></div></div>
            </div>`).join("") : note(t("dashboard.noOrdersPeriod"));
    }

    function badge(order) {
        const closed = isClosed(order) && !isPrinted(order);
        const look = closed ? "bg-slate-100 text-slate-600" : isPrinted(order) ? "bg-emerald-100 text-emerald-800" : "bg-amber-100 text-amber-800";
        const key = closed && order.status !== "canceled" ? "orders.statusRefunded" : {
            new: "orders.statusNew", ready_to_print: "orders.statusReadyToPrint", printed: "orders.statusPrinted",
            shipped: "orders.statusShipped", canceled: "orders.statusCanceled",
        }[order.status];
        return `<span class="inline-block px-2 py-0.5 rounded text-xs font-semibold whitespace-nowrap ${look}">${key ? t(key) : esc(order.status)}</span>`;
    }

    function ago(isoDate) {
        const minutes = Math.max(0, Math.round((Date.now() - new Date(isoDate)) / 60000));
        const en = getLang() !== "de";
        if (minutes < 1) return en ? "just now" : "gerade eben";
        if (minutes < 60) return en ? `${minutes} min ago` : `vor ${minutes} Min.`;
        const hours = Math.round(minutes / 60);
        if (hours < 24) return en ? `${hours} h ago` : `vor ${hours} Std.`;
        const days = Math.round(hours / 24);
        return en ? `${days} d ago` : `vor ${days} Tg.`;
    }

    function renderLatest() {
        const source = { ebay: "eBay", shopify: "Shopify", amazon: "Amazon", manual: "Manuell" };
        const latest = orders.slice(0, LATEST_COUNT);
        byId("latest-orders").innerHTML = latest.length ? latest.map(o => {
            const first = o.items[0];
            const title = first ? first.product_title : o.external_order_ref || "—";
            const more = o.items.length > 1 ? ` +${o.items.length - 1}` : "";
            const margin = o.total_profit === null ? null : Number(o.total_profit);
            const statusClass = isClosed(o) && !isPrinted(o) ? "canceled" : o.status === "shipped" ? "ship" : isPrinted(o) ? "done" : "open";
            const key = isClosed(o) && o.status !== "canceled" && !isPrinted(o) ? "orders.statusRefunded" : {
                new: "orders.statusNew", ready_to_print: "orders.statusReadyToPrint", printed: "orders.statusPrinted",
                shipped: "orders.statusShipped", canceled: "orders.statusCanceled",
            }[o.status];
            return `
            <div class="orow">
                <div class="oinfo"><div class="oname" title="${esc(title)}">${esc(title)}${more}</div>
                    <div class="ometa"><span class="plat ${esc(o.source || "manual")}">${esc(source[o.source] || o.source || "")}</span>${o.ordered_at ? ago(o.ordered_at) : ""}</div></div>
                <div class="oamt"><div class="av">${o.total_amount === undefined ? "" : money(Number(o.total_amount))}</div>
                    <div class="am" ${margin !== null && margin < 0 ? 'style="color:var(--red)"' : ""}>${margin === null ? "—" : `${margin > 0 ? "+" : ""}${money(margin)}`}</div></div>
                <span class="status ${statusClass}">${key ? t(key) : esc(o.status)}</span>
            </div>`; }).join("") : note(t("dashboard.noOrders"));
    }

    function renderOrders() {
        if (orders) { renderRing(); renderTop(); renderLatest(); return; }
        const text = note(t(ordersFailed ? "dashboard.boxError" : "dashboard.boxLoading"));
        ["ship-ring", "top-products", "latest-orders"].forEach(id => { byId(id).innerHTML = text; });
    }

    async function get(path) {
        const response = await fetch(`${API_URL}${path}`, { headers: authHeaders() });
        if (response.status === 401) { logout(); throw new Error("401"); }
        if (!response.ok) throw new Error(response.status);
        return response.json();
    }

    function load() {
        const now = today();
        const start = iso(new Date(now.getFullYear(), now.getMonth() - 1, 1));
        get(`/orders/profit-history?start=${start}&end=${iso(now)}&group=day`)
            .then(data => { history = data; renderFigures(); })
            .catch(() => {}); // the figures themselves come from /orders/summary
        get("/orders")
            .then(data => { orders = data; ordersFailed = false; })
            .catch(() => { ordersFailed = true; }) // the last list stays, if there is one
            .then(renderOrders);
    }

    document.addEventListener("langchange", () => { renderFigures(); renderOrders(); });
    document.addEventListener("datachanged", load);
    renderOrders();
    load();
})();
