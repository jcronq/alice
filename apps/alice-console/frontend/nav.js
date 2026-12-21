// alice-console nav redesign (prototype).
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
                   config: "Config", services: "Services", inference: "Inference",
                   models: "Models", credentials: "Credentials", account: "Profile" };
  let pages = [];
  let currentPage = null;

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
  const md = (text) => (window.marked ? window.marked.parse(text) : `<pre>${esc(text)}</pre>`);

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
  async function openPage(slug) {
    window.consoleActivateTab("page");
    currentPage = slug;
    history.replaceState(null, "", `#page/${slug}`);
    const title = (pages.find(p => p.slug === slug) || {}).title || slug;
    $("#mobileTitle").textContent = title;
    markActivePage();
    const body = $("#pageBody");
    body.innerHTML = `<p class="dim">Loading ${esc(title)}…</p>`;
    try {
      const d = await getJSON(`/api/nav/page/${encodeURIComponent(slug)}`);
      body.innerHTML = md(d.markdown);
    } catch (e) {
      body.innerHTML = `<p class="err">Couldn't load ${esc(title)}: ${esc(e.message)}</p>`;
    }
  }
  async function loadPages() {
    try { pages = (await getJSON("/api/nav/pages")).pages || []; } catch { pages = []; }
    renderPageNav();
  }

  // ─── Tasks (yours) ───
  function card(t, opts = {}) {
    const chips = (t.tags || []).filter(x => !x.startsWith("github-") && !x.startsWith("woy-")).slice(0, 2)
      .map(x => `<span class="chip">${esc(x)}</span>`).join("");
    const status = opts.status ? `<span class="status st-${esc(t.status)}">${esc(t.status)}</span>` : "";
    return `<li class="task-card${opts.woy ? " woy" : ""}">
      <div class="task-main"><div class="task-title">${esc(t.title)}</div>
        ${t.context ? `<div class="task-ctx">${esc(t.context)}</div>` : ""}
        <div class="task-meta">${status}<span class="dim">${esc(t.id)} · ${ago(t.updated)}</span>${chips}</div></div>
      ${opts.woy ? `<div class="task-actions"><button class="btn-primary btn-sm">Done</button><button class="btn-link btn-sm">Reply</button></div>` : ""}
    </li>`;
  }
  async function loadTasks() {
    try {
      const d = await getJSON("/api/nav/tasks");
      const n = d.waiting.length + d.todos.length;
      for (const id of ["#tasksBadge", "#tasksBadgeMobile"]) {
        const b = $(id); if (!b) continue; b.hidden = n === 0; b.textContent = n;
      }
      $("#woyCount").textContent = d.waiting.length;
      $("#todoCount").textContent = d.todos.length;
      $("#woyList").innerHTML = d.waiting.map(t => card(t, { woy: true })).join("") || `<li class="empty">Nothing waiting on you.</li>`;
      $("#todoList").innerHTML = d.todos.map(t => card(t, { status: true })).join("") || `<li class="empty">No to-dos.</li>`;
    } catch (e) { $("#woyList").innerHTML = `<li class="err">${esc(e.message)}</li>`; }
  }

  // ─── Activity (Alice's) ───
  async function loadActivity() {
    try {
      const d = await getJSON("/api/nav/activity");
      const live = d.running.length;
      $("#activityLive").hidden = live === 0; $("#activityCount").textContent = live;
      $("#activityLiveMobile").hidden = live === 0;
      $("#runCount").textContent = d.running.length;
      $("#blockedCount").textContent = d.blocked.length;
      $("#stalledCount").textContent = d.stalled.length;
      $("#stalledGroup").hidden = d.stalled.length === 0;
      $("#stalledList").innerHTML = d.stalled.map(t => card(t, { status: true })).join("");
      $("#runList").innerHTML = d.running.map(t => card(t, { status: true })).join("") || `<li class="empty">Alice is idle.</li>`;
      $("#blockedList").innerHTML = d.blocked.map(t => card(t, { status: true })).join("") || `<li class="empty">Nothing blocked.</li>`;
      $("#backlogLine").textContent = d.backlog ? `+ ${d.backlog} drafts in the backlog` : "";
    } catch (e) { $("#runList").innerHTML = `<li class="err">${esc(e.message)}</li>`; }
  }

  // ─── subscription usage (server-side fetch; token never reaches the browser) ───
  async function loadUsage() {
    try {
      const d = await getJSON("/api/nav/usage");
      if (!d.available || !d.seven_day) return;
      const used = d.seven_day.used_pct, left = Math.max(0, Math.round(100 - used));
      $("#usageText").textContent = `${left}% left this week`;
      const fill = $("#usageFill");
      fill.style.width = `${Math.min(100, used)}%`;
      fill.className = used >= 90 ? "hot" : used >= 70 ? "warm" : "";
      const r = d.seven_day.resets_at ? new Date(d.seven_day.resets_at) : null;
      const when = r ? r.toLocaleString("en-US", { timeZone: "America/New_York", weekday: "short", hour: "numeric" }).replace(",", "") : "";
      const five = d.five_hour ? ` · 5-hr: ${Math.round(100 - d.five_hour.used_pct)}% left` : "";
      $("#usageSub").textContent = (when ? `resets ${when}` : "") + five;
      $("#usageRow").hidden = false;
    } catch { /* hide on error */ }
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
    const sys = ["config", "services", "inference", "models", "credentials", "account", "about"].includes(name);
    $("#profileBtn")?.classList.toggle("active", sys);
    if (name === "tasks") loadTasks();
    if (name === "activity") loadActivity();
    if (name === "about") loadAbout();
  });

  document.addEventListener("DOMContentLoaded", async () => {
    wireMenu($("#profileBtn"), $("#profileMenu"));
    $("#profileBtn").addEventListener("click", loadUsage);
    wireMenu($("#pagesMoreBtn"), $("#pagesMoreMenu"));
    $("#pagesSheetBtn").addEventListener("click", (e) => {
      e.stopPropagation(); const s = $("#pagesSheet"); const open = s.hidden; closeMenus(); s.hidden = !open;
    });
    $("#pagesSheet").addEventListener("click", (e) => { if (e.target.id === "pagesSheet" || e.target.closest(".menu-item")) closeMenus(); });
    $("#aboutEditBtn").addEventListener("click", () => { $("#aboutEditNote").hidden = false; });
    try {
      const me = await getJSON("/api/me");
      const init = (me.username || "?").slice(0, 1).toUpperCase();
      $("#avatarInitial").textContent = init; $("#avatarInitialLg").textContent = init;
      $("#menuName").textContent = me.username.charAt(0).toUpperCase() + me.username.slice(1);
      $("#menuInstance").textContent = `${me.instance} instance`;
    } catch { /* app.js handles 401 */ }
    loadTasks(); loadActivity(); loadUsage();   // badges on boot
    await loadPages();
    const m = /^#page\/([a-z0-9-]+)$/.exec(initialHash);
    if (m) openPage(m[1]);
    setInterval(() => { loadTasks(); loadActivity(); }, 30000);
  });
})();
