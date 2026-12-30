// alice-console: what needs a yes. A bar on every view, a group on Tasks, and /approve/<id> with everything he says yes to
// and the two buttons. Data and answers: /api/approvals (backend/approvals.py). An answer goes out with the digest of what
// this page shows, so it can't count for anything else. Loaded after review.js and before nav.js and app.js.
(() => {
  "use strict";
  const $ = (s) => document.querySelector(s);
  const POLL_MS = 5000;
  const PATH = /^\/approve\/([0-9a-f-]{1,40})$/;
  const el = (tag, attrs = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") n.className = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v === true ? "" : v);
    }
    n.append(...kids.flat().filter((x) => x !== null && x !== undefined && x !== false));
    return n;
  };
  const day = (d) => d.toLocaleDateString([], { weekday: "long" });
  function until(s) {
    const d = new Date(s * 1000), t = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    return d.toDateString() === new Date().toDateString() ? t : `${day(d)}, ${t}`;
  }
  const size = (n) => (n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`);

  // ─── the bar and the list ───
  let waiting = [];
  function paintList() {
    const bar = $("#yesBar"), here = rid;
    const others = waiting.filter((v) => v.id !== here);
    bar.hidden = !others.length;
    if (others.length) {
      bar.href = others.length === 1 ? `/approve/${others[0].id}` : "/#tasks";
      $("#yesBarHead").textContent = others.length === 1 ? "Needs your yes" : `${others.length} things need your yes`;
      $("#yesBarTitle").textContent = others[0].title;
    }
    $("#yesGroup").hidden = !waiting.length;
    $("#yesCount").textContent = waiting.length || "";
    $("#yesList").replaceChildren(...waiting.map((v) => el("li", {}, el("a", { class: "task-card review-card", href: `/approve/${v.id}` },
      el("span", { class: "task-main" }, el("strong", { class: "task-title" }, v.title), el("span", { class: "task-ctx" }, v.does),
        el("span", { class: "task-meta dim" }, `until ${until(v.expires)}`)),
      el("span", { class: "review-open" }, "Look")))));
    if (waiting.length) document.body.classList.add("has-own-tasks");
    api.count = waiting.length;
    document.dispatchEvent(new CustomEvent("console-approvals"));
  }
  async function loadList() {
    if (document.hidden) return;
    try {
      const r = await fetch("/api/approvals", { credentials: "same-origin", cache: "no-store", redirect: "manual" });
      if (!r.ok) return;
      const d = await r.json();
      if (JSON.stringify(d.open) === JSON.stringify(waiting)) return;
      waiting = d.open;
      paintList();
    } catch { /* offline: the next look tries again */ }
  }

  // ─── the page ───
  let rid = "", shown = null, timer = null, busy = false, seen = "";

  function fileView(f) {
    const src = `/api/approvals/${rid}/file/${encodeURIComponent(f.id)}`;
    const bad = el("p", { class: "err", role: "alert", hidden: true }, "This one didn't load, or it changed after you were asked.");
    const onerror = () => { bad.hidden = false; };
    const media = { src, onerror, "aria-label": f.name };
    return el("figure", { class: "review-file" },
      el("figcaption", {}, el("strong", {}, f.name), ` ${size(f.bytes || 0)}`),
      f.kind === "image" ? el("img", { ...media, alt: f.name, class: "md-thumb", onclick: (e) => window.consoleOpenLightbox?.(e.target) })
        : f.kind === "audio" ? el("audio", { ...media, controls: true, preload: "metadata" })
        : f.kind === "video" ? el("video", { ...media, controls: true, playsinline: true, preload: "metadata" })
        : el("a", { class: "review-btn second", href: src, target: "_blank", rel: "noopener" }, f.kind === "document" ? `Open ${f.name}` : `Download ${f.name}`),
      bad);
  }
  const SETTLED = { approved: "You approved this.", declined: "You declined this. Nothing happens.", expired: "Nobody answered in time, so it is a no. Nothing happens.",
    withdrawn: "This isn't needed any more. Nothing happens." };
  function render(v) {
    const says = v.state === "open" ? "" : v.answer && v.answer.via === "signal" ? "You answered this on Signal." : SETTLED[v.state];
    const err = el("p", { class: "err", role: "alert", id: "yesErr", hidden: true });
    const buttons = ["Decline", "Approve"].map((name) => el("button", { type: "button", class: `review-btn${name === "Decline" ? " second" : ""}`,
      "data-answer": name.toLowerCase(), onclick: () => answer(name.toLowerCase(), v, err) }, name));
    $("#yesView").replaceChildren(...[
      el("h2", {}, v.title),
      says ? el("div", { class: "review-box" }, el("p", { "data-testid": "yes-settled" }, says),
        v.state === "withdrawn" && v.replaced_by && el("p", {}, el("a", { href: `/approve/${v.replaced_by}` }, "There is a newer one: look at that"))) : null,
      el("div", { class: "review-box yes-does" }, el("h3", {}, says ? "What it was about" : "If you approve"), el("p", {}, v.does),
        v.why && el("p", { class: "muted" }, v.why),
        v.text.length > 400 && v.files.length ? el("p", { class: "muted" }, `${v.files.length === 1 ? "A file is" : `${v.files.length} files are`} further down.`) : null),
      v.text ? el("section", {}, el("h3", {}, "Word for word"), el("blockquote", { class: "yes-text" }, v.text)) : null,
      v.files.length ? el("section", {}, el("h3", {}, v.files.length === 1 ? "The file" : "The files"), v.files.map(fileView)) : null,
      says ? null : el("div", { class: "yes-answer" }, err, el("div", { class: "review-answer-row" }, buttons),
        el("p", { class: "muted" }, `No answer by ${until(v.expires)} is a no.`)),
    ].filter(Boolean));
  }
  function message(text) { $("#yesView").replaceChildren(el("p", { class: "muted" }, text)); }

  async function answer(action, v, err) {
    if (busy) return;
    busy = true; err.hidden = true;
    const btns = document.querySelectorAll("#yesView [data-answer]");
    btns.forEach((b) => { b.disabled = true; });
    try {
      const r = await fetch(`/api/approvals/${v.id}/answer`, { method: "POST", credentials: "same-origin", redirect: "manual",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action, digest: v.digest }) });
      if (r.ok) { shown = null; waiting = waiting.filter((x) => x.id !== v.id); }
      else {
        const j = await r.json().catch(() => ({}));
        err.textContent = r.type === "opaqueredirect" || r.status === 401 ? "You were signed out. Reload the page to sign in, then answer again."
          : typeof j.detail === "string" ? j.detail : "That didn't go through. Try again.";
        err.hidden = false;
      }
      if (r.ok || r.status === 409) { if (r.ok) paintList(); busy = false; await load(r.status === 409); }
    } catch {
      err.textContent = "The connection dropped. Reload the page to see if your answer went through."; err.hidden = false;
    } finally { busy = false; btns.forEach((b) => { b.disabled = false; }); }
  }

  // ``keep``: an error is on the page; it is only drawn anew if something else is true now.
  async function load(keep) {
    const want = rid;
    if (!want || busy) return;
    let r = null, v = null;
    try {
      r = await fetch(`/api/approvals/${want}`, { credentials: "same-origin", cache: "no-store" });
      if (r.ok) v = await r.json();
    } catch { /* below */ }
    if (rid !== want || busy) return;
    if (r && r.status === 401 && !shown) { location.href = `/login?next=${encodeURIComponent(location.pathname)}`; return; }
    if (v) {
      const key = JSON.stringify(v);
      if (key !== shown) { const note = keep && $("#yesErr") && !$("#yesErr").hidden ? $("#yesErr").textContent : ""; shown = key; render(v);
        if (note && $("#yesErr")) { $("#yesErr").textContent = note; $("#yesErr").hidden = false; } }
      if (v.state === "open" && seen !== want && !document.hidden) {
        seen = want;
        fetch(`/api/approvals/${want}/seen`, { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: "{}" }).catch(() => { seen = ""; });
      }
    } else if (r && r.status === 404) { shown = null; message("There is nothing here for you. It may be long over."); }
    else if (!shown) message("This can't be loaded right now. Trying again…");
  }
  function sync() {
    clearInterval(timer); timer = null;
    if (!rid || document.hidden) return;
    load();
    timer = setInterval(load, POLL_MS);
  }
  function open(id, push) {
    const url = `/approve/${id}`;
    if (window.consoleApp?.opens(url)) return;
    if (push && location.pathname !== url) history.pushState(null, "", url);
    if (rid !== id) { rid = id; shown = null; message("Loading…"); window.scrollTo(0, 0); }
    window.consoleActivateTab("approve", url);
    paintList(); sync();
  }
  document.addEventListener("console-tab", (e) => {
    if (e.detail.name === "approve") document.querySelectorAll('.tab[data-tab="tasks"]').forEach((t) => t.classList.add("active"));
    else if (rid) { rid = ""; shown = null; document.querySelectorAll("#yesPage audio, #yesPage video").forEach((m) => m.pause()); paintList(); sync(); }
  });
  document.addEventListener("visibilitychange", () => { sync(); loadList(); });
  document.addEventListener("click", (e) => {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const a = e.composedPath().find((n) => n instanceof HTMLAnchorElement && n.hasAttribute("href"));
    const m = a && a.target !== "_blank" && a.origin === location.origin && PATH.exec(a.pathname);
    if (m) { e.preventDefault(); open(m[1], true); }
  });
  window.addEventListener("popstate", () => { const m = PATH.exec(location.pathname); if (m) open(m[1], false); });
  const api = window.consoleApprovals = { count: 0, open, path: () => (PATH.exec(location.pathname) || [])[1] || "" };
  loadList();
  setInterval(loadList, POLL_MS);
})();
