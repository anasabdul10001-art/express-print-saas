// Dashboard design B helpers: greeting, hero mirror of the real summary
// figures, platform chips from the real connection lists, bell placement
// and the search filter. No data of its own — everything shown comes from
// elements the existing dashboard code already fills.
(function () {
    const byId = id => document.getElementById(id);
    const english = () => document.documentElement.lang === "en";

    // Greeting + date. The name mirrors the sidebar profile once it loads.
    function renderGreeting() {
        const el = byId("nd-greeting");
        if (!el) return;
        const hour = new Date().getHours();
        const hello = english()
            ? (hour < 11 ? "Good morning" : hour < 18 ? "Hello" : "Good evening")
            : (hour < 11 ? "Guten Morgen" : hour < 18 ? "Hallo" : "Guten Abend");
        const name = (byId("sidebar-user-name") || {}).textContent?.trim();
        el.textContent = name && name !== "—" ? `${hello}, ${name.split(" ")[0]}` : hello;
        const date = byId("nd-date");
        if (date) date.textContent = new Date().toLocaleDateString(english() ? "en-US" : "de-DE",
            { weekday: "long", day: "numeric", month: "long", year: "numeric" });
    }

    // Hero card mirrors the summary elements (single source: /orders/summary).
    const MIRRORS = [
        ["summary-profit-today", "nd-hero-profit"],
        ["compare-profit-today", "nd-hero-compare"],
        ["summary-orders-today", "nd-hero-orders-today"],
        ["summary-profit-month", "nd-hero-profit-month"],
        ["summary-orders-month", "nd-hero-orders-month"],
    ];
    function mirror() {
        MIRRORS.forEach(([from, to]) => {
            const source = byId(from), target = byId(to);
            if (source && target) target.textContent = source.textContent;
        });
    }

    // Chips follow the real connection lists (accounts rendered by dashboard.html).
    const CHIPS = [["ebay-accounts", "nd-chip-ebay"], ["shopify-accounts", "nd-chip-shopify"], ["amazon-accounts", "nd-chip-amazon"]];
    function renderChips() {
        CHIPS.forEach(([listId, chipId]) => {
            const list = byId(listId), chip = byId(chipId);
            if (!list || !chip) return;
            const count = list.children.length;
            chip.classList.toggle("is-on", count > 0);
            const state = chip.querySelector("small");
            if (state) state.textContent = count > 0
                ? (english() ? "connected" : "verbunden")
                : (english() ? "not connected" : "nicht verbunden");
        });
    }

    // Move the desktop bell (injected by alert-bell.js next to the language
    // switch) into the header; the mobile one stays in the mobile header.
    function placeBell() {
        const slot = byId("nd-bell-slot");
        if (!slot || slot.firstChild) return;
        const bells = document.querySelectorAll("[data-alert-bell]");
        const desktop = [...bells].find(bell => !bell.closest("header"));
        if (desktop) slot.appendChild(desktop);
    }

    // Search filters the already-rendered top products / latest orders.
    function wireSearch() {
        const input = byId("nd-search");
        if (!input) return;
        input.addEventListener("input", () => {
            const query = input.value.trim().toLowerCase();
            ["top-products", "latest-orders"].forEach(id => {
                const box = byId(id);
                if (!box) return;
                box.querySelectorAll("li").forEach(li => {
                    li.style.display = !query || li.textContent.toLowerCase().includes(query) ? "" : "none";
                });
            });
        });
    }

    function init() {
        renderGreeting();
        mirror();
        renderChips();
        placeBell();
        wireSearch();
        const observer = new MutationObserver(() => { renderGreeting(); mirror(); renderChips(); placeBell(); });
        ["sidebar-user-name", "summary-profit-today", "compare-profit-today", "summary-orders-today",
         "summary-profit-month", "summary-orders-month", "ebay-accounts", "shopify-accounts", "amazon-accounts"]
            .forEach(id => { const el = byId(id); if (el) observer.observe(el, { childList: true, characterData: true, subtree: true }); });
        document.addEventListener("langchange", () => { renderGreeting(); renderChips(); });
        // alert-bell.js loads async via layout.js; retry placement briefly.
        let tries = 0;
        const timer = setInterval(() => { placeBell(); if (byId("nd-bell-slot")?.firstChild || ++tries > 20) clearInterval(timer); }, 250);
    }

    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
    else init();
})();
