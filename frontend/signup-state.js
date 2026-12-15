// Public pages: what visitors see while new sign-ups are closed, plus a
// fetch helper that waits for the server to wake up.
//
// Load after translations.js and i18n.js. While registration is closed
// (REGISTRATION_OPEN=false on the server):
//   - the element #signup-closed (a banner) is shown,
//   - every link to register.html becomes a waitlist link (an e-mail to the
//     operator address from /legal/operator, or contact.html as a fallback),
//   - elements marked data-signup-only are hidden (e.g. "no credit card needed").
// Links added later (pricing cards rendered after the plans load) are
// switched as well.
(function () {
    const API = ["localhost", "127.0.0.1"].includes(location.hostname) ? location.origin : "https://express-print-saas.onrender.com";

    // While the server restarts (every deploy) a request can fail or be answered
    // with 502/503. Retry a few times before giving up.
    window.fetchWithRetry = async function (url, options, onRetry) {
        const delays = [2000, 4000, 6000, 8000, 10000, 10000];
        let lastError;
        for (let attempt = 0; attempt <= delays.length; attempt++) {
            try {
                const response = await fetch(url, options);
                if (response.ok || response.status < 500) return response;
                lastError = new Error("status " + response.status);
            } catch (err) {
                lastError = err;
            }
            if (attempt === delays.length) break;
            if (onRetry) onRetry(attempt + 1);
            await new Promise(resolve => setTimeout(resolve, delays[attempt]));
        }
        throw lastError;
    };

    let waitlistHref = "contact.html";

    function switchLinks(root) {
        if (!document.documentElement.classList.contains("signup-closed")) return;
        (root.querySelectorAll ? root : document).querySelectorAll('a[href^="register.html"]').forEach(link => {
            link.setAttribute("href", waitlistHref);
            link.setAttribute("data-i18n", "signup.waitlistCta");
            link.textContent = window.t ? t("signup.waitlistCta") : "Auf die Warteliste";
        });
        (root.querySelectorAll ? root : document).querySelectorAll("[data-signup-only]").forEach(el => el.classList.add("hidden"));
    }

    async function init() {
        let status;
        try {
            const response = await window.fetchWithRetry(API + "/auth/registration-status");
            status = await response.json();
        } catch (err) {
            return; // the server refuses a closed sign-up anyway
        }
        if (status.open) return;

        try {
            const operator = await (await fetch(API + "/legal/operator")).json();
            if (operator.email) {
                const subject = encodeURIComponent(window.t ? t("signup.waitlistSubject") : "Warteliste NettoDesk");
                waitlistHref = `mailto:${operator.email}?subject=${subject}`;
            }
        } catch (err) { /* contact.html stays the fallback */ }

        document.documentElement.classList.add("signup-closed");
        const banner = document.getElementById("signup-closed");
        if (banner) banner.classList.remove("hidden");
        switchLinks(document);

        new MutationObserver(records => {
            records.forEach(record => record.addedNodes.forEach(node => {
                if (node.nodeType === 1) switchLinks(node.parentNode || node);
            }));
        }).observe(document.body, { childList: true, subtree: true });
    }

    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
    else init();
})();
