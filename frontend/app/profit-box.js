// "What do I earn with one piece?" right inside a product form, before anything is saved or listed.
// The server does the math (/pricing/calculate), so it always matches the price calculator page.
const ProfitBox = (() => {
    const STORE = "profit_box_label_cost"; // postage used last time in this browser
    const DEFAULT_LABEL = "1.10";          // the default of the price calculator page
    const DEFAULT_FEE = "11";
    const eur = v => Number(v).toLocaleString("de-DE", { style: "currency", currency: "EUR" });
    const pct = v => Number(v).toLocaleString("de-DE", { maximumFractionDigits: 2 }) + " %";
    const lastLabel = () => { try { return localStorage.getItem(STORE) || DEFAULT_LABEL; } catch (e) { return DEFAULT_LABEL; } };

    // Shows the result in box. options: apiUrl, headers(), label and shipping (ids of the two amounts that only
    // the calculation needs: postage, shipping paid by the buyer) and read(), the values of the form:
    //   price, purchase, supplier, packaging, fee (empty = automatic), productId (optional),
    //   buyerShipping (only when the form has its own field for it), note (text instead of a result)
    function attach(box, options) {
        box.classList.add("text-sm");
        box.setAttribute("aria-live", "polite");
        const label = document.getElementById(options.label), shippingInput = document.getElementById(options.shipping);
        const fees = {}; // product id -> fee percent known from the product or its sales
        let ticket = 0, timer = null;

        function reset() {
            label.value = lastLabel();
            shippingInput.value = "0";
            update();
        }
        const hint = text => {
            box.innerHTML = `<p class="text-slate-600"></p>`;
            box.firstChild.textContent = text;
        };
        async function feePercent(form) {
            if (form.fee !== "" && form.fee != null) return form.fee;
            if (!form.productId) return DEFAULT_FEE;
            if (!fees[form.productId]) {
                const r = await fetch(`${options.apiUrl}/pricing/fee-info/${encodeURIComponent(form.productId)}`, { headers: options.headers() });
                if (!r.ok) return DEFAULT_FEE;
                const info = await r.json();
                // A value stored on the product was just emptied in the form: the observed one counts then.
                fees[form.productId] = info.source === "product" ? info.observed_percent || DEFAULT_FEE : info.fee_percent;
            }
            return fees[form.productId];
        }

        async function calculate(mine) {
            const form = options.read();
            if (form.note) { hint(form.note); return; }
            const price = Number(form.price || 0);
            if (form.purchase === "" || form.purchase == null || !(price > 0)) {
                hint("Einkaufspreis und Verkaufspreis eintragen: dann steht hier sofort dein Gewinn je Stück.");
                return;
            }
            const shipping = Number((form.buyerShipping === undefined ? shippingInput.value : form.buyerShipping) || 0);
            try {
                const fee = await feePercent(form);
                const r = await fetch(`${options.apiUrl}/pricing/calculate`, {
                    method: "POST",
                    headers: { ...options.headers(), "Content-Type": "application/json" },
                    body: JSON.stringify({
                        purchase_price: form.purchase, supplier_shipping_cost: form.supplier || 0, packaging_cost: form.packaging || 0,
                        label_cost: label.value || 0, fee_percent: fee,
                        check_price: (price + shipping).toFixed(2), // eBay charges its fee on the shipping too
                    }),
                });
                const data = await r.json().catch(() => ({}));
                if (mine !== ticket) return;
                if (!r.ok) { hint(typeof data.detail === "string" ? data.detail : "Bitte die Beträge prüfen (keine negativen Zahlen)."); return; }
                render(data, shipping, fee);
            } catch (e) { if (mine === ticket) hint("Der Gewinn konnte gerade nicht berechnet werden. Bitte gleich noch einmal versuchen."); }
        }

        function render(data, shipping, fee) {
            const sale = data.at_check_price, profit = Number(sale.profit), regular = data.vat_mode === "regular";
            const line = (name, value) => `<div class="flex justify-between gap-4"><span>${name}</span><span class="whitespace-nowrap">${value}</span></div>`;
            const minimum = Math.max(Number(data.break_even_price) - shipping, 0);
            box.innerHTML = `<div class="border rounded-lg p-3 ${profit < 0 ? "border-red-200 bg-red-50" : "border-emerald-200 bg-emerald-50"}">
                <p class="text-2xl font-bold ${profit < 0 ? "text-red-700" : "text-emerald-700"}">${profit < 0 ? "Verlust" : "Reingewinn"} je Stück: ${eur(Math.abs(profit))}</p>
                <p class="text-slate-600 mb-2">Marge ${pct(sale.margin_percent)} · Mindestpreis ohne Verlust: <b>${eur(minimum)}</b></p>
                <div class="text-slate-700 space-y-1 max-w-md">
                    ${line(shipping > 0 ? "Käufer zahlt (Preis + Versand)" : "Verkaufspreis", eur(sale.price))}
                    ${regular ? line("− Umsatzsteuer 19 %", eur(sale.sales_vat)) : ""}
                    ${line(`− eBay-Gebühren (${pct(fee)} + 0,35 €)`, eur(sale.ebay_fees))}
                    ${line(`− Einkauf, Lieferantenversand, Verpackung, Porto${regular ? " (ohne Vorsteuer)" : ""}`, eur(sale.goods_and_label_net))}
                </div>
                <p class="text-xs text-slate-500 mt-2">Für eine Bestellung mit einem Stück, ohne Werbekosten und Einkommensteuer.</p></div>`;
        }

        // Call this whenever a value of the form changed; waits until typing pauses.
        function update() {
            const mine = ++ticket;
            clearTimeout(timer);
            timer = setTimeout(() => calculate(mine), 300);
        }
        [label, shippingInput].forEach(input => input.addEventListener("input", e => {
            e.stopPropagation(); // not part of the surrounding form: nothing to save or to list again
            if (input === label) try { localStorage.setItem(STORE, label.value); } catch (err) { /* storage blocked */ }
            update();
        }));
        reset();
        // setLabel: the postage chosen for this product, when the page knows it
        return { update, reset, setLabel(euros) { label.value = Number(euros).toFixed(2); update(); } };
    }
    return { attach };
})();
