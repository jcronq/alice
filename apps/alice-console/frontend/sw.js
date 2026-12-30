// alice-console service worker: Web Push only. Served at /sw.js with
// Service-Worker-Allowed: / and Cache-Control: no-cache (backend/push.py).
//
// Deliberately NO fetch handler: every request still goes straight to the
// network, so routes, the session cookie / login redirect and Cloudflare
// Access behave exactly as without a worker, and nothing is ever cached
// (no stale UI after a deploy).
"use strict";

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  let d = {};
  try {
    d = event.data ? event.data.json() : {};
  } catch {
    d = { body: event.data ? event.data.text() : "" };
  }
  // iOS revokes a subscription whose pushes don't show a notification, so
  // every push shows one.
  const shown = [];
  if (Number.isInteger(d.badge) && self.navigator && self.navigator.setAppBadge) shown.push(self.navigator.setAppBadge(d.badge).catch(() => {}));
  shown.push(
    self.registration.showNotification(d.title || "Alice", {
      body: d.body || "New message",
      tag: d.tag || "alice-chat",
      renotify: true,
      icon: "/icons/icon-192.png",
      badge: "/icons/icon-192.png",
      data: { url: d.url || "/#chat", msg_id: d.msg_id || "", digest: d.digest || "" },
      // Something that needs a yes. A yes is given on the page, behind the lock of the phone; a no may be given here.
      // iOS shows no buttons on these: a tap opens the page there.
      ...(d.digest ? { actions: [{ action: "decline", title: "Decline" }, { action: "look", title: "Look and approve" }], requireInteraction: true } : {}),
    })
  );
  event.waitUntil(Promise.all(shown));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const data = event.notification.data || {};
  const target = new URL(data.url || "/#chat", self.location.origin);
  const yes = /^\/approve\/([0-9a-f-]+)$/.exec(target.pathname);
  if (event.action === "decline" && yes) {
    const failed = () => self.registration.showNotification("That didn't go through", {
      body: "Tap to open it and answer there.", tag: event.notification.tag, icon: "/icons/icon-192.png", data: { ...data, digest: "" } });
    event.waitUntil(fetch(`/api/approvals/${yes[1]}/answer`, { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "decline", digest: data.digest }) }).then((r) => (r.ok || r.status === 409 ? null : failed()), failed));
    return;
  }
  if (target.origin !== self.location.origin) target.href = new URL("/#chat", self.location.origin).href;
  event.waitUntil(
    (async () => {
      const wins = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
      for (const c of wins) {
        if (new URL(c.url).origin !== self.location.origin) continue;
        // An open console: bring it forward and let push.js go there. The
        // sign-in page runs no push.js: open the target, which asks for
        // sign-in and comes back to it.
        if (new URL(c.url).pathname === "/login") {
          try {
            await c.navigate(target.href);
            await c.focus();
            return;
          } catch {
            break;
          }
        }
        try {
          await c.focus();
        } catch {}
        c.postMessage({ type: "alice-push-open", msg_id: data.msg_id || "", url: target.pathname });
        return;
      }
      await self.clients.openWindow(target.href);
    })()
  );
});
