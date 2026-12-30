// The first sign-in of a new install (backend/first_run.py).
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const form = $("welcomeForm"), err = $("welcomeError"), open = document.body.dataset.state === "open";
  form.hidden = !open;
  $("welcomeNoCode").hidden = open;
  $("welcomeReload").addEventListener("click", () => location.reload());
  $("showPw").addEventListener("change", (e) => { $("password").type = e.target.checked ? "text" : "password"; });
  // K7QM4XWP → K7QM-4XWP while typing at the end.
  $("code").addEventListener("input", (e) => {
    const el = e.target;
    if (el.selectionStart !== el.value.length) return;
    const raw = el.value.toUpperCase().replace(/[^A-Z0-9]/g, "").slice(0, 8);
    el.value = raw.length > 4 ? `${raw.slice(0, 4)}-${raw.slice(4)}` : raw;
  });
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    err.hidden = true;
    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    const say = (m) => { err.textContent = m; err.hidden = false; button.disabled = false; };
    try {
      const r = await fetch("/api/first-run", {
        method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ code: $("code").value, name: $("username").value, password: $("password").value }),
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) return say(r.status === 429 ? "Too many tries. Wait a quarter of an hour." : j.detail || "That didn't work.");
      try { sessionStorage.setItem("aliceWelcome", j.username || ""); } catch { /* private window */ }
      location.href = j.redirect || "/";
    } catch {
      say("Alice's computer didn't answer. Is it on, and are you on the same network?");
    }
  });
})();
