// alice-console primary nav.
//
// Primary nav = Chat · Tasks · Activity · <Alice-published pages>.
// Machinery (Config/Services/Inference/Models/Credentials) + Profile +
// "What Alice knows about you" + Sign out live in the avatar menu.
// Phone (≤720px): bottom tab bar (Chat/Tasks/Activity/Pages), avatar top-right.
//
// Loaded BEFORE app.js so it can stash the initial #page/<slug> hash
// (app.js's bootstrap replaceState()s the hash synchronously).
(() => {
  "use strict";
  const initialHash = location.hash;
  const $ = (s, r = document) => r.querySelector(s);
  const esc = (t) => String(t ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const MAX_TOP_PAGES = 4;
  const TITLES = { chat: "Chat", tasks: "Tasks", activity: "Activity", pages: "Pages", about: "About you",
                   review: "Review", config: "Config", services: "Services", inference: "Inference",
                   models: "Models", "model-notes": "Model notes", credentials: "Credentials", account: "Profile", secrets: "Secrets" };
  // Review pages in the menu: so many of each kind at first, then more on request.
  const REVIEWS_SHOWN = 5, REVIEWS_STEP = 20;
  const NO_REVIEWS = { waiting: [], done: [], done_total: 0 };
  let pages = [];
  let reviews = NO_REVIEWS;
  let allWaiting = false, doneShown = REVIEWS_SHOWN;
  let currentReview = null;
  let currentPage = null;
  let owner = true;   // set from /api/me; Activity polling is owner-only

  // iOS home-screen app (navigator.standalone is iOS-only): style.css gives
  // <html> a screen-tall min-height there, which is what makes iOS 26 grow
  // the short launch viewport to the whole screen (no band under the tab
  // bar). Browser tabs, Android and desktop never get the class.
  if (navigator.standalone === true) document.documentElement.classList.add("pwa-standalone");

  const getJSON = async (u) => {
    const r = await fetch(u, { credentials: "same-origin" });
    if (!r.ok) throw new Error(`${u}: ${r.status}`);
    return r.json();
  };
  const ago = (iso) => {
    const t = Date.parse(iso); if (!t) return "";
    const m = Math.max(0, Math.round((Date.now() - t) / 60000));
    if (m < 60) return `${m}m ago`;
    const h = Math.round(m / 60); if (h < 48) return `${h}h ago`;
    return `${Math.round(h / 24)}d ago`;
  };
  // Markdown → HTML, then strip anything active (script/iframe/on*= /
  // javascript: URLs). Page + vault content is Alice-authored, but it is
  // still text we didn't write; links open in a new tab like chat links.
  const md = (text) => {
    if (!window.marked) return `<pre>${esc(text)}</pre>`;
    const tpl = document.createElement("template");
    tpl.innerHTML = window.marked.parse(String(text ?? ""), { gfm: true });
    return sanitize(tpl);
  };
  const sanitize = (tpl) => {
    tpl.content.querySelectorAll("script,iframe,object,embed,style,link,meta,form,base").forEach(n => n.remove());
    tpl.content.querySelectorAll("*").forEach(n => {
      for (const a of [...n.attributes]) {
        const v = a.value.trim().toLowerCase();
        if (a.name.startsWith("on") || (["href", "src", "xlink:href", "action"].includes(a.name) && /^(javascript|data|vbscript):/.test(v))) n.removeAttribute(a.name);
      }
      if (n.tagName === "A" && n.getAttribute("href") && !window.consoleFixAnchor(n).inApp) { n.target = "_blank"; n.rel = "noopener noreferrer"; }
    });
    return tpl.innerHTML;
  };
  const agoS = (s) => (s == null ? "" : ago(new Date(Date.now() - s * 1000).toISOString()));
  // A link to the home-only status site opens the same page here (review.js).
  const anchor = (href, text, cls = "") => {
    const l = window.consoleLink(href);
    if (!l.inApp && !/^https?:\/\//i.test(l.url)) return esc(text);
    const c = [cls, l.homeOnly ? "home-only" : ""].filter(Boolean).join(" ");
    return `<a${c ? ` class="${c}"` : ""} href="${esc(l.url)}"${l.inApp ? "" : ` target="_blank" rel="noopener noreferrer"`}>${esc(text)}</a>`;
  };
  const link = (href, text) => anchor(href, text);
  const setCount = (id, n) => { const el = $(id); if (el) el.textContent = n; };

  // ─── menus (profile + pages overflow + phone sheet) ───
  const menuButtons = [];
  function wireMenu(btn, menu) {
    menuButtons.push(btn);
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const open = menu.hidden;
      closeMenus();
      if (open) foldReviews();
      menu.hidden = !open;
      btn.setAttribute("aria-expanded", String(open));
    });
  }
  function closeMenus() {
    document.querySelectorAll(".menu").forEach(m => { m.hidden = true; });
    menuButtons.forEach(b => b.setAttribute("aria-expanded", "false"));     // others on the page say what they open themselves
    const sheet = $("#pagesSheet"); if (sheet) sheet.hidden = true;
  }
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".menu")) closeMenus();
    else if (e.target.closest(".menu-item")) closeMenus();
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeMenus(); });

  // ─── dynamic pages ───
  function pageButton(p, cls) {
    const b = document.createElement("button");
    b.className = cls;
    b.dataset.slug = p.slug;
    b.textContent = p.title;
    b.addEventListener("click", () => openPage(p.slug));
    return b;
  }
  // A review page in the menu; a real link, opened by review.js.
  const REVIEW_STATE = { waiting: "Waiting", approved: "Answered", changes: "Changes asked" };
  const day = (at) => {
    const d = new Date(at * 1000);
    return d.toLocaleDateString([], { month: "short", day: "numeric", ...(d.getFullYear() === new Date().getFullYear() ? {} : { year: "numeric" }) });
  };
  function reviewEntry(r, cls) {
    const a = document.createElement("a");
    a.className = `${cls} review-entry`;
    a.href = `/review/${encodeURIComponent(r.slug)}`;
    a.dataset.review = r.slug;
    const state = REVIEW_STATE[r.state] || "Closed";
    a.innerHTML = `<span class="review-entry-title">${esc(r.title)}</span>` + (r.state === "waiting"
      ? `<span class="status st-review">${state}</span>`
      : `<span class="dim">${esc([state, r.at ? day(r.at) : ""].filter(Boolean).join(" · "))}</span>`);
    return a;
  }
  // What a menu holds: waiting reviews, the pages, settled reviews.
  function menuEntries(list, cls) {
    const label = (text) => Object.assign(document.createElement("div"), { className: "menu-label", textContent: text });
    const more = (key, text, act) => {
      const b = Object.assign(document.createElement("button"), { type: "button", className: "btn-link menu-more", textContent: text });
      b.dataset.more = key;
      b.addEventListener("click", (e) => { e.stopPropagation(); act(); });   // the menu stays open
      return b;
    };
    const { waiting, done, done_total: total } = reviews;
    const plain = list.map(p => pageButton(p, `${cls} page-tab`));
    if (!waiting.length && !total) return plain;
    const out = [], first = allWaiting ? waiting : waiting.slice(0, REVIEWS_SHOWN);
    if (first.length) out.push(label("Waiting for your answer"), ...first.map(r => reviewEntry(r, cls)));
    if (first.length < waiting.length) out.push(more("waiting", `Show all ${waiting.length}`, () => { allWaiting = true; renderPageNav(); }));
    if (plain.length) out.push(label("Pages"), ...plain);
    const old = done.slice(0, doneShown);
    if (old.length) out.push(label("Answered or closed"), ...old.map(r => reviewEntry(r, cls)));
    if (old.length < total) out.push(more("done", `Show older (${total - old.length})`, () => { doneShown += REVIEWS_STEP; loadPages(); }));
    return out;
  }
  // Swap a menu's entries under whoever is using it: the focus stays on the
  // same entry, or goes to the first new one when its button is gone.
  function fillMenu(box, entries) {
    const key = (n) => n?.dataset.review ? `r:${n.dataset.review}` : n?.dataset.more ? `m:${n.dataset.more}` : n?.dataset.slug ? `p:${n.dataset.slug}` : "";
    const had = box.contains(document.activeElement) ? key(document.activeElement) : "";
    const before = new Set([...box.children].map(key));
    box.replaceChildren(...entries);
    if (had) (entries.find(n => key(n) === had) || entries.find(n => key(n) && !before.has(key(n))) || entries.find(key))?.focus({ preventScroll: true });
  }
  function foldReviews() {
    if (!allWaiting && doneShown === REVIEWS_SHOWN) return;
    allWaiting = false; doneShown = REVIEWS_SHOWN;
    renderPageNav();
  }
  function renderPageNav() {
    const top = $("#pageTabs"), more = $("#pagesMore"), moreMenu = $("#pagesMoreMenu"), sheet = $("#pagesSheetList");
    top.replaceChildren(...pages.slice(0, MAX_TOP_PAGES).map(p => pageButton(p, "tab page-tab")));
    const rest = pages.slice(MAX_TOP_PAGES);
    const inMenu = menuEntries(rest, "menu-item"), inSheet = menuEntries(pages, "menu-item sheet-item");
    more.hidden = inMenu.length === 0;
    fillMenu(moreMenu, inMenu);
    const none = () => [Object.assign(document.createElement("p"), { className: "dim", textContent: "No pages published." })];
    fillMenu(sheet, inSheet.length ? inSheet : none());
    const inView = menuEntries(pages, "menu-item sheet-item");
    fillMenu($("#pagesView"), inView.length ? inView : none());
    markActivePage();
  }
  function markActivePage() {
    document.querySelectorAll(".page-tab").forEach(b => b.classList.toggle("active", b.dataset.slug === currentPage));
    document.querySelectorAll(".review-entry").forEach(a => a.classList.toggle("active", a.dataset.review === currentReview));
    const anyMore = [...document.querySelectorAll("#pagesMoreMenu .page-tab")].some(b => b.dataset.slug === currentPage);
    $("#pagesMoreBtn")?.classList.toggle("active", anyMore);
    $("#pagesSheetBtn")?.classList.toggle("active", !!currentPage);
  }
  // Published-page extras on top of md(): a colour chip next to inline-code
  // hex colours (and ▇ placeholder cells in the same table row take that
  // colour), tables in a horizontal scroller (phones), and relative
  // ``assets/…`` images proxied from the status site as lazy thumbnails
  // that open full size in a lightbox.
  const HEX = /^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i;
  function renderPage(body, markdown) {
    body.innerHTML = md(markdown);
    body.querySelectorAll("code").forEach(c => {
      const hex = c.textContent.trim();
      if (!HEX.test(hex) || c.closest("pre")) return;
      const chip = document.createElement("span");
      chip.className = "swatch"; chip.style.background = hex; chip.setAttribute("aria-hidden", "true");
      const pair = Object.assign(document.createElement("span"), { className: "hex-chip" });
      c.replaceWith(pair); pair.append(chip, c);
      c.closest("tr")?.querySelectorAll("td").forEach(td => {
        if (/^[▇█■▉◼]+$/.test(td.textContent.trim())) { td.classList.add("swatch-cell"); td.style.color = hex; }
      });
    });
    body.querySelectorAll("table").forEach(t => {
      const wrap = Object.assign(document.createElement("div"), { className: "md-table-wrap" });
      t.before(wrap); wrap.append(t);
    });
    fixImages(body);
  }
  function fixImages(body) {
    body.querySelectorAll("img").forEach(img => {
      const m = /^(?:\.\/)?assets\/([A-Za-z0-9_./-]+)$/.exec(img.getAttribute("src") || "");
      if (m && !m[1].includes("..")) img.src = `/api/nav/asset/${m[1]}`;
      img.loading = "lazy"; img.decoding = "async";
      if (!img.closest("a")) img.classList.add("md-thumb");
    });
  }
  function openLightbox(img) {
    let box = $("#imgLightbox");
    if (!box) {
      box = Object.assign(document.createElement("div"), { id: "imgLightbox", className: "img-lightbox", hidden: true });
      box.append(document.createElement("img"));
      box.addEventListener("click", () => { box.hidden = true; });
      document.addEventListener("keydown", (e) => { if (e.key === "Escape") box.hidden = true; });
      document.body.append(box);
    }
    const big = box.querySelector("img");
    big.src = img.currentSrc || img.src; big.alt = img.alt;
    box.hidden = false;
  }
  window.consoleOpenLightbox = openLightbox;
  let pageMarkdown = null;  // markdown last rendered into #pageBody (live refresh diff)
  async function openPage(slug) {
    // The full address in one step: a refresh that caught a bare #page opened Chat.
    if (!window.consoleActivateTab("page", `/#page/${slug}`)) return;
    currentPage = slug;
    pageMarkdown = null;
    const title = (pages.find(p => p.slug === slug) || {}).title || slug;
    $("#mobileTitle").textContent = title;
    markActivePage();
    const body = $("#pageBody");
    body.innerHTML = `<p class="dim">Loading ${esc(title)}…</p>`;
    if (!$(`#pageRead [data-page="page/${slug}"]`)) window.consoleRead?.mount($("#pageRead"), "");
    try {
      const d = await getJSON(`/api/nav/page/${encodeURIComponent(slug)}`);
      if (currentPage !== slug) return;
      pageMarkdown = d.markdown;
      renderPage(body, d.markdown);
      window.consoleRead?.mount($("#pageRead"), `page/${slug}`);
    } catch (e) {
      if (currentPage === slug) body.innerHTML = `<p class="err">Couldn't load ${esc(title)}: ${esc(e.message)}</p>`;
    }
  }
  window.consoleOpenPage = openPage;
  // Silent re-fetch of the open page: swap the body only when the markdown
  // changed, so there's no "Loading…" flash; the scroller keeps its offset.
  async function refreshOpenPage() {
    const slug = currentPage;
    if (!slug || pageMarkdown === null) return;
    let d;
    try { d = await getJSON(`/api/nav/page/${encodeURIComponent(slug)}`); } catch { return; }
    if (currentPage !== slug || d.markdown === pageMarkdown) return;
    pageMarkdown = d.markdown;
    const body = $("#pageBody");
    const scrollers = [];
    for (let el = body; el; el = el.parentElement) if (el.scrollTop) scrollers.push([el, el.scrollTop]);
    if (document.scrollingElement?.scrollTop) scrollers.push([document.scrollingElement, document.scrollingElement.scrollTop]);
    renderPage(body, d.markdown);
    window.consoleRead?.mount($("#pageRead"), `page/${slug}`);
    for (const [el, top] of scrollers) el.scrollTop = top;
  }
  let renderedPages = false;
  // Re-render only when the list really changed, so an open More menu /
  // phone sheet isn't replaced (and closed) every poll.
  const noPages = (document.documentElement.dataset.off || "").split(" ").includes("pages");   // backend/parts.py
  async function loadPages() {
    if (noPages) return;
    let next, asked = doneShown, nextReviews;
    try { ({ pages: next, reviews: nextReviews } = await getJSON(`/api/nav/pages?done=${asked}`)); }
    catch { if (!renderedPages) renderPageNav(); return; }  // keep the last list on a blip
    if (asked < doneShown) return;   // he wanted more meanwhile: that answer is on its way
    next = Array.isArray(next) ? next : [];
    // null: the reviews couldn't be read just now; missing: an older console.
    if (nextReviews === null) nextReviews = reviews;
    else if (!nextReviews) nextReviews = NO_REVIEWS;
    const sig = (l, r) => JSON.stringify([l.map(p => [p.slug, p.title]), r]);
    if (renderedPages && sig(next, nextReviews) === sig(pages, reviews)) return;
    pages = next;
    reviews = nextReviews;
    renderedPages = true;
    renderPageNav();
    if (currentPage) {
      const p = pages.find(x => x.slug === currentPage);
      if (p) $("#mobileTitle").textContent = p.title;
    }
  }
  // Pages are live: poll every few seconds while the tab is visible, and
  // catch up at once when it becomes visible again.
  const PAGES_POLL_MS = 5000;
  let pagesTimer = null;
  const pollPages = () => { loadPages(); refreshOpenPage(); };
  function syncPagesPolling() {
    clearInterval(pagesTimer); pagesTimer = null;
    if (document.hidden) return;
    pollPages();
    pagesTimer = setInterval(pollPages, PAGES_POLL_MS);
  }

  // ─── Tasks (yours) — status-site "Your to-do" tier ───
  // One line of markdown (bold, code, links) → sanitized inline HTML.
  const mdInline = (text) => {
    if (!window.marked || !window.marked.parseInline) return esc(text);
    const tpl = document.createElement("template");
    tpl.innerHTML = window.marked.parseInline(String(text ?? ""), { gfm: true });
    return sanitize(tpl);
  };
  // Waiting items by "kind:id" (Ask Alice + jump-back from a chat chip).
  let woyItems = new Map();
  function woyCard(t) {
    const kind = t.kind === "ask" ? "ask" : "woy";
    const ask = t.id ? `<button class="btn-link btn-sm task-ask" data-ask="1" title="Ask Alice about this" aria-label="Ask Alice about this"><svg class="ask-ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h16v11H9l-5 4z"/></svg>Ask</button>` : "";
    const done = t.actionable
      ? `<button class="btn-primary btn-sm" data-act="done" data-kind="${kind}" data-id="${esc(t.id)}">Done</button><button class="btn-link btn-sm" data-act="snooze" data-kind="${kind}" data-id="${esc(t.id)}" title="Snooze until tomorrow 9 AM">Snooze</button>` : "";
    const actions = ask || done ? `<div class="task-actions">${done}${ask}</div>` : "";
    // Asks are markdown: inline title, a body that can hold a numbered
    // list, and link pills (from ``waiting-ask --link`` / title links).
    const links = (t.links || []).filter(l => /^https?:\/\//i.test(l.url || ""))
      .map(l => anchor(l.url, l.label || "Open →", "task-link")).join("");
    // The whole card is tappable (→ Chat with an "About:" chip); buttons and
    // links inside it keep doing their own thing (see the #woyList handler).
    return `<li class="task-card woy${t.id ? " askable" : ""}" data-kind="${kind}" data-id="${esc(t.id)}"${t.id ? ` title="Tap to ask Alice about this"` : ""}>
      <div class="task-main"><div class="task-title">${mdInline(t.title)}</div>
        ${t.detail ? `<div class="task-ctx${kind === "ask" ? " task-md" : ""}">${kind === "ask" ? md(t.detail) : mdInline(t.detail)}</div>` : ""}
        ${links ? `<div class="task-links">${links}</div>` : ""}
        <div class="task-meta"><span class="dim">${esc(t.id)}${t.when ? ` · ${esc(t.when)} old` : ""}</span></div></div>
      ${actions}</li>`;
  }
  function reviewCard(r) {
    return `<li><a class="task-card review-card" href="/review/${encodeURIComponent(r.slug)}"><span class="task-main">
      <strong class="task-title">${esc(r.title)}</strong>
      <span class="task-ctx">${esc(r.summary)}</span>
      <span class="task-meta dim">${esc(r.asked_at ? `asked ${ago(r.asked_at)}` : "")}</span></span>
      <span class="review-open">Open</span></a></li>`;
  }
  const noteCard = (n) => `<li class="task-card"><div class="task-main"><div class="task-title">${mdInline(n.title)}</div>${n.detail ? `<div class="task-ctx">${mdInline(n.detail)}</div>` : ""}</div></li>`;
  function setTasksBadge(n) {
    for (const id of ["#tasksBadge", "#tasksBadgeMobile"]) {
      const b = $(id); if (!b) continue; b.hidden = !n; b.textContent = n;
    }
  }
  async function loadTasks() {
    let d;
    try { d = await getJSON("/api/nav/tasks"); }
    catch (e) { $("#tasksErr").hidden = false; $("#tasksErr").textContent = `Couldn't load tasks: ${e.message}`; return; }
    $("#tasksErr").hidden = d.available !== false;
    if (d.available === false) $("#tasksErr").textContent = `Tasks unavailable: ${d.reason || "status site unreachable"}`;
    setTasksBadge(d.count || 0);
    setCount("#woyCount", d.waiting.length);
    woyItems = new Map(d.waiting.filter(t => t.id).map(t => [`${t.kind === "ask" ? "ask" : "woy"}:${t.id}`, t]));
    document.body.classList.toggle("has-own-tasks", d.waiting.length > 0);
    $("#woyList").innerHTML = d.waiting.map(woyCard).join("") || `<li class="empty">Nothing waiting on you.</li>`;
    fixImages($("#woyList"));
    $("#reviewGroup").hidden = !d.reviews.length; setCount("#reviewCount", d.reviews.length);
    $("#reviewList").innerHTML = d.reviews.map(reviewCard).join("");
    $("#notesGroup").hidden = !d.notes.length; setCount("#notesCount", d.notes.length);
    $("#notesList").innerHTML = d.notes.map(noteCard).join("");
    $("#tasksFoot").textContent = d.ts ? `Same list as the status site's "Your to-do" · as of ${new Date(d.ts).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}` : "";
  }
  // Plain-text title for the chip (titles are inline markdown).
  const plain = (mdText) => {
    const tpl = document.createElement("template");
    tpl.innerHTML = mdInline(mdText);
    return (tpl.content.textContent || "").replace(/\s+/g, " ").trim();
  };
  function askAbout(card) {
    const t = woyItems.get(`${card.dataset.kind}:${card.dataset.id}`);
    const chat = $("#aliceChat");
    if (!t || !chat || typeof chat.setAbout !== "function") return;
    const about = { kind: t.kind === "ask" ? "ask" : "task", id: t.id, title: plain(t.title) || t.id };
    if (window.consoleActivateTab("chat", "", { about })) chat.setAbout(about);
  }
  // A chip in a sent bubble → back to that item on the Tasks tab.
  async function openTodo(kind, id) {
    if (!window.consoleActivateTab("tasks", "", { todo: { kind, id } })) return;
    await loadTasks();
    const k = kind === "ask" ? "ask" : "woy";
    const card = [...document.querySelectorAll("#woyList .task-card")]
      .find(c => c.dataset.kind === k && c.dataset.id === id);
    if (!card) {
      $("#tasksErr").hidden = false;
      $("#tasksErr").textContent = `${id} isn't on your list any more (done or snoozed).`;
      return;
    }
    card.scrollIntoView({ block: "center", behavior: "smooth" });
    card.classList.add("flash");
    setTimeout(() => card.classList.remove("flash"), 1600);
  }
  window.consoleOpenTodo = openTodo;
  async function taskAction(btn) {
    const card = btn.closest(".task-card");
    card.querySelectorAll("button").forEach(b => { b.disabled = true; });
    try {
      const r = await fetch("/api/nav/task-action", {
        method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ task_id: btn.dataset.id, action: btn.dataset.act, kind: btn.dataset.kind || "woy" }),
      });
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.status);
      card.classList.add("task-gone");
      await loadTasks();
    } catch (e) {
      card.querySelectorAll("button").forEach(b => { b.disabled = false; });
      const err = card.querySelector(".task-err") || Object.assign(document.createElement("div"), { className: "task-err err" });
      err.textContent = `Couldn't ${btn.dataset.act}: ${e.message}`;
      card.querySelector(".task-main").append(err);
    }
  }

  // ─── Activity: what he asked for, what runs, what got done ───
  // The tile and its body are built apart: a tile with something more to say is
  // a <details> (keyboard and screen readers work by themselves), one without
  // is plain. ``key`` holds a tile's identity across refreshes and lists, so a
  // running job he has opened is still open when it moves to Done today.
  const tile = ({ key, cls = "", head, body = "" }) => ({ key, body,
    html: `<li class="task-card ${cls}" data-key="${esc(key)}">${body
      ? `<details class="task-main tile"><summary class="tile-head">${head}</summary><div class="tile-body">${body}</div></details>`
      : `<div class="task-main tile-head">${head}</div>`}</li>` });
  const openTiles = new Set();
  const nodeOf = (html) => { const t = document.createElement("template"); t.innerHTML = html; return t.content.firstElementChild; };

  // Bring a list up to date and touch only what changed: open tiles stay open,
  // the focused one keeps its focus.
  function patchList(ul, tiles, empty = "") {
    if (!tiles.length) {
      if (ul._html !== empty) { ul.innerHTML = empty ? `<li class="empty">${esc(empty)}</li>` : ""; ul._html = empty; }
      return;
    }
    ul._html = null;
    const old = new Map([...ul.children].filter(li => li.dataset.key).map(li => [li.dataset.key, li]));
    // First out with what is gone: moving a tile past it would cost the focus.
    const keep = new Set(tiles.map(t => t.key)), used = new Set();
    for (const li of [...ul.children]) if (!keep.has(li.dataset.key)) li.remove();
    let at = ul.firstElementChild;
    for (const t of tiles) {
      if (used.has(t.key)) continue;
      used.add(t.key);
      let li = old.get(t.key);
      if (!li || li._html !== t.html) {
        const next = nodeOf(t.html), was = li?.querySelector("details.tile"), now = next.querySelector("details.tile");
        if (was && now) {
          if (li.className !== next.className) li.className = next.className;
          for (const part of [".tile-head", ".tile-body"]) {
            const from = now.querySelector(part), to = was.querySelector(part);
            if (from.innerHTML !== to.innerHTML) to.innerHTML = from.innerHTML;
          }
        } else {
          if (now) now.open = openTiles.has(t.key);
          if (li) { if (at === li) at = next; li.replaceWith(next); }
          li = next;
        }
        li._html = t.html;
      }
      if (li === at) at = at.nextElementSibling;
      else ul.insertBefore(li, at);
    }
  }
  // "toggle" doesn't bubble; listen on the way down.
  $('[data-panel="activity"]').addEventListener("toggle", (e) => {
    const key = e.target.closest?.("[data-key]")?.dataset.key;
    if (key && e.target.isConnected) openTiles[e.target.open ? "add" : "delete"](key);
  }, true);

  // Whatever he is reading stays where it is when something above it grows.
  function keepPlace(change) {
    const panel = $('[data-panel="activity"]');
    const top = $("header")?.getBoundingClientRect().bottom || 0, eye = top + (innerHeight - top) / 4;
    const box = (li) => li.getBoundingClientRect();
    const own = document.activeElement?.closest('[data-panel="activity"] [data-key]');
    const mark = !panel.classList.contains("active") || window.scrollY <= 0 ? null
      : own && box(own).bottom > top && box(own).top < innerHeight ? own   // the tile he is on
      : [...panel.querySelectorAll("[data-key]")].find(li => box(li).bottom > eye);
    const before = mark?.getBoundingClientRect().top;
    change();
    if (mark?.isConnected) {
      const moved = mark.getBoundingClientRect().top - before;
      if (Math.abs(moved) >= 1) window.scrollBy({ top: moved, behavior: "instant" });
    }
  }

  // Plain-English duration: 45s / 12m / 1h 05m.
  const dur = (sec) => {
    if (sec == null || !isFinite(sec)) return "";
    sec = Math.max(0, Math.round(sec));
    if (sec < 60) return `${sec}s`;
    if (sec < 3600) return `${Math.floor(sec / 60)}m`;
    return `${Math.floor(sec / 3600)}h ${String(Math.floor((sec % 3600) / 60)).padStart(2, "0")}m`;
  };
  // Epoch seconds → "3:42 PM", with the day when it isn't today.
  const when = (at) => {
    if (!at) return "";
    const d = new Date(at * 1000), day = new Date(); day.setHours(0, 0, 0, 0);
    const time = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    if (d >= day) return time;
    day.setDate(day.getDate() - 1);
    return `${d >= day ? "yesterday" : d.toLocaleDateString([], { month: "short", day: "numeric" })} ${time}`;
  };
  const chip = (cls, text) => `<span class="status ${cls}">${esc(text)}</span>`;
  const head = (title, meta, dot = false) => `<span class="task-title">${dot ? '<span class="live-dot"></span>' : ""}${title}</span>
    <span class="task-meta">${meta}</span>`;
  const dim = (...parts) => { const t = parts.filter(Boolean).join(" · "); return t ? `<span class="dim">${esc(t)}</span>` : ""; };
  // [[label, html], …] without the empty ones.
  const facts = (rows) => {
    const have = rows.filter(([, html]) => html);
    return have.length ? `<dl class="tile-facts">${have.map(([k, html]) => `<dt>${k}</dt><dd>${html}</dd>`).join("")}</dl>` : "";
  };
  const steps = (list) => (list || []).length
    ? `<ol class="tile-steps">${list.map(s => `<li><span class="dim">${esc(when(s.at))}</span> ${esc(s.text)}</li>`).join("")}</ol>` : "";
  const links = (list) => {
    const safe = (list || []).filter(l => /^https:\/\//.test(l.url || ""));
    return safe.length ? `<p class="tile-links">${safe.map(l => anchor(l.url, l.label || "Open it")).join(" · ")}</p>` : "";
  };
  const titles = (list) => (list || []).filter(Boolean).map(esc).join("<br>");

  const ASKED = {
    working: ["Being worked on", "st-building", "since"], paused: ["Begun, paused", "st-ready", "begun"],
    written: ["Written, not live yet", "st-reviewing", "since"], not_started: ["Not started", "st-ready", "asked"],
    live: ["Live", "st-merged", "since"],
  };
  const STANDS = {
    working: "A job is working on it.", paused: "It was begun, but nothing is running for it right now.",
    written: "It is written, but you can't use it yet.", not_started: "Work on it hasn't begun.", live: "You can use it.",
  };
  const askedCard = (a) => {
    const [label, cls, word] = ASKED[a.state];
    const at = a.state === "not_started" ? a.asked_at : a.state === "written" || a.state === "live" ? a.changed_at : a.started_at;
    const said = a.job?.progress?.[0];
    const more = a.words || a.will_have || a.left || a.waits_for || a.links.length || a.job || a.steps.length > 1;
    return tile({
      key: `asked:${a.id}`, cls: "asked-card", head: head(esc(a.title), chip(cls, label) + dim(at ? `${word} ${when(at)}` : ""), a.state === "working"),
      body: more ? facts([
        ["In your words", a.words && `“${esc(a.words)}”`],
        ["What you will have", esc(a.will_have)],
        ["Where it stands", STANDS[a.state]],
        ["What is left", esc(a.left)],
        ["Waiting for", esc(a.waits_for)],
        ["The job doing it", a.job && `${esc(a.job.title)}${said ? `<br>${esc(said.text)} <span class="dim">${esc(when(said.at))}</span>`
          : a.job.last_active_at ? `<br><span class="dim">last active ${esc(when(a.job.last_active_at))}</span>` : ""}`],
        ["Steps so far, newest first", steps(a.steps)],
      ]) + links(a.links) : "",
    });
  };
  const workerCard = (w) => {
    const age = w.started_at ? Date.now() / 1000 - w.started_at : w.age_seconds;
    const said = w.progress || [];
    const more = said.length || w.last_active_at || (w.asked || []).length;
    return tile({
      key: `job:${w.handle}`, cls: "worker-card", head: head(esc(w.title), chip("st-building", "running") + dim(age != null ? `for ${dur(age)}` : ""), true),
      body: more ? facts([
        ["You asked for", titles(w.asked)],
        ["Started", esc(when(w.started_at))],
        ["Last active", esc(when(w.last_active_at))],
        ["Changed on the way", w.steers ? (w.steers === 1 ? "once" : `${w.steers} times`) : ""],
        ["What it said last, newest first", steps(said) || "Nothing readable yet."],
      ]) : "",
    });
  };
  const OUTCOME = { done: ["done", "st-merged"], failed: ["failed", "st-blocked"], cancelled: ["stopped", "st-ready"],
    cut_off: ["cut off by a restart", "st-blocked"] };
  const doneWorkerCard = (w) => {
    const [label, cls] = OUTCOME[w.outcome] || [w.outcome || "done", "st-ready"];
    const prs = (w.prs || []).map(p => ({ url: p.url, label: `Pull request ${p.label || ""}`.trim() }));
    const more = (w.progress || []).length || prs.length || (w.asked || []).length;
    return tile({
      key: `job:${w.handle}`, cls: "worker-card done",
      head: head(esc(w.title), chip(cls, label) + dim(when(w.finished_at), w.duration_seconds != null ? `took ${dur(w.duration_seconds)}` : "")),
      body: more ? facts([
        ["You asked for", titles(w.asked)],
        ["Started", esc(when(w.started_at))],
        ["Ended", esc(when(w.finished_at))],
        ["What it said last, newest first", steps(w.progress)],
      ]) + links(prs) : "",
    });
  };
  // Agents that aren't jobs of Speaking's: a task with somebody on it.
  const runCard = (r) => tile({ key: `run:${r.id}`, head: head(esc(r.title), chip("st-building", "running") + dim(r.elapsed ? `for ${r.elapsed}` : ""), true) });
  const surfaceCard = (s, i) => tile({ key: `note:${s.label}:${i}`, head: `<span class="task-title">${esc(s.label)}</span>
    ${s.preview ? `<span class="task-ctx">${esc(s.preview)}</span>` : ""}<span class="task-meta">${dim(agoS(s.age_seconds))}</span>` });
  const ref = (x) => (x.repo && x.number ? `${x.repo}#${x.number}` : "");
  const pipeCard = (p) => tile({ key: `pipe:${p.repo}:${p.number}:${p.title}`, head: `<span class="task-title">${link(p.link, p.title)}</span>
    ${p.reason ? `<span class="task-ctx">${esc(p.reason)}</span>` : ""}
    <span class="task-meta">${p.state ? chip(`st-${p.state}`, p.state) : ""}${dim(ref(p), p.age_seconds != null ? agoS(p.age_seconds) : "")}</span>` });
  const staleCard = (p) => tile({ key: `stale:${p.repo}:${p.number}:${p.title}`, cls: "stale-card", head: `<span class="task-title">${link(p.link, p.title)}</span>
    <span class="task-ctx">${esc(p.stale_reason)}</span>
    <span class="task-meta">${p.state ? chip("", p.state) : ""}${dim(ref(p), p.age_seconds != null ? agoS(p.age_seconds) : "")}</span>` });
  const waitCard = (t) => tile({ key: `wait:${t.id}:${t.title}`, cls: "wait-card", head: `<a class="task-title wait-link" href="#tasks" data-goto="tasks">${mdInline(t.title)}</a>
    <span class="task-meta">${dim(t.when ? `${t.when} old` : "")}</span>` });
  // A resolved ask: its verb title; open, the full ask as on the Tasks card.
  const doneCard = (p) => p.kind === "ask"
    ? tile({ key: `ask:${p.id || p.title}`, cls: "done-ask", head: head(esc(p.title), chip("st-merged", "ask done")),
             body: p.md ? `<div class="task-ctx task-md">${md(p.md)}</div>` : "" })
    : tile({ key: `pr:${p.link || p.title}`, head: `<span class="task-title">${link(p.link, p.title)}</span><span class="task-meta">${dim(ref(p))}</span>` });

  async function loadActivity() {
    let d;
    try { d = await getJSON("/api/nav/activity"); }
    catch (e) { $("#activityErr").hidden = false; $("#activityErr").textContent = `Couldn't load activity: ${e.message}`; return; }
    $("#activityErr").hidden = d.available !== false;
    if (d.available === false) $("#activityErr").textContent = `Activity unavailable: ${d.reason || "status site unreachable"}`;
    $("#activityLive").hidden = !d.live; setCount("#activityCount", d.live);
    $("#activityLiveMobile").hidden = !d.live;
    // [list, group to hide when empty, count, tiles, words for an empty list]
    const lists = [
      ["asked", null, d.asked?.length, (d.asked || []).map(askedCard), "Nothing you asked for is open."],
      ["run", null, d.workers.length + d.running.length, [...d.workers.map(workerCard), ...d.running.map(runCard)], "Nothing running right now."],
      ["wait", "waitGroup", d.waiting.length, d.waiting.map(waitCard)],
      ["note", "noteGroup", d.surfaces.length, d.surfaces.map(surfaceCard)],
      ["pipe", "pipeGroup", d.pipeline.length, d.pipeline.map(pipeCard)],
      ["blocked", "blockedGroup", d.blocked.length, d.blocked.map(pipeCard)],
      ["stale", "staleGroup", d.stale.length, d.stale.map(staleCard)],
      ["done", null, d.done_workers.length + d.done_today.length, [...d.done_workers.map(doneWorkerCard), ...d.done_today.map(doneCard)], "Nothing finished yet today."],
    ];
    keepPlace(() => {
      $("#askedGroup").hidden = !d.asked;   // null: the status site is older than this page
      for (const [name, group, n, tiles, empty] of lists) {
        if (group) $(`#${group}`).hidden = !n;
        setCount(`#${name}Count`, n || "");
        patchList($(`#${name}List`), tiles, empty);
      }
    });
    $("#activityFoot").textContent = d.ts ? `As of ${new Date(d.ts).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}` : "";
  }

  // Activity is live while it's on screen: every 10 s while the tab is
  // open and the page visible (at once on becoming visible); the 30 s
  // background poll keeps the badge fresh otherwise. Same shape as Pages.
  const ACTIVITY_POLL_MS = 10000;
  let activityTimer = null;
  function syncActivityPolling() {
    clearInterval(activityTimer); activityTimer = null;
    if (document.hidden || document.body.dataset.tab !== "activity") return;
    loadActivity();
    activityTimer = setInterval(loadActivity, ACTIVITY_POLL_MS);
  }

  // ─── subscription usage (server-side fetch; token never reaches the browser) ───
  // At most one /api/nav/usage request per 5 min across tabs (the backend
  // separately allows ≤1 upstream call per 5 min per process).
  const USAGE_MIN_MS = 5 * 60 * 1000;
  async function loadUsage() {
    try {
      let d = null, fresh = false;
      try {
        const c = JSON.parse(localStorage.getItem("aliceUsage") || "null");
        if (c && Date.now() - c.at < USAGE_MIN_MS) { d = c.d; fresh = true; }
      } catch { /* bad cache: refetch */ }
      if (!fresh) {
        try { localStorage.setItem("aliceUsage", JSON.stringify({ at: Date.now(), d: null })); } catch {}
        d = await getJSON("/api/nav/usage");
        try { localStorage.setItem("aliceUsage", JSON.stringify({ at: Date.now(), d })); } catch {}
      }
      if (!d) return;  // another tab's request is in flight; keep the panel as is
      const fill = $("#usageFill");
      if (!d.available || !d.seven_day) {
        // Say why instead of hiding the panel (expired login, rate limit, …).
        $("#usageText").textContent = "unavailable";
        fill.style.width = "0%"; fill.className = "";
        $("#usageSub").textContent = d.reason || "Usage not available right now.";
        $("#usageRow").hidden = false;
        return;
      }
      const used = d.seven_day.used_pct, left = Math.max(0, Math.round(100 - used));
      $("#usageText").textContent = `${left}% left this week`;
      fill.style.width = `${Math.min(100, used)}%`;
      fill.className = used >= 90 ? "hot" : used >= 70 ? "warm" : "";
      const r = d.seven_day.resets_at ? new Date(d.seven_day.resets_at) : null;
      const when = r ? r.toLocaleString("en-US", { timeZone: "America/New_York", weekday: "short", hour: "numeric" }).replace(",", "") : "";
      const five = d.five_hour ? ` · 5-hr: ${Math.round(100 - d.five_hour.used_pct)}% left` : "";
      let sub = (when ? `resets ${when}` : "") + five;
      if (d.stale && d.fetched_at) {
        const at = new Date(d.fetched_at).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
        sub += `${sub ? " · " : ""}as of ${at}${d.reason ? ` (${d.reason})` : ""}`;
      }
      $("#usageSub").textContent = sub;
      $("#usageRow").hidden = false;
    } catch { /* network error: leave the panel as it was */ }
  }

  // ─── What Alice knows about you ───
  async function loadAbout() {
    try {
      const d = await getJSON("/api/nav/about-me");
      $("#aboutPath").parentElement.hidden = !d.exists;
      if (!d.exists) { $("#aboutBody").innerHTML = `<p class="dim">Nothing yet. Alice writes this page herself as she gets to know you.</p>`; return; }
      $("#aboutPath").textContent = d.path;
      $("#aboutUpdated").textContent = String(d.updated).slice(0, 10);
      // Wikilinks → plain text for display.
      $("#aboutBody").innerHTML = md(d.markdown.replace(/\[\[([^\]|]+)\|?([^\]]*)\]\]/g, (_, a, b) => b || a.split("/").pop()));
      window.consoleRead?.mount($("#aboutRead"), "about");
    } catch (e) { $("#aboutBody").innerHTML = `<p class="err">${esc(e.message)}</p>`; }
  }

  // ─── tab change hook (fired by app.js activateTab) ───
  document.addEventListener("console-tab", (e) => {
    const name = e.detail.name;
    currentReview = name === "review" ? window.consoleReviewPath() : null;
    if (name !== "page") currentPage = null;
    markActivePage();
    if (TITLES[name]) $("#mobileTitle").textContent = TITLES[name];
    document.body.dataset.tab = name;
    const sys = ["config", "services", "inference", "models", "credentials", "account", "about", "model-notes", "secrets"].includes(name);
    $("#profileBtn")?.classList.toggle("active", sys);
    if (name === "tasks") loadTasks();
    if (owner) syncActivityPolling();
    if (name === "about") loadAbout();
  });

  // The sign-in name, where the header and the menu show it; account.js calls this after a change.
  function showName(name) {
    for (const id of ["#avatarInitial", "#avatarInitialLg", "#avatarInitialXl"]) { const el = $(id); if (el) el.textContent = name.slice(0, 1).toUpperCase(); }
    $("#menuName").textContent = name.charAt(0).toUpperCase() + name.slice(1);
  }
  window.consoleShowName = showName;

  // Profile picture (backend/avatar.py): image over the initial when set,
  // ?v=<content hash> so a new upload is a new URL. account.js calls this
  // after upload / remove.
  function setAvatar(version) {
    const pairs = [["#avatarImg", "#avatarInitial"], ["#avatarImgLg", "#avatarInitialLg"], ["#avatarImgXl", "#avatarInitialXl"]];
    for (const [imgSel, initSel] of pairs) {
      const img = $(imgSel), init = $(initSel);
      if (!img) continue;
      if (version) {
        img.onerror = () => { img.hidden = true; if (init) init.hidden = false; };
        img.src = `/api/account/avatar?v=${encodeURIComponent(version)}`;
        img.hidden = false; if (init) init.hidden = true;
      } else {
        img.removeAttribute("src"); img.hidden = true; if (init) init.hidden = false;
      }
    }
    $("#profileBtn")?.classList.toggle("has-img", !!version);
    document.body.dataset.avatar = version ? "image" : "letter";
  }
  window.consoleSetAvatar = setAvatar;

  {
    const chat = $("#aliceChat");
    if (chat) chat.linkFixer = window.consoleFixAnchor;
    if (chat && window.consoleApp) chat.removeAttribute("voice-url");   // the app itself listens and speaks
  }

  document.addEventListener("DOMContentLoaded", async () => {
    wireMenu($("#profileBtn"), $("#profileMenu"));
    $("#profileBtn").addEventListener("click", () => { if (!document.body.classList.contains("role-limited")) loadUsage(); });
    wireMenu($("#pagesMoreBtn"), $("#pagesMoreMenu"));
    $("#pagesSheetBtn").addEventListener("click", (e) => {
      e.stopPropagation(); const s = $("#pagesSheet"); const open = s.hidden; closeMenus(); if (open) foldReviews(); s.hidden = !open;
    });
    $("#pagesSheet").addEventListener("click", (e) => { if (e.target.id === "pagesSheet" || e.target.closest(".menu-item")) closeMenus(); });
    $("#pageBody").addEventListener("click", (e) => { const i = e.target.closest("img.md-thumb"); if (i) openLightbox(i); });
    $("#woyList").addEventListener("click", (e) => {
      const b = e.target.closest("button[data-act]");
      if (b) { e.stopPropagation(); taskAction(b); return; }   // Done / Snooze never open the chat
      const card = e.target.closest(".task-card.askable");
      if (!card) return;
      if (e.target.closest("button[data-ask]")) { e.stopPropagation(); askAbout(card); return; }
      if (e.target.closest("a, button, input, textarea, select")) return;    // links open; other controls keep theirs
      const pic = e.target.closest("img.md-thumb");
      if (pic?.naturalWidth) { openLightbox(pic); return; }                  // a picture opens large, as on the pages
      if (String(window.getSelection?.() || "").trim()) return;              // selecting text isn't a tap
      askAbout(card);
    });
    const handed = window.consoleApp?.handed();   // the app opened this page for something
    if (handed?.about) $("#aliceChat")?.setAbout?.(handed.about);
    if (handed?.todo) openTodo(handed.todo.kind, handed.todo.id);
    document.addEventListener("alice-chat-about-open", (e) => {
      const d = e.detail || {};
      if (d.id) openTodo(d.kind, d.id);
    });
    $("#waitList").addEventListener("click", (e) => {
      const a = e.target.closest("[data-goto]"); if (!a) return;
      e.preventDefault(); document.querySelector(`.tab[data-tab="${a.dataset.goto}"]`)?.click();
    });
    // Phones hide <alice-chat>'s own header (style.css); its Clear view lives here.
    $("#clearChatBtn")?.addEventListener("click", () => { closeMenus(); $("#aliceChat")?.clear?.(); });
    try {
      const me = await getJSON("/api/me");
      owner = me.role === "owner";
      showName(me.username || "?");
      setAvatar(me.avatar_version);
      $("#menuInstance").textContent = `${me.instance} instance`;
    } catch { /* app.js handles 401 */ }
    if (!owner) {
      // Household: only their own to-dos (items marked ``for: <them>``; the
      // server scopes them). The Tasks tab shows up once there are any.
      loadTasks(); setInterval(loadTasks, 30000);
      return;   // Activity / Pages / usage are the owner's (server: 403)
    }
    loadTasks(); loadActivity(); loadUsage();   // badges on boot
    await loadPages();
    const m = /^#page\/([a-z0-9-]+)$/.exec(initialHash);
    if (m) openPage(m[1]);
    setInterval(() => { loadTasks(); loadActivity(); }, 30000);
    if (!document.hidden) pagesTimer = setInterval(pollPages, PAGES_POLL_MS);
    document.addEventListener("visibilitychange", syncPagesPolling);
    document.addEventListener("visibilitychange", syncActivityPolling);
    syncActivityPolling();
  });
})();
