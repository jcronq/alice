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
  const TITLES = { chat: "Chat", tasks: "Tasks", activity: "Activity", about: "About you",
                   review: "Review", config: "Config", services: "Services", inference: "Inference",
                   models: "Models", "model-notes": "Model notes", credentials: "Credentials", account: "Profile" };
  let pages = [];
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
  function wireMenu(btn, menu) {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const open = menu.hidden;
      closeMenus();
      menu.hidden = !open;
      btn.setAttribute("aria-expanded", String(open));
    });
  }
  function closeMenus() {
    document.querySelectorAll(".menu").forEach(m => { m.hidden = true; });
    document.querySelectorAll("[aria-expanded]").forEach(b => b.setAttribute("aria-expanded", "false"));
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
  function renderPageNav() {
    const top = $("#pageTabs"), more = $("#pagesMore"), moreMenu = $("#pagesMoreMenu"), sheet = $("#pagesSheetList");
    top.replaceChildren(...pages.slice(0, MAX_TOP_PAGES).map(p => pageButton(p, "tab page-tab")));
    const rest = pages.slice(MAX_TOP_PAGES);
    more.hidden = rest.length === 0;
    moreMenu.replaceChildren(...rest.map(p => pageButton(p, "menu-item page-tab")));
    sheet.replaceChildren(...(pages.length ? pages.map(p => pageButton(p, "menu-item sheet-item page-tab"))
      : [Object.assign(document.createElement("p"), { className: "dim", textContent: "No pages published." })]));
    markActivePage();
  }
  function markActivePage() {
    document.querySelectorAll(".page-tab").forEach(b => b.classList.toggle("active", b.dataset.slug === currentPage));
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
    window.consoleActivateTab("page", `/#page/${slug}`);
    currentPage = slug;
    pageMarkdown = null;
    const title = (pages.find(p => p.slug === slug) || {}).title || slug;
    $("#mobileTitle").textContent = title;
    markActivePage();
    const body = $("#pageBody");
    body.innerHTML = `<p class="dim">Loading ${esc(title)}…</p>`;
    try {
      const d = await getJSON(`/api/nav/page/${encodeURIComponent(slug)}`);
      if (currentPage !== slug) return;
      pageMarkdown = d.markdown;
      renderPage(body, d.markdown);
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
    for (const [el, top] of scrollers) el.scrollTop = top;
  }
  let renderedPages = false;
  // Re-render only when the list really changed, so an open More menu /
  // phone sheet isn't replaced (and closed) every poll.
  async function loadPages() {
    let next;
    try { next = (await getJSON("/api/nav/pages")).pages; }
    catch { if (!renderedPages) renderPageNav(); return; }  // keep the last list on a blip
    next = Array.isArray(next) ? next : [];
    const sig = (l) => JSON.stringify(l.map(p => [p.slug, p.title]));
    if (renderedPages && sig(next) === sig(pages)) return;
    pages = next;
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
    window.consoleActivateTab("chat");
    chat.setAbout({ kind: t.kind === "ask" ? "ask" : "task", id: t.id, title: plain(t.title) || t.id });
  }
  // A chip in a sent bubble → back to that item on the Tasks tab.
  async function openTodo(kind, id) {
    window.consoleActivateTab("tasks");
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

  // ─── Activity (Alice's) — status-site "In flight" / "Blocked" / "Done today" ───
  const ref = (x) => (x.repo && (x.number || x.issue) ? `${x.repo}#${x.number || x.issue}` : "");
  const runCard = (r) => `<li class="task-card"><div class="task-main"><div class="task-title">${esc(r.title)}</div>
    <div class="task-meta"><span class="status st-${r.state === "active" ? "building" : "ready"}">${esc(r.state || "running")}</span><span class="dim">${esc([r.id, ref(r), r.agents ? `${r.agents} agent${r.agents > 1 ? "s" : ""}` : "", r.elapsed].filter(Boolean).join(" · "))}</span></div></div></li>`;
  const surfaceCard = (s) => `<li class="task-card"><div class="task-main"><div class="task-title">${esc(s.label)}</div>
    ${s.preview ? `<div class="task-ctx">${esc(s.preview)}</div>` : ""}
    <div class="task-meta"><span class="status st-selected">${esc(s.type || "surface")}</span><span class="dim">${agoS(s.age_seconds)}</span></div></div></li>`;
  const pipeCard = (p) => `<li class="task-card"><div class="task-main"><div class="task-title">${link(p.link, p.title)}</div>
    ${p.reason ? `<div class="task-ctx">${esc(p.reason)}</div>` : ""}
    <div class="task-meta">${p.state ? `<span class="status st-${esc(p.state)}">${esc(p.state)}</span>` : ""}<span class="dim">${esc(ref(p))}${p.age_seconds != null ? ` · ${agoS(p.age_seconds)}` : ""}</span></div></div></li>`;
  // Plain-English duration: 45s / 12m / 1h 05m.
  const dur = (sec) => {
    if (sec == null || !isFinite(sec)) return "";
    sec = Math.max(0, Math.round(sec));
    if (sec < 60) return `${sec}s`;
    if (sec < 3600) return `${Math.floor(sec / 60)}m`;
    return `${Math.floor(sec / 3600)}h ${String(Math.floor((sec % 3600) / 60)).padStart(2, "0")}m`;
  };
  // Speaking's background workers (bg-<hex>): age ticks from started_at.
  const workerCard = (w) => {
    const age = w.started_at ? Date.now() / 1000 - w.started_at : w.age_seconds;
    return `<li class="task-card worker-card" data-handle="${esc(w.handle)}"><div class="task-main">
      <div class="task-title"><span class="live-dot" title="Running"></span>${esc(w.title)}</div>
      <div class="task-meta"><span class="status st-building">running</span><span class="dim">${esc(["for " + dur(age), w.steers ? `steered ${w.steers}×` : ""].filter(x => x && x !== "for ").join(" · "))}</span></div></div></li>`;
  };
  const OUTCOME = { done: ["done", "st-merged"], failed: ["failed", "st-blocked"], cancelled: ["stopped", "st-ready"] };
  const prPills = (prs) => (prs || []).filter(p => /^https:\/\//.test(p.url || ""))
    .map(p => `<a class="task-link" href="${esc(p.url)}" target="_blank" rel="noopener noreferrer">${esc(p.label || "PR")}</a>`).join("");
  const doneWorkerCard = (w) => {
    const [label, cls] = OUTCOME[w.outcome] || [w.outcome || "done", "st-ready"];
    const when = w.finished_at ? new Date(w.finished_at * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }) : "";
    const pills = prPills(w.prs);
    return `<li class="task-card worker-card done"><div class="task-main"><div class="task-title">${esc(w.title)}</div>
      ${pills ? `<div class="task-links">${pills}</div>` : ""}
      <div class="task-meta"><span class="status ${cls}">${esc(label)}</span><span class="dim">${esc([when, w.duration_seconds != null ? `took ${dur(w.duration_seconds)}` : ""].filter(Boolean).join(" · "))}</span></div></div></li>`;
  };
  const waitCard = (t) => `<li class="task-card wait-card"><div class="task-main"><a class="task-title wait-link" href="#tasks" data-goto="tasks">${mdInline(t.title)}</a>
    <div class="task-meta"><span class="dim">${esc([t.id, t.when ? `${t.when} old` : ""].filter(Boolean).join(" · "))}</span></div></div></li>`;
  const doneCard = (p) => p.kind === "ask" ? doneAskCard(p)
    : `<li class="task-card"><div class="task-main"><div class="task-title">${link(p.link, p.title)}</div><div class="task-meta"><span class="dim">${esc(ref(p))}</span></div></div></li>`;
  // A resolved ask: just its verb title; tap to expand the full ask, rendered
  // with the same markdown as the Tasks card (bold, tappable links, wraps).
  const doneAskCard = (a) => {
    const meta = `<div class="task-meta"><span class="status st-merged">ask done</span></div>`;
    if (!a.md) return `<li class="task-card done-ask"><div class="task-main"><div class="task-title">${esc(a.title)}</div>${meta}</div></li>`;
    return `<li class="task-card done-ask"><details class="task-main done-ask-more"><summary class="task-title">${esc(a.title)}</summary>
      <div class="task-ctx task-md">${md(a.md)}</div>${meta}</details></li>`;
  };
  const staleCard = (p) => `<li class="task-card stale-card"><div class="task-main"><div class="task-title">${link(p.link, p.title)}</div>
    <div class="task-ctx">${esc(p.stale_reason)}</div>
    <div class="task-meta">${p.state ? `<span class="status">${esc(p.state)}</span>` : ""}<span class="dim">${esc(ref(p))}${p.age_seconds != null ? ` · ${agoS(p.age_seconds)}` : ""}</span></div></div></li>`;
  async function loadActivity() {
    let d;
    try { d = await getJSON("/api/nav/activity"); }
    catch (e) { $("#activityErr").hidden = false; $("#activityErr").textContent = `Couldn't load activity: ${e.message}`; return; }
    $("#activityErr").hidden = d.available !== false;
    if (d.available === false) $("#activityErr").textContent = `Activity unavailable: ${d.reason || "status site unreachable"}`;
    const workers = d.workers || [], waiting = d.waiting || [], doneWorkers = d.done_workers || [];
    const running = workers.length + d.running.length + d.surfaces.length;
    $("#activityLive").hidden = !d.live; setCount("#activityCount", d.live);
    $("#activityLiveMobile").hidden = !d.live;
    setCount("#runCount", running);
    $("#runList").innerHTML = (workers.map(workerCard).join("") + d.running.map(runCard).join("") + d.surfaces.map(surfaceCard).join("")) || `<li class="empty">Nothing running right now.</li>`;
    $("#waitGroup").hidden = !waiting.length; setCount("#waitCount", waiting.length);
    $("#waitList").innerHTML = waiting.map(waitCard).join("");
    setCount("#pipeCount", d.pipeline.length);
    $("#pipeList").innerHTML = d.pipeline.map(pipeCard).join("") || `<li class="empty">Nothing in flight.</li>`;
    setCount("#blockedCount", d.blocked.length);
    $("#blockedList").innerHTML = d.blocked.map(pipeCard).join("") || `<li class="empty">Nothing blocked.</li>`;
    const stale = d.stale || [];
    $("#staleGroup").hidden = !stale.length; setCount("#staleCount", stale.length);
    $("#staleList").innerHTML = stale.map(staleCard).join("");
    setCount("#doneCount", doneWorkers.length + d.done_today.length);
    $("#doneList").innerHTML = (doneWorkers.map(doneWorkerCard).join("") + d.done_today.map(doneCard).join("")) || `<li class="empty">Nothing finished yet today.</li>`;
    $("#activityFoot").textContent = d.ts ? `Same data as the status site Overview · as of ${new Date(d.ts).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}` : "";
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
      if (!d.exists) { $("#aboutBody").innerHTML = `<p class="dim">No person note yet.</p>`; return; }
      $("#aboutPath").textContent = d.path;
      $("#aboutUpdated").textContent = String(d.updated).slice(0, 10);
      // Wikilinks → plain text for display.
      $("#aboutBody").innerHTML = md(d.markdown.replace(/\[\[([^\]|]+)\|?([^\]]*)\]\]/g, (_, a, b) => b || a.split("/").pop()));
    } catch (e) { $("#aboutBody").innerHTML = `<p class="err">${esc(e.message)}</p>`; }
  }

  // ─── tab change hook (fired by app.js activateTab) ───
  document.addEventListener("console-tab", (e) => {
    const name = e.detail.name;
    if (name !== "page") { currentPage = null; markActivePage(); }
    if (TITLES[name]) $("#mobileTitle").textContent = TITLES[name];
    document.body.dataset.tab = name;
    const sys = ["config", "services", "inference", "models", "credentials", "account", "about", "model-notes"].includes(name);
    $("#profileBtn")?.classList.toggle("active", sys);
    if (name === "tasks") loadTasks();
    if (owner) syncActivityPolling();
    if (name === "about") loadAbout();
  });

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

  { const chat = $("#aliceChat"); if (chat) chat.linkFixer = window.consoleFixAnchor; }

  document.addEventListener("DOMContentLoaded", async () => {
    wireMenu($("#profileBtn"), $("#profileMenu"));
    $("#profileBtn").addEventListener("click", () => { if (!document.body.classList.contains("role-limited")) loadUsage(); });
    wireMenu($("#pagesMoreBtn"), $("#pagesMoreMenu"));
    $("#pagesSheetBtn").addEventListener("click", (e) => {
      e.stopPropagation(); const s = $("#pagesSheet"); const open = s.hidden; closeMenus(); s.hidden = !open;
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
      if (String(window.getSelection?.() || "").trim()) return;              // selecting text isn't a tap
      askAbout(card);
    });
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
      const init = (me.username || "?").slice(0, 1).toUpperCase();
      for (const id of ["#avatarInitial", "#avatarInitialLg", "#avatarInitialXl"]) { const el = $(id); if (el) el.textContent = init; }
      setAvatar(me.avatar_version);
      $("#menuName").textContent = me.username.charAt(0).toUpperCase() + me.username.slice(1);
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
