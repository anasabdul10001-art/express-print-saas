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

// Shared in-page confirmation for every page under app/ (same dialog the orders
// page and eBay-Zentrale already use): window.askConfirm(text) resolves true only
// on OK; Abbrechen, Escape or clicking outside resolve false and change nothing.
// window.ndAlert(text) shows a message in the same box with a single OK button and
// resolves when it is dismissed. Replaces the native browser dialogs everywhere.
(function () {
    let resolveCurrent = null, returnFocus = null, box = null;

    function build() {
        if (box) return box;
        const style = document.createElement("style");
        style.textContent = `
            .nd-shared-backdrop { position: fixed; inset: 0; z-index: 10000; display: flex; align-items: center;
                justify-content: center; padding: 1rem; background: rgba(28,20,19,.45); }
            .nd-shared-backdrop.nd-hidden { display: none; }
            .nd-shared-box { box-sizing: border-box; width: 100%; max-width: 32rem; padding: 1.25rem;
                border: 1px solid #F0DFCE; border-radius: 18px; background: #FCF4EC; color: #1C1413;
                box-shadow: 0 24px 48px -16px rgba(28,20,19,.45); font-family: inherit; }
            .nd-shared-box h2 { margin: 0 0 .75rem; font-size: 1.125rem; line-height: 1.75rem; font-weight: 800; }
            .nd-shared-text { margin: 0; font-size: .9375rem; line-height: 1.5rem; white-space: pre-wrap;
                overflow-wrap: anywhere; max-height: 50vh; overflow-y: auto; }
            .nd-shared-actions { display: flex; flex-wrap: wrap; gap: .5rem; justify-content: flex-end; margin-top: 1.25rem; }
            .nd-shared-btn { font-size: .875rem; font-weight: 600; padding: .5rem .75rem; border-radius: 12px;
                background: #fff; border: 1px solid #F0DFCE; color: #1C1413; cursor: pointer; }
            .nd-shared-btn.nd-strong { background: #1C1413; border-color: #1C1413; color: #FFF6EE; }
            .nd-shared-btn:focus-visible { outline: 3px solid rgba(244,128,80,.55); outline-offset: 2px; }
        `;
        document.head.appendChild(style);
        box = document.createElement("div");
        box.className = "nd-shared-backdrop nd-hidden";
        box.innerHTML = `<div class="nd-shared-box" role="alertdialog" aria-modal="true"
                aria-labelledby="nd-shared-title" aria-describedby="nd-shared-text">
            <h2 id="nd-shared-title">Sind Sie sicher?</h2>
            <p id="nd-shared-text" class="nd-shared-text"></p>
            <div class="nd-shared-actions">
                <button type="button" id="nd-shared-cancel" class="nd-shared-btn">Abbrechen</button>
                <button type="button" id="nd-shared-ok" class="nd-shared-btn nd-strong">OK</button>
            </div>
        </div>`;
        document.body.appendChild(box);
        box.querySelector("#nd-shared-ok").onclick = () => close(true);
        box.querySelector("#nd-shared-cancel").onclick = () => close(false);
        box.addEventListener("click", e => { if (e.target === box) close(false); });
        document.addEventListener("keydown", e => { if (e.key === "Escape" && resolveCurrent) close(false); });
        return box;
    }

    function close(answer) {
        const resolve = resolveCurrent;
        resolveCurrent = null;
        if (box) box.classList.add("nd-hidden");
        if (returnFocus && returnFocus.focus) returnFocus.focus();
        if (resolve) resolve(answer);
    }

    function show(text, withCancel) {
        return new Promise(resolve => {
            if (resolveCurrent) close(false);
            resolveCurrent = resolve;
            returnFocus = document.activeElement;
            const el = build();
            el.querySelector("#nd-shared-title").textContent = withCancel ? "Sind Sie sicher?" : "Hinweis";
            el.querySelector("#nd-shared-text").textContent = String(text ?? "");
            el.querySelector("#nd-shared-cancel").style.display = withCancel ? "" : "none";
            el.classList.remove("nd-hidden");
            el.querySelector("#nd-shared-ok").focus();
        });
    }

    if (typeof window.askConfirm !== "function") window.askConfirm = text => show(text, true);
    window.ndAlert = text => show(text, false);
})();
