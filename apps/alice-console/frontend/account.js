// alice-console Account tab: change password + passkeys.
// Backend: backend/security.py. Passkey ceremony helpers: passkey.js.
(() => {
  "use strict";
  const $ = (sel) => document.querySelector(sel);

  const say = (el, ok, msg) => {
    el.hidden = false;
    el.className = "account-msg " + (ok ? "ok" : "err");
    el.textContent = msg;
  };

  // ---- change password ----
  const pwForm = $("#pwForm");
  const pwMsg = $("#pwMsg");
  pwForm?.addEventListener("submit", async (e) => {
    e.preventDefault();
    pwMsg.hidden = true;
    const current = $("#pwCurrent").value;
    const next = $("#pwNew").value;
    if (next !== $("#pwConfirm").value) return say(pwMsg, false, "New passwords don't match.");
    try {
      const r = await fetch("/api/account/password", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ current, new: next }),
      });
      let j = {};
      try { j = await r.json(); } catch {}
      if (r.status === 401) { location.href = "/login"; return; }
      if (!r.ok) return say(pwMsg, false, r.status === 429 ? "Too many attempts — wait a few minutes." : (j.detail || `failed (${r.status})`));
      pwForm.reset();
      say(pwMsg, true, "Password changed. Other sessions are signed out.");
    } catch (ex) {
      say(pwMsg, false, "Network error: " + ex.message);
    }
  });

  // ---- passkeys ----
  const list = $("#passkeyList");
  const addBtn = $("#passkeyAddBtn");
  const pkMsg = $("#passkeyMsg");

  async function loadPasskeys() {
    let data;
    try {
      const r = await fetch("/api/account/passkeys", { credentials: "same-origin" });
      if (r.status === 401) { location.href = "/login"; return; }
      data = await r.json();
    } catch { return; }
    const me = await fetch("/api/me", { credentials: "same-origin" }).then((r) => r.json()).catch(() => null);
    if (me && me.username) $("#pwUsername").value = me.username;
    list.replaceChildren();
    for (const p of data.passkeys || []) {
      const li = document.createElement("li");
      const name = document.createElement("span");
      const used = p.last_used ? `last used ${p.last_used.slice(0, 10)}` : "never used";
      name.textContent = `${p.label} · ${p.rp_id} · ${used}`;
      const del = document.createElement("button");
      del.className = "btn-link btn-danger";
      del.textContent = "Remove";
      del.addEventListener("click", async () => {
        if (!confirm(`Remove passkey "${p.label}"?`)) return;
        await fetch(`/api/account/passkeys/${encodeURIComponent(p.id)}/delete`, { method: "POST", credentials: "same-origin" });
        loadPasskeys();
      });
      li.append(name, del);
      list.append(li);
    }
    if (!(data.passkeys || []).length) {
      const li = document.createElement("li");
      li.className = "muted";
      li.textContent = "No passkeys yet.";
      list.append(li);
    }
    addBtn.hidden = !(data.rp_id && window.alicePasskey && window.alicePasskey.supported());
  }

  addBtn?.addEventListener("click", async () => {
    pkMsg.hidden = true;
    try {
      const label = (navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || "this device";
      await window.alicePasskey.register(label);
      say(pkMsg, true, "Passkey added.");
      loadPasskeys();
    } catch (ex) {
      say(pkMsg, false, ex.message || "Passkey registration failed.");
    }
  });

  // ---- sessions ----
  const revokeMsg = $("#revokeMsg");
  $("#revokeBtn")?.addEventListener("click", async () => {
    revokeMsg.hidden = true;
    if (!confirm("Sign out every other browser and device?")) return;
    try {
      const r = await fetch("/api/account/sessions/revoke", { method: "POST", credentials: "same-origin" });
      if (r.status === 401) { location.href = "/login"; return; }
      say(revokeMsg, r.ok, r.ok ? "Done. Every other session is signed out." : `failed (${r.status})`);
    } catch (ex) {
      say(revokeMsg, false, "Network error: " + ex.message);
    }
  });

  // ---- profile picture (backend/avatar.py) ----
  const avFile = $("#avatarFile");
  const avMsg = $("#avatarMsg");
  const avRemove = $("#avatarRemoveBtn");
  const avatarSet = (v) => {
    if (window.consoleSetAvatar) window.consoleSetAvatar(v);
    if (avRemove) avRemove.hidden = !v;
  };
  async function loadAvatar() {
    try {
      const me = await fetch("/api/me", { credentials: "same-origin" }).then((r) => r.json());
      avatarSet(me.avatar_version || null);
    } catch {}
  }
  avFile?.addEventListener("change", async () => {
    const f = avFile.files && avFile.files[0];
    if (!f) return;
    avMsg.hidden = true;
    const fd = new FormData();
    fd.append("file", f, f.name || "avatar");
    try {
      const r = await fetch("/api/account/avatar", { method: "POST", credentials: "same-origin", body: fd });
      let j = {};
      try { j = await r.json(); } catch {}
      if (r.status === 401) { location.href = "/login"; return; }
      if (!r.ok) return say(avMsg, false, j.detail || `Upload failed (${r.status}).`);
      avatarSet(j.avatar_version);
      say(avMsg, true, "Profile picture updated.");
    } catch (ex) {
      say(avMsg, false, "Network error: " + ex.message);
    } finally {
      avFile.value = "";
    }
  });
  avRemove?.addEventListener("click", async () => {
    avMsg.hidden = true;
    try {
      const r = await fetch("/api/account/avatar/delete", { method: "POST", credentials: "same-origin" });
      if (r.status === 401) { location.href = "/login"; return; }
      if (!r.ok) return say(avMsg, false, `Remove failed (${r.status}).`);
      avatarSet(null);
      say(avMsg, true, "Profile picture removed.");
    } catch (ex) {
      say(avMsg, false, "Network error: " + ex.message);
    }
  });

  document.querySelector('.tab[data-tab="account"]')?.addEventListener("click", loadAvatar);
  if (document.querySelector('.tab-panel[data-panel="account"]')?.classList.contains("active")) loadAvatar();

  document.querySelector('.tab[data-tab="account"]')?.addEventListener("click", loadPasskeys);
  if (document.querySelector('.tab-panel[data-panel="account"]')?.classList.contains("active")) loadPasskeys();
})();
