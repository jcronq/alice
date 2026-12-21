// alice-console one-time setup link (backend/setup_links.py). The token is
// in the URL fragment; it's read once and wiped from the address bar.
(() => {
  "use strict";
  const token = location.hash.slice(1);
  history.replaceState(null, "", location.pathname);
  document.getElementById("setupHost").textContent = location.host;
  const err = document.getElementById("setupError");
  const btn = document.getElementById("setupBtn");
  const show = (m) => { err.textContent = m; err.hidden = false; };
  if (!token) { btn.hidden = true; show("This link is incomplete. Ask for a new one."); return; }
  if (!(window.alicePasskey && window.alicePasskey.supported())) {
    btn.hidden = true; show("This browser can't make passkeys here. Open the link in Safari or Chrome over https."); return;
  }
  btn.addEventListener("click", async () => {
    err.hidden = true;
    btn.disabled = true;
    try {
      const label = (navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || "this device";
      const r = await window.alicePasskey.setup(token, label);
      location.href = r.redirect || "/";
    } catch (ex) {
      show(ex.message || "Setup failed.");
      btn.disabled = false;
    }
  });
})();
