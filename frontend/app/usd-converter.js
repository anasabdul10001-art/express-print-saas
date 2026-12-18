// Dollar prices in euros: with the two amounts the seller knows (invoice total in
// dollars, euros really paid) or with the ECB rate of a chosen day. Only fills the
// euro fields; what is saved is always euros.
(function () {
    const today = () => {
        const d = new Date();
        return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
    };
    const money = v => Number(v).toFixed(2).replace(".", ",");
    const rate = v => Number(v).toFixed(4).replace(".", ",");
    const day = iso => iso.split("-").reverse().join(".");
    const cache = {};

    async function ecbRate(apiUrl, headers, date) {
        if (!date) throw new Error("Bitte das Kaufdatum angeben.");
        if (cache[date]) return cache[date];
        const response = await fetch(`${apiUrl}/purchases/exchange-rate?day=${encodeURIComponent(date)}`, { headers });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Der Kurs ist gerade nicht abrufbar.");
        if (date !== today()) cache[date] = data;  // today's rate may still be published
        return data;
    }

    // options: apiUrl, headers() and the ids of the euro fields: price, shipping (optional)
    function attach(box, options) {
        const name = "usd-method-" + options.price;
        const field = (key, label, type = "number") =>
            `<label class="block">${label} <input data-usd="${key}" type="${type}" ${type === "number" ? 'min="0" step="0.0001"' : ""} class="mt-1 w-full p-2 border border-slate-300 rounded bg-white"></label>`;
        box.innerHTML = `
            <details class="border border-sky-200 bg-sky-50 rounded p-3 text-sm">
                <summary class="cursor-pointer font-semibold">Preis in US-Dollar eingeben</summary>
                <div class="grid gap-3 sm:grid-cols-2 mt-2">
                    ${field("price", "Einkaufspreis je Stück ($)")}
                    ${options.shipping ? field("shipping", "Lieferantenversand je Stück ($, optional)") : ""}
                    <div class="sm:col-span-2 space-y-1">
                        <label class="flex gap-2"><input type="radio" name="${name}" value="paid" checked> <span>Mit dem wirklich bezahlten Euro-Betrag (Kontoauszug oder Rechnung)</span></label>
                        <label class="flex gap-2"><input type="radio" name="${name}" value="ecb"> <span>Mit dem Kurs der Europäischen Zentralbank an einem Tag</span></label>
                    </div>
                    <div data-usd="paid-row" class="sm:col-span-2 grid gap-3 sm:grid-cols-2">
                        ${field("total", "Ganze Rechnung in Dollar ($)")}
                        ${field("paid", "Dafür bezahlt in Euro (€)")}
                    </div>
                    <div data-usd="ecb-row" class="sm:col-span-2 hidden">${field("date", "Kaufdatum (nicht der Tag, an dem die Ware ankommt)", "date")}</div>
                    <div class="sm:col-span-2"><button type="button" data-usd="apply" class="bg-slate-900 text-white font-semibold px-4 py-2 rounded">In Euro übernehmen</button></div>
                    <p data-usd="result" class="sm:col-span-2 font-semibold" aria-live="polite"></p>
                </div>
            </details>`;
        const el = key => box.querySelector(`[data-usd="${key}"]`);
        const method = () => box.querySelector(`input[name="${name}"]:checked`).value;
        const say = (text, isError) => { el("result").textContent = text; el("result").classList.toggle("text-red-700", !!isError); };
        let ticket = 0;
        const showMethod = () => {
            el("paid-row").classList.toggle("hidden", method() !== "paid");
            el("ecb-row").classList.toggle("hidden", method() !== "ecb");
        };
        // Enter inside the box must not submit the surrounding form.
        box.addEventListener("keydown", e => { if (e.key === "Enter" && e.target.tagName === "INPUT") e.preventDefault(); });
        box.addEventListener("input", () => { ticket++; say(""); });
        box.addEventListener("change", showMethod);

        el("apply").onclick = async () => {
            const mine = ++ticket;
            const price = Number(el("price").value);
            const shipping = options.shipping && el("shipping").value !== "" ? Number(el("shipping").value) : null;
            if (!(price > 0)) { say("Bitte den Preis je Stück in Dollar eingeben.", true); return; }
            let perEuro, source;
            try {
                if (method() === "paid") {
                    const total = Number(el("total").value), paid = Number(el("paid").value);
                    if (!(total > 0) || !(paid > 0)) throw new Error("Bitte beide Beträge eingeben: die Rechnung in Dollar und was du dafür in Euro bezahlt hast.");
                    perEuro = total / paid;
                    if (perEuro < 0.7 || perEuro > 1.8) throw new Error("Die beiden Beträge passen nicht zusammen. Bitte prüfen.");
                    source = "aus dem bezahlten Euro-Betrag";
                } else {
                    const found = await ecbRate(options.apiUrl, options.headers(), el("date").value);
                    if (mine !== ticket) return;
                    perEuro = Number(found.usd_per_eur);
                    source = `EZB-Kurs vom ${day(found.rate_date)}`;
                }
            } catch (e) { if (mine === ticket) say(e.message, true); return; }
            const inEuro = usd => (Math.round(usd / perEuro * 100 + 1e-9) / 100).toFixed(2);
            // Filled like typed, so the page can react (the profit calculator does).
            const fill = (id, value) => {
                document.getElementById(id).value = value;
                document.getElementById(id).dispatchEvent(new Event("input", { bubbles: true }));
            };
            fill(options.price, inEuro(price));
            let text = `${money(price)} $ = ${money(inEuro(price))} €`;
            if (shipping !== null) {
                fill(options.shipping, inEuro(shipping));
                text += ` · Versand ${money(shipping)} $ = ${money(inEuro(shipping))} €`;
            }
            say(`${text} (1 € = ${rate(perEuro)} $, ${source}). Zum Speichern noch „Speichern“ drücken.`);
        };

        return {
            reset() {
                ticket++;
                box.querySelectorAll("input:not([type=radio])").forEach(i => i.value = "");
                box.querySelector(`input[name="${name}"][value="paid"]`).checked = true;
                el("date").value = el("date").max = today();
                box.querySelector("details").open = false;
                showMethod();
                say("");
            },
        };
    }

    window.UsdConverter = { attach, ecbRate, today, money, rate, day };
})();
