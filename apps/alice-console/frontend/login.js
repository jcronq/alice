// alice-console login page. External file (not inline) — the CSP is
// script-src 'self'.
(() => {
  "use strict";
  const form = document.getElementById("loginForm");
  const err = document.getElementById("loginError");
  document.getElementById("loginHost").textContent = location.host;

  const show = (msg) => { err.textContent = msg; err.hidden = false; };
  const failMessage = async (r) => {
    if (r.status === 429) return "Too many attempts — wait a few minutes and try again.";
    try { return (await r.json()).detail || "Sign-in failed."; } catch { return "Sign-in failed."; }
  };

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    err.hidden = true;
    const data = new URLSearchParams(new FormData(form));
    try {
      const r = await fetch("/login", { method: "POST", body: data, credentials: "same-origin" });
      if (r.ok) {
        const j = await r.json();
        location.href = j.redirect || "/";
      } else {
        show(r.status === 401 ? "Invalid credentials." : await failMessage(r));
      }
    } catch (ex) {
      show("Network error: " + ex.message);
    }
  });

  const pk = document.getElementById("passkeyLoginBtn");
  if (document.body.dataset.passkeyOnly) {
    // Passwords are off: the form's fields go, the passkey button stays.
    for (const el of form.querySelectorAll("label, input, button[type=submit]")) el.hidden = true;
    pk.textContent = "Sign in with Face ID";
    pk.className = "btn-primary passkey-btn";
    const hint = document.createElement("p");
    hint.className = "muted";
    hint.textContent = "No passkey on this device yet? Open your setup link at home.";
    form.append(hint);
  }
  if (window.alicePasskey && window.alicePasskey.supported()) {
    pk.hidden = false;
    pk.addEventListener("click", async () => {
      err.hidden = true;
      try {
        const r = await window.alicePasskey.login();
        location.href = r.redirect || "/";
      } catch (ex) {
        show(ex.message || "Passkey sign-in failed.");
      }
    });
  }
})();
