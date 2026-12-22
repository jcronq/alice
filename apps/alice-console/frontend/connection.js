// alice-console header mark = can a message reach Alice right now?
//
// No poll of its own. It listens to <alice-chat>'s existing SSE stream
// (/api/chat/stream, open on every tab), into which the console puts a
// ``console.link`` frame every 10 s: {chat: chat backend up, alice: her
// daemon's liveness file is fresh (null = unknown)}. See _with_link in
// backend/main.py.
//
//   connected     fresh link frame, chat and alice both up
//   reconnecting  link lost for less than GIVE_UP_MS (blips under GRACE_MS
//                 change nothing on screen)
//   disconnected  link lost for longer, device offline, signed out, or the
//                 console says Alice's side is down
(() => {
  "use strict";
  const GRACE_MS = 1200;
  const GIVE_UP_MS = 15000;
  const STALE_MS = 25000;        // two and a half missed link frames
  const RESUME_MS = 10000;       // hidden / asleep longer: assume the socket is dead
  const CONNECT_MS = 10000;      // a connection attempt hanging this long is restarted
  const RETRY_MS = [2000, 4000, 8000, 15000];

  const btn = document.getElementById("connBtn");
  const tip = document.getElementById("connTip");
  const live = document.getElementById("connLive");
  if (!btn || !tip) return;

  const TEXT = {
    starting: "Connecting to Alice…",
    connected: "Connected to Alice.",
    reconnecting: "Reconnecting to Alice…",
    offline: "Not connected. This device is offline.",
    signin: "Not connected. You're signed out, so sign in again.",
    console: "Not connected. Can't reach the console; still trying.",
    service: "Not connected. The console is up, but its chat service is down.",
    alice: "Not connected. The console is up, but Alice isn't responding.",
  };

  const now = () => Date.now();
  const chat = () => document.getElementById("aliceChat");
  let up = false;                // a link frame arrived on the current stream
  let link = null;               // last link frame
  let linkAt = 0;
  let frameAt = 0;
  let lostAt = now();
  let authLost = false;
  let hiddenAt = document.hidden ? now() : 0;
  let tickAt = now();
  let retries = 0;
  let retryAt = now() + CONNECT_MS;
  let shown = "";

  function paint(state, why = state) {
    if (shown === why) return;
    const first = !shown || shown === "starting";
    shown = why;
    btn.dataset.state = state;
    btn.setAttribute("aria-label", TEXT[why]);
    tip.textContent = TEXT[why];
    // Announce changes, not the ordinary first connect.
    if (live && !(first && state === "connected")) live.textContent = TEXT[why];
  }

  function restart() {
    up = false;
    retryAt = now() + Math.max(CONNECT_MS, RETRY_MS[Math.min(retries, RETRY_MS.length - 1)]);
    retries += 1;
    chat()?.reconnectStream?.();
  }

  function evaluate() {
    if (document.hidden) return;
    const t = now();
    if (authLost) { paint("disconnected", "signin"); return; }
    const offline = navigator.onLine === false;
    const fresh = up && t - frameAt < STALE_MS;
    if (!offline && fresh && link.chat) {
      lostAt = 0; retries = 0;
      if (link.alice === false) paint("disconnected", "alice");
      else paint("connected");
      return;
    }
    if (!lostAt) lostAt = t;
    const gone = t - lostAt;
    if (gone < GRACE_MS) return;
    if (offline) paint("disconnected", "offline");
    else if (gone < GIVE_UP_MS) paint("reconnecting");
    else paint("disconnected", link && !link.chat && t - linkAt < STALE_MS ? "service" : "console");
  }

  // Back from the background (iOS suspends the app and its sockets, often
  // without an error event) or from sleep: start a new stream at once. Time
  // spent away doesn't count towards giving up.
  function resume(away) {
    tickAt = now();
    lostAt = 0;
    if (!authLost && (away >= RESUME_MS || !up)) { retries = 0; restart(); }
    evaluate();
  }

  function tick() {
    const t = now();
    const gap = t - tickAt;
    tickAt = t;
    if (document.hidden) return;
    if (gap >= RESUME_MS) { resume(gap); return; }
    if (up && t - frameAt >= STALE_MS) { up = false; retryAt = t; }
    if (!up && !authLost && navigator.onLine !== false && t >= retryAt) restart();
    evaluate();
  }

  document.addEventListener("alice-chat-link", (e) => {
    const d = e.detail || {};
    if (d.phase === "frame") {
      frameAt = now();
      if (d.link) { link = d.link; linkAt = frameAt; up = true; }
    } else if (d.phase === "error") {
      up = false;
      // EventSource retries dropped connections itself, but never after an
      // HTTP error (502 while the console restarts): that one is ours.
      if (d.closed) retryAt = now() + RETRY_MS[Math.min(retries, RETRY_MS.length - 1)];
      else retryAt = now() + CONNECT_MS;
    }
    evaluate();
  });
  document.addEventListener("alice-chat-auth", (e) => {
    const lost = !(e.detail && e.detail.signedIn);
    if (lost === authLost) return;
    authLost = lost;
    if (!lost) restart();
    evaluate();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { hiddenAt = now(); return; }
    const away = hiddenAt ? now() - hiddenAt : 0;
    hiddenAt = 0;
    resume(away);
  });
  window.addEventListener("pageshow", (e) => { if (e.persisted) resume(RESUME_MS); });
  window.addEventListener("offline", evaluate);
  window.addEventListener("online", () => resume(RESUME_MS));
  setInterval(tick, 1000);

  // ---- tap / keyboard focus → plain-English status ----
  const show = (on) => { tip.hidden = !on; btn.setAttribute("aria-expanded", String(on)); };
  btn.addEventListener("click", () => {
    show(tip.hidden);
    if (!tip.hidden && !up && !authLost) { retries = 0; restart(); }   // asking = try now
  });
  btn.addEventListener("focus", () => { if (btn.matches(":focus-visible")) show(true); });
  btn.addEventListener("blur", () => show(false));
  document.addEventListener("pointerdown", (e) => { if (!e.target.closest?.("#conn")) show(false); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") show(false); });

  paint("starting");
})();
