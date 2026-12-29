// Deutsche Post INTERNETMARKE: Portokasse settings and "buy a stamp" on the orders page.
// Uses the page's API_URL, authHeaders() and logout(). Nothing is shown until the
// server has its API credentials.
const Internetmarke = (() => {
    const TERMS_URL = "https://www.internetmarke.de/agb.html";
    let status = null;
    let purchases = [];
    let plans = {};

    const esc = (value) => String(value ?? "").replace(/[&<>"']/g,
        (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
    const price = (cents) => (cents / 100).toLocaleString("de-DE", { style: "currency", currency: "EUR" });

    const cm = (mm) => (mm / 10).toLocaleString("de-DE");
    const range = (min, max) => (min ? `${cm(min)}–${cm(max)} cm` : `bis ${cm(max)} cm`);

    // Length, width, height and weight, exactly as Deutsche Post's list limits them.
    function limits(p) {
        const parts = [`Länge ${range(p.min_length_mm, p.max_length_mm)}`,
            `Breite ${range(p.min_width_mm, p.max_width_mm)}`, `Höhe ${range(0, p.max_height_mm)}`];
        if (p.max_weight_g) {
            parts.push(p.min_weight_g > 1 ? `Gewicht ${p.min_weight_g}–${p.max_weight_g} g` : `Gewicht bis ${p.max_weight_g} g`);
        }
        return parts.join(" · ");
    }

    function productRow(p, checked) {
        const tags = [p.tracking ? "mit Sendungsnummer/Nachweis laut Liste (T&T)" : "",
            p.contract_required ? "nur mit Vertrag bei der Deutschen Post" : ""].filter(Boolean).join(" · ");
        return `
            <label data-row data-search="${esc(p.name.toLowerCase())}" class="flex gap-2 p-2 border border-slate-300 rounded cursor-pointer">
                <input type="radio" name="im-product" value="${p.code}" class="mt-1" ${checked ? "checked" : ""}>
                <span class="flex-1">
                    <span class="flex justify-between gap-3"><span class="font-semibold">${esc(p.name)}</span><b class="whitespace-nowrap">${price(p.price_cents)}</b></span>
                    <span class="block text-xs text-slate-600">${esc(limits(p))}</span>
                    ${p.note ? `<span class="block text-xs text-slate-500">${esc(p.note)}</span>` : ""}
                    ${tags ? `<span class="block text-xs text-amber-700">${esc(tags)}</span>` : ""}
                </span>
            </label>`;
    }

    async function api(path, options = {}) {
        const response = await fetch(`${API_URL}/internetmarke${path}`, {
            ...options,
            headers: { ...authHeaders(), ...(options.body ? { "Content-Type": "application/json" } : {}) },
        });
        if (response.status === 401) { logout(); throw new Error("Bitte neu anmelden."); }
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            const error = new Error(typeof data.detail === "string" ? data.detail : `Fehler ${response.status}`);
            error.status = response.status;
            throw error;
        }
        return data;
    }

    async function downloadPdf(purchaseId) {
        const response = await fetch(`${API_URL}/internetmarke/purchases/${purchaseId}/label`, { headers: authHeaders() });
        if (!response.ok) throw new Error("Das PDF konnte nicht geladen werden.");
        const link = document.createElement("a");
        link.href = URL.createObjectURL(await response.blob());
        link.download = "internetmarke.pdf";
        link.click();
        URL.revokeObjectURL(link.href);
    }

    // A free sample from Deutsche Post, to try the printer before paying for a stamp.
    async function downloadPreview(formatId) {
        const response = await fetch(`${API_URL}/internetmarke/preview?page_format_id=${formatId}`, { headers: authHeaders() });
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            throw new Error(typeof data.detail === "string" ? data.detail : "Die Vorschau konnte nicht geladen werden.");
        }
        const link = document.createElement("a");
        link.href = URL.createObjectURL(await response.blob());
        link.download = `Vorschau-${formatId}.pdf`;
        link.click();
        URL.revokeObjectURL(link.href);
    }

    // ---- orders page ----

    async function loadOrdersData() {
        try {
            status = await api("/status");
            if (status.configured && status.connected) {
                purchases = await api("/purchases");
                plans = await api("/orders-plan").catch(() => ({}));
            }
        } catch (e) { status = null; }
        return !!(status && status.configured && status.connected);
    }

    // The purchase that matters for an order: one that cost money, or might have.
    const purchaseFor = (orderId) => purchases.find((p) => p.order_id === orderId && p.status !== "FAILED");

    function button(order) {
        if (!status || !status.configured || !status.connected) return "";
        const bought = purchaseFor(order.id);
        const css = "ml-2 bg-white hover:bg-slate-50 border border-slate-300 text-slate-700 text-xs font-semibold py-1 px-3 rounded transition";
        const country = order.recipient_address?.country_code || "";
        const make = (action, id, text) =>
            `<button type="button" class="${css}" data-im="${action}" data-id="${esc(id)}" data-country="${esc(country)}">${text}</button>`;
        if (bought && bought.status === "BOUGHT") {
            const closed = order.status === "canceled" || order.fully_refunded;
            if (bought.has_label && closed && bought.own_address) {
                return make("reprint", bought.id, "Marke erneut drucken")
                    + make("keep", bought.id, "Brief nicht verschickt – Marke aufheben");
            }
            if (bought.has_label) return make("reprint", bought.id, "Marke erneut drucken");
            return bought.can_fetch_label ? make("fetch", bought.id, "Etikett erneut laden (bezahlt)")
                : '<span class="ml-2 text-xs text-slate-500">Briefmarke gekauft (PDF gelöscht)</span>';
        }
        if (bought) {
            return `<span class="ml-2 text-xs font-semibold text-red-700">Kauf unklar – Portokasse prüfen (Nr. ${esc(bought.shop_order_id)})</span>`
                + make("release", bought.id, "Nicht abgebucht");
        }
        const kept = purchases.find((p) => p.spare && p.previous_order_id === order.id);
        if (kept) return '<span class="ml-2 text-xs text-emerald-700">Marke aufgehoben – wird für die nächste passende Bestellung verwendet</span>'
            + make("unkeep", kept.id, "Rückgängig");
        if (order.status === "shipped" || order.status === "canceled" || order.fully_refunded) return "";
        if (plans[order.id]?.waiting_for_balance) {
            // The automatic purchase failed for lack of balance: after the top-up
            // NettoDesk buys and prints by itself - or right now with this button.
            return `<div class="mt-2 flex flex-wrap items-center gap-2 text-xs">
                <span class="font-semibold text-amber-700">Automatischer Kauf wartet${plans[order.id]?.auto_error ? `: ${esc(plans[order.id].auto_error)}` : " – NettoDesk versucht es von selbst weiter."}</span>
                <button type="button" class="bg-slate-900 hover:bg-slate-700 text-white font-semibold py-1 px-3 rounded transition disabled:opacity-50" data-im="balance-retry" data-id="${esc(order.id)}">Jetzt versuchen</button>
            </div>` + choiceBox(order, country);
        }
        const autoError = plans[order.id]?.auto_error
            ? `<div class="mt-2 text-xs font-semibold text-amber-700">Automatisch nicht gekauft: ${esc(plans[order.id].auto_error)}</div>` : "";
        return autoError + choiceBox(order, country);
    }

    // ---- the stamp next to each open order: seen, and changeable, before anything is bought ----

    const productsFor = (country) => {
        const abroad = !!country && country.toUpperCase() !== "DE";
        return (status.products || []).filter((p) => p.international === abroad);
    };
    const findProduct = (country, code) => productsFor(country).find((p) => String(p.code) === String(code));

    function choiceOptions(list, chosen) {
        const option = (p) => `<option value="${p.code}" ${p.code === chosen ? "selected" : ""}>${esc(p.name)} – ${price(p.price_cents)}${p.contract_required ? " (nur mit Vertrag)" : ""}</option>`;
        const group = (label, items) => (items.length ? `<optgroup label="${label}">${items.map(option).join("")}</optgroup>` : "");
        return group("Ohne Sendungsnummer", list.filter((p) => !p.tracking))
            + group("Mit Sendungsnummer (Einschreiben) – die Nummer geht an eBay", list.filter((p) => p.tracking));
    }

    function printSize() {
        const s = status.print_settings || {};
        return s.paper_width_mm ? `Druck: ${s.paper_width_mm} × ${s.paper_height_mm} mm, ${s.zoom_percent} %${s.turn ? ", gedreht" : ""}`
            : "Druck: Datei der Post unverändert";
    }

    // What the seller is about to buy: the reason it was picked, the size and weight it allows, how it is printed.
    function choiceInfo(box) {
        const plan = plans[box.dataset.order] || {};
        const chosen = findProduct(box.dataset.country, box.querySelector("[data-im-choice]").value);
        const lines = [];
        if (!chosen) {
            lines.push(`<span class="text-amber-700">${esc(plan.reason || "Bitte das Porto wählen.")}</span>`);
        } else {
            if (plan.ok && plan.code === chosen.code) lines.push(`<span class="text-emerald-700">${plan.is_default ? "Dein Standard-Porto" : plan.mixed ? "Automatisch für alle Stück der Bestellung (mehrere Produkte – größtes nötiges Porto)" : plan.weight_g ? `Automatisch nach Gewicht gewählt (ca. ${plan.weight_g} g)` : "Automatisch nach Stückzahl gewählt"}</span>`);
            else if (plan.ok) lines.push(`<span class="font-semibold text-amber-700">Von Hand geändert – automatisch wäre: ${esc(plan.name)} (${price(plan.price_cents)})</span>`);
            else lines.push("Von Hand gewählt");
            lines.push(esc(limits(chosen)));
            if (chosen.tracking) lines.push("mit Sendungsnummer");
        }
        lines.push(esc(printSize()));
        return lines.join(" · ");
    }

    function refreshChoice(box) {
        const chosen = findProduct(box.dataset.country, box.querySelector("[data-im-choice]").value);
        const button = box.querySelector('[data-im="print"]');
        button.disabled = !chosen;
        button.textContent = chosen ? `Marke kaufen & drucken (${price(chosen.price_cents)})` : "Erst Porto wählen";
        box.querySelector("[data-im-info]").innerHTML = choiceInfo(box);
    }

    function choiceBox(order, country) {
        const list = productsFor(country);
        if (!list.length) return '<span class="ml-2 text-xs text-amber-700">Zurzeit ist kein Porto-Produkt hinterlegt.</span>';
        const plan = plans[order.id];
        const chosen = plan && plan.ok && list.some((p) => p.code === plan.code) ? plan.code : null;
        const box = document.createElement("div");
        box.innerHTML = `
            <div data-im-box data-order="${esc(order.id)}" data-country="${esc(country)}" class="mt-2 flex flex-wrap items-center gap-2 text-xs">
                <span class="font-semibold text-slate-600">Porto:</span>
                <select data-im-choice aria-label="Porto für diese Bestellung" class="p-1 rounded border border-slate-300 bg-white max-w-full">
                    ${chosen ? "" : '<option value="">Porto wählen …</option>'}${choiceOptions(list, chosen)}
                </select>
                <button type="button" class="bg-slate-900 hover:bg-slate-700 text-white font-semibold py-1 px-3 rounded transition disabled:opacity-50" data-im="print" data-id="${esc(order.id)}" data-country="${esc(country)}"></button>
                <span data-im-info class="basis-full text-slate-500"></span>
            </div>`;
        refreshChoice(box.firstElementChild);
        return box.innerHTML;
    }

    function openBuyDialog(orderId, country, done) {
        const abroad = !!country && country.toUpperCase() !== "DE";
        const products = status.products.filter((p) => p.international === abroad);
        if (!products.length) { showBanner("Zurzeit ist kein Porto-Produkt hinterlegt.", true); return; }
        const dialog = document.createElement("dialog");
        dialog.className = "rounded-xl p-0 w-full max-w-lg shadow-xl";
        dialog.innerHTML = `
            <div class="p-5 space-y-3 text-sm">
                <h3 class="text-lg font-bold">Briefmarke kaufen (INTERNETMARKE)</h3>
                <p class="text-slate-500">Bezahlt wird aus deiner eigenen Portokasse.</p>
                <p class="font-semibold">Porto – ${abroad ? "Ausland" : "Deutschland"} (${products.length} Produkte)</p>
                <input type="search" data-search-box placeholder="Suchen, z. B. Großbrief oder Einschreiben" class="w-full p-2 border border-slate-300 rounded">
                <div class="space-y-2 overflow-y-auto pr-1" style="max-height:40vh" role="radiogroup">
                    ${products.map((p, index) => productRow(p, !abroad && index === 0)).join("")}
                </div>
                ${abroad ? '<p class="text-xs text-amber-700">Waren in Länder außerhalb der EU brauchen zusätzlich eine Zollerklärung. Diese erstellt NettoDesk nicht.</p>' : ""}
                <label class="flex gap-2"><input type="checkbox" data-terms>
                    <span>Ich akzeptiere die <a class="underline" href="${TERMS_URL}" target="_blank" rel="noopener">AGB INTERNETMARKE</a> der Deutschen Post.</span></label>
                <p data-error class="text-red-700" aria-live="polite"></p>
                <div class="flex justify-end gap-2">
                    <button type="button" data-cancel class="border border-slate-300 rounded px-4 py-2">Abbrechen</button>
                    <button type="button" data-confirm class="bg-slate-900 text-white font-semibold rounded px-4 py-2 disabled:opacity-50" disabled></button>
                </div>
            </div>`;
        document.body.appendChild(dialog);
        const terms = dialog.querySelector("[data-terms]");
        const confirmButton = dialog.querySelector("[data-confirm]");
        const radios = [...dialog.querySelectorAll('input[name="im-product"]')];
        const chosen = () => {
            const radio = radios.find((r) => r.checked);
            return radio && products.find((p) => String(p.code) === radio.value);
        };
        const refresh = () => {
            confirmButton.textContent = chosen() ? `Kostenpflichtig kaufen: ${price(chosen().price_cents)}` : "Bitte Porto wählen";
            confirmButton.disabled = !terms.checked || !chosen();
        };
        dialog.querySelector("[data-search-box]").addEventListener("input", (event) => {
            const words = event.target.value.toLowerCase().split(/\s+/).filter(Boolean);
            dialog.querySelectorAll("[data-row]").forEach((row) => {
                row.hidden = !words.every((word) => row.dataset.search.includes(word));
                row.style.display = row.hidden ? "none" : "";
            });
        });
        let busy = false;
        radios.forEach((radio) => radio.addEventListener("change", refresh));
        terms.addEventListener("change", refresh);
        dialog.querySelector("[data-cancel]").addEventListener("click", () => dialog.close());
        dialog.addEventListener("cancel", (event) => { if (busy) event.preventDefault(); });
        dialog.addEventListener("close", () => dialog.remove());
        confirmButton.addEventListener("click", async () => {
            busy = true;
            confirmButton.disabled = true;
            dialog.querySelector("[data-cancel]").disabled = true;
            confirmButton.textContent = "Wird gekauft …";
            try {
                const result = await api(`/orders/${orderId}/buy`, {
                    method: "POST",
                    body: JSON.stringify({ product_code: chosen().code, price_cents: chosen().price_cents, accept_terms: terms.checked }),
                });
                dialog.close();
                showBanner(result.message, !result.has_label);
                if (result.has_label && !result.print_job_id) await downloadPdf(result.id);
            } catch (e) {
                // No second click from this dialog: the page reload shows what really happened.
                dialog.querySelector("[data-error]").textContent = e.message;
                confirmButton.textContent = "Nicht erfolgreich";
                dialog.querySelector("[data-cancel]").disabled = false;
                dialog.querySelector("[data-cancel]").textContent = "Schließen";
                busy = false;
            }
            done();
        });
        refresh();
        dialog.showModal();
    }

    function watchOrders(container, reload) {
        const refresh = async () => { await loadOrdersData(); reload(); };
        container.addEventListener("change", (event) => {
            const box = event.target.closest("[data-im-box]");
            if (box && event.target.matches("[data-im-choice]")) refreshChoice(box);
        });
        container.addEventListener("click", async (event) => {
            const target = event.target.closest("[data-im]");
            if (!target) return;
            const { im, id } = target.dataset;
            try {
                if (im === "balance-retry") {
                    target.disabled = true;
                    target.textContent = "Portokasse wird geprüft …";
                    const result = await api("/balance-retry", { method: "POST" });
                    showBanner(result.message, !!result.error || result.waiting > 0);
                    await refresh();
                    return;
                }
                if (im === "buy") { openBuyDialog(id, target.dataset.country, refresh); return; }
                if (im === "print") {
                    // Exactly the stamp shown next to the order, at the price shown.
                    const box = target.closest("[data-im-box]");
                    const chosen = box && findProduct(box.dataset.country, box.querySelector("[data-im-choice]").value);
                    if (!chosen) { showBanner("Bitte zuerst das Porto wählen.", true); return; }
                    target.disabled = true;
                    target.textContent = "Wird gekauft und gedruckt …";
                    try {
                        const result = await api(`/orders/${id}/print-stamp`, {
                            method: "POST", body: JSON.stringify({ product_code: chosen.code, price_cents: chosen.price_cents }),
                        });
                        showBanner(result.message, !result.has_label);
                        if (result.has_label && !result.print_job_id) await downloadPdf(result.id);
                    } catch (e) {
                        if (e.status === 422) { showBanner(`${e.message} Bitte das Porto selbst wählen.`, true); openBuyDialog(id, target.dataset.country, refresh); }
                        else showBanner(e.message, true);
                    }
                    await refresh();
                    return;
                }
                if (im === "reprint") {
                    const result = await api(`/purchases/${id}/print`, { method: "POST" });
                    showBanner(result.message, false);
                    return;
                }
                if (im === "pdf") { await downloadPdf(id); return; }
                if (im === "keep") {
                    if (!(await askConfirm("Nur wenn dieser Brief NICHT verschickt wurde:\n\nDie Marke wird aufgehoben und bei der nächsten Bestellung mit dem gleichen Porto verwendet – dann wird nichts neu gekauft und NettoDesk druckt sie mit der neuen Adresse.\n\nDas alte Etikett bitte wegwerfen: Eine Marke darf nur einmal verwendet werden."))) return;
                    await api(`/purchases/${id}/keep`, { method: "POST" });
                    showBanner("Marke aufgehoben. Sie wird bei der nächsten passenden Bestellung verwendet.", false);
                }
                if (im === "unkeep") {
                    await api(`/purchases/${id}/unkeep`, { method: "POST" });
                    showBanner("Die Marke gehört wieder zur ursprünglichen Bestellung.", false);
                }
                if (im === "fetch") {
                    const result = await api(`/purchases/${id}/fetch-label`, { method: "POST" });
                    showBanner(result.message, !result.has_label);
                }
                if (im === "release") {
                    if (!(await askConfirm("Hast du in der Portokasse geprüft, dass für diese Nummer NICHTS abgebucht wurde? Sonst bezahlst du doppelt."))) return;
                    await api(`/purchases/${id}/not-charged`, { method: "POST" });
                }
                await refresh();
            } catch (e) { showBanner(e.message, true); }
        });
    }

    // ---- settings page: three steps ----

    const APPROVAL_URL = "https://portokasse.deutschepost.de/portokasse/#!/data/business-apps";
    // Matched by the name in Deutsche Post's list. None of them is 100 x 150 mm.
    const FORMAT_CHOICES = [
        { match: /Endlos-Etikett 102\s?mm/i, title: "Etikettendrucker, ca. 10 cm breit", hint: "Für 4×6-Drucker (Empfehlung)" },
        { match: /DK-11202/i, title: "Kleine Etiketten 62 × 100 mm", hint: "Zum Beispiel Brother" },
        { match: /^DIN A4 Normalpapier$/i, title: "Normaler Drucker", hint: "A4-Papier" },
    ];

    const primary = "bg-slate-900 text-white font-semibold rounded px-4 py-2 disabled:opacity-50";
    const secondary = "border border-slate-300 rounded px-4 py-2 disabled:opacity-50";

    function stepHeader(number, title, state) {
        const badge = state === "done" ? "bg-green-600 text-white"
            : state === "active" ? "bg-slate-900 text-white" : "bg-slate-200 text-slate-500";
        return `<div class="flex items-center gap-3">
            <span class="flex h-7 w-7 shrink-0 items-center justify-center rounded-full font-bold ${badge}">${state === "done" ? "✓" : number}</span>
            <h4 class="font-semibold ${state === "todo" ? "text-slate-400" : ""}">${title}</h4></div>`;
    }

    // ---- paper and size, with a live picture ----

    const PAPER_SIZES = [[100, 150, "100 × 150 mm (4×6 Zoll)"], [105, 148, "105 × 148 mm (A6)"], [62, 100, "62 × 100 mm"]];

    function mountPrintSettings(panel) {
        const stored = status.print_settings || {};
        const width = stored.paper_width_mm || 100;
        const height = stored.paper_height_mm || 150;
        const known = PAPER_SIZES.some(([w, h]) => w === width && h === height);
        const field = "p-2 border border-slate-300 rounded";
        panel.innerHTML = `
            <p class="font-semibold">Druck anpassen</p>
            <p class="text-slate-500">${stored.paper_width_mm ? `Gespeichert: ${width} × ${height} mm, ${stored.zoom_percent} %`
                : "Noch nichts gespeichert: Die Datei der Post wird unverändert gedruckt."}</p>
            <div class="grid md:grid-cols-2 gap-4">
                <div class="space-y-3">
                    <label class="block">Papier im Drucker
                        <select data-paper class="mt-1 w-full ${field}">${PAPER_SIZES.map(([w, h, name]) =>
                            `<option value="${w}x${h}" ${w === width && h === height ? "selected" : ""}>${name}</option>`).join("")}
                            <option value="custom" ${known ? "" : "selected"}>Eigene Größe …</option></select></label>
                    <div data-custom class="flex gap-2 ${known ? "hidden" : ""}">
                        <label>Breite (mm)<input data-width type="number" min="40" max="210" value="${width}" class="block w-28 ${field}"></label>
                        <label>Höhe (mm)<input data-height type="number" min="30" max="300" value="${height}" class="block w-28 ${field}"></label>
                    </div>
                    <label class="block">Größe: <b data-zoom-label translate="no"></b>
                        <input data-zoom type="range" min="100" max="200" step="5" value="${stored.zoom_percent || 100}" class="w-full"></label>
                    <label class="flex gap-2"><input data-turn type="checkbox" ${stored.turn ? "checked" : ""}> Um 90° drehen</label>
                    <p data-warning class="hidden rounded border border-amber-300 bg-amber-50 p-2">Die Deutsche Post empfiehlt den Druck in
                        tatsächlicher Größe (100 %). Vergrößert drucken auf eigenes Risiko.</p>
                    <div class="flex flex-wrap items-center gap-3">
                        <button type="button" data-save class="${primary}">Speichern</button>
                        <button type="button" data-reset class="underline text-slate-600">Unverändert drucken</button>
                    </div>
                </div>
                <div class="space-y-2">
                    <div class="flex justify-center rounded bg-slate-100 p-3">
                        <img data-image alt="Vorschau des Etiketts" class="hidden max-h-96 max-w-full border border-slate-400 bg-white shadow"></div>
                    <p data-info class="text-slate-500" aria-live="polite">Vorschau wird geladen …</p>
                </div>
            </div>`;
        const q = (name) => panel.querySelector(`[data-${name}]`);
        let timer = null;
        let latest = 0;

        const values = () => {
            const custom = q("paper").value === "custom";
            const [w, h] = custom ? [Number(q("width").value), Number(q("height").value)]
                : q("paper").value.split("x").map(Number);
            return { paper_width_mm: w, paper_height_mm: h, zoom_percent: Number(q("zoom").value), turn: q("turn").checked };
        };

        async function draw() {
            const mine = ++latest;
            try {
                const data = await api(`/print-preview?${new URLSearchParams(values())}`);
                if (mine !== latest) return; // an older answer arrived late
                q("image").src = `data:image/png;base64,${data.image}`;
                q("image").classList.remove("hidden");
                const reduced = data.applied_percent < values().zoom_percent
                    ? `Passt nicht größer auf das Papier: ${data.applied_percent} %. ` : "";
                q("info").textContent = status.own_address
                    ? `${reduced}Die Testseite zeigt das Porto-Zeichen mit einer Beispiel-Adresse, so wie NettoDesk sie daneben druckt.`
                    : `${reduced}Die Testseite zeigt nur das Porto-Zeichen. Auf dem echten Etikett kommen die Adressen dazu; reicht der Platz nicht, wird automatisch verkleinert.`;
            } catch (e) {
                if (mine === latest) q("info").textContent = e.message;
            }
        }

        function changed() {
            q("custom").classList.toggle("hidden", q("paper").value !== "custom");
            q("zoom-label").textContent = `${q("zoom").value} %`;
            q("warning").classList.toggle("hidden", Number(q("zoom").value) <= 100);
            clearTimeout(timer);
            timer = setTimeout(draw, 350);
        }

        async function save(settings) {
            try {
                status.print_settings = await api("/print-settings", { method: "PUT", body: JSON.stringify(settings) });
                mountPrintSettings(panel);
                showToast("Gespeichert.", false);
            } catch (e) { report(q("info"), e.message, true); }
        }

        ["paper", "width", "height", "zoom", "turn"].forEach((name) => q(name).addEventListener("input", changed));
        q("save").addEventListener("click", () => save(values()));
        q("reset").addEventListener("click", () => save({ paper_width_mm: null, paper_height_mm: null }));
        changed();
    }

    async function mountSettings(box) {
        try { status = await api("/status"); } catch (e) { return; }
        if (!status.configured) return;
        box.classList.remove("hidden");
        const input = (name, label, value = "", type = "text", max = 50) => `
            <label class="block">${label}
                <input name="${name}" type="${type}" maxlength="${max}" value="${esc(value)}" required autocomplete="${type === "password" ? "new-password" : "off"}"
                       class="mt-1 w-full p-2 border border-slate-300 rounded"></label>`;
        const sender = status.sender || {};
        const connected = status.connected;
        const saved = connected && status.page_format_id !== null;
        box.innerHTML = `
            <h3 class="text-lg font-bold">Deutsche Post – Briefmarken (INTERNETMARKE)</h3>
            <p class="text-slate-500">${saved ? "Fertig: Du kannst bei deinen Bestellungen Briefmarken kaufen."
                : "In drei Schritten kaufst du Briefmarken direkt bei deinen Bestellungen. Das Porto zahlst du aus deiner eigenen Portokasse."}</p>

            <div class="space-y-3">
                ${stepHeader(1, "Portokasse anmelden", connected ? "done" : "active")}
                ${connected ? '<button type="button" data-edit class="underline text-slate-600">Zugangsdaten oder Absender ändern</button>'
                    : '<p class="text-slate-500">Noch keine Portokasse? <a class="underline" href="https://portokasse.deutschepost.de/portokasse/#!/register" target="_blank" rel="noopener">Hier kostenlos anlegen</a>.</p>'}
                <form class="space-y-3 ${connected ? "hidden" : ""}" data-connect>
                    <div class="grid sm:grid-cols-2 gap-3">
                        ${input("username", "E-Mail der Portokasse", "", "email", 100)}
                        ${input("password", "Passwort der Portokasse", "", "password", 22)}
                        ${input("sender_name", "Absender: Name / Firma", sender.name)}
                        ${input("sender_street", "Straße und Hausnummer", sender.street)}
                        ${input("sender_zip", "PLZ", sender.zip, "text", 10)}
                        ${input("sender_city", "Ort", sender.city, "text", 35)}
                    </div>
                    <label class="flex gap-2"><input type="checkbox" name="accept_terms" required>
                        <span>Ich akzeptiere die <a class="underline" href="${TERMS_URL}" target="_blank" rel="noopener">AGB INTERNETMARKE</a> der Deutschen Post.</span></label>
                    <button class="${primary}">Weiter</button>
                </form>
            </div>

            <div class="space-y-3">
                <div data-step2>${stepHeader(2, "NettoDesk in der Portokasse erlauben", connected ? "done" : "todo")}</div>
                <div data-approval class="hidden rounded-lg border border-amber-300 bg-amber-50 p-4 space-y-3">
                    <p class="font-semibold">Fast geschafft: Deine Erlaubnis fehlt noch.</p>
                    <ol class="list-decimal pl-5 space-y-1">
                        <li>Öffne die Portokasse mit dem Knopf unten und melde dich an. Kommt ein Code per E-Mail, nimm den aus der <b>neuesten</b> Nachricht.</li>
                        <li>Gehe zu <b>Meine Daten → Geschäftsanwendungen</b> und klicke auf <b>Bearbeiten</b>.</li>
                        <li>Wähle bei <b>nettodesk</b> den Status <b>Freigegeben</b> und klicke auf <b>Änderungen übernehmen</b>.</li>
                        <li>Komm hierher zurück und klicke auf <b>Erneut prüfen</b>.</li>
                    </ol>
                    <div class="flex flex-wrap gap-2">
                        <a class="${primary} inline-block" href="${APPROVAL_URL}" target="_blank" rel="noopener">Portokasse öffnen</a>
                        <button type="button" data-retry class="${secondary} bg-white">Erneut prüfen</button>
                    </div>
                    <p class="text-slate-600">Schon freigegeben und es klappt trotzdem nicht? Dann prüfe E-Mail und Passwort oben. Probiere nicht oft hintereinander.</p>
                </div>
            </div>

            <div class="space-y-3">
                ${stepHeader(3, "Drucker wählen", saved ? "done" : connected ? "active" : "todo")}
                ${saved ? `<div class="flex flex-wrap items-center gap-3">
                    <button type="button" data-preview="${status.page_format_id}" class="${secondary}">Kostenlose Testseite laden</button>
                    <button type="button" data-load-formats class="underline text-slate-600">Druckformat ändern</button></div>` : ""}
                <div data-choices class="space-y-2"></div>
                ${saved ? '<div data-print class="rounded-lg border border-slate-200 p-4 space-y-3"></div>' : ""}
                ${saved ? '<div data-mode class="rounded-lg border border-slate-200 p-4 space-y-2"></div>' : ""}
            </div>

            <p data-result aria-live="polite" class="font-semibold"></p>
            ${connected ? '<button type="button" data-disconnect class="block text-red-700 underline">Portokasse trennen</button>' : ""}`;

        const result = box.querySelector("[data-result]");
        const form = box.querySelector("[data-connect]");
        const approval = box.querySelector("[data-approval]");
        const retry = box.querySelector("[data-retry]");
        const choices = box.querySelector("[data-choices]");

        form.addEventListener("submit", async (event) => {
            event.preventDefault();
            const body = Object.fromEntries(new FormData(form));
            body.accept_terms = form.accept_terms.checked;
            const submit = form.querySelector("button");
            submit.disabled = retry.disabled = true;
            result.textContent = "Wird geprüft …";
            try {
                await api("/connect", { method: "POST", body: JSON.stringify(body) });
                form.password.value = "";
                await mountSettings(box);
            } catch (e) {
                submit.disabled = retry.disabled = false;
                // 409: Deutsche Post refused the login, usually because the approval is still missing.
                if (e.status === 409) {
                    box.querySelector("[data-step2]").innerHTML = stepHeader(2, "NettoDesk in der Portokasse erlauben", "active");
                    approval.classList.remove("hidden");
                    result.textContent = "Noch nicht verbunden.";
                }
                else result.textContent = e.message;
            }
        });
        // requestSubmit runs the required-field checks first.
        retry.addEventListener("click", () => form.requestSubmit());
        box.querySelector("[data-edit]")?.addEventListener("click", () => form.classList.toggle("hidden"));

        async function save(id) {
            try {
                await api("/page-format", { method: "PUT", body: JSON.stringify({ page_format_id: id }) });
                await mountSettings(box);
                report(box.querySelector("[data-result]"), "Gespeichert. Prüfe den ersten Ausdruck, ob alles vollständig ist.", false);
            } catch (e) { report(result, e.message, true); }
        }

        async function showFormats() {
            choices.textContent = "Formate werden geladen …";
            try {
                const { formats } = await api("/page-formats");
                const cards = FORMAT_CHOICES.map((choice, index) => {
                    const format = formats.find((f) => choice.match.test(f.name));
                    if (!format) return "";
                    const mark = format.id === status.page_format_id ? "border-green-600 bg-green-50"
                        : index === 0 ? "border-slate-900" : "border-slate-300";
                    return `<div><button type="button" data-format-id="${format.id}" class="block w-full text-left border-2 rounded-lg p-3 ${mark}">
                        <span class="block font-semibold">${choice.title}</span>
                        <span class="block text-slate-500">${choice.hint} · ${esc(format.name)}</span></button>
                        <button type="button" data-preview="${format.id}" class="mt-1 underline text-slate-600">Kostenlose Testseite für dieses Format</button></div>`;
                }).join("");
                choices.innerHTML = `${cards}
                    <details><summary class="cursor-pointer underline text-slate-600">Anderes Format</summary>
                        <select class="mt-2 w-full p-2 border border-slate-300 rounded"><option value="">Bitte wählen …</option>${formats.map((f) =>
                            `<option value="${f.id}" ${f.id === status.page_format_id ? "selected" : ""}>${esc(f.name)}</option>`).join("")}</select></details>`;
                choices.querySelectorAll("[data-format-id]").forEach((b) =>
                    b.addEventListener("click", () => save(Number(b.dataset.formatId))));
                choices.querySelector("select").addEventListener("change", (event) => {
                    if (event.target.value) save(Number(event.target.value));
                });
            } catch (e) {
                choices.innerHTML = `<p>${esc(e.message)}</p><button type="button" class="${secondary}">Nochmal laden</button>`;
                choices.querySelector("button").addEventListener("click", showFormats);
            }
        }

        // One listener for the whole box, also for buttons that are drawn later.
        box.onclick = async (event) => {
            const button = event.target.closest("[data-preview]");
            if (!button) return;
            button.disabled = true;
            result.textContent = "Testseite wird erstellt …";
            try {
                await downloadPreview(button.dataset.preview);
                result.textContent = "Testseite heruntergeladen. Sie ist kein Porto: nicht auf einen Brief kleben.";
            } catch (e) { result.textContent = e.message; }
            button.disabled = false;
        };
        box.querySelector("[data-load-formats]")?.addEventListener("click", showFormats);
        box.querySelector("[data-disconnect]")?.addEventListener("click", async () => {
            if (!(await askConfirm("Verbindung zur Portokasse trennen?"))) return;
            try { await api("/disconnect", { method: "POST" }); await mountSettings(box); }
            catch (e) { result.textContent = e.message; }
        });
        if (connected && !saved) await showFormats();
        if (saved) { mountPrintSettings(box.querySelector("[data-print]")); mountPrintMode(box.querySelector("[data-mode]")); }
    }

    // ---- per product: which stamp for how many pieces ----

    // The editor itself, used in the product form and in the envelope dialog of the product list.
    // inForm: the piece weight comes from the form's own "Gewicht (kg)" field, so it is not asked twice.
    // Returns { save(pieceWeightG) } or null when the Portokasse is not connected yet.
    async function mountTiers(box, productId, { inForm = false } = {}) {
        box.innerHTML = '<p class="text-sm text-slate-500">Porto wird geladen…</p>';
        let info, saved = { tiers: [] }, weight = {};
        try {
            info = await api("/status");
            if (productId) {
                saved = await api(`/products/${productId}/tiers`);
                weight = await api(`/products/${productId}/postage-weight`);
            }
        } catch (e) { box.innerHTML = `<p class="text-sm text-red-700">${esc(e.message)}</p>`; return null; }
        if (!info.configured || !info.connected) {
            box.innerHTML = '<p class="text-sm text-slate-500">Porto nach Stückzahl: zuerst in den Einstellungen die Portokasse verbinden.</p>';
            return null;
        }
        const home = info.products.filter((p) => !p.international);
        const abroad = info.products.filter((p) => p.international);
        const option = (p, chosen) => `<option value="${p.code}" data-cents="${p.price_cents}" ${p.code === chosen ? "selected" : ""}>${esc(p.name)} - ${price(p.price_cents)}</option>`;
        // Stamps with a real tracking number (Einschreiben) are listed apart, so they are easy to pick.
        const options = (list, chosen, empty) => (empty ? `<option value="">${empty}</option>` : "")
            + `<optgroup label="Ohne Sendungsnummer">${list.filter((p) => !p.tracking).map((p) => option(p, chosen)).join("")}</optgroup>`
            + `<optgroup label="Mit Sendungsnummer (Einschreiben) - die Nummer geht an eBay">${list.filter((p) => p.tracking).map((p) => option(p, chosen)).join("")}</optgroup>`;
        const field = "w-full p-1 border border-slate-300 rounded text-sm";
        const row = (tier) => `
            <div data-tier class="grid gap-2 p-2 border border-slate-300 rounded items-end" style="grid-template-columns: 6rem 7rem 1fr 1fr 2rem">
                <label class="text-xs text-slate-600">ab Stück<input type="number" min="1" step="1" data-qty value="${tier.min_quantity}" class="${field}"></label>
                <span class="text-xs text-slate-600">gilt für<b data-span class="block text-sm text-slate-900 py-1"></b></span>
                <label class="text-xs text-slate-600">Porto Deutschland<select data-home class="${field}">${options(home, tier.product_code, tier.product_code ? "" : "– Porto wählen –")}</select></label>
                <label class="text-xs text-slate-600">Porto Ausland<select data-abroad class="${field}">${options(abroad, tier.intl_product_code, "kein Ausland")}</select></label>
                <button type="button" data-remove class="text-red-700 pb-1" title="Stufe löschen">✕</button>
            </div>`;
        box.innerHTML = `
            <div class="space-y-3 text-sm">
                <div class="p-3 border border-slate-300 rounded space-y-2">
                    <p class="font-semibold">Automatisch nach Gewicht</p>
                    <p class="text-slate-500">${inForm ? "Gewicht (kg) oben" : "Gewicht je Stück"} plus Verpackung ergibt das Gesamtgewicht der Bestellung. NettoDesk wählt dann das günstigste Porto, das passt. Das gilt, solange unten keine eigenen Stufen eingetragen sind.</p>
                    <div class="grid gap-2" style="grid-template-columns: 1fr 1fr">
                        ${inForm ? "" : `<label class="text-xs text-slate-600">Gewicht je Stück (g)<input type="number" min="1" data-piece-g value="${weight.piece_weight_g ?? ""}" class="${field}"></label>`}
                        <label class="text-xs text-slate-600">Verpackung je Sendung (g)<input type="number" min="0" data-pack-g value="${weight.packaging_g ?? ""}" class="${field}"></label>
                    </div>
                    <label class="flex gap-2 text-xs text-slate-700"><input type="checkbox" data-tracked ${weight.tracked ? "checked" : ""}> Mit Sendungsnummer (Einschreiben Einwurf). Die echte Nummer geht immer an eBay.</label>
                </div>
                <p class="font-semibold">Oder eigene Stufen nach Stückzahl</p>
                <p class="text-slate-500">Eigene Stufen haben Vorrang vor dem Gewicht. Kommt eine Bestellung, zählt NettoDesk die Stück und nimmt die passende Stufe; Porto und Preis stehen dann in der Bestellung. Über der letzten Stufe gilt die letzte Stufe. Enthält eine Bestellung mehrere Produkte, gilt für alle Stück zusammen das größte nötige Porto. Der Preis kommt immer aus der aktuellen Preisliste der Post.</p>
                <div data-rows class="space-y-2"></div>
                <button type="button" data-add class="${secondary}">+ Stufe hinzufügen</button>
                <p data-error class="text-red-700 font-semibold" aria-live="polite"></p>
            </div>`;
        const rows = box.querySelector("[data-rows]");
        // "gilt für": each tier runs up to the piece before the next one, the last one has no end.
        const relabel = () => {
            const all = [...rows.querySelectorAll("[data-tier]")];
            all.forEach((r, i) => {
                const qty = r.querySelector("[data-qty]");
                if (i === 0) { qty.value = 1; qty.readOnly = true; qty.title = "Die erste Stufe beginnt immer bei 1 Stück."; }
                else { qty.readOnly = false; qty.title = ""; }
                const from = Number(qty.value), next = all[i + 1] ? Number(all[i + 1].querySelector("[data-qty]").value) : null;
                r.querySelector("[data-span]").textContent = next == null ? `ab ${from} Stück`
                    : next - 1 > from ? `${from}–${next - 1} Stück` : next - 1 === from ? `${from} Stück` : "Reihenfolge prüfen";
            });
        };
        const add = (tier) => { rows.insertAdjacentHTML("beforeend", row(tier)); relabel(); };
        saved.tiers.forEach(add);
        // No tiers yet: show the first row at once, with nothing chosen, so the stamp list is visible
        // without hunting for "+ Stufe hinzufügen". Left empty, it saves nothing and the weight rule applies.
        if (!saved.tiers.length) add({ min_quantity: 1, product_code: null, intl_product_code: null });
        box.querySelector("[data-add]").addEventListener("click", () => {
            const last = rows.querySelector("[data-tier]:last-child");
            add({ min_quantity: last ? Number(last.querySelector("[data-qty]").value || 0) + 1 : 1,
                  product_code: Number(last?.querySelector("[data-home]").value) || home[0]?.code,
                  intl_product_code: Number(last?.querySelector("[data-abroad]").value) || null });
        });
        rows.addEventListener("click", (event) => {
            if (event.target.closest("[data-remove]")) { event.target.closest("[data-tier]").remove(); relabel(); }
        });
        rows.addEventListener("input", relabel);
        const error = box.querySelector("[data-error]");
        return {
            // pieceWeightG: from the product form; undefined in the dialog, which has its own field.
            async save(id = productId, pieceWeightG) {
                error.textContent = "";
                const all = [...rows.querySelectorAll("[data-tier]")];
                const empty = all.filter((r) => !r.querySelector("[data-home]").value);
                if (empty.length && all.length > 1) { error.textContent = "Porto: bitte für jede Stufe ein Porto Deutschland wählen."; return false; }
                const tiers = all.filter((r) => r.querySelector("[data-home]").value).map((r) => ({
                    min_quantity: Number(r.querySelector("[data-qty]").value),
                    product_code: Number(r.querySelector("[data-home]").value),
                    intl_product_code: Number(r.querySelector("[data-abroad]").value) || null }))
                    .sort((x, y) => x.min_quantity - y.min_quantity);
                const pack = box.querySelector("[data-pack-g]").value;
                const piece = inForm ? pieceWeightG : Number(box.querySelector("[data-piece-g]").value) || null;
                try {
                    await api(`/products/${id}/postage-weight`, { method: "PUT", body: JSON.stringify({
                        piece_weight_g: piece || null, packaging_g: pack === "" ? null : Number(pack),
                        tracked: box.querySelector("[data-tracked]").checked }) });
                    await api(`/products/${id}/tiers`, { method: "PUT", body: JSON.stringify({ tiers }) });
                    return true;
                } catch (e) { error.textContent = `Porto: ${e.message}`; return false; }
            },
        };
    }

    async function openTiers(productId, title) {
        const dialog = document.createElement("dialog");
        dialog.className = "rounded-xl p-0 w-full max-w-3xl shadow-xl";
        dialog.innerHTML = `
            <div class="p-5 space-y-3 text-sm">
                <h3 class="text-lg font-bold">Porto für dieses Produkt</h3>
                <p class="text-slate-600">${esc(title)}</p>
                <div data-editor></div>
                <div class="flex justify-end gap-2">
                    <button type="button" data-cancel class="${secondary}">Abbrechen</button>
                    <button type="button" data-save class="${primary}">Speichern</button>
                </div>
            </div>`;
        document.body.appendChild(dialog);
        dialog.querySelector("[data-cancel]").addEventListener("click", () => dialog.close());
        dialog.addEventListener("close", () => dialog.remove());
        dialog.showModal();
        const editor = await mountTiers(dialog.querySelector("[data-editor]"), productId);
        const saveButton = dialog.querySelector("[data-save]");
        if (!editor) { saveButton.disabled = true; return; }
        saveButton.addEventListener("click", async () => { if (await editor.save()) dialog.close(); });
    }

    // Shows the result of a save next to the setting and as a message in the window (toast.js).
    function report(out, text, isError) {
        out.textContent = text;
        showToast(text, isError);
    }

    function mountPrintMode(box) {
        const manual = status.print_mode !== "auto";
        box.innerHTML = `
            <p class="font-semibold">Wie soll gedruckt werden?</p>
            <label class="flex gap-2"><input type="radio" name="im-mode" value="manual" ${manual ? "checked" : ""}>
                <span><b>Mit einem Klick:</b> in der Bestellliste auf „Marke kaufen &amp; drucken“ klicken. Gekauft, adressiert und gedruckt wird in einem Schritt.</span></label>
            <label class="flex gap-2"><input type="radio" name="im-mode" value="auto" ${manual ? "" : "checked"}>
                <span><b>Automatisch:</b> sobald eine neue Bestellung eintrifft, wird die Marke gekauft und gedruckt. Bestellungen ohne eingerichtetes Porto, nur mit dem Standard-Porto oder mit mehreren verschiedenen Produkten (Porto ist dort vorausgewählt) bleiben für deinen Klick stehen. Reicht das Guthaben deiner Portokasse einmal nicht, wartet die Bestellung – nach dem Aufladen kauft und druckt NettoDesk die Marke von selbst.</span></label>
            <div data-balance class="p-3 border border-slate-300 rounded space-y-2"></div>
            <label class="flex gap-2"><input type="checkbox" data-own-address ${status.own_address ? "checked" : ""}>
                <span><b>Adresse selbst drucken (Marke ohne Adresse kaufen):</b> NettoDesk kauft die Marke ohne Adresse und druckt Absender und Empfänger daneben. Wird eine Bestellung storniert oder erstattet und der Brief nicht verschickt, kannst du die Marke aufheben – sie wird dann für die nächste Bestellung mit dem gleichen Porto verwendet, statt eine neue zu kaufen. Gilt für Briefe innerhalb Deutschlands ohne Einschreiben; Einschreiben, Ausland und Adressen mit Sonderzeichen druckt weiter die Deutsche Post.</span></label>
            <div data-kept class="hidden p-3 border border-slate-300 rounded space-y-1"></div>
            <label class="flex gap-2"><input type="checkbox" data-send-number ${status.send_stamp_number === false ? "" : "checked"}>
                <span><b>Markennummer an eBay senden:</b> Nach dem Druck wird die Bestellung bei eBay als versendet gemeldet. Mit Haken zeigt eBay die Nummer der Marke als Sendungsnummer (Deutsche Post), ohne Haken wird nur „versendet“ gemeldet.</span></label>
            <div class="p-3 border border-slate-300 rounded space-y-2">
                <p class="font-semibold">Standard-Porto</p>
                <p class="text-slate-500">Wird vorausgewählt, wenn beim Produkt weder eigene Stufen noch ein Gewicht eingetragen sind. Du kannst es bei jeder Bestellung ändern. Im Modus „Automatisch“ wird damit allein nichts gekauft.</p>
                <label class="block text-xs text-slate-600">Deutschland<select data-default-home class="w-full p-1 border border-slate-300 rounded text-sm"><option value="">kein Standard</option>${choiceOptions(status.products.filter((p) => !p.international), status.default_product_code)}</select></label>
                <label class="block text-xs text-slate-600">Ausland<select data-default-abroad class="w-full p-1 border border-slate-300 rounded text-sm"><option value="">kein Standard</option>${choiceOptions(status.products.filter((p) => p.international), status.default_intl_product_code)}</select></label>
            </div>
            <p class="text-slate-500">Das Porto je Produkt stellst du unter Produkte beim Brief-Symbol ein. Bezahlt wird aus deiner Portokasse.</p>
            <p data-mode-result aria-live="polite" class="font-semibold"></p>`;
        const home = box.querySelector("[data-default-home]"), abroad = box.querySelector("[data-default-abroad]");
        [home, abroad].forEach((select) => select.addEventListener("change", async () => {
            const out = box.querySelector("[data-mode-result]");
            try {
                const saved = await api("/default-postage", { method: "PUT", body: JSON.stringify({
                    product_code: Number(home.value) || null, intl_product_code: Number(abroad.value) || null }) });
                Object.assign(status, saved);
                report(out, "Standard-Porto gespeichert.", false);
            } catch (e) { report(out, e.message, true); }
        }));
        box.querySelector("[data-own-address]").addEventListener("change", async (event) => {
            const out = box.querySelector("[data-mode-result]");
            try {
                await api("/own-address", { method: "PUT", body: JSON.stringify({ own_address: event.target.checked }) });
                status.own_address = event.target.checked;
                report(out, event.target.checked ? "Gespeichert: Neue Marken werden ohne Adresse gekauft." : "Gespeichert: Die Deutsche Post druckt die Adresse wieder in die Marke.", false);
            } catch (e) { report(out, e.message, true); event.target.checked = !event.target.checked; }
        });
        showKept(box.querySelector("[data-kept]"));
        box.querySelector("[data-send-number]").addEventListener("change", async (event) => {
            const out = box.querySelector("[data-mode-result]");
            try {
                await api("/send-stamp-number", { method: "PUT", body: JSON.stringify({ send: event.target.checked }) });
                status.send_stamp_number = event.target.checked;
                report(out, "Gespeichert.", false);
            } catch (e) { report(out, e.message, true); event.target.checked = !event.target.checked; }
        });
        box.querySelectorAll("[name=im-mode]").forEach((radio) => radio.addEventListener("change", async () => {
            const out = box.querySelector("[data-mode-result]");
            try {
                await api("/print-mode", { method: "PUT", body: JSON.stringify({ mode: radio.value }) });
                status.print_mode = radio.value;
                report(out, radio.value === "auto" ? "Automatisch gespeichert." : "Klick-Modus gespeichert.", false);
            } catch (e) { report(out, e.message, true); }
        }));
        showBalance(box.querySelector("[data-balance]"));
    }

    // Last known Portokasse balance, stamps waiting for a top-up, and the button
    // that checks at once instead of waiting for the background check.
    function showBalance(panel) {
        const known = status.wallet_cents !== null && status.wallet_cents !== undefined;
        const low = known && status.wallet_cents < (status.low_balance_cents || 500);
        const when = status.wallet_checked_at
            ? new Date(status.wallet_checked_at).toLocaleString("de-DE", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" })
            : null;
        panel.innerHTML = `
            <p class="font-semibold">Portokasse-Guthaben</p>
            <p class="${low ? "font-semibold text-amber-700" : "text-slate-500"}">${known
                ? `Zuletzt bekannt: ${price(status.wallet_cents)}${when ? ` (Stand ${esc(when)})` : ""}${low ? " – bitte bald aufladen." : ""}`
                : "Noch nicht bekannt – wird beim nächsten Kauf oder mit dem Knopf unten geprüft."}</p>
            ${status.waiting_for_balance ? `<p class="font-semibold text-amber-700">${status.waiting_for_balance} Bestellung(en) warten auf den automatischen Kauf. NettoDesk versucht es von selbst weiter und kauft und druckt die Marken, sobald es geht.</p>` : ""}
            <button type="button" data-balance-retry class="${secondary}">Aufgeladen – jetzt versuchen</button>`;
        panel.querySelector("[data-balance-retry]").addEventListener("click", async (event) => {
            const button = event.currentTarget;
            button.disabled = true;
            button.textContent = "Portokasse wird geprüft …";
            try {
                const result = await api("/balance-retry", { method: "POST" });
                status = await api("/status");
                showBalance(panel);
                showToast(result.message, !!result.error || result.waiting > 0);
            } catch (e) {
                showToast(e.message, true);
                button.disabled = false;
                button.textContent = "Aufgeladen – jetzt versuchen";
            }
        });
    }

    // Stamps kept from cancelled orders, waiting for the next order with the same postage.
    async function showKept(panel) {
        let list = [];
        try { list = (await api("/purchases")).filter((p) => p.spare); } catch (e) { return; }
        if (!list.length) { panel.classList.add("hidden"); return; }
        const name = (code) => (status.products.find((p) => p.code === code) || {}).name || `Porto ${code}`;
        const day = (iso) => new Date(`${iso}T12:00:00`).toLocaleDateString("de-DE");
        panel.innerHTML = `<p class="font-semibold">Aufgehobene Marken (${list.length})</p>
            <p class="text-slate-500 text-xs">Werden automatisch für die nächste Bestellung mit genau diesem Porto und Preis verwendet.</p>
            ${list.map((p) => `<div class="flex flex-wrap items-center justify-between gap-2 text-sm">
                <span>${esc(name(p.product_code))} – ${price(p.price_cents)} · gültig bis ${esc(day(p.valid_until))}</span>
                <button type="button" data-unkeep="${esc(p.id)}" class="underline text-slate-600 text-xs">Doch verwendet (rückgängig)</button></div>`).join("")}`;
        panel.classList.remove("hidden");
        panel.querySelectorAll("[data-unkeep]").forEach((button) => button.addEventListener("click", async () => {
            try { await api(`/purchases/${button.dataset.unkeep}/unkeep`, { method: "POST" }); showKept(panel); }
            catch (e) { showBanner(e.message, true); }
        }));
    }

    // True once the Portokasse is connected: then the stamp button does everything and the old label buttons are hidden.
    const isActive = () => !!(status && status.configured && status.connected);

    return { loadOrdersData, button, watchOrders, mountSettings, openTiers, mountTiers, isActive };
})();
