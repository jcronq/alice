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
  const NOTES_MAX = 8000;   // the servers cut off what is longer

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
      return (yes ? (doc && eachFile() ? "You sent your verdicts." : doc && talksFile() ? "You sent your picks." : "You approved this.") : status === "closed" ? "You asked for changes. This one is closed now." : "You asked for changes. It comes back to your list when there is something new to look at.")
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
  // A longer text stands on the page itself: a text file of the item called page.txt
  // (Markdown). A sound called read-aloud.mp3 is that text, read out: it comes first.
  const pageFile = () => (doc.files || []).find(f => f.name === "page.txt");
  const readFile = () => (doc.files || []).find(f => f.name === "read-aloud.mp3");
  function pageView(f, sound) {
    const box = el("div", { "data-testid": "review-text" }, el("p", { class: "dim" }, "Loading…"));
    fetch(fileUrl(f), { credentials: "same-origin" })
      .then(r => { if (!r.ok) throw new Error(); return r.text(); })
      .then(t => box.replaceChildren(untrusted(t)))
      .catch(() => box.replaceChildren(el("p", { class: "err", role: "alert" }, "The text didn't load. Reload the page to try again.")));
    return [sound && readAloud(sound), box];
  }
  function readAloud(f) {
    const label = () => audio.paused ? (audio.currentTime > 0 && !audio.ended ? "▶ Go on reading" : "▶ Read aloud") : "❚❚ Pause";
    const show = () => { btn.textContent = label(); };
    const audio = el("audio", { src: fileUrl(f), preload: "metadata", controls: true, "aria-label": "Read aloud", onpause: show, onended: show,
      onplay: (e) => { show(); document.querySelectorAll("#reviewPage audio, #reviewPage video").forEach(m => { if (m !== e.target) m.pause(); }); },
      onerror: () => { bad.hidden = false; } });
    const bad = el("p", { class: "err", role: "alert", hidden: true }, "The sound didn't load. Reload the page to try again.");
    const btn = el("button", { type: "button", class: "review-btn", "data-testid": "review-read",
      onclick: () => { if (audio.paused) audio.play().catch(() => { bad.hidden = false; }); else audio.pause(); } }, "▶ Read aloud");
    return el("div", { class: "review-file review-read" }, btn, audio, bad);
  }
  function filesView() {
    const groups = new Map();
    const inPage = pageFile() ? [pageFile(), readFile()] : [];
    for (const f of (doc.files || []).filter(f => !inPage.includes(f))) groups.set(f.group || "", [...(groups.get(f.group || "") || []), f]);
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
      const send = $("#picksSend");
      const count = () => talks.scenes.filter(s => (talkPicks[s.id] || {}).pick).length;
      const paint = () => { if (send) { send.disabled = !count(); $("#picksCount").textContent = `${count()} of ${talks.scenes.length} picked`; } };
      box.replaceChildren(...talks.scenes.map(s => talkScene(s, talks.question, paint)));
      if (send) send.notes = () => talkNotes(talks);
      paint();
    }).catch(() => { box.replaceChildren(el("p", { class: "err", role: "alert" }, "The talks didn't load. Reload the page to try again.")); });
    return box;
  }
  // Sends what was picked on the page as the notes of one answer. The page puts
  // notes() on the button and says in #picksCount how far he is.
  function notesAnswer(label) {
    const err = el("p", { class: "err", role: "alert", hidden: true });
    const fail = (text) => { err.textContent = text; err.hidden = false; };
    const rev = doc.rev, forSlug = slug;
    const btn = el("button", { type: "button", id: "picksSend", class: "review-btn", disabled: true, onclick: async () => {
      const notes = btn.notes();
      if (notes.length > NOTES_MAX) { fail(`Your remarks are ${notes.length - NOTES_MAX} characters too long together. Shorten some, then send again.`); return; }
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
      } finally { btn.disabled = false; btn.textContent = label; }
    } }, label);
    return [el("h3", {}, "Done?"), el("p", { class: "muted", id: "picksCount" }), el("div", { class: "review-answer-row" }, btn), err];
  }
  // Many files, each with a verdict of its own, one at a time: play it, tap a
  // verdict, and the next one plays. The data is a text file of the item called
  // each.txt:
  //   {question?, verdicts: ["Keep", …], together?: "Keep",
  //    items: [{id, name, group?, file: file name}]}
  // ``together`` names the verdict whose files he can play one after another.
  // Kept on this device until he sends them, like the picks above.
  const eachFile = () => (doc.files || []).find(f => f.name === "each.txt");
  const REMARK_MAX = 300;
  function eachView(file, sent) {
    const box = el("div", {}, el("p", { class: "dim" }, "Loading…"));
    const forSlug = slug, key = `review-each:${doc.slug}:${doc.rev}`;
    let kept = {};
    try { kept = JSON.parse(localStorage.getItem(key) || "{}"); } catch { /* private mode */ }
    fetch(fileUrl(file), { credentials: "same-origin" }).then(r => { if (!r.ok) throw new Error(r.status); return r.json(); }).then(data => {
      if (slug !== forSlug) return;
      box.replaceChildren(...eachPage(data, { at: "", given: {}, chosen: [], ...kept },
        (s) => { try { localStorage.setItem(key, JSON.stringify(s)); } catch { /* private mode */ } }, sent));
    }).catch(() => { box.replaceChildren(el("p", { class: "err", role: "alert" }, "The list didn't load. Reload the page to try again.")); });
    return box;
  }
  function eachPage(data, state, save, sent) {
    const items = data.items.map(i => ({ ...i, f: (doc.files || []).find(f => f.name === i.file) }));
    const urls = new Map(items.filter(i => i.f).map(i => [i.id, fileUrl(i.f)]));
    const given = (i) => (state.given[i.id] || {}).verdict || "";
    const remarkOf = (i) => (state.given[i.id] || {}).remark || "";
    const mine = (i) => state.given[i.id] || (state.given[i.id] = {});
    const isSound = (i) => !!i.f && i.f.kind === "audio";
    const left = () => items.filter(i => !given(i)).length;
    const groups = (list) => { const m = new Map(); list.forEach(i => m.set(i.group || "", [...(m.get(i.group || "") || []), i])); return [...m]; };
    let cur = items.find(i => i.id === state.at) || items.find(i => !given(i)) || items[0];

    // One player for all of them: a phone lets it start again by itself once he
    // has tapped it. The next few are fetched ahead, so a tap plays at once.
    let playing = null, queue = [], pause = null;
    const player = el("audio", { preload: "auto",
      onplay: () => document.querySelectorAll("#reviewPage audio, #reviewPage video").forEach(m => { if (m !== player) m.pause(); }),
      onloadedmetadata: () => { player.controls = player.duration > 5; },
      onended: () => { if (queue.length) pause = setTimeout(() => { if (player.isConnected && $("#reviewPage").offsetParent) play(queue.shift()); }, 350); else quiet(); },
      onpause: () => { if (player.paused && !player.ended) quiet(); },
      onerror: () => { if (playing) { bad.hidden = false; quiet(); } } });
    const bad = el("p", { class: "err", role: "alert", hidden: true }, "This one didn't load. Tap play to try again, or reload the page.");
    const fetched = new Set();
    function ahead(list) {
      for (const i of list) {
        if (!isSound(i) || fetched.has(i.id)) continue;
        fetched.add(i.id);
        fetch(urls.get(i.id), { credentials: "same-origin" }).then(r => { if (!r.ok) throw new Error(r.status); return r.blob(); })
          .then(b => { urls.set(i.id, URL.createObjectURL(b)); }).catch(() => { fetched.delete(i.id); });
      }
    }
    function play(i) {
      clearTimeout(pause);
      bad.hidden = true;
      playing = i;
      if (!sent && !inRow.dataset.on) { mine(i).plays = (mine(i).plays || 0) + 1; save(state); }   // how often he needed it says something, too
      player.src = urls.get(i.id);
      player.play().catch(e => { if (e.name === "NotAllowedError") quiet(); });
      paintPlaying();
    }
    function quiet() { clearTimeout(pause); queue = []; playing = null; paintPlaying(); }
    const stop = () => { queue = []; player.pause(); quiet(); };

    // ── one at a time
    const name = el("h3", { class: "each-name" }), count = el("span", { class: "each-left", "aria-live": "polite" });
    const bar = el("progress", { max: items.length, "aria-label": "How many are judged" });
    const stage = el("div", { class: "each-stage" });
    const playBtn = el("button", { type: "button", class: "review-btn each-play", onclick: () => { const on = playing === cur; stop(); if (!on) play(cur); } });
    let shownAt = 0;
    const verdicts = data.verdicts.map(v => el("button", { type: "button", class: "review-btn second", "data-verdict": v, disabled: sent, onclick: () => judge(v) }, v));
    const remark = el("input", { id: "each-remark", type: "text", maxlength: REMARK_MAX, autocomplete: "off", disabled: sent,
      oninput: () => { mine(cur).remark = remark.value; save(state); } });
    const back = el("button", { type: "button", class: "btn-link", onclick: () => show(items[items.indexOf(cur) - 1], true) }, "← Back");
    const skip = el("button", { type: "button", class: "btn-link", onclick: () => show(items[items.indexOf(cur) + 1], true) }, "Next →");
    const last = el("p", { class: "muted each-last", "aria-live": "polite" });
    const card = el("section", { class: "each-card" }, el("div", { class: "each-head" }, name, count), bar, stage, bad, player,
      data.question && el("p", { class: "each-question" }, data.question), el("div", { class: "each-verdicts" }, verdicts),
      el("label", { for: "each-remark" }, "A remark, if you like (write it before you tap):"), remark,
      el("div", { class: "each-steps" }, back, skip), last);
    function judge(v) {
      if (Date.now() - shownAt < 350) return;   // the second tap of a double one: not for the next file
      const was = cur;
      mine(was).verdict = v;
      last.textContent = `${was.name}: ${v}`;
      const n = items.indexOf(was), open = [...items.slice(n + 1), ...items.slice(0, n)].find(i => !given(i));
      if (open) show(open, true);
      else { stop(); save(state); paint(); last.textContent += ". All are judged."; }
    }
    function show(i, start) {
      cur = i; state.at = i.id; shownAt = Date.now();
      save(state);
      stop();
      bad.hidden = !!i.f;
      stage.replaceChildren(isSound(i) ? playBtn : i.f ? fileView(i.f) : "");
      player.controls = false;
      remark.value = remarkOf(i);
      paint();
      const n = items.indexOf(i);
      ahead(items.slice(n, n + 4));
      if (start && isSound(i)) play(i);
    }
    const jump = (i) => { show(i, true); card.scrollIntoView({ block: "start" }); };

    // ── all of them, to go back to one
    const cells = items.map(i => el("button", { type: "button", class: "each-cell", "data-id": i.id, onclick: () => jump(i) }, el("span", {}, i.name), el("small")));
    const all = el("details", { class: "each-all" }, el("summary", {}, `See all ${items.length} and go back to one`),
      groups(items).map(([g, list]) => [g && el("h4", {}, g), el("div", { class: "each-grid" }, list.map(i => cells[items.indexOf(i)]))]).flat());

    // ── the kept ones, one after another
    const together = el("section", { class: "each-together", hidden: true });
    const chosen = () => items.filter(i => given(i) === data.together && state.chosen.includes(i.id));
    const inRow = el("button", { type: "button", class: "review-btn", onclick: () => {
      const on = inRow.dataset.on;
      stop();
      if (on) return;
      const list = chosen().filter(isSound);
      inRow.dataset.on = "1"; queue = list.slice(1); play(list[0]);
    } });
    const now = el("div", { class: "each-now" });
    const besides = el("div", {});
    let lastInRow = null, builtFrom = null;
    function choose(ids, on) {
      state.chosen = on ? [...new Set([...state.chosen, ...ids])] : state.chosen.filter(id => !ids.includes(id));
      save(state); paintTogether();
      ahead(chosen());
    }
    function paintTogether() {
      const list = data.together ? items.filter(i => given(i) === data.together) : [];
      together.hidden = list.length < 2;
      const picked = chosen(), sounds = picked.filter(isSound), key = JSON.stringify([list.map(i => i.id), picked.map(i => i.id)]);
      if (key !== builtFrom) {
        const focus = together.contains(document.activeElement) && document.activeElement.dataset.key;
        builtFrom = key;
        together.replaceChildren(el("h3", {}, `“${data.together}”, side by side`),
          el("p", { class: "dim" }, list.some(isSound) ? "Tap the ones to compare, then play them one after another." : "Tap the ones to compare."),
          ...groups(list).flatMap(([g, some]) => {
            const ids = some.map(i => i.id), full = ids.every(id => state.chosen.includes(id));
            return [el("div", { class: "each-grouphead" }, el("h4", {}, g), el("button", { type: "button", class: "btn-link", "data-key": `all-${g}`, "aria-label": `${full ? "None" : "All"} of ${g || "them"}`, onclick: () => choose(ids, !full) }, full ? "None" : "All")),
              el("div", { class: "each-grid" }, some.map(i => el("button", { type: "button", class: "each-cell", "data-key": i.id, "data-choose": i.id, "aria-pressed": String(picked.includes(i)),
                onclick: () => choose([i.id], !picked.includes(i)) }, i.name)))];
          }),
          list.some(isSound) ? el("div", { class: "each-row" }, inRow, now) : "", besides);
        besides.replaceChildren(...picked.filter(i => i.f && !isSound(i)).map(i => el("div", {}, el("h4", {}, i.name), fileView(i.f))));
        if (focus) [...together.querySelectorAll("[data-key]")].find(b => b.dataset.key === focus)?.focus({ preventScroll: true });
      }
      const on = !!(playing && inRow.dataset.on);
      inRow.disabled = !on && !sounds.length;
      inRow.textContent = on ? "■ Stop" : sounds.length ? `▶ Play ${sounds.length === 1 ? "it" : `these ${sounds.length}`}` : "▶ Play";
      together.querySelectorAll("[data-choose]").forEach(b => b.classList.toggle("now", on && b.dataset.choose === playing.id));
      now.replaceChildren(...(lastInRow ? [el("span", {}, `${on ? "Now" : "Last"}: ${lastInRow.name}`), el("button", { type: "button", class: "btn-link", onclick: () => jump(lastInRow) }, "Go to it")] : []));
    }
    function paintPlaying() {
      if (!playing) delete inRow.dataset.on;
      else if (inRow.dataset.on) lastInRow = playing;
      const on = playing === cur;
      playBtn.textContent = on ? "■ Playing" : "▶ Play";
      playBtn.classList.toggle("on", on);
      paintTogether();
    }
    function paint() {
      const n = items.indexOf(cur), open = left();
      name.replaceChildren(cur.name, cur.group ? el("span", { class: "dim" }, ` ${cur.group}`) : "");
      count.textContent = open ? `${open} left` : "All judged";
      bar.value = items.length - open;
      verdicts.forEach(b => { const on = b.dataset.verdict === given(cur); b.classList.toggle("second", !on); b.setAttribute("aria-pressed", String(on)); });
      back.disabled = n === 0; skip.disabled = n === items.length - 1;
      cells.forEach((c, k) => { c.lastChild.textContent = given(items[k]) || "–"; c.classList.toggle("done", !!given(items[k])); c.setAttribute("aria-current", String(items[k] === cur)); });
      paintPlaying();
      const send = $("#picksSend");
      if (!send) return;
      send.disabled = open === items.length;
      send.notes = () => eachNotes(data, state);
      $("#picksCount").textContent = open === items.length ? "Nothing judged yet. Your verdicts stay on this device until you send them."
        : open ? `${items.length - open} of ${items.length} judged. You can stop and come back on this device, or send now: the other ${open} go out as “not judged”. You can send once.`
        : `All ${items.length} judged. You can send once.`;
    }
    show(cur, false);
    return [card, together, all];
  }
  // One line for each file, in the order of the page.
  function eachNotes(data, state) {
    const of = (i) => state.given[i.id] || {};
    const done = data.items.filter(i => of(i).verdict).length;
    return [`${done} of ${data.items.length} judged.`, ...data.items.map(i => {
      const remark = (of(i).remark || "").replace(/\s+/g, " ").trim();
      const plays = of(i).plays > 1 ? ` (played ${of(i).plays} times)` : "";
      return `${i.name}: ${of(i).verdict || "not judged"}${plays}${remark ? `. Remark: ${remark}` : ""}`;
    })].join("\n");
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
    const talks = talksFile(), each = eachFile();
    part("files", doc.files, talks || each ? () => null : filesView);
    part("answer", [!!settled, doc.rev, doc.approve_does, doc.changes_does], () => settled ? null : each ? notesAnswer("Send my verdicts") : talks ? notesAnswer("Send my picks") : answerForm());
    // After the answer part: the page fills in its button and count.
    part("body", [doc.markdown, (each || talks || pageFile() || {}).id, each && !!settled], () => each ? eachView(each, !!settled) : talks ? talksView(talks) : pageFile() ? pageView(pageFile(), readFile()) : doc.markdown ? untrusted(doc.markdown) : null);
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
    if (window.consoleApp?.opens(url)) return;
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
