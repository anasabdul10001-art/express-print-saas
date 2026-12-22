// Language detection + switching. Loaded after translations.js.
//
// Default is auto-detected from the browser (navigator.language) on first
// visit; a manual choice via the DE/EN switcher overrides that and is
// remembered in localStorage from then on, per device/browser (there's no
// account-level language preference - each browser picks for itself).
(function () {
    const SUPPORTED = ["de", "en"];

    function detectLang() {
        const saved = localStorage.getItem("lang");
        if (saved && SUPPORTED.includes(saved)) return saved;
        const browserLang = (navigator.language || "de").slice(0, 2).toLowerCase();
        return SUPPORTED.includes(browserLang) ? browserLang : "de";
    }

    // Pages whose body exists in German only (data-de-only) stay fully
    // German instead of mixing a translated nav with a German body.
    const deOnly = document.documentElement.hasAttribute("data-de-only");
    let currentLang = deOnly ? "de" : detectLang();

    function t(key) {
        const dict = window.TRANSLATIONS || {};
        const table = dict[currentLang] || dict.de || {};
        return table[key] || key;
    }
    window.t = t;
    window.getLang = function () {
        return currentLang;
    };

    const LOCALES = { de: "de-DE", en: "en-IE" };

    window.formatNumber = function (value) {
        return new Intl.NumberFormat(LOCALES[currentLang]).format(value);
    };
    window.formatMoney = function (amount, currency) {
        try {
            return new Intl.NumberFormat(LOCALES[currentLang], { style: "currency", currency: currency || "EUR" }).format(amount);
        } catch (err) {
            return `${Number(amount).toFixed(2)} ${currency}`;
        }
    };

    // A text with a count: "key.one" / "key.other" by the plural rules of the
    // language, "key.unlimited" when there is no count. {n} is the number.
    window.tn = function (key, count) {
        if (count === null || count === undefined) return t(`${key}.unlimited`);
        const form = new Intl.PluralRules(currentLang).select(Number(count)) === "one" ? "one" : "other";
        return t(`${key}.${form}`).replace("{n}", window.formatNumber(count));
    };

    // Plan names are stored once (admin panel); names without a translation stay as they are.
    window.planName = function (name) {
        const key = `plan.name.${name}`;
        const text = t(key);
        return text === key ? name : text;
    };

    function applyTranslations() {
        // Pages that exist in one language only (data-content-lang) keep that language;
        // the parts around the text (data-ui-lang, the footer) follow the visitor's choice.
        const contentLang = document.documentElement.getAttribute("data-content-lang");
        document.documentElement.lang = contentLang || currentLang;
        document.querySelectorAll("[data-ui-lang]").forEach((el) => {
            el.lang = currentLang;
        });
        document.querySelectorAll("[data-german-only]").forEach((el) => {
            el.hidden = currentLang === "de";
        });

        document.querySelectorAll("[data-i18n]").forEach((el) => {
            // A key missing from the loaded texts keeps the wording written in the page.
            const text = t(el.getAttribute("data-i18n"));
            if (text !== el.getAttribute("data-i18n") || !el.textContent.trim()) el.textContent = text;
        });
        document.querySelectorAll("[data-i18n-html]").forEach((el) => {
            el.innerHTML = t(el.getAttribute("data-i18n-html"));
        });
        document.querySelectorAll("[data-i18n-placeholder]").forEach((el) => {
            el.setAttribute("placeholder", t(el.getAttribute("data-i18n-placeholder")));
        });
        document.querySelectorAll("[data-i18n-content]").forEach((el) => {
            el.setAttribute("content", t(el.getAttribute("data-i18n-content")));
        });
        document.querySelectorAll("[data-lang-btn]").forEach((btn) => {
            if (deOnly) btn.hidden = true;
            const active = btn.getAttribute("data-lang-btn") === currentLang;
            btn.classList.toggle("text-brand-deep", active);
            btn.classList.toggle("text-slate-400", !active);
            btn.setAttribute("aria-pressed", String(active));
        });

        // Lets a page's own script re-render dynamic content (e.g. the
        // pricing cards) in the new language without a full reload.
        document.dispatchEvent(new CustomEvent("langchange"));
    }
    window.applyTranslations = applyTranslations;

    function setLang(lang) {
        if (!SUPPORTED.includes(lang) || lang === currentLang) return;
        currentLang = lang;
        localStorage.setItem("lang", lang);
        applyTranslations();
    }
    window.setLang = setLang;

    function init() {
        applyTranslations();
        document.querySelectorAll("[data-lang-btn]").forEach((btn) => {
            btn.addEventListener("click", () => setLang(btn.getAttribute("data-lang-btn")));
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
