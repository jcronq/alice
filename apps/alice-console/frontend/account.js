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
        body: JSON.stringify({ current, new: next, endpoint: await window.consolePushEndpoint() }),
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

  // ---- your name: to sign in, and what Alice calls you (backend/own_name.py) ----
  const signForm = $("#signNameForm"), signMsg = $("#signNameMsg"), calledForm = $("#calledForm"), calledMsg = $("#calledMsg");
  let passkeysOnly = false, hasPasskey = false;

  function showSignIn(name) {
    $("#signNameNow").textContent = name;
    $("#pwUsername").value = name;
  }

  function showProof() {
    $("#signNamePw").hidden = passkeysOnly;
    $("#signNameCurrent").required = !passkeysOnly;
    $("#signNameBtn").hidden = passkeysOnly;
    $("#signNamePasskeyBtn").hidden = !hasPasskey;
    $("#signNamePasskeyBtn").textContent = passkeysOnly ? "Change it with your passkey" : "Use a passkey instead";
    $("#signNamePasskeyBtn").className = passkeysOnly ? "btn-primary" : "btn-link";
  }

  async function loadNames() {
    try {
      const r = await fetch("/api/account/name", { credentials: "same-origin" });
      if (!r.ok) return;                       // only the owner has these two
      const j = await r.json();
      passkeysOnly = j.passkey_only;
      showSignIn(j.sign_in);
      showProof();
      calledForm.hidden = j.called === null;
      if (document.activeElement !== $("#calledName")) $("#calledName").value = j.called || "";
      $("#nameSection").hidden = false;
    } catch { /* the rest of the page works without */ }
  }

  async function send(url, body, msg) {
    const r = await fetch(url, {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    const j = await r.json().catch(() => ({}));
    if (r.status === 401 && !body.passkey) { location.href = "/login"; return null; }
    if (r.ok) return j;
    say(msg, false, r.status === 429 ? "Too many attempts. Wait a few minutes." : (j.detail || `failed (${r.status})`));
    return null;
  }

  async function changeSignIn(proof) {
    signMsg.hidden = true;
    const buttons = signForm.querySelectorAll("button");
    if (!$("#signName").reportValidity()) return;
    buttons.forEach((b) => { b.disabled = true; });
    try {
      const j = await send("/api/account/sign-in-name", { name: $("#signName").value, ...(await proof()) }, signMsg);
      if (!j) return;
      signForm.reset();
      showSignIn(j.sign_in);
      window.consoleShowName?.(j.sign_in);
      say(signMsg, true, `Done. From now on you sign in as "${j.sign_in}". If your browser saved the old name with your password, let it save the new one.${hasPasskey ? " Your passkey goes on working, also where your device still shows the old name beside it." : ""}`);
    } catch (ex) {
      say(signMsg, false, ex.name === "NotAllowedError" ? "The passkey wasn't used, so nothing was changed." : (ex.message || "It didn't work. Nothing was changed."));
    } finally { buttons.forEach((b) => { b.disabled = false; }); }
  }

  signForm?.addEventListener("submit", (e) => {
    e.preventDefault();
    if (passkeysOnly) return;                  // Enter in the field: the passkey has its button
    changeSignIn(async () => ({ current: $("#signNameCurrent").value }));
  });
  $("#signNamePasskeyBtn")?.addEventListener("click", () => changeSignIn(async () => ({ passkey: await window.alicePasskey.answer() })));

  calledForm?.addEventListener("submit", async (e) => {
    e.preventDefault();
    calledMsg.hidden = true;
    try {
      const j = await send("/api/account/called", { name: $("#calledName").value }, calledMsg);
      if (!j) return;
      $("#calledName").value = j.called;
      const canRestart = !(document.documentElement.dataset.off || "").split(" ").includes("credentials");
      $("#calledRestartBtn").hidden = !canRestart;
      say(calledMsg, true, `Saved. Your messages here reach her under the name ${j.called} from now on. Everywhere else she uses it after her next restart.`);
    } catch (ex) { say(calledMsg, false, "Network error: " + ex.message); }
  });
  $("#calledRestartBtn")?.addEventListener("click", async (e) => {
    if (!confirm("Restart Alice now? What she is doing at the moment is broken off.")) return;
    const btn = e.currentTarget;
    btn.disabled = true;
    say(calledMsg, true, "Restarting her…");
    try {
      const r = await fetch("/api/alice/restart", { method: "POST", credentials: "same-origin" });
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.ok) { btn.hidden = true; say(calledMsg, true, "Restarted. She knows your name now."); }
      else say(calledMsg, false, "The restart didn't work. The name is saved all the same.");
    } catch { say(calledMsg, false, "The restart didn't work. The name is saved all the same."); }
    btn.disabled = false;
  });

  // ---- passkeys ----
  const list = $("#passkeyList");
  const addBtn = $("#passkeyAddBtn");
  const pkMsg = $("#passkeyMsg");

  async function loadPasskeys() {
    loadNames();
    let data;
    try {
      const r = await fetch("/api/account/passkeys", { credentials: "same-origin" });
      if (r.status === 401) { location.href = "/login"; return; }
      data = await r.json();
    } catch { return; }
    const me = await fetch("/api/me", { credentials: "same-origin" }).then((r) => r.json()).catch(() => null);
    if (me && me.username) $("#pwUsername").value = me.username;
    const pwSec = $("#passwordSection");
    if (pwSec) pwSec.hidden = !!(me && me.passkey_only);
    const rl = $("#remoteLinkBtn");
    if (rl) rl.hidden = !(me && me.lan);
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
        const r = await fetch(`/api/account/passkeys/${encodeURIComponent(p.id)}/delete`, { method: "POST", credentials: "same-origin" });
        if (!r.ok) {
          let d = `failed (${r.status})`;
          try { d = (await r.json()).detail || d; } catch {}
          say(pkMsg, false, d);
        }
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
    hasPasskey = !addBtn.hidden && (data.passkeys || []).some((p) => p.rp_id === data.rp_id);
    showProof();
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

  // Setup link for another device: 15 minutes, console.jcronq.com, minted
  // from a fresh sign-in here at home; works at home, or away through
  // Cloudflare Access as this person (backend/setup_links.py).
  $("#remoteLinkBtn")?.addEventListener("click", async () => {
    const out = $("#remoteLinkOut");
    out.hidden = true;
    try {
      const r = await fetch("/api/account/setup-link/remote", { method: "POST", credentials: "same-origin" });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) { say(out, false, j.detail || `failed (${r.status})`); return; }
      out.replaceChildren();
      const a = document.createElement("a");
      a.href = j.url;
      a.textContent = "Open this on the other device within 15 minutes";
      out.append(a);
      out.className = "account-msg ok";
      out.hidden = false;
    } catch (ex) {
      say(out, false, "Network error: " + ex.message);
    }
  });

  // ---- your recordings (backend/clips.py: only the caller's own) ----
  const recMsg = $("#recordingsMsg");
  let recWhat = null;
  async function loadRecordings() {
    const sec = $("#recordingsSection");
    if (!sec) return;
    let j;
    try {
      const r = await fetch("/api/voice/clips/list", { credentials: "same-origin" });
      if (!r.ok) throw new Error(r.status);
      j = await r.json();
    } catch { sec.hidden = true; return; }
    const none = !j.clips.length && !j.older && !j.more;
    sec.hidden = false;
    recWhat ??= $("#recordingsWhat").textContent;
    $("#recordingsWhat").textContent = j.on ? "What you say to Alice here, in the app and on your own calls, and what she says to you, is kept until you delete it, also on the "
      + "storage in your network. Fireside talks are not. In the console only you can see, hear or delete it." : recWhat;
    $("#recordingsCount").textContent = none ? "Nothing is kept right now." : [
      j.away ? "The storage in your network doesn't answer, so what is there isn't listed." : j.more ? `${j.more} more, from before these.` : "",
      j.older ? `${j.older} older ${j.older === 1 ? "one isn't" : "ones aren't"} listed: it isn't certain who said ${j.older === 1 ? "it" : "them"}.` : "",
    ].filter(Boolean).join(" ");
    $("#recordingsDeleteAll").hidden = none;
    $("#recordingsList").replaceChildren(...j.clips.map((c) => {
      const li = document.createElement("li");
      const what = document.createElement("span");
      const when = new Date(c.at * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
      what.textContent = `${c.private ? "🔒 " : ""}${when} · ${c.by === "alice" ? "Alice: " : ""}${c.text || "no words"}`;
      const play = document.createElement("audio");
      play.controls = true;
      play.preload = "none";
      play.src = `/api/voice/clips/${encodeURIComponent(c.id)}/audio`;
      play.setAttribute("aria-label", `Recording from ${when}`);
      const del = document.createElement("button");
      del.className = "btn-link btn-danger";
      del.textContent = "Delete";
      del.setAttribute("aria-label", `Delete the recording from ${when}`);
      del.addEventListener("click", () => removeRecordings(`/${encodeURIComponent(c.id)}`));
      li.append(what, play, del);
      return li;
    }));
  }
  async function removeRecordings(which) {
    recMsg.hidden = true;
    let ok = false, later = false;
    try {
      const r = await fetch("/api/voice/clips" + which, { method: "DELETE", credentials: "same-origin" });
      ok = r.ok;
      later = (await r.json()).later === true;
    } catch {}
    if (!ok) say(recMsg, false, "It couldn't be deleted. Please try again.");
    else if (later) say(recMsg, true, "Deleted here. What is on the storage in your network goes as soon as that answers.");
    loadRecordings();
  }
  $("#recordingsDeleteAll")?.addEventListener("click", () => {
    if (confirm("Delete all your recordings? This can't be undone.")) removeRecordings("");
  });

  document.addEventListener("console-tab", (e) => { if (e.detail.name === "account") loadRecordings(); });
  if (document.querySelector('.tab-panel[data-panel="account"]')?.classList.contains("active")) loadRecordings();

  // ---- sessions ----
  const revokeMsg = $("#revokeMsg");
  $("#revokeBtn")?.addEventListener("click", async () => {
    revokeMsg.hidden = true;
    if (!confirm("Sign out every other browser and device?")) return;
    try {
      const r = await fetch("/api/account/sessions/revoke", {
        method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ endpoint: await window.consolePushEndpoint() }),
      });
      if (r.status === 401) { location.href = "/login"; return; }
      let d = `failed (${r.status})`;
      if (!r.ok) { try { d = (await r.json()).detail || d; } catch {} }
      say(revokeMsg, r.ok, r.ok ? "Done. Every other session is signed out." : d);
    } catch (ex) {
      say(revokeMsg, false, "Network error: " + ex.message);
    }
  });

  // ---- private calls (backend/calls/kept.py) ----
  const pcSection = $("#privateCallsSection");
  const pcMsg = $("#privateCallsMsg");
  const whenOf = (s) => new Date(s * 1000).toLocaleString([], { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  async function loadPrivateCalls() {
    let calls;
    try {
      const r = await fetch("/api/calls/private", { credentials: "same-origin" });
      if (!r.ok) return;
      calls = (await r.json()).calls || [];
    } catch { return; }
    pcSection.hidden = !calls.length;
    $("#privateCallsList").replaceChildren(...calls.map((c) => {
      const li = document.createElement("li");
      const name = document.createElement("span");
      name.textContent = `${whenOf(c.began)} · ${c.messages} message${c.messages === 1 ? "" : "s"}`;
      const del = document.createElement("button");
      del.className = "btn-link btn-danger";
      del.textContent = "Delete";
      del.addEventListener("click", () => forgetCalls({ id: c.id }, `Delete what was said in private on the call of ${whenOf(c.began)}, and its sound if that was kept? This can't be undone.`));
      li.append(name, del);
      return li;
    }));
  }
  async function forgetCalls(which, question) {
    pcMsg.hidden = true;
    if (!confirm(question)) return;
    try {
      const r = await fetch("/api/calls/private/delete", {
        method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify(which),
      });
      if (r.status === 401) { location.href = "/login"; return; }
      const got = await r.json().catch(() => ({}));
      say(pcMsg, r.ok, r.ok ? (got.later ? "Deleted here. Sound that is on the storage in your network goes as soon as that answers." : "Deleted.")
        : got.detail || `failed (${r.status})`);
    } catch (ex) {
      say(pcMsg, false, "Network error: " + ex.message);
    }
    loadPrivateCalls();
  }
  $("#privateCallsAllBtn")?.addEventListener("click", () => forgetCalls({ all: true }, "Delete what was said in private on all your calls, and their sound if that was kept? This can't be undone."));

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
  // Crop dialog. The server decodes the upload (HEIC/AVIF/… → JPEG preview,
  // EXIF-rotated, ≤1600px) and holds it under a token; we show that preview,
  // the user pans/zooms a square under a circle mask, and Save sends the
  // square as normalized 0-1 coords of the preview. Nothing is stored
  // before Save. State is zoom + the crop centre in image fractions, so a
  // resize/rotation keeps the framing.
  const crop = {
    modal: $("#avatarCropModal"), stage: $("#avatarCropStage"), img: $("#avatarCropImg"),
    status: $("#avatarCropStatus"), zoomIn: $("#avatarCropZoom"), msg: $("#avatarCropMsg"),
    save: $("#avatarCropSave"), cancel: $("#avatarCropCancel"),
    token: null, W: 0, H: 0, z: 1, ux: 0.5, uy: 0.5, busy: false, seq: 0,
  };
  const ZMAX = 5;
  const side = () => crop.stage.clientWidth || 1;
  // displayed image size at zoom z: "cover" the square at z=1
  const dims = (z) => { const k = (side() / Math.min(crop.W, crop.H)) * z; return [crop.W * k, crop.H * k]; };
  function clampCentre() {
    const S = side(), [dw, dh] = dims(crop.z);
    const hx = S / (2 * dw), hy = S / (2 * dh);
    crop.ux = Math.min(Math.max(crop.ux, hx), 1 - hx);
    crop.uy = Math.min(Math.max(crop.uy, hy), 1 - hy);
  }
  function render() {
    if (!crop.W) return;
    clampCentre();
    const S = side(), [dw, dh] = dims(crop.z), k = dw / crop.W;
    const tx = S / 2 - crop.ux * dw, ty = S / 2 - crop.uy * dh;
    crop.img.style.width = crop.W + "px";
    crop.img.style.height = crop.H + "px";
    crop.img.style.transform = `translate(${tx}px, ${ty}px) scale(${k})`;
    crop.zoomIn.value = String(crop.z);
  }
  // zoom to z keeping the image point under stage point (cx, cy) fixed
  function zoomAt(z, cx, cy) {
    z = Math.min(Math.max(z, 1), ZMAX);
    const S = side(), [dw0, dh0] = dims(crop.z), [dw1, dh1] = dims(z);
    const pu = crop.ux + (cx - S / 2) / dw0, pv = crop.uy + (cy - S / 2) / dh0;
    crop.z = z;
    crop.ux = pu - (cx - S / 2) / dw1;
    crop.uy = pv - (cy - S / 2) / dh1;
    render();
  }
  function panBy(dx, dy) {
    const [dw, dh] = dims(crop.z);
    crop.ux -= dx / dw;
    crop.uy -= dy / dh;
    render();
  }
  function cropRect() {
    const S = side(), [dw, dh] = dims(crop.z), w = S / dw, h = S / dh;
    return { x: crop.ux - w / 2, y: crop.uy - h / 2, w, h };
  }
  const stagePt = (e) => { const r = crop.stage.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };

  const ptrs = new Map();
  let pinch = null;
  crop.stage.addEventListener("pointerdown", (e) => {
    if (!crop.W) return;
    try { crop.stage.setPointerCapture(e.pointerId); } catch {}
    ptrs.set(e.pointerId, stagePt(e));
    crop.stage.classList.add("dragging");
    if (ptrs.size === 2) {
      const [a, b] = [...ptrs.values()];
      pinch = { d: Math.hypot(a[0] - b[0], a[1] - b[1]) || 1, z: crop.z, m: [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2] };
    }
    e.preventDefault();
  });
  crop.stage.addEventListener("pointermove", (e) => {
    if (!ptrs.has(e.pointerId)) return;
    const prev = ptrs.get(e.pointerId), cur = stagePt(e);
    ptrs.set(e.pointerId, cur);
    if (ptrs.size >= 2 && pinch) {
      const [a, b] = [...ptrs.values()];
      const m = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
      panBy(m[0] - pinch.m[0], m[1] - pinch.m[1]);
      zoomAt(pinch.z * (Math.hypot(a[0] - b[0], a[1] - b[1]) / pinch.d), m[0], m[1]);
      pinch.m = m;
    } else if (ptrs.size === 1) {
      panBy(cur[0] - prev[0], cur[1] - prev[1]);
    }
    e.preventDefault();
  });
  const ptrEnd = (e) => {
    ptrs.delete(e.pointerId);
    if (ptrs.size < 2) pinch = null;
    if (!ptrs.size) crop.stage.classList.remove("dragging");
  };
  crop.stage.addEventListener("pointerup", ptrEnd);
  crop.stage.addEventListener("pointercancel", ptrEnd);
  crop.stage.addEventListener("wheel", (e) => {
    if (!crop.W) return;
    e.preventDefault();
    const [cx, cy] = stagePt(e);
    zoomAt(crop.z * Math.exp(-e.deltaY * (e.deltaMode === 1 ? 0.05 : 0.0015)), cx, cy);
  }, { passive: false });
  // iOS Safari fires its own gesture events on pinch — keep the page from zooming
  for (const t of ["gesturestart", "gesturechange"]) crop.stage.addEventListener(t, (e) => e.preventDefault());
  crop.stage.addEventListener("keydown", (e) => {
    const step = 12, S = side();
    const k = { ArrowLeft: [step, 0], ArrowRight: [-step, 0], ArrowUp: [0, step], ArrowDown: [0, -step] }[e.key];
    if (k) { panBy(k[0], k[1]); e.preventDefault(); }
    else if (e.key === "+" || e.key === "=") { zoomAt(crop.z * 1.1, S / 2, S / 2); e.preventDefault(); }
    else if (e.key === "-") { zoomAt(crop.z / 1.1, S / 2, S / 2); e.preventDefault(); }
  });
  crop.zoomIn.addEventListener("input", () => zoomAt(parseFloat(crop.zoomIn.value) || 1, side() / 2, side() / 2));
  if (window.ResizeObserver) new ResizeObserver(() => render()).observe(crop.stage);

  function closeCrop() {
    crop.seq++;  // drop any in-flight preview response
    crop.modal.hidden = true;
    crop.token = null;
    crop.W = crop.H = 0;
    crop.img.hidden = true;
    crop.img.removeAttribute("src");
    ptrs.clear(); pinch = null;
    avFile.value = "";
  }
  function cropError(text) {
    crop.status.hidden = true;
    say(crop.msg, false, text);
  }
  async function openCrop(f) {
    const seq = ++crop.seq;
    crop.msg.hidden = true;
    crop.save.disabled = true;
    crop.img.hidden = true;
    crop.status.hidden = false;
    crop.status.textContent = "Uploading…";
    crop.z = 1; crop.ux = crop.uy = 0.5; crop.W = crop.H = 0;
    crop.zoomIn.value = "1";
    crop.modal.hidden = false;
    const fd = new FormData();
    fd.append("file", f, f.name || "photo");
    let r, j = {};
    try {
      r = await fetch("/api/account/avatar/preview", { method: "POST", credentials: "same-origin", body: fd });
      try { j = await r.json(); } catch {}
    } catch (ex) {
      if (seq === crop.seq) cropError("Network error: " + ex.message);
      return;
    }
    if (seq !== crop.seq) return;
    if (r.status === 401) { location.href = "/login"; return; }
    if (!r.ok) {
      closeCrop();
      return say(avMsg, false, j.detail || `Upload failed (${r.status}).`);
    }
    crop.status.textContent = "Loading…";
    crop.token = j.token;
    crop.img.onload = () => {
      if (seq !== crop.seq) return;
      crop.W = crop.img.naturalWidth || j.width;
      crop.H = crop.img.naturalHeight || j.height;
      crop.img.hidden = false;
      crop.status.hidden = true;
      crop.save.disabled = false;
      render();
      crop.stage.focus({ preventScroll: true });
    };
    crop.img.onerror = () => { if (seq === crop.seq) cropError("Couldn't load the preview — pick the picture again."); };
    crop.img.src = `/api/account/avatar/preview/${encodeURIComponent(j.token)}`;
  }

  avFile?.addEventListener("change", () => {
    const f = avFile.files && avFile.files[0];
    if (!f) return;
    avMsg.hidden = true;
    openCrop(f);
  });
  crop.cancel.addEventListener("click", closeCrop);
  crop.modal.addEventListener("click", (e) => { if (e.target === crop.modal && !crop.busy) closeCrop(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !crop.modal.hidden && !crop.busy) closeCrop(); });
  crop.save.addEventListener("click", async () => {
    if (!crop.token || !crop.W || crop.busy) return;
    crop.busy = true;
    crop.save.disabled = true;
    crop.msg.hidden = true;
    try {
      const r = await fetch("/api/account/avatar/save", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: crop.token, crop: cropRect() }),
      });
      let j = {};
      try { j = await r.json(); } catch {}
      if (r.status === 401) { location.href = "/login"; return; }
      if (!r.ok) {
        crop.save.disabled = r.status === 410;  // expired: only Cancel + re-pick helps
        return say(crop.msg, false, j.detail || `Save failed (${r.status}).`);
      }
      avatarSet(j.avatar_version);
      closeCrop();
      say(avMsg, true, "Profile picture updated.");
    } catch (ex) {
      crop.save.disabled = false;
      say(crop.msg, false, "Network error: " + ex.message);
    } finally {
      crop.busy = false;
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

  document.querySelector('.tab[data-tab="account"]')?.addEventListener("click", loadPrivateCalls);
  if (document.querySelector('.tab-panel[data-panel="account"]')?.classList.contains("active")) loadPrivateCalls();
})();
