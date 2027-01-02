// The app's Pages: the documents among them, /#pages (the list) and /#page/<page>, /#page/<page>/c3 (to a
// comment). The document itself is page.js; this file gives it a place, an address and the way into the chat.
// The pages programs keep up and the reviews, in the same list, are nav.js's, which also opens the addresses.
(() => {
  "use strict";
  const $$ = (s) => [...document.querySelectorAll(s)], at = (id) => document.getElementById(id);
  const off = (document.documentElement.dataset.off || "").split(" ").includes("pages");   // backend/parts.py
  const source = window.AlicePage.http("/api/pages");
  let part = null, here = "", list = null;

  const onSignedOut = () => { location.href = `/login?next=${encodeURIComponent(location.pathname + location.hash)}`; };
  const onLink = (a) => (window.consoleFixAnchor ? window.consoleFixAnchor(a) : null);
  const title = (t) => { if (document.body.dataset.tab === "doc") at("mobileTitle").textContent = t; };

  // To push.js: which one is in front of them.
  const tell = () => document.dispatchEvent(new CustomEvent("console-doc", { detail: { page: here } }));
  function close() { part?.destroy(); part = null; here = ""; list?.destroy(); list = null; }
  function open(page, comment = "") {
    if (off) return;
    if (part && here === page) { if (comment) part.show(comment); return; }
    // Back leads to the list again.
    if (document.body.dataset.tab === "pages" && !window.consoleApp) history.pushState(null, "", "/#pages");
    const name = `/#page/${page}${comment ? `/${comment}` : ""}`;
    if (!window.consoleActivateTab("doc", name)) return;       // the iPhone app shows it as its next screen
    close();
    here = page;
    tell();
    window.scrollTo(0, 0);
    part = window.AlicePage.mount(at("docBox"), {
      page, comment, source, onSignedOut, onLink, onTitle: title, onBack: () => window.consoleActivateTab("pages"),
      onText: () => window.consoleRead?.mount(at("docRead"), `page/${page}`),
      onPicture: (img) => window.consoleOpenLightbox?.(img),
      onQuote: ({ title: name, block, text }) => {
        if (window.consoleActivateTab("chat")) at("aliceChat")?.quoteText?.(text, `About the page “${name}” (${page}, ${block}):`);
      },
    });
  }
  window.consoleOpenDoc = open;

  async function look() {
    if (off || document.hidden || document.body.classList.contains("role-limited")) return;
    let d;
    try { d = await source.list(); } catch { return; }
    const news = d.pages.filter((p) => !p.away && (p.new || p.changes || p.offers || p.failed)).length;
    for (const n of $$("[data-pages-badge]")) { n.hidden = !news; n.textContent = news; }
  }

  document.addEventListener("console-tab", (e) => {
    if (e.detail.name !== "doc") { const was = here; close(); if (was) tell(); }
    if (e.detail.name === "pages" && !off) {
      list = window.AlicePage.mountList(at("pagesDocs"), { source, onSignedOut, onOpen: (id) => open(id) });
      look();
    }
  });
  document.addEventListener("DOMContentLoaded", () => { look(); setInterval(look, 30000); document.addEventListener("visibilitychange", look); });
})();
