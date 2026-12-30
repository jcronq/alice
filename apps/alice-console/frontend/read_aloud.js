// Read aloud: a button on every page that holds text (backend/reading/, docs/components/read_aloud.md).
//
//   window.consoleRead.mount(box, page)   the bar for ``page`` ("page/plan", "review/new-map", …) in ``box``;
//                                         the same page again: look whether its text has changed
//   window.consoleRead.leave()            the page isn't shown any more: stop, the place is kept
//
// One <audio> for the whole console, with one address for the whole page, so that it goes on with
// the phone locked. The address says a length that is rather too big (backend/reading/sounds.py);
// ``seconds`` is the real one, once it is known, and the sound is stopped there.
//
// One sound at a time: what plays elsewhere on the page stops when this begins, and the other way round.
// In a conversation with Alice the page stops as soon as somebody speaks and goes on only when they
// tap; when it is she who speaks, it goes on by itself half a second later.
(() => {
  "use strict";
  const SPEEDS = [1, 1.25, 1.5], SPEED_KEY = "read-aloud-speed";
  const SAVE_MS = 5000, BACK_S = 15, AFTER_HER_MS = 500;
  const $ = (s, r = document) => r.querySelector(s);
  const el = (tag, attrs, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) k.startsWith("on") ? n.addEventListener(k.slice(2), v) : n.setAttribute(k, v);
    n.append(...kids);
    return n;
  };
  const clock = (s) => {
    s = Math.max(0, Math.round(s));
    const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, two = (n) => String(n).padStart(2, "0");
    return (h ? `${h}:${two(m)}` : m) + `:${two(s % 60)}`;
  };
  const about = (s) => s < 90 ? "about a minute" : `about ${Math.round(s / 60)} min`;

  const audio = el("audio", { preload: "none" });
  audio.hidden = true;
  let speed = 1;
  try { speed = SPEEDS.find(s => String(s) === localStorage.getItem(SPEED_KEY)) || 1; } catch { /* private mode */ }
  let now = null;         // the bar whose sound is in ``audio``
  let saved = 0;          // when the place was last told
  let talking = false;    // a conversation is on
  let hers = false;       // stopped because she speaks: goes on after her
  let after = null;       // the timer for that

  const bars = new Map();   // box → bar

  function bar(box, page) {
    const b = { box, page, info: null, at: 0, wait: false, error: "", asked: 0 };
    const main = el("button", { type: "button", class: "review-btn", "data-testid": "read-aloud", onclick: () => playing(b) ? pause() : play(b) });
    const back = el("button", { type: "button", class: "read-small", "aria-label": "Back 15 seconds", title: "Back 15 seconds", onclick: () => seek(b, b.at - BACK_S) }, "↺ 15 s");
    const fast = el("button", { type: "button", class: "read-small", onclick: () => {
      speed = SPEEDS[(SPEEDS.indexOf(speed) + 1) % SPEEDS.length];
      try { localStorage.setItem(SPEED_KEY, String(speed)); } catch { /* private mode */ }
      audio.defaultPlaybackRate = audio.playbackRate = speed;
      bars.forEach(paint); tellSystem();
    } });
    const line = el("input", { type: "range", min: "0", step: "1", class: "read-line", "aria-label": "Place in the page",
      oninput: () => { b.drag = Number(line.value); paint(b); }, onchange: () => { const to = b.drag; b.drag = null; seek(b, to ?? Number(line.value)); } });
    const time = el("span", { class: "read-time" });
    const err = el("p", { class: "err", role: "alert" });
    b.parts = { main, back, fast, line, time, err };
    b.node = el("div", { class: "read-bar", "data-page": page }, el("div", { class: "read-row" }, main, back, fast, time), line, err);
    return b;
  }
  const playing = (b) => now === b && !audio.paused;
  const total = (b) => (b.info && b.info.seconds) || 0;

  function paint(b) {
    const { main, back, fast, line, time, err } = b.parts;
    const on = playing(b), begun = b.at > 0 || now === b, all = total(b), at = b.drag ?? b.at;
    main.textContent = on ? (b.wait ? "❚❚ One moment…" : "❚❚ Pause") : begun && b.at > 0 ? "▶ Go on reading" : "▶ Read aloud";
    back.hidden = fast.hidden = line.hidden = !begun;
    fast.textContent = `${speed}×`;
    fast.setAttribute("aria-label", `Speed ${speed}. Tap to change`);
    line.max = String(Math.max(1, Math.round(all)));
    line.value = String(Math.round(at));
    line.setAttribute("aria-valuetext", clock(at));
    time.textContent = !all ? (begun ? clock(at) : "") : !begun ? (b.info.exact ? clock(all) : about(all)) : `${clock(at)} of ${b.info.exact ? "" : "about "}${clock(all)}`;
    b.seen ||= b.box.isConnected;
    err.textContent = b.error;
    err.hidden = !b.error;
  }

  // ─── what the server knows ───
  async function look(b) {
    const mine = ++b.asked;
    let info = null;
    try {
      const r = await fetch(`/api/read?page=${encodeURIComponent(b.page)}`, { credentials: "same-origin", cache: "no-store" });
      if (r.ok) info = await r.json();
      else if (r.status >= 500) return;        // not now: what is shown stays
    } catch { return; }
    if (mine !== b.asked || bars.get(b.box) !== b || playing(b)) return;
    if (!info || !info.ok) { if (now === b) drop(); b.info = null; b.box.replaceChildren(); return; }
    if (now === b && b.info && b.info.key === info.key) { b.info = { ...info, url: b.info.url }; paint(b); return; }
    if (now === b) drop();                     // its text has changed: another sound
    b.info = info; b.at = info.place || 0; b.error = "";
    if (b.node.parentNode !== b.box) b.box.replaceChildren(b.node);
    paint(b);
  }
  // Tell how far he is; the answer says how much of it there is.
  async function save(b, last = false) {
    if (!b.info || b.info.key === undefined) return;
    saved = Date.now();
    const key = b.info.key, all = total(b), at = b.info.exact && all && b.at > all - 3 ? 0 : b.at;
    try {
      const r = await fetch("/api/read/place", { method: "POST", credentials: "same-origin", keepalive: last,
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({ page: b.page, key, at: Math.round(at * 100) / 100 }) });
      if (!r.ok || !b.info || b.info.key !== key) return;
      const d = await r.json();
      if (d.exact && d.seconds) { b.info.seconds = d.seconds; b.info.exact = true; }
      if (d.made !== null) b.made = d.exact ? null : d.made;
      paint(b); tellSystem();
    } catch { /* the next one tells */ }
  }

  // ─── playing ───
  function drop() {
    if (!now) return;
    const b = now;
    now = null; hers = false; b.wait = false;
    audio.pause();
    audio.removeAttribute("src"); audio.load();
    paint(b);
  }
  // Inside the tap: a phone lets nothing else start a sound.
  function play(b) {
    if (!b.info) return;
    clearTimeout(after); hers = false; b.error = "";
    if (now !== b || !audio.src || audio.error) {
      if (now && now !== b) { const was = now; audio.pause(); save(was); now = null; paint(was); }
      now = b; b.made = b.info.exact ? null : 0;
      b.start = b.at; saved = 0;
      audio.src = b.info.url + (b.at ? `#t=${b.at}` : "");
      audio.defaultPlaybackRate = speed;
    }
    quietOthers();
    audio.playbackRate = speed;
    b.wait = true;
    audio.play().catch((e) => { if (e.name === "NotAllowedError") { b.wait = false; paint(b); } });
    paint(b);
  }
  function pause() { clearTimeout(after); hers = false; audio.pause(); }
  async function seek(b, to) {
    if (b.made && to > b.made - 1) await save(b);   // there is more by now
    const end = b.made ? b.made - 1 : b.info.exact && total(b) ? total(b) - 0.5 : Infinity;   // not past what there is
    b.at = Math.max(0, Math.min(to, end));
    if (now === b && audio.readyState > 0) audio.currentTime = b.at;
    else b.start = b.at;
    if (now !== b) save(b);
    paint(b);
  }
  async function done() {
    const b = now;
    if (!b) return;
    audio.pause();
    drop();
    b.at = 0;
    await save(b);
    look(b);                                   // whole by now, or a newer text
  }
  audio.addEventListener("loadedmetadata", () => {
    if (now && now.start && Math.abs(audio.currentTime - now.start) > 1) audio.currentTime = now.start;
  });
  audio.addEventListener("timeupdate", () => {
    const b = now;
    if (!b || audio.readyState < 1 || audio.seeking) return;
    if (b.start) { if (Math.abs(audio.currentTime - b.start) > 2 && audio.currentTime < b.start) return; b.start = 0; }
    b.at = audio.currentTime;
    if (b.info.exact && total(b) && b.at >= total(b) - 0.2) return done();
    if (!audio.paused && Date.now() - saved > SAVE_MS) save(b);
    paint(b);
  });
  audio.addEventListener("playing", () => { if (now) { now.wait = false; paint(now); tellSystem(); } });
  audio.addEventListener("waiting", () => { if (now) { now.wait = true; paint(now); } });
  audio.addEventListener("play", () => { if (now) paint(now); });
  audio.addEventListener("pause", () => { if (now) { now.wait = false; paint(now); if (!audio.ended) save(now); } });
  audio.addEventListener("ended", async () => {
    const b = now;
    if (!b) return;
    await save(b);                             // it can be longer than its address said: go on in the whole one
    if (now === b && b.info.exact && total(b) - b.at > 3) {
      const at = b.at;
      drop(); await look(b); b.at = at; play(b);
    } else done();
  });
  audio.addEventListener("error", async () => {
    const b = now;
    if (!b || !audio.src || !audio.error) return;
    const at = b.at;
    drop();
    await look(b);                             // a restart, or the text has changed: the next tap goes on
    b.at = b.at || at;
    b.error = "The sound stopped. Tap to go on.";
    paint(b);
  });

  // The lock screen: what is being read, and its buttons.
  function tellSystem() {
    const ms = navigator.mediaSession;
    if (!ms || !now || audio.paused) return;
    try {
      ms.metadata = new MediaMetadata({ title: now.info.title || "Read aloud", artist: "Alice" });
      ms.setActionHandler("play", () => now && play(now));
      ms.setActionHandler("pause", pause);
      ms.setActionHandler("seekbackward", (d) => now && seek(now, now.at - (d.seekOffset || BACK_S)));
      ms.setActionHandler("seekforward", (d) => now && seek(now, now.at + (d.seekOffset || BACK_S)));
      if (total(now)) ms.setPositionState({ duration: Math.max(total(now), now.at), position: now.at, playbackRate: speed });
    } catch { /* not all of it is there everywhere */ }
  }

  // ─── one sound at a time ───
  const chat = () => $("#aliceChat");
  const elsewhere = () => [document, chat()?.shadowRoot].filter(Boolean).flatMap(r => [...r.querySelectorAll("audio, video")]).filter(m => m !== audio);
  function quietOthers() {
    elsewhere().forEach(m => m.pause());
    chat()?.stopSpeaking?.();
  }
  const other = (e) => { if (e.target !== audio && now && !audio.paused && !e.target.muted) pause(); };
  document.addEventListener("play", other, true);

  // ─── with a conversation on, or her voice in the chat ───
  function speaks(who) {
    if (!now) return;
    if (who === "they") { clearTimeout(after); hers = false; if (!audio.paused) audio.pause(); }
    else if (who === "she") { clearTimeout(after); if (!audio.paused) { audio.pause(); hers = talking; } }
    else if (hers) {
      clearTimeout(after);
      after = setTimeout(() => { if (hers && now) play(now); }, AFTER_HER_MS);
    }
  }
  document.addEventListener("alice-chat-conversation", (e) => { talking = !!e.detail.on; if (!talking) speaks("nobody"); });
  document.addEventListener("alice-chat-speaking", (e) => speaks(e.detail.who));

  // ─── pages ───
  function leave() { if (now) pause(); }
  function mount(box, page) {
    bars.forEach((b, x) => { if (b.seen && !x.isConnected) { if (now === b) drop(); bars.delete(x); } });   // its part of the page was built anew
    const had = bars.get(box);
    if (had && had.page === page) { look(had); return; }
    if (had && now === had) { audio.pause(); drop(); }
    box.replaceChildren();
    if (!page) { bars.delete(box); return; }
    const b = bar(box, page);
    bars.set(box, b);
    look(b);
  }
  window.consoleRead = { mount, leave };
  const HOME = { page: "#pageRead", review: "#reviewPage", about: "#aboutRead", "model-notes": "#mnRead" };
  document.addEventListener("console-tab", (e) => { if (now && !$(HOME[e.detail.name] || "#none")?.contains(now.box)) leave(); });
  window.addEventListener("pagehide", () => { if (now && !audio.paused) save(now, true); });
  document.addEventListener("DOMContentLoaded", () => {
    document.body.append(audio);
    chat()?.shadowRoot?.addEventListener("play", other, true);
  });
})();
