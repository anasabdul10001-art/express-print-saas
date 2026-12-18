// Warns about words in a listing that can bring a brand complaint at eBay. It only warns: the seller decides.
const SensitiveWords = (() => {
    // Fine as "für iPhone" (what the item fits), risky as a name of the item itself.
    const BRANDS = ["iPhone", "iPad", "iPod", "iMac", "AirPods", "AirTag", "MacBook", "MagSafe", "Samsung", "Galaxy", "Huawei", "Xiaomi",
        "Google", "Microsoft", "Sony", "PlayStation", "Xbox", "Nintendo", "JBL", "Bose", "Beats", "Anker", "Ugreen", "Baseus", "Logitech",
        "Dyson", "Bosch", "Makita", "Lego", "Disney", "Nike", "Adidas"];
    const FITS = /(^|[^\p{L}])(für|fuer|for|pour|per|para|voor|do|dla|kompatibel mit|compatible with|compatible avec|compatibile con|compatible con)(?![\p{L}])[^.!?\n]*$/iu;
    const BRAND_LINE = /^\s*(marke|markenname|brand|marque|marca|merk|marka)\s*:\s*(.+?)\s*$/i;
    // "kein Original-Apple-Produkt" and the same in the other listing languages: the harmless way to name Apple
    const DENIAL = /[^.!?\n]*(^|[^\p{L}])(kein|keine|not|pas|non|no|geen|nie)(?![\p{L}])[^.!?\n]*apple[^.!?\n]*/giu;
    const whole = word => new RegExp(`(?<![\\p{L}\\p{N}])${word}(?![\\p{L}\\p{N}])`, "giu");

    // texts: {"Titel": "...", "Beschreibung": "...", "Artikelmerkmale": "Marke: ...\n..."}
    // Returns [{word, places, advice, serious}], the serious ones first.
    function find(texts) {
        const found = [], entries = Object.entries(texts).map(([place, text]) => [place, String(text || "")]);
        const brands = entries.flatMap(([, text]) => text.split("\n")).map(l => (l.match(BRAND_LINE) || [])[2]).filter(Boolean);
        const isBrand = word => brands.some(b => b.toLowerCase() === word.toLowerCase());
        const places = (word, risky = () => true, clean = t => t) => entries.filter(([, text]) => {
            const t = clean(text);
            return [...t.matchAll(whole(word))].some(m => risky(t.slice(0, m.index)));
        }).map(([place]) => place);
        const add = (word, where, advice, serious = false) => { if (where.length) found.push({ word, places: where, advice, serious }); };

        add("Lightning", places("Lightning"), "Geschützter Name von Apple. Besser „8-Pin“ schreiben.", true);
        add("MFi", places("MFi"), "Nur mit einer Lizenz von Apple erlaubt. Ohne Nachweis löschen.", true);
        const denied = entries.filter(([, text]) => text.match(DENIAL)).map(([place]) => place);
        if (isBrand("Apple") && denied.length)
            add("Apple", denied, "Widerspruch: Als Marke steht „Apple“, im Text steht „kein Original-Apple-Produkt“. Ist es ein Original, den Satz löschen. Sonst die Marke auf „Markenlos“ ändern.", true);
        else
            add("Apple", places("Apple", undefined, t => t.replace(DENIAL, "")), "Nur behalten, wenn dein Artikel wirklich von Apple ist. Sonst „für iPhone“ schreiben und als Marke „Markenlos“ eintragen.", isBrand("Apple"));
        BRANDS.forEach(word => add(word, places(word, before => !FITS.test(before)),
            `Markenname ohne „für“ davor. Nur behalten, wenn dein Artikel wirklich von dieser Marke ist. Sonst „für ${word}“ schreiben.`));
        return found.sort((a, b) => b.serious - a.serious);
    }

    // fields: {"Titel": element, ...}. Returns the words found last, for the question before publishing.
    function attach(box, fields) {
        let last = null, found = [];
        function check() {
            const texts = Object.fromEntries(Object.entries(fields).map(([place, el]) => [place, el.value]));
            const now = JSON.stringify(texts);
            if (now === last) return found;
            last = now;
            found = find(texts);
            box.innerHTML = "";
            box.classList.toggle("hidden", !found.length);
            if (!found.length) return found;
            const head = document.createElement("p");
            head.className = "font-semibold";
            head.textContent = "⚠ Bitte diese Wörter prüfen (Markenrecht):";
            const list = document.createElement("ul");
            list.className = "mt-1 space-y-1";
            found.forEach(f => {
                const item = document.createElement("li"), word = document.createElement("b");
                if (f.serious) item.className = "text-red-700";
                word.textContent = `„${f.word}“`;
                item.append(word, ` (${f.places.join(", ")}): ${f.advice}`);
                list.append(item);
            });
            box.append(head, list);
            return found;
        }
        Object.values(fields).forEach(el => el.addEventListener("input", check));
        check();
        return { check, words: () => check().map(f => f.word) };
    }

    return { find, attach };
})();
if (typeof module !== "undefined") module.exports = SensitiveWords;
