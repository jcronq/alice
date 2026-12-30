// The owner's app (backend/parts.py): hides the parts that are off, says when there is a newer
// version, and greets once after the first sign-in. The author's consoles don't load this file.
(() => {
  "use strict";
  const off = new Set((document.documentElement.dataset.off || "").split(" ").filter(Boolean));
  const el = (tag, cls, text) => Object.assign(document.createElement(tag), { className: cls, textContent: text || "" });

  function hideParts() {
    const gone = (n) => { if (n) { n.hidden = true; n.classList.add("part-off"); } };
    for (const part of off) document.querySelectorAll(`.tab[data-tab="${part}"], [data-panel="${part}"], .config-section-btn[data-section="${part}"], .config-section[data-section="${part}"]`).forEach(gone);
    if (off.has("pages")) document.querySelectorAll("#pagesMore, #pagesSheetBtn, .nav-sep, #pageTabs").forEach(gone);
    // An address of a part that isn't there opens the chat.
    if (off.has(location.hash.slice(1))) history.replaceState(null, "", "/#chat");
  }

  function note(text, more) {
    const box = el("div", "home-note");
    box.setAttribute("role", "status");
    box.append(el("p", "", text));
    if (more) box.append(more);
    const close = el("button", "btn-link", "Close");
    close.type = "button";
    close.addEventListener("click", () => box.remove());
    box.append(close);
    document.querySelector(".app-main")?.prepend(box);
    return close;
  }

  async function start() {
    hideParts();
    if (!document.body.classList.contains("app-page")) return;
    let name = "";
    try { name = sessionStorage.getItem("aliceWelcome") || ""; sessionStorage.removeItem("aliceWelcome"); } catch { /* fine */ }
    if (name) note(`You're signed in. Next time your name is "${name}". Say hello to Alice below.`);
    let app;
    try {
      const r = await fetch("/api/app", { credentials: "same-origin" });
      if (!r.ok) return;
      app = await r.json();
    } catch { return; }
    const about = document.getElementById("menuInstance");
    if (about && app.version) {
      const say = () => { if (about.textContent !== `Alice ${app.version}`) about.textContent = `Alice ${app.version}`; };
      say();
      new MutationObserver(say).observe(about, { childList: true });
    }
    if (!app.update) return;
    let seen = "";
    try { seen = localStorage.getItem("aliceUpdateSeen") || ""; } catch { /* fine */ }
    if (seen === app.newest) return;
    const how = el("p", "muted", "On the computer she runs on, type: ");
    how.append(el("code", "", "alice-update"));
    note(`Alice ${app.newest} is out. You have ${app.version}.`, how)
      .addEventListener("click", () => { try { localStorage.setItem("aliceUpdateSeen", app.newest); } catch { /* fine */ } });
  }
  document.addEventListener("DOMContentLoaded", start);
})();
