// Floating reminder after every login (and right after registering): without
// the print program (Windows or macOS) nothing is printed. login.html / register.html set
// the flag; it is used once, so the message shows once per login, not on every
// page. "Installed" = a print program of this account was online in the last
// 30 days.
(function () {
    const FLAG = "nd_show_agent_hint";
    const IS_MAC = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent || "");
    // macOS has two downloads (Apple Silicon / Intel) and the browser cannot
    // tell them apart reliably, so Mac users land on the Print-Agents page
    // with both buttons and the "which Mac is it?" note.
    const DOWNLOAD_URL = IS_MAC
        ? "print-agents.html"
        : "https://github.com/anasabdul10001-art/express-print-saas/releases/download/print-agent-v1.4.0/NettoDesk-Print-Agent-Setup.exe";
    const INSTALLED_WITHIN_MS = 30 * 24 * 3600 * 1000;

    let show = false;
    try {
        show = sessionStorage.getItem(FLAG) === "1";
        sessionStorage.removeItem(FLAG);
    } catch (err) { return; }
    if (!show) return;

    const token = localStorage.getItem("access_token");
    if (!token) return;
    const API_URL = ["localhost", "127.0.0.1"].includes(location.hostname) ? location.origin : "https://express-print-saas.onrender.com";

    function tr(key, fallback) {
        const text = typeof window.t === "function" ? window.t(key) : null;
        return text && text !== key ? text : fallback;
    }

    function isInstalled(agents) {
        const now = Date.now();
        return agents.some(a => a.status !== "disabled" && a.last_seen_at
            && now - new Date(a.last_seen_at).getTime() < INSTALLED_WITHIN_MS);
    }

    function render() {
        const overlay = document.createElement("div");
        overlay.id = "agent-hint";
        overlay.setAttribute("role", "dialog");
        overlay.setAttribute("aria-modal", "true");
        overlay.setAttribute("aria-labelledby", "agent-hint-title");
        overlay.className = "fixed inset-0 z-50 flex items-center justify-center p-4 bg-slate-900/50";
        overlay.innerHTML = `
            <div class="bg-white rounded-2xl shadow-xl max-w-md w-full p-6 space-y-4">
                <div class="flex items-start gap-3">
                    <div class="flex-shrink-0 w-10 h-10 rounded-full bg-brand/20 flex items-center justify-center text-xl" aria-hidden="true">🖨️</div>
                    <div class="space-y-2">
                        <h2 id="agent-hint-title" class="text-lg font-bold text-slate-900"></h2>
                        <p class="text-sm text-slate-600" data-part="text"></p>
                    </div>
                </div>
                <ol class="text-sm text-slate-600 list-decimal pl-5 space-y-1" data-part="steps"></ol>
                <div class="flex flex-wrap gap-2 justify-end pt-2">
                    <button type="button" data-part="later" class="py-2 px-4 rounded text-sm font-semibold text-slate-600 hover:bg-slate-100 transition"></button>
                    <a data-part="guide" href="print-agents.html" class="py-2 px-4 rounded text-sm font-semibold border border-slate-300 text-slate-700 hover:bg-slate-50 transition"></a>
                    <a data-part="download" href="${DOWNLOAD_URL}" class="py-2 px-4 rounded text-sm font-bold bg-brand hover:bg-brand-hover text-ink transition"></a>
                </div>
            </div>`;
        const part = name => overlay.querySelector(`[data-part="${name}"]`);
        overlay.querySelector("#agent-hint-title").textContent = tr("agentHint.title", "Druckprogramm installieren");
        part("text").textContent = tr("agentHint.text",
            "Damit NettoDesk deine Versandetiketten und Briefmarken auf deinem Drucker druckt, braucht dein Computer das kleine NettoDesk-Druckprogramm (Windows oder macOS). Ohne das Programm wird nichts gedruckt.");
        [
            tr("agentHint.step1", "Programm herunterladen und starten."),
            tr("agentHint.step2", "Unter „Print-Agents“ einen Agent anlegen und Agent-ID + API-Key im Programm einfügen."),
            tr("agentHint.step3", "Drucker und Papiergröße wählen, Testdruck machen – fertig."),
        ].forEach(step => {
            const li = document.createElement("li");
            li.textContent = step;
            part("steps").appendChild(li);
        });
        part("later").textContent = tr("agentHint.later", "Später");
        part("guide").textContent = tr("agentHint.guide", "Zur Anleitung");
        part("download").textContent = tr("agentHint.download", "⬇ Programm herunterladen");

        function close() {
            overlay.remove();
            document.removeEventListener("keydown", onKey);
        }
        function onKey(event) { if (event.key === "Escape") close(); }
        part("later").addEventListener("click", close);
        overlay.addEventListener("click", event => { if (event.target === overlay) close(); });
        document.addEventListener("keydown", onKey);

        document.body.appendChild(overlay);
        part("download").focus({ preventScroll: true });
    }

    fetch(`${API_URL}/print-agents`, { headers: { "Authorization": `Bearer ${token}` } })
        .then(response => response.ok ? response.json() : null)
        .then(agents => {
            if (!Array.isArray(agents) || isInstalled(agents)) return;
            if (document.body) render();
            else document.addEventListener("DOMContentLoaded", render);
        })
        .catch(() => {});
})();
