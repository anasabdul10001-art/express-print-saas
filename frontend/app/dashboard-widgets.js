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
        const done = list.filter(o => !isClosed(o) && isPrinted(o)).length;
        const open = list.length - closed - done;
        const share = done + open ? Math.round(done / (done + open) * 100) : 0;
        const parts = [
            { label: t("dashboard.ringDone"), count: done, stroke: "stroke-emerald-600", dot: "bg-emerald-600" },
            { label: t("dashboard.ringOpen"), count: open, stroke: "stroke-brand", dot: "bg-brand" },
            { label: t("dashboard.ringClosed"), count: closed, stroke: "stroke-slate-300", dot: "bg-slate-300" },
        ];
        let start = 0;
        const gap = parts.filter(p => p.count).length > 1 ? 1 : 0;
        const arcs = parts.filter(p => p.count).map(p => {
            const length = p.count / list.length * 100;
            const arc = `<circle cx="60" cy="60" r="48" pathLength="100" fill="none" stroke-width="13" class="${p.stroke}"
                stroke-dasharray="${Math.max(length - gap, 0.5)} 100" stroke-dashoffset="${-start}"/>`;
            start += length;
            return arc;
        }).join("");
        byId("ship-ring").innerHTML = `
            <div class="relative w-40 h-40 mx-auto">
                <svg viewBox="0 0 120 120" class="w-full h-full -rotate-90" aria-hidden="true">${arcs}</svg>
                <div class="absolute inset-0 flex flex-col items-center justify-center">
                    <span class="text-3xl font-bold tracking-tight">${done + open ? `${share} %` : "—"}</span>
                    <span class="text-xs text-slate-500">${t("dashboard.ringCenter")}</span>
                </div>
            </div>
            <dl class="mt-5 text-sm divide-y divide-slate-100">
                ${parts.map(p => `<div class="flex items-center gap-2 py-2">
                    <span class="w-2.5 h-2.5 rounded-full ${p.dot}" aria-hidden="true"></span>
                    <dt class="text-slate-600">${p.label}</dt><dd class="ml-auto font-bold">${p.count}</dd></div>`).join("")}
            </dl>`;
    }

    const picture = (url) => `
        <span class="flex-shrink-0 w-11 h-11 rounded-lg bg-slate-100 overflow-hidden">
            ${url ? `<img src="${esc(url)}" alt="" loading="lazy" class="w-full h-full object-cover" onerror="this.remove()">` : ""}
        </span>`;

    function renderTop() {
        const products = new Map();
        recent().filter(o => !isClosed(o)).forEach(o => o.items.forEach(item => {
            const key = item.product_id || item.product_title;
            const entry = products.get(key) || { title: item.product_title, image: item.image_url, sold: 0 };
            entry.sold += item.quantity;
            entry.image = entry.image || item.image_url;
            products.set(key, entry);
        }));
        const top = [...products.values()].sort((a, b) => b.sold - a.sold).slice(0, TOP_COUNT);
        byId("top-products").innerHTML = top.length ? `<ul data-numbered="list" style="--number-start:0rem" class="space-y-1">${top.map(p => `
            <li class="flex items-center gap-3 py-2">
                ${picture(p.image)}
                <div class="min-w-0 flex-1">
                    <div class="flex items-baseline justify-between gap-3 text-sm">
                        <span class="line-clamp-2 sm:line-clamp-1 break-words font-semibold" title="${esc(p.title)}">${esc(p.title)}</span>
                        <span class="flex-shrink-0 font-bold">${p.sold} <span class="font-normal text-slate-500">${t("dashboard.pieces")}</span></span>
                    </div>
                    <div class="mt-1.5 h-2 rounded-full bg-slate-100"><div class="h-2 rounded-full bg-brand" style="width:${p.sold / top[0].sold * 100}%"></div></div>
                </div>
            </li>`).join("")}</ul>` : note(t("dashboard.noOrdersPeriod"));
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

    function renderLatest() {
        const source = { ebay: "eBay", shopify: "Shopify", amazon: "Amazon" };
        const latest = orders.slice(0, LATEST_COUNT); // the list comes newest first
        byId("latest-orders").innerHTML = latest.length ? `<ul data-numbered="list" style="--number-start:0rem" class="space-y-1">${latest.map(o => {
            const first = o.items[0];
            const title = first ? first.product_title : o.external_order_ref || "—";
            const more = o.items.length > 1 ? ` +${o.items.length - 1}` : "";
            const when = o.ordered_at ? new Date(o.ordered_at).toLocaleString(locale(), {
                timeZone: "Europe/Berlin", day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) : "";
            const margin = o.total_profit === null ? null : Number(o.total_profit);
            return `
            <li class="flex items-center gap-3 py-2 text-sm">
                ${picture(first && first.image_url)}
                <div class="min-w-0 flex-1">
                    <p class="line-clamp-2 sm:line-clamp-1 break-words font-semibold" title="${esc(title)}">${esc(title)}${more}</p>
                    <p class="text-xs text-slate-500">${[when, source[o.source]].filter(Boolean).join(" · ")}</p>
                </div>
                <div class="flex-shrink-0 text-right">
                    <p class="font-bold ${margin === null ? "text-slate-500" : margin < 0 ? "text-red-600" : "text-emerald-600"}">${margin === null ? "—" : money(margin)}</p>
                    ${badge(o)}
                </div>
            </li>`; }).join("")}</ul>` : note(t("dashboard.noOrders"));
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
