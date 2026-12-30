// alice-console review pages: /review/<slug>, what the owner is asked to look
// at, with everything the status site's own page has (summary, the question,
// clips, pictures, his answer). Data and answers go through /api/review/*
// (backend/review.py) to the status site; nothing is kept here.
//
// Also window.consoleLink: turns an address on the home-only status site into
// the console page with the same content, so a link in the chat or on the
// Tasks tab works away from home too. Loaded before nav.js and app.js.
(() => {
  "use strict";
  const $ = (s, r = document) => r.querySelector(s);
  const POLL_MS = 5000;
  const SLUG = /^[a-z0-9][a-z0-9-]*$/i;

  // ─── addresses ───
  // Private and link-local addresses, and names only a home network knows.
  const HOME_HOST = /^(?:10\.|127\.|192\.168\.|169\.254\.|172\.(?:1[6-9]|2\d|3[01])\.|\[(?:::1\]|f[cd][0-9a-f]{2}:|fe80:))|^[^.:[\]]+$|\.(?:local|lan|internal|localdomain|home\.arpa)$/i;
  const consolePage = (p) => p.startsWith("review-") && SLUG.test(p.slice(7)) ? `/review/${p.slice(7)}`
    : p === "chat" ? "/#chat"
    : p === "overview" || p === "index" ? "/#tasks"
    : SLUG.test(p) ? `/#page/${p}` : "";
  // href → {url, inApp, homeOnly}. ``onSite``: the text comes from the status
  // site, so a relative address (``?p=…``, ``#…``) is relative to that site.
  function consoleLink(href, { onSite = false } = {}) {
    const raw = String(href || "").trim();
    const keep = { url: raw, inApp: false, homeOnly: false };
    if (!/^https?:\/\//i.test(raw)) {
      const m = /^(?:\/?\?p=([^&#]+)|#(.+))/.exec(raw);
      const page = m && (m[1] || (onSite || /^#review-/.test(raw) ? m[2] : ""));
      const url = page ? consolePage(page) : "";
      return url ? { url, inApp: true, homeOnly: false } : keep;
    }
    let u;
    try { u = new URL(raw); } catch { return keep; }
    if (u.origin === location.origin) {
      const here = u.pathname + u.search + u.hash;
      return routeOf(here) ? { url: here, inApp: true, homeOnly: false } : keep;
    }
    if (!HOME_HOST.test(u.hostname)) return keep;
    const page = u.pathname === "/" ? u.searchParams.get("p") || (/^#review-/.test(u.hash) ? u.hash.slice(1) : "") : "";
    const url = page ? consolePage(page) : "";
    return url ? { url, inApp: true, homeOnly: false } : { ...keep, homeOnly: true };
  }
  const routeOf = (url) => /^\/(?:review\/([A-Za-z0-9_-]+)$|#(?:(page)\/([a-z0-9-]+)|(chat|tasks|activity))$)/.exec(url);
  // Rewrite a rendered link in place.
  function fixAnchor(a, opts) {
    const l = consoleLink(a.getAttribute("href"), opts);
    if (l.homeOnly) { a.classList.add("home-only"); a.title = "Only opens on your home network"; }
    if (!l.inApp) return l;
    if (a.textContent.trim() === a.getAttribute("href")) a.textContent = new URL(l.url, location.origin).href;
    a.setAttribute("href", l.url);
    a.removeAttribute("target"); a.removeAttribute("rel");
    return l;
  }
  window.consoleLink = consoleLink;
  window.consoleFixAnchor = fixAnchor;

  // Open an address of ours without reloading the app. False = not one.
  function go(url) {
    const m = routeOf(url);
    if (!m) return false;
    if (m[1]) open(m[1], true);
    else if (m[2]) window.consoleOpenPage?.(m[3]);
    else window.consoleActivateTab(m[4]);
    return true;
  }
  // composedPath: links inside <alice-chat>'s shadow tree count too.
  document.addEventListener("click", (e) => {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const a = e.composedPath().find(n => n instanceof HTMLAnchorElement && n.hasAttribute("href"));
    if (!a || a.hasAttribute("download") || a.target === "_blank" || a.origin !== location.origin) return;
    if (go(a.pathname + a.search + a.hash)) e.preventDefault();
  });
  window.addEventListener("popstate", () => {
    const url = location.pathname + location.hash;
    const m = routeOf(url);
    if (m && m[1]) open(m[1], false);
    else if (m) go(url);
  });

  // ─── the page ───
  const el = (tag, attrs = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") n.className = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v === true ? "" : v);
    }
    n.append(...kids.flat().filter(x => x !== null && x !== undefined && x !== false));
    return n;
  };
  // Markdown from a plan note or a player's bug report: only plain formatting
  // and web links get through. The template is inert, so nothing in it runs.
  const PLAIN_TAGS = new Set(("P BR HR H1 H2 H3 H4 H5 H6 UL OL LI A STRONG EM DEL CODE PRE " +
    "BLOCKQUOTE TABLE THEAD TBODY TR TH TD").split(" "));
  function untrusted(md) {
    const box = el("div", { class: "md-page" });
    if (!window.marked) { box.textContent = md; return box; }
    const tpl = document.createElement("template");
    tpl.innerHTML = window.marked.parse(String(md), { gfm: true });
    for (const n of [...tpl.content.querySelectorAll("*")]) {
      if (!PLAIN_TAGS.has(n.tagName)) { n.replaceWith(n.textContent || ""); continue; }
      for (const a of [...n.attributes]) {
        if (!(a.name === "href" && /^(https?:\/\/|#|\/?\?p=)/i.test(a.value))) n.removeAttribute(a.name);
      }
    }
    tpl.content.querySelectorAll("a[href]").forEach(a => {
      if (!fixAnchor(a, { onSite: true }).inApp) { a.target = "_blank"; a.rel = "noopener noreferrer"; }
    });
    tpl.content.querySelectorAll("table").forEach(t => {
      const wrap = el("div", { class: "md-table-wrap" });
      t.before(wrap); wrap.append(t);
    });
    box.append(tpl.content);
    return box;
  }

  let slug = "";          // the open page; "" = none
  let doc = null;         // last /api/review payload
  let lastText = null;    // its JSON; null = nothing shown yet
  let answered = null;    // {rev, action, notes} given on this visit
  let timer = null;
  const parts = new Map();   // part name → what it was last built from

  // Rebuild a part only when its input changed: a poll must not cut off a clip
  // that is playing or wipe what he is typing.
  function part(name, input, build) {
    const key = JSON.stringify(input);
    if (parts.get(name) === key) return;
    parts.set(name, key);
    $(`#review-${name}`).replaceChildren(...[build()].flat().filter(Boolean));
  }
  const ago = (iso) => {
    const m = Math.max(0, Math.round((Date.now() - Date.parse(iso)) / 60000));
    if (isNaN(m)) return "";
    return m < 1 ? "just now" : m < 60 ? `${m} min ago` : m < 2880 ? `${Math.round(m / 60)} h ago` : `${Math.round(m / 1440)} days ago`;
  };
  function settledText() {
    const mine = answered && (!doc || answered.rev === doc.rev) ? answered : null;
    const status = doc ? doc.status : "";
    const a = mine || (doc && doc.answer);
    // An answered item can be closed later: it still says what he answered.
    if (a || status === "approved" || status === "changes") {
      const yes = a ? a.action === "approve" : status === "approved";
      return (yes ? (doc && talksFile() ? "You sent your picks." : "You approved this.") : status === "closed" ? "You asked for changes. This one is closed now." : "You asked for changes. It comes back to your list when there is something new to look at.")
        + (a && a.notes ? `\nYou wrote: ${a.notes}` : "");
    }
    return status === "closed" ? "This was taken off your list. Nothing to do here." : "";
  }

  // One thing to look at or listen to. Starting one clip stops the others.
  function fileView(f) {
    const src = `/api/review/${encodeURIComponent(doc.slug)}/file/${encodeURIComponent(f.id)}`;
    const name = f.caption || f.text || f.name;
    const bad = el("p", { class: "err", role: "alert", hidden: true }, "This one didn't load. Reload the page to try again.");
    const onerror = () => { bad.hidden = false; };
    const onplay = (e) => document.querySelectorAll("#reviewPage audio, #reviewPage video").forEach(m => { if (m !== e.target) m.pause(); });
    const media = { src, onerror, preload: "metadata", controls: true, "aria-label": name, onplay };
    return el("figure", { class: "review-file" },
      f.caption || f.text ? el("figcaption", {},
        f.caption && el("strong", {}, f.caption), f.text && el("blockquote", {}, f.text)) : null,
      f.kind === "audio" ? el("audio", media)
        : f.kind === "video" ? el("video", { ...media, playsinline: true })
        : f.kind === "image" ? el("img", { src, alt: name, class: "md-thumb", loading: "lazy", onerror, onclick: (e) => window.consoleOpenLightbox?.(e.target) })
        : el("a", { class: "review-btn second", href: src, target: "_blank", rel: "noopener" }, `Open ${f.name}`),
      bad);
  }
  function filesView() {
    const groups = new Map();
    for (const f of doc.files || []) groups.set(f.group || "", [...(groups.get(f.group || "") || []), f]);
    return [...groups].map(([name, files]) => el("section", {}, name && el("h3", {}, name), files.map(fileView)));
  }
  // Versions of the same conversations, side by side and unlabelled: he reads
  // (or taps his way through) each, picks one per scene, and only then sees how
  // each was made. The data is a text file of the item called talks.txt:
  //   {question, scenes: [{id, title, intro, versions: [{label, method, parts: [part]}]}]}
  //   part: {title?, note?, audio?: file name} and one of
  //     nodes: {n1: {npc, options: [{text, to}], rejoin?, end?}}   tapped through, from n1
  //     script: [{npc} | {you, others: []}]                        read from top to bottom
  // His picks stay on this device until he sends them, as the notes of his answer.
  const talksFile = () => (doc.files || []).find(f => f.name === "talks.txt");
  const fileUrl = (f) => `/api/review/${encodeURIComponent(doc.slug)}/file/${encodeURIComponent(f.id)}`;
  let talkPicks = {};
  const picksKey = () => `review-talks:${doc.slug}:${doc.rev}`;
  function savePicks() { try { localStorage.setItem(picksKey(), JSON.stringify(talkPicks)); } catch { /* private mode */ } }

  // A tree of pieces → the ones shown so far, and the answers to tap.
  function talkTree(nodes) {
    const box = el("div", { class: "talk" });
    const own = (id) => (nodes[id].options || []).map((o, i) => ({ ...o, key: `${id}.${i}` }));
    const answersAfter = (id, used) => (nodes[id].rejoin ? answersAfter(nodes[id].rejoin, used) : own(id)).filter(o => o.to && !used.has(o.key));
    function start() {
      const used = new Set();
      box.replaceChildren();
      (function say(id, jump) {
        const piece = el("p", { class: "talk-npc", tabindex: "-1" }, nodes[id].npc);
        box.append(piece);
        if (jump) piece.focus({ preventScroll: true });
        const opts = nodes[id].end ? [] : answersAfter(id, used);
        if (!opts.length) {
          box.append(el("div", { class: "talk-end" }, el("span", { class: "dim" }, "The talk ends here."),
            el("button", { type: "button", class: "btn-link", onclick: () => { start(); box.scrollIntoView({ block: "start" }); } }, "Start again")));
          return;
        }
        const row = el("div", { class: "talk-options" }, opts.map(o => el("button", { type: "button", class: "talk-option", onclick: () => {
          used.add(o.key);
          row.replaceWith(el("p", { class: "talk-you" }, o.text));
          say(o.to, true);
        } }, o.text)));
        box.append(row);
      })("n1", false);
    }
    start();
    return box;
  }
  const talkScript = (lines) => el("div", { class: "talk" }, lines.flatMap(l => l.npc !== undefined ? el("p", { class: "talk-npc" }, l.npc) : [
    el("p", { class: "talk-you" }, l.you),
    (l.others || []).length ? el("p", { class: "talk-others" }, "Could also have said: ", l.others.join(" / ")) : null].filter(Boolean)));

  function talkScene(scene, question, onPick) {
    const views = scene.versions.map(v => el("div", { role: "tabpanel", hidden: true, "aria-label": `Version ${v.label}` }, (v.parts || []).map(p => {
      const clip = p.audio && (doc.files || []).find(f => f.name === p.audio);
      return el("div", { class: "talk-part" }, p.title && el("h4", {}, p.title), p.note && el("p", { class: "dim" }, p.note),
        clip && el("figure", { class: "review-file" }, el("figcaption", { class: "dim" }, p.nodes ? "Listen to one way through:" : "Listen:"),
          el("audio", { src: fileUrl(clip), controls: true, preload: "none", "aria-label": `Version ${v.label}, read aloud`,
            onplay: (e) => document.querySelectorAll("#reviewPage audio").forEach(m => { if (m !== e.target) m.pause(); }) })),
        p.nodes ? talkTree(p.nodes) : talkScript(p.script || []));
    })));
    const tabs = scene.versions.map((v, i) => el("button", { type: "button", role: "tab", class: "talk-tab", onclick: () => show(i) }, v.label));
    function show(i) {
      views.forEach((n, k) => { n.hidden = k !== i; n.querySelectorAll("audio").forEach(m => { if (k !== i) m.pause(); }); });
      tabs.forEach((n, k) => n.setAttribute("aria-selected", String(k === i)));
    }
    show(0);
    const mine = () => talkPicks[scene.id] || (talkPicks[scene.id] = {});
    const reveal = el("div", { class: "talk-reveal", "aria-live": "polite" });
    const choices = [...scene.versions.map(v => v.label), "none"].map(label => el("button", { type: "button", class: "review-btn second", "data-pick": label, onclick: () => {
      if (!mine().first) mine().first = label;   // what he chose before he knew
      mine().pick = label; savePicks(); paint(); onPick();
    } }, label === "none" ? "Can't tell" : label));
    function paint() {
      const { pick } = mine();
      choices.forEach(b => { const on = b.dataset.pick === pick; b.classList.toggle("second", !on); b.setAttribute("aria-pressed", String(on)); });
      reveal.replaceChildren(...(pick ? [el("p", {}, el("strong", {}, "How they were made")), ...scene.versions.map(v => el("p", {}, el("strong", {}, `${v.label}: `), v.method))] : []));
    }
    const remark = el("textarea", { id: `talk-remark-${scene.id}`, maxlength: 1500, oninput: (e) => { mine().remark = e.target.value; savePicks(); } });
    remark.value = mine().remark || "";
    paint();
    return el("section", { class: "talk-scene", "data-scene": scene.id }, el("h3", {}, scene.title), scene.intro && el("p", {}, scene.intro),
      el("div", { class: "talk-tabs", role: "tablist", "aria-label": "Versions" }, tabs), views,
      el("div", { class: "review-box" }, el("p", {}, el("strong", {}, question)), el("div", { class: "talk-choices" }, choices), reveal,
        el("label", { for: remark.id }, "A remark, if you like:"), remark));
  }
  // The notes that go out with his answer.
  function talkNotes(talks) {
    return talks.scenes.map(s => {
      const p = talkPicks[s.id] || {}, how = (l) => { const v = s.versions.find(x => x.label === l); return v ? `${l} (${v.method})` : "can't tell"; };
      return `${s.title}: ${p.pick ? how(p.first) : "no pick"}${p.pick && p.pick !== p.first ? `, changed after the reveal to ${how(p.pick)}` : ""}${(p.remark || "").trim() ? `\n  Remark: ${p.remark.trim()}` : ""}`;
    }).join("\n");
  }
  function talksView(file) {
    const box = el("div", {}, el("p", { class: "dim" }, "Loading…"));
    const forSlug = slug;
    try { talkPicks = JSON.parse(localStorage.getItem(picksKey()) || "{}"); } catch { talkPicks = {}; }
    fetch(fileUrl(file), { credentials: "same-origin" }).then(r => { if (!r.ok) throw new Error(r.status); return r.json(); }).then(talks => {
      if (slug !== forSlug) return;
      const send = $("#talksSend");
      const count = () => talks.scenes.filter(s => (talkPicks[s.id] || {}).pick).length;
      const paint = () => { if (send) { send.disabled = !count(); $("#talksCount").textContent = `${count()} of ${talks.scenes.length} picked`; } };
      box.replaceChildren(...talks.scenes.map(s => talkScene(s, talks.question, paint)));
      if (send) send.talkNotes = () => talkNotes(talks);
      paint();
    }).catch(() => { box.replaceChildren(el("p", { class: "err", role: "alert" }, "The talks didn't load. Reload the page to try again.")); });
    return box;
  }
  function talksAnswer() {
    const err = el("p", { class: "err", role: "alert", hidden: true });
    const fail = (text) => { err.textContent = text; err.hidden = false; };
    const rev = doc.rev, forSlug = slug;
    const btn = el("button", { type: "button", id: "talksSend", class: "review-btn", disabled: true, onclick: async () => {
      const notes = btn.talkNotes();
      err.hidden = true; btn.disabled = true; btn.textContent = "Sending…";
      try {
        const r = await fetch(`/api/review/${encodeURIComponent(forSlug)}/answer`, { method: "POST", credentials: "same-origin",
          headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action: "approve", notes, rev }) });
        if (r.status === 401) { fail("You were signed out. Your picks are kept here: reload the page to sign in, then send again."); return; }
        const j = await r.json().catch(() => ({}));
        if (!r.ok) { fail(`That didn't go through: ${j.detail || `error ${r.status}`}.`); return; }
        if (slug !== forSlug) return;
        answered = { rev, action: "approve", notes };
        render();
        $("#review-ask").scrollIntoView({ block: "center" });
      } catch {
        fail("The connection dropped. Reload the page to see whether your answer went through.");
      } finally { btn.disabled = false; btn.textContent = "Send my picks"; }
    } }, "Send my picks");
    return [el("h3", {}, "Done?"), el("p", { class: "dim", id: "talksCount" }), el("div", { class: "review-answer-row" }, btn), err];
  }
  function mainLink() {
    if (!doc.link) return null;
    const a = el("a", { class: "review-btn", href: doc.link.url, "data-testid": "review-link" }, doc.link.label);
    if (!fixAnchor(a, { onSite: true }).inApp) { a.target = "_blank"; a.rel = "noopener noreferrer"; }
    return el("p", {}, a);
  }
  function answerForm() {
    const notes = el("textarea", { id: "reviewNotes", maxlength: 8000 });
    const err = el("p", { class: "err", role: "alert", hidden: true });
    const approve = el("button", { type: "button", class: "review-btn", "data-testid": "review-approve", onclick: () => send("approve") }, "Approve");
    const change = el("button", { type: "button", class: "review-btn second", "data-testid": "review-changes", onclick: () => send("modify") }, "Ask for changes");
    const rev = doc.rev, forSlug = slug;
    const fail = (text) => { err.textContent = text; err.hidden = false; };
    async function send(action) {
      const text = notes.value.trim();
      err.hidden = true;
      if (action === "modify" && !text) { fail("Write what should change first."); notes.focus(); return; }
      const btn = action === "approve" ? approve : change, label = btn.textContent;
      approve.disabled = change.disabled = true;
      btn.textContent = "Sending…";
      try {
        const r = await fetch(`/api/review/${encodeURIComponent(forSlug)}/answer`, {
          method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action, notes: text, rev }),
        });
        if (r.status === 401) { fail("You were signed out. Copy what you wrote, then reload the page to sign in."); return; }
        const j = await r.json().catch(() => ({}));
        if (!r.ok) { fail(`That didn't go through: ${j.detail || `error ${r.status}`}.`); return; }
        if (slug !== forSlug) return;
        answered = { rev, action, notes: text };
        render();
        $("#review-ask").scrollIntoView({ block: "center" });
      } catch {
        fail("The connection dropped. Reload the page to see whether your answer went through.");
      } finally {
        approve.disabled = change.disabled = false;
        btn.textContent = label;
      }
    }
    return [
      el("h3", {}, "Your answer"),
      doc.approve_does && el("p", {}, el("strong", {}, "Approve: "), doc.approve_does),
      el("p", {}, el("strong", {}, "Ask for changes: "), doc.changes_does || "It is changed the way you say, and it comes back here."),
      el("label", { for: "reviewNotes" }, "What should change? (With Approve, a note if you like.)"),
      notes, el("div", { class: "review-answer-row" }, approve, change), err,
    ];
  }
  function message(text) {
    parts.clear();
    for (const p of ["head", "ask", "link", "files", "body", "answer", "technical"]) $(`#review-${p}`).replaceChildren();
    $("#review-ask").append(el("p", { "data-testid": "review-settled" }, text));
  }
  function render() {
    // An answered bug or to-do has no page any more: keep saying what he chose.
    if (!doc) return message(settledText() || "There is nothing to review here any more.");
    const settled = settledText();
    part("head", [doc.title, doc.summary, doc.asked_at], () => [
      el("h2", {}, doc.title || ""),
      doc.asked_at && el("p", { class: "dim" }, `Asked ${ago(doc.asked_at)}`),
      doc.summary && el("p", { class: "review-prose", "data-testid": "review-summary" }, doc.summary)]);
    part("ask", [settled, doc.ask], () => settled ? el("p", { "data-testid": "review-settled" }, settled) : [
      el("h3", {}, "What I need from you"), el("p", {}, doc.ask || ""),
      el("button", { type: "button", class: "btn-link", onclick: () => $("#review-answer").scrollIntoView({ behavior: "smooth" }) }, "Go to your answer ↓")]);
    part("link", doc.link, mainLink);
    const talks = talksFile();
    part("files", doc.files, talks ? () => null : filesView);
    part("answer", [!!settled, doc.rev, doc.approve_does, doc.changes_does], () => settled ? null : talks ? talksAnswer() : answerForm());
    // After the answer part: its button shows how many scenes are picked.
    part("body", [doc.markdown, talks && talks.id], () => talks ? talksView(talks) : doc.markdown ? untrusted(doc.markdown) : null);
    part("technical", doc.technical, () => (doc.technical || []).length ? ["Technical details: ",
      ...doc.technical.flatMap((l, i) => [i ? ", " : "", el("a", { href: l.url, target: "_blank", rel: "noopener noreferrer" }, l.label)])] : null);
  }

  async function load() {
    const want = slug;
    let r, text;
    try {
      r = await fetch(`/api/review/${encodeURIComponent(want)}`, { credentials: "same-origin", cache: "no-store" });
      text = r.ok ? await r.text() : "";
    } catch { r = null; }
    if (slug !== want) return;
    if (r && r.status === 401 && lastText === null) { location.href = `/login?next=${encodeURIComponent(location.pathname)}`; return; }
    if (r && (r.ok || r.status === 404)) {
      if (text === lastText) return;
      lastText = text;
      doc = text ? JSON.parse(text) : null;
      render();
    } else if (lastText === null) {   // later on: keep what is shown, the next look tries again
      message(r && r.status === 403 ? "This page isn't available for your account." : "This page can't be loaded right now. Trying again…");
    }
  }
  function sync() {
    clearInterval(timer); timer = null;
    if (!slug || document.hidden) return;
    load();
    timer = setInterval(load, POLL_MS);
  }
  document.addEventListener("visibilitychange", sync);

  function open(s, push) {
    // A line of the to-do list has no page of its own here: show it on Tasks.
    const item = /^(task|ask)-(.+)$/.exec(s);
    if (item) { window.consoleOpenTodo?.(item[1], item[1] === "task" ? s : item[2]); return; }
    const url = `/review/${s}`;
    if (push && location.pathname !== url) history.pushState(null, "", url);
    window.consoleActivateTab("review", url);
    if (slug !== s) {
      slug = s; doc = lastText = answered = null;
      message("Loading…");
      window.scrollTo(0, 0);
    }
    sync();
  }
  document.addEventListener("console-tab", (e) => {
    const here = e.detail.name === "review";
    // The review page belongs to Tasks: keep that tab lit.
    if (here) document.querySelectorAll('.tab[data-tab="tasks"]').forEach(t => t.classList.add("active"));
    else if (slug) {
      slug = "";
      document.querySelectorAll("#reviewPage audio, #reviewPage video").forEach(m => m.pause());
      sync();
    }
  });
  window.consoleReviewPath = () => (/^\/review\/([A-Za-z0-9_-]+)$/.exec(location.pathname) || [])[1] || "";
  window.consoleOpenReview = open;
})();
