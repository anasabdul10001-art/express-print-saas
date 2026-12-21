// Brand colours live in the prebuilt assets/tailwind.css (no Tailwind CDN:
// the Play CDN generated styles at runtime and broke in Safari). This
// config is kept only as the source record of those colours.
window.tailwind = window.tailwind || {};
tailwind.config = {
    theme: {
        extend: {
            colors: {
                brand: { DEFAULT: "#F48050", hover: "#F6916A", deep: "#A8431F", soft: "#FDEBE2" },
                cream: "#FCF4EC",
                ink: "#1C1413",
                line: "#EFE4D8",
            },
        },
    },
};


// Numbers always in Western digits (0-9), whatever the browser or page language.
// Browser page translation (e.g. Chrome -> Arabic) rewrites digits and Chrome
// draws number/date inputs in the page language's digits. So: every element
// whose text is only a number, price, date or percentage is marked
// translate="no", and number/date inputs get lang="en". Runs on every page and
// on content that is added later (search results, tables).
(function () {
    const NUMERIC = /^[\s\d.,:\/%+\-–—−€$£#()×]*\d[\s\d.,:\/%+\-–—−€$£#()×]*(\s?(EUR|USD|GBP|Stk\.?|pcs|x))?$/;
    const INPUT_TYPES = { number: 1, date: 1, "datetime-local": 1, month: 1, time: 1 };

    function guard(el) {
        if (el.nodeType !== 1) return;
        if (el.tagName === "INPUT") {
            if (INPUT_TYPES[el.type]) el.setAttribute("lang", "en");
            return;
        }
        if (el.children.length === 0) {
            const text = el.textContent.trim();
            if (text && NUMERIC.test(text)) {
                el.setAttribute("translate", "no");
                el.classList.add("notranslate");
            }
        }
    }

    function scan(root) {
        if (!root || root.nodeType !== 1) return;
        guard(root);
        root.querySelectorAll("input, span, td, th, p, div, b, strong, bdi, small, li, a, label, option").forEach(guard);
    }

    function start() {
        scan(document.body);
        new MutationObserver(records => {
            for (const r of records) {
                if (r.type === "characterData") {
                    guard(r.target.parentElement || r.target);
                } else {
                    r.addedNodes.forEach(n => n.nodeType === 1 ? scan(n) : n.parentElement && guard(n.parentElement));
                }
            }
        }).observe(document.body, { childList: true, subtree: true, characterData: true });
    }

    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
    else start();
})();


// "Back to top" button on every page: appears after scrolling down, scrolls smoothly back up.
(function () {
    function mount() {
        if (document.getElementById("nd-to-top")) return;
        const button = document.createElement("button");
        button.id = "nd-to-top";
        button.type = "button";
        const label = () => {
            button.title = window.getLang && getLang() === "en" ? "Back to top" : "Nach oben";
            button.setAttribute("aria-label", button.title);
        };
        label();
        document.addEventListener("langchange", label);
        button.textContent = "\u2191";
        button.style.cssText = "position:fixed;right:18px;bottom:18px;z-index:9999;width:44px;height:44px;border-radius:50%;"
            + "border:0;background:#F48050;color:#fff;font-size:22px;line-height:1;cursor:pointer;display:none;"
            + "box-shadow:0 2px 8px rgba(0,0,0,.3)";
        button.addEventListener("click", () => window.scrollTo({ top: 0, behavior: "smooth" }));
        document.body.appendChild(button);
        const update = () => { button.style.display = window.scrollY > 400 ? "block" : "none"; };
        window.addEventListener("scroll", update, { passive: true });
        update();
    }
    if (document.body) mount(); else document.addEventListener("DOMContentLoaded", mount);
})();
