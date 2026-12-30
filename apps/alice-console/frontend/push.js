// alice-console Web Push (backend/push.py, worker /sw.js):
//  * registers the service worker (https origins only),
//  * reports this page's visibility (visibilitychange + 15 s heartbeat) so
//    the server doesn't push while any console page is in view,
//  * Account → Notifications: On/Off, Send test, other devices,
//  * a tapped notification opens Chat and scrolls to that reply.
(() => {
  "use strict";
  const $ = (sel) => document.querySelector(sel);

  const ua = navigator.userAgent || "";
  const isIOS = /iPhone|iPad|iPod/.test(ua) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const standalone = !!(window.matchMedia && window.matchMedia("(display-mode: standalone)").matches) || navigator.standalone === true;
  const secure = window.isSecureContext === true;
  const hasSW = "serviceWorker" in navigator;
  const hasPush = hasSW && "PushManager" in window && "Notification" in window;

  let swReg = null;
  let vapidKey = null;

  const post = (url, body, extra = {}) => fetch(url, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    ...extra,
  });

  // ---- service worker + VAPID key (prefetched: the tap handler must not wait) ----
  const swReady = (async () => {
    if (!secure || !hasSW) return null;
    try {
      swReg = await navigator.serviceWorker.register("/sw.js", { scope: "/" });
    } catch (e) {
      console.warn("alice-console: service worker registration failed", e);
    }
    return swReg;
  })();
  if (secure && hasPush) {
    fetch("/api/push/vapid-public-key", { credentials: "same-origin" })
      .then((r) => (r.ok ? r.json() : null))
      .then((j) => { vapidKey = (j && j.public_key) || null; })
      .catch(() => {});
  }

  // ---- presence: the server's "is he looking at it right now?" ----
  const clientId = (() => {
    const fresh = () => (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2));
    try {
      let id = sessionStorage.getItem("alicePushClient");
      if (!id) { id = fresh(); sessionStorage.setItem("alicePushClient", id); }
      return id;
    } catch { return fresh(); }
  })();
  const visibleNow = () => document.visibilityState === "visible";
  // redirect: "manual" — when the Cloudflare Access session lapses the edge
  // 302s this to its login page; followed, that's a silent CORS failure, and
  // the page looked healthy while every send died (Jason 2026-12-21). Seen
  // as an opaqueredirect / 401 instead, it tells <alice-chat> to show
  // "Signed out — tap to sign in".
  const beat = (visible) => {
    post("/api/push/presence", { client_id: clientId, visible }, { keepalive: true, redirect: "manual" })
      .then((r) => {
        if (r && (r.type === "opaqueredirect" || r.status === 401 || r.status === 403)) {
          window.dispatchEvent(new CustomEvent("alice-auth-lapsed", { detail: { source: "presence" } }));
        }
      })
      .catch(() => {});
  };
  document.addEventListener("visibilitychange", () => beat(visibleNow()));
  window.addEventListener("pagehide", () => beat(false));
  window.addEventListener("pageshow", () => beat(visibleNow()));
  setInterval(() => { if (visibleNow()) beat(true); }, 15000);
  beat(visibleNow());

  // ---- tasks (backend/task_alerts.py): what is opened or done takes its notification and its number away ----
  async function tidyTasks() {
    if (!swReg || !swReg.getNotifications || !visibleNow()) return;
    try {
      const r = await fetch("/api/tasks/alerts", { credentials: "same-origin", redirect: "manual" });
      if (!r.ok) return;                                   // also: an account without them
      const d = await r.json();
      if (!d.known) return;
      const there = new Set(d.alerts.map((a) => `alice-task:${a.id}`));
      for (const n of await swReg.getNotifications()) if (n.tag.startsWith("alice-task:") && !there.has(n.tag)) n.close();
      if (navigator.setAppBadge) await navigator.setAppBadge(d.badge);      // 0 takes it away
    } catch { /* offline, or no permission for a number: the next look tries again */ }
  }
  // review.js: he has this task in front of him.
  window.consoleTaskSeen = (id, news) => post("/api/tasks/alerts/seen", { id, news }).then(tidyTasks).catch(() => {});
  document.addEventListener("visibilitychange", tidyTasks);
  setInterval(tidyTasks, 15000);
  swReady.then(tidyTasks);

  // ---- notification tap → Chat, scrolled to the reply ----
  function openChatAt(msgId) {
    const tab = document.querySelector('.tab[data-tab="chat"]');
    if (tab && !tab.classList.contains("active")) tab.click();
    if (!msgId) return;
    let tries = 0;
    const timer = setInterval(() => {
      // <alice-chat> keeps its rendered rows in _rendered (row → element, el._row).
      const chat = document.querySelector("alice-chat");
      const els = chat && chat._rendered ? Array.from(chat._rendered.values()) : [];
      const el = els.find((e) => e && e._row && String(e._row.id) === msgId);
      if (el) {
        clearInterval(timer);
        el.scrollIntoView({ block: "center" });
        el.classList.add("flash");
        setTimeout(() => el.classList.remove("flash"), 1200);
      } else if (++tries > 40) {
        clearInterval(timer);
      }
    }, 250);
  }
  const params = new URLSearchParams(location.search);
  if (params.has("m")) {
    history.replaceState(null, "", location.pathname + location.hash);
    openChatAt(params.get("m") || "");
  }
  if (hasSW) {
    navigator.serviceWorker.addEventListener("message", (e) => {
      if (!e.data || e.data.type !== "alice-push-open") return;
      const review = /^\/review\/([a-z0-9-]+)$/.exec(e.data.url || "");
      const yes = /^\/approve\/([0-9a-f-]+)$/.exec(e.data.url || "");
      if (review) window.consoleOpenReview(review[1], true);
      else if (yes) window.consoleApprovals.open(yes[1], true);
      else openChatAt(String(e.data.msg_id || ""));
    });
  }

  // ---- Account → Notifications ----
  const stateEl = $("#notifyState");
  const helpEl = $("#notifyHelp");
  const toggle = $("#notifyToggle");
  const testBtn = $("#notifyTest");
  const msgEl = $("#notifyMsg");
  const devList = $("#notifyDevices");
  if (!stateEl) return;

  const say = (ok, text) => {
    msgEl.hidden = !text;
    msgEl.className = "account-msg " + (ok ? "ok" : "err");
    msgEl.textContent = text || "";
  };

  function b64uToBytes(s) {
    const pad = "=".repeat((4 - (s.length % 4)) % 4);
    const raw = atob((s + pad).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(raw, (c) => c.charCodeAt(0));
  }

  function deviceLabel() {
    let dev = "Browser";
    if (/iPhone/.test(ua)) dev = "iPhone";
    else if (/iPad/.test(ua) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1)) dev = "iPad";
    else if (/Android/.test(ua)) dev = "Android";
    else if (/Macintosh/.test(ua)) dev = "Mac";
    else if (/Windows/.test(ua)) dev = "Windows";
    else if (/Linux/.test(ua)) dev = "Linux";
    let br = /Edg\//.test(ua) ? "Edge" : /Firefox\//.test(ua) ? "Firefox" : /Chrome\/|CriOS\//.test(ua) ? "Chrome" : "Safari";
    if (standalone) br = "home-screen app";
    return `${dev} · ${br}`;
  }

  function show(state, label, help) {
    stateEl.dataset.state = state;
    stateEl.textContent = label;
    helpEl.hidden = !help;
    helpEl.textContent = help || "";
  }

  async function serverSubs() {
    const r = await fetch("/api/push/subscriptions", { credentials: "same-origin" });
    if (r.status === 401) { location.href = "/login"; return []; }
    return r.ok ? (await r.json()).subscriptions || [] : [];
  }

  function renderDevices(subs, myEndpoint) {
    devList.replaceChildren();
    for (const s of subs) {
      const li = document.createElement("li");
      const name = document.createElement("span");
      const mine = s.endpoint === myEndpoint;
      const last = s.last_ok ? `last delivered ${s.last_ok.slice(0, 16).replace("T", " ")} UTC` : "nothing delivered yet";
      name.textContent = `${s.label}${mine ? " (this device)" : ""} · ${last}`;
      li.append(name);
      if (!mine) {
        const del = document.createElement("button");
        del.className = "btn-link btn-danger";
        del.textContent = "Remove";
        del.addEventListener("click", async () => {
          if (!confirm(`Stop notifications on "${s.label}"?`)) return;
          await post(`/api/push/subscriptions/${encodeURIComponent(s.id)}/delete`, {});
          refresh();
        });
        li.append(del);
      }
      devList.append(li);
    }
  }

  let current = null; // this device's live PushSubscription, when on
  async function refresh() {
    toggle.hidden = true;
    testBtn.hidden = true;
    current = null;
    if (!secure) {
      renderDevices([], null);
      return show("insecure", "Notifications: not available on this address",
        "Browsers only allow notifications on https. Open the console's https address (on iPhone: the home-screen app) to turn them on.");
    }
    if (isIOS && !standalone) {
      renderDevices([], null);
      return show("ios-browser", "Notifications: only in the home-screen app",
        "On iPhone, notifications only work in the installed app. In Safari tap Share → Add to Home Screen, open Alice from the Home Screen, then come back here and tap Turn on.");
    }
    if (!hasPush) {
      renderDevices([], null);
      return show("unsupported", "Notifications: not supported in this browser", "");
    }
    await swReady;
    let subs = [];
    try { subs = await serverSubs(); } catch {}
    const local = swReg ? await swReg.pushManager.getSubscription().catch(() => null) : null;
    renderDevices(subs, local && local.endpoint);
    if (Notification.permission === "denied") {
      return show("denied", "Notifications: blocked",
        isIOS ? "Notifications are turned off for this app. iPhone Settings → Notifications → Alice → Allow Notifications, then reopen Alice."
          : "Notifications are blocked for this site. Allow them in the browser's site settings, then reload.");
    }
    if (!swReg) {
      return show("unsupported", "Notifications: unavailable", "The service worker didn't register. Reload and try again.");
    }
    toggle.hidden = false;
    if (local && subs.some((s) => s.endpoint === local.endpoint)) {
      current = local;
      toggle.textContent = "Turn off";
      testBtn.hidden = false;
      return show("on", "Notifications: On", "This device gets a notification when Alice replies and no console page is open in front of you, and one for every new task.");
    }
    toggle.textContent = "Turn on";
    return show("off", "Notifications: Off", "");
  }

  async function turnOn() {
    if (!swReg || !vapidKey) return say(false, "Still loading — try again in a second.");
    say(true, "");
    try {
      // First thing in the tap handler: iOS only asks for permission from a user tap.
      if (Notification.permission !== "granted") {
        const p = await Notification.requestPermission();
        if (p !== "granted") return refresh();
      }
      const sub = await swReg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64uToBytes(vapidKey) });
      const r = await post("/api/push/subscribe", { subscription: sub.toJSON(), label: deviceLabel() });
      if (!r.ok) {
        const j = await r.json().catch(() => ({}));
        await sub.unsubscribe().catch(() => {});
        return say(false, j.detail || `Couldn't turn on (${r.status}).`);
      }
      say(true, "Notifications are on for this device.");
    } catch (e) {
      say(false, "Couldn't turn on: " + (e && e.message ? e.message : e));
    }
    refresh();
  }

  async function turnOff() {
    try {
      const sub = current || (swReg && (await swReg.pushManager.getSubscription()));
      if (sub) {
        await post("/api/push/unsubscribe", { endpoint: sub.endpoint });
        await sub.unsubscribe().catch(() => {});
      }
      say(true, "Notifications are off for this device.");
    } catch (e) {
      say(false, "Couldn't turn off: " + (e && e.message ? e.message : e));
    }
    refresh();
  }

  toggle.addEventListener("click", () => (current ? turnOff() : turnOn()));
  testBtn.addEventListener("click", async () => {
    if (!current) return;
    testBtn.disabled = true;
    try {
      const r = await post("/api/push/test", { endpoint: current.endpoint });
      const j = await r.json().catch(() => ({}));
      if (r.ok) say(true, "Test sent — it should arrive in a few seconds.");
      else { say(false, j.detail || `Test failed (${r.status}).`); refresh(); }
    } catch (e) {
      say(false, "Network error: " + e.message);
    } finally {
      testBtn.disabled = false;
    }
  });

  document.addEventListener("console-tab", (e) => { if (e.detail && e.detail.name === "account") refresh(); });
  if ((location.hash || "").slice(1) === "account") refresh();
  window.alicePush = { refresh };
})();
