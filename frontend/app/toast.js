// Included at the end of every page under app/. Shows the result of a save (or any other
// action) as a box in the middle of the bottom edge of the window, so it is seen wherever
// the page is scrolled to. Success goes away by itself; an error stays longer and can be closed.
//
// Pages call window.showToast(text, isError) directly, and the message helpers the pages
// already have (showBanner, banner, say, profileMessage, privacyMessage) are wrapped below, so every message
// they show also appears here. Their own box on the page stays as it was.
(function () {
    const SUCCESS_MS = 3500;
    const ERROR_MS = 8000;

    const style = document.createElement("style");
    style.textContent = `
        #nd-toast-stack { position: fixed; left: 50%; bottom: 1.5rem; transform: translateX(-50%); z-index: 9999;
            display: flex; flex-direction: column; align-items: center; gap: .5rem; pointer-events: none;
            width: max-content; max-width: calc(100vw - 2rem); }
        .nd-toast { pointer-events: auto; display: flex; align-items: flex-start; gap: .6rem; padding: .85rem 1.1rem;
            border-radius: .75rem; font-size: .95rem; font-weight: 600; line-height: 1.35; color: #fff;
            box-shadow: 0 10px 30px rgba(15, 23, 42, .25); max-width: 36rem;
            opacity: 0; transform: translateY(12px); transition: opacity .2s, transform .2s; }
        .nd-toast.nd-in { opacity: 1; transform: none; }
        .nd-toast-ok { background: #047857; }
        .nd-toast-error { background: #dc2626; }
        .nd-toast-icon { flex-shrink: 0; font-size: 1.1rem; line-height: 1.2; }
        .nd-toast-close { flex-shrink: 0; margin-left: .25rem; background: none; border: 0; color: inherit;
            font-size: 1.2rem; line-height: 1; cursor: pointer; opacity: .8; }
        .nd-toast-close:hover { opacity: 1; }
    `;
    document.head.appendChild(style);

    function stack() {
        let el = document.getElementById("nd-toast-stack");
        if (!el) {
            el = document.createElement("div");
            el.id = "nd-toast-stack";
            el.setAttribute("role", "status");
            el.setAttribute("aria-live", "polite");
            document.body.appendChild(el);
        }
        return el;
    }

    function hide(toast) {
        if (!toast.isConnected) return;
        toast.classList.remove("nd-in");
        setTimeout(() => toast.remove(), 250);
    }

    window.showToast = function (text, isError) {
        text = String(text ?? "").trim();
        if (!text || !document.body) return;
        const holder = stack();
        // The same message twice in a row (e.g. a page box and a direct call) is shown once.
        const last = holder.lastElementChild;
        if (last && last.dataset.text === text && last.classList.contains("nd-in")) return;
        while (holder.children.length >= 3) holder.firstElementChild.remove();

        const toast = document.createElement("div");
        toast.className = "nd-toast " + (isError ? "nd-toast-error" : "nd-toast-ok");
        toast.dataset.text = text;
        const icon = document.createElement("span");
        icon.className = "nd-toast-icon";
        icon.textContent = isError ? "⚠" : "✓";
        const body = document.createElement("span");
        body.textContent = text;
        const close = document.createElement("button");
        close.type = "button";
        close.className = "nd-toast-close";
        close.setAttribute("aria-label", "Schließen");
        close.textContent = "×";
        close.onclick = () => hide(toast);
        toast.append(icon, body, close);
        holder.appendChild(toast);
        requestAnimationFrame(() => toast.classList.add("nd-in"));
        setTimeout(() => hide(toast), isError ? ERROR_MS : SUCCESS_MS);
    };

    // The pages' own helpers take (text, isError); the ones with only (text) show errors only
    // (eks.html, euer.html and portokasse.html).
    function wrap(name) {
        const original = window[name];
        if (typeof original !== "function" || original.__toast) return;
        const errorsOnly = original.length < 2;
        const wrapped = function (text, isError) {
            const result = original.apply(this, arguments);
            window.showToast(text, errorsOnly ? true : isError);
            return result;
        };
        wrapped.__toast = true;
        window[name] = wrapped;
    }
    const HELPERS = ["showBanner", "banner", "say", "profileMessage", "privacyMessage"];
    HELPERS.forEach(wrap);
    // Also after scripts that come later on the page.
    document.addEventListener("DOMContentLoaded", () => HELPERS.forEach(wrap));
})();
