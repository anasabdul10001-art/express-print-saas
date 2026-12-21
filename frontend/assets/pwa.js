// NettoDesk as an installable app (PWA): service worker, install banner,
// push-notification button in the app menu and a mobile bottom navigation.
// Notification permission is only requested when the user presses the button.
(function () {
  "use strict";
  var inApp = location.pathname.indexOf("/app/") === 0;
  var english = function () { return document.documentElement.lang === "en"; };
  var api = ["localhost", "127.0.0.1"].indexOf(location.hostname) >= 0
    ? location.origin : "https://express-print-saas.onrender.com";

  if ("serviceWorker" in navigator) {
    window.addEventListener("load", function () {
      navigator.serviceWorker.register("/sw.js").catch(function () { /* app still works */ });
    });
  }

  // ---- install banner -----------------------------------------------------
  var deferredPrompt = null;
  var dismissed = false;
  try { dismissed = localStorage.getItem("nd_install_dismissed") === "1"; } catch (err) { /* private mode */ }
  var standalone = window.matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
  var isIos = /iphone|ipad|ipod/i.test(navigator.userAgent);

  function showInstallBanner(iosHint) {
    if (standalone || dismissed || document.getElementById("nd-install-banner")) return;
    var banner = document.createElement("div");
    banner.id = "nd-install-banner";
    banner.setAttribute("role", "dialog");
    var title = english() ? "Install the NettoDesk app" : "NettoDesk-App installieren";
    var text = iosHint
      ? (english() ? "Tap Share, then “Add to Home Screen”."
                   : "Tippe auf Teilen und dann auf „Zum Home-Bildschirm“.")
      : (english() ? "Orders, profit and customer messages right on your phone."
                   : "Bestellungen, Gewinn und Kundennachrichten direkt auf deinem Handy.");
    banner.innerHTML =
      '<img src="/pwa/icon-192.png" alt="">' +
      '<div class="nd-install-text"><strong></strong><span></span></div>' +
      (iosHint ? "" : '<button type="button" class="nd-install-go"></button>') +
      '<button type="button" class="nd-install-close" aria-label="×">×</button>';
    banner.querySelector("strong").textContent = title;
    banner.querySelector("span").textContent = text;
    banner.querySelector(".nd-install-close").addEventListener("click", function () {
      dismissed = true;
      try { localStorage.setItem("nd_install_dismissed", "1"); } catch (err) { /* ignore */ }
      banner.remove();
    });
    var go = banner.querySelector(".nd-install-go");
    if (go) {
      go.textContent = english() ? "Install" : "Installieren";
      go.addEventListener("click", function () {
        if (!deferredPrompt) return;
        deferredPrompt.prompt();
        deferredPrompt.userChoice.then(function () { banner.remove(); deferredPrompt = null; });
      });
    }
    document.body.appendChild(banner);
  }

  window.addEventListener("beforeinstallprompt", function (event) {
    event.preventDefault();
    deferredPrompt = event;
    showInstallBanner(false);
  });
  window.addEventListener("appinstalled", function () {
    var banner = document.getElementById("nd-install-banner");
    if (banner) banner.remove();
  });
  if (isIos && inApp) {
    document.addEventListener("DOMContentLoaded", function () { showInstallBanner(true); });
  }

  if (!inApp) return;

  // ---- mobile bottom navigation ------------------------------------------
  var NAV = [
    ["dashboard.html", "Dashboard", "Dashboard",
     '<path d="M3 12l9-9 9 9"/><path d="M5 10v10h5v-6h4v6h5V10"/>'],
    ["orders.html", "Bestellungen", "Orders",
     '<path d="M6 7h15l-1.5 9h-12z"/><path d="M6 7L5 3H2"/><circle cx="9" cy="20" r="1.6"/><circle cx="18" cy="20" r="1.6"/>'],
    ["ebay-tools.html", "Nachrichten", "Messages",
     '<path d="M21 12a8 8 0 0 1-8 8H4l-1 1V12a8 8 0 0 1 8-8h2a8 8 0 0 1 8 8z"/>'],
    ["print-agents.html", "Drucken", "Printing",
     '<path d="M6 9V3h12v6"/><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/><rect x="6" y="14" width="12" height="8"/>'],
    ["settings.html", "Mehr", "More",
     '<circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/>'],
  ];

  function addBottomNav() {
    if (document.getElementById("nd-bottom-nav")) return;
    var page = location.pathname.split("/").pop();
    var nav = document.createElement("nav");
    nav.id = "nd-bottom-nav";
    nav.setAttribute("aria-label", english() ? "App navigation" : "App-Navigation");
    NAV.forEach(function (item) {
      var a = document.createElement("a");
      a.href = item[0];
      if (item[0] === page) { a.className = "nd-active"; a.setAttribute("aria-current", "page"); }
      a.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + item[3] + "</svg><span></span>";
      a.querySelector("span").textContent = english() ? item[2] : item[1];
      nav.appendChild(a);
    });
    document.body.appendChild(nav);
    document.body.classList.add("nd-has-bottom-nav");
  }

  // ---- push notifications --------------------------------------------------
  function token() {
    try { return localStorage.getItem("access_token"); } catch (err) { return null; }
  }
  function authHeaders() { return { Authorization: "Bearer " + token(), "Content-Type": "application/json" }; }
  function urlBase64ToUint8Array(base64) {
    var padding = "=".repeat((4 - (base64.length % 4)) % 4);
    var raw = atob((base64 + padding).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(raw, function (c) { return c.charCodeAt(0); });
  }

  function addPushButton() {
    var nav = document.querySelector("body aside nav");
    if (!nav || document.getElementById("nd-push-button") || !token()) return;
    var supported = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
    var button = document.createElement("button");
    button.type = "button";
    button.id = "nd-push-button";
    button.innerHTML =
      '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
      'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      '<path d="M18 8a6 6 0 1 0-12 0c0 7-3 8-3 8h18s-3-1-3-8"/><path d="M13.7 20a2 2 0 0 1-3.4 0"/></svg><span></span>';
    var label = button.querySelector("span");
    nav.appendChild(button);

    function render(state) {
      button.setAttribute("aria-pressed", state === "on" ? "true" : "false");
      label.textContent = english()
        ? { on: "Notifications on", off: "Enable notifications", blocked: "Notifications blocked",
            unsupported: "Notifications: install the app first" }[state]
        : { on: "Benachrichtigungen an", off: "Benachrichtigungen aktivieren",
            blocked: "Benachrichtigungen blockiert",
            unsupported: "Benachrichtigungen: erst App installieren" }[state];
    }

    if (!supported) { render("unsupported"); button.disabled = true; return; }
    if (Notification.permission === "denied") { render("blocked"); button.disabled = true; return; }

    navigator.serviceWorker.ready.then(function (registration) {
      return registration.pushManager.getSubscription();
    }).then(function (subscription) {
      render(subscription ? "on" : "off");
    }).catch(function () { render("off"); });

    button.addEventListener("click", function () {
      button.disabled = true;
      navigator.serviceWorker.ready.then(function (registration) {
        return registration.pushManager.getSubscription().then(function (existing) {
          if (existing) {
            return fetch(api + "/push/subscribe", {
              method: "DELETE", headers: authHeaders(),
              body: JSON.stringify({ endpoint: existing.endpoint }),
            }).then(function () { return existing.unsubscribe(); })
              .then(function () { render("off"); });
          }
          return Notification.requestPermission().then(function (permission) {
            if (permission !== "granted") { render(permission === "denied" ? "blocked" : "off"); return null; }
            return fetch(api + "/push/vapid-public-key", { headers: authHeaders() })
              .then(function (r) { return r.json(); })
              .then(function (data) {
                return registration.pushManager.subscribe({
                  userVisibleOnly: true,
                  applicationServerKey: urlBase64ToUint8Array(data.public_key),
                });
              })
              .then(function (subscription) {
                var json = subscription.toJSON();
                return fetch(api + "/push/subscribe", {
                  method: "POST", headers: authHeaders(),
                  body: JSON.stringify({ endpoint: json.endpoint,
                                         p256dh: json.keys.p256dh, auth: json.keys.auth }),
                });
              })
              .then(function () {
                render("on");
                return fetch(api + "/push/test", { method: "POST", headers: authHeaders() });
              });
          });
        });
      }).catch(function () { render("off"); })
        .then(function () { button.disabled = false; });
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    addBottomNav();
    addPushButton();
  });
})();
