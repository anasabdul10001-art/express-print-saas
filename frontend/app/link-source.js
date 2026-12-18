// What a product page said about price, variants and shipping, shown next to the form that was filled from
// its link. The supplier's price is only ever offered as the purchase price, never as the selling price.
const LinkSource = (() => {
    const number = (v, digits = 2) => Number(v).toLocaleString("de-DE", { minimumFractionDigits: 2, maximumFractionDigits: digits });
    const money = p => `${number(p.value, 4)} ${p.currency === "EUR" ? "€" : p.currency === "USD" ? "$" : p.currency}`;
    const make = (tag, className, text) => {
        const el = document.createElement(tag);
        if (className) el.className = className;
        if (text) el.textContent = text;
        return el;
    };

    // The share button of an app copies a whole message: take the link out of it.
    const linkIn = text => (String(text).match(/https?:\/\/[^\s<>"']+/) || [""])[0];

    // options: apiUrl, headers(), setPurchase(euros as text), askPrice (only fill it in when the seller says so,
    //   for pages that may be a competitor's offer and not a purchase), setVariant({name: value}, picture),
    //   details (show description and specifics), listingLink (offer the new-listing page)
    function attach(box, options) {
        let ticket = 0;
        function clear() { ticket++; box.innerHTML = ""; }

        function show(source) {
            clear();
            const mine = ticket;
            const panel = make("div", "border border-slate-200 bg-white rounded-lg p-3 space-y-3");
            box.append(panel);

            // ---- price
            const priceLine = make("p", "font-semibold");
            priceLine.setAttribute("aria-live", "polite");
            const priceButton = make("button", "hidden border border-slate-300 font-semibold px-3 py-1.5 rounded", "Als Einkaufspreis übernehmen");
            priceButton.type = "button";
            function suggest(euros) {
                if (!options.askPrice) { options.setPurchase(euros); return ", als Einkaufspreis vorgeschlagen."; }
                priceButton.onclick = () => { options.setPurchase(euros); priceButton.classList.add("hidden"); };
                priceButton.classList.remove("hidden");
                return ".";
            }
            let priceTicket = 0;
            async function usePrice(price) {
                const own = ++priceTicket;
                priceButton.classList.add("hidden");
                const current = () => mine === ticket && own === priceTicket;
                if (!price) { priceLine.textContent = "Auf der Seite steht kein lesbarer Preis: bitte den Einkaufspreis selbst eintragen."; return; }
                if (price.currency === "EUR") {
                    priceLine.textContent = `Preis der Seite: ${money(price)}${suggest(Number(price.value).toFixed(2))}`;
                    return;
                }
                if (!options.askPrice) options.setPurchase("");
                const byHand = `Preis der Seite: ${money(price)}. Bitte den Einkaufspreis in Euro selbst eintragen.`;
                priceLine.textContent = byHand;
                if (price.currency !== "USD") return;
                try {
                    const rate = await UsdConverter.ecbRate(options.apiUrl, options.headers(), UsdConverter.today());
                    if (!current()) return;
                    const euros = (Math.round(price.value / Number(rate.usd_per_eur) * 100 + 1e-9) / 100).toFixed(2);
                    priceLine.textContent = `Preis der Seite: ${money(price)} = ${number(euros)} € (EZB-Kurs vom ${UsdConverter.day(rate.rate_date)})${suggest(euros)} Hast du schon bezahlt, zählt der wirklich bezahlte Euro-Betrag.`;
                } catch (e) { if (current()) priceLine.textContent = byHand; }
            }
            panel.append(priceLine, priceButton);
            usePrice(source.price);

            const tiers = source.price_tiers || [];
            if (tiers.length > 1) {
                const label = make("label", "block", "Preis je nach Bestellmenge ");
                const select = make("select", "mt-1 w-full p-2 border border-slate-300 rounded bg-white");
                tiers.forEach((tier, i) => select.append(new Option(`${tier.max ? `${tier.min} bis ${tier.max}` : `ab ${tier.min}`} Stück: ${money(tier)}`, i)));
                select.onchange = () => usePrice(tiers[Number(select.value)]);
                label.append(select);
                panel.append(label);
            }

            // ---- variants: with their own price and picture (eBay), otherwise the choice is only a help
            const variants = source.variants || [], chosen = { ...(source.chosen || {}) };
            const pick = () => {
                const names = source.options.map(o => o.name).filter(n => chosen[n]);
                const complete = names.length === source.options.length;
                const variant = complete ? variants.find(v => names.every(n => v.values[n] === chosen[n])) : null;
                options.setVariant(Object.fromEntries(names.map(n => [n, chosen[n]])), variant && variant.picture);
                missing.classList.toggle("hidden", !(complete && variants.length && !variant));
                if (variant) usePrice(variant.price);
            };
            const missing = make("p", "hidden text-red-700", "Diese Kombination gibt es in dem Angebot nicht.");
            (source.options || []).forEach(option => {
                const label = make("label", "block", `${option.name} (deine Variante) `);
                const select = make("select", "mt-1 w-full p-2 border border-slate-300 rounded bg-white");
                select.append(new Option("– bitte wählen –", ""));
                option.values.forEach(v => select.append(new Option(v, v)));
                select.value = chosen[option.name] || "";
                select.onchange = () => { chosen[option.name] = select.value; pick(); };
                label.append(select);
                panel.append(label);
            });
            panel.append(missing);
            if (Object.keys(chosen).length) options.setVariant(chosen, null);

            (source.notes || []).forEach(text => panel.append(make("p", "text-slate-600", text)));
            panel.append(make("p", "p-2 rounded bg-amber-50 text-amber-900",
                "Bilder und Texte gehören oft dem Shop oder einem anderen Verkäufer. Verwende sie in deinem Angebot nur mit dessen Erlaubnis, sonst nimm eigene Fotos."));

            // ---- what the form has no field for
            if (options.details && (source.description || (source.specifics || []).length)) {
                const more = make("details", "border border-slate-200 rounded p-2");
                more.append(make("summary", "cursor-pointer font-semibold", "Beschreibung und Merkmale der Seite (wird nicht gespeichert)"));
                const list = make("ul", "mt-2 space-y-1");
                (source.specifics || []).forEach(s => list.append(make("li", "", `${s.name}: ${s.value}`)));
                more.append(list, make("p", "mt-2 whitespace-pre-line text-slate-600", source.description));
                panel.append(more);
            }
            const links = make("p", "flex flex-wrap gap-4");
            if (/^https?:\/\//.test(source.source_url || "")) {
                const open = make("a", "underline", "Seite öffnen");
                open.href = source.source_url;
                open.target = "_blank";
                open.rel = "noopener noreferrer";
                links.append(open);
                if (options.listingLink) {
                    const listing = make("a", "underline", "Daraus ein neues eBay-Angebot vorbereiten");
                    listing.href = `new-listing.html?link=${encodeURIComponent(source.source_url)}`;
                    links.append(listing);
                }
            }
            panel.append(links);
        }
        return { show, clear };
    }

    // For shops that show programs a robot check: the page as the seller's own browser saved it.
    // use(file, button) sends it. Returns { disable(on) }.
    function savedPage(box, use) {
        box.innerHTML = `
            <ol class="list-decimal pl-5 space-y-1 text-slate-600">
                <li>Die Produktseite in deinem Browser öffnen (am Computer).</li>
                <li>Strg+S drücken und die Seite speichern.</li>
                <li>Oben den Link einfügen und hier die gespeicherte Datei (Endung .html) wählen.</li>
            </ol>
            <div class="mt-2 flex flex-wrap items-center gap-2">
                <input type="file" accept=".html,.htm,text/html" aria-label="Gespeicherte Seite" class="text-sm">
                <button type="button" class="bg-brand text-ink font-semibold px-4 py-2 rounded disabled:opacity-50">Seite übernehmen</button>
            </div>
            <p class="hidden mt-2 text-red-700" aria-live="polite"></p>`;
        const input = box.querySelector("input"), button = box.querySelector("button[type=button]:last-of-type"), message = box.querySelector("p");
        const say = text => { message.textContent = text; message.classList.toggle("hidden", !text); };
        button.onclick = () => {
            const file = input.files[0];
            if (!file) { say("Bitte zuerst die gespeicherte Datei wählen."); return; }
            if (file.size > 8 * 1024 * 1024) { say("Die Datei ist größer als 8 MB."); return; }
            say("");
            use(file, button);
        };
        return { disable(on) { button.disabled = on; } };
    }

    return { attach, savedPage, linkIn };
})();
