// The owner's app (backend/parts.py): hides the parts that are off, says when there is a newer
// version, and greets once after the first sign-in. The author's consoles don't load this file.
(() => {
  "use strict";
  const off = new Set((document.documentElement.dataset.off || "").split(" ").filter(Boolean));
  const el = (tag, cls, text) => Object.assign(document.createElement(tag), { className: cls, textContent: text || "" });

  function hideParts() {
    const gone = (n) => { if (n) { n.hidden = true; n.classList.add("part-off"); } };
    for (const part of off) document.querySelectorAll(`.tab[data-tab="${part}"], [data-panel="${part}"], ${part === "voice" ? '.config-section-btn[data-section="voice"], .config-section[data-section="voice"]' : "[data-none]"}`).forEach(gone);
    document.querySelector("#loginForm #username")?.focus();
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

  // Closes the note by itself when that is over.
  function goneWhen(close, over) {
    const look = setInterval(async () => {
      try {
        if (over(await (await fetch("/api/app", { credentials: "same-origin" })).json())) { clearInterval(look); close.click(); }
      } catch { /* next time */ }
    }, 10000);
    close.addEventListener("click", () => clearInterval(look));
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
    // Lines that speak of the author's set-up, or of nothing.
    const quiet = () => {
      const foot = document.getElementById("tasksFoot"), usage = document.getElementById("usageRow"), text = document.getElementById("usageText");
      if (foot && !foot.hidden) foot.hidden = true;
      if (usage && !usage.hidden && /unavailable/i.test(text?.textContent || "")) usage.hidden = true;
    };
    quiet();
    for (const id of ["tasksFoot", "usageRow"]) { const n = document.getElementById(id); if (n) new MutationObserver(quiet).observe(n, { childList: true, subtree: true, attributes: true, attributeFilter: ["hidden"] }); }
    if (app.sign_in_missing) {
      const how = el("p", "muted", "On the computer she runs on, type: ");
      how.append(el("code", "", "~/alice/install.sh"), el("br"), "It takes you to the sign-in and leaves the rest as it is. What you write to her meanwhile isn't lost.");
      const close = note("Alice can't answer yet: she has no sign-in for the AI model.", how);
      goneWhen(close, (now) => now.sign_in_missing === false);
    }
    // Once, until it changes: she works without Signal too.
    let told = "";
    try { told = localStorage.getItem("aliceSignalSeen") || ""; if (!app.signal_missing) localStorage.removeItem("aliceSignalSeen"); } catch { /* fine */ }
    if (app.signal_missing && told !== app.signal_missing) {
      const unlinked = app.signal_missing === "not-linked", how = el("p", "muted", unlinked
        ? "A phone number is filled in, but she was never linked to it. Everything else works. "
        : "Signal doesn't answer at the moment. Everything else works, and she keeps trying.");
      if (unlinked) how.append(Object.assign(el("a", "", "How to link her"), { href: "https://github.com/jcronq/alice/blob/master/docs/QUICKSTART.md#add-signal", target: "_blank", rel: "noopener" }));
      let over = false;
      const close = note("Alice isn't on Signal.", how);
      close.addEventListener("click", () => { try { if (!over) localStorage.setItem("aliceSignalSeen", app.signal_missing); } catch { /* fine */ } });
      goneWhen(close, (now) => (over = !now.signal_missing));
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
