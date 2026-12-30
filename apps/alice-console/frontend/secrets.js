// "Secrets": save, replace or delete a key or password on the server
// (backend/secrets_page.py). A value goes in by one request and never comes out.
//
// The value is only ever in the text field and in that request: not in a
// variable that outlives it, a log, the address or the browser's storage. The
// field is emptied when it is saved, when he leaves the view and when the page goes.
// Questions are asked in the page: the app's web view has no confirm().
(() => {
  "use strict";
  const $ = (s) => document.querySelector(s);
  const nameField = $("#secName"), value = $("#secValue"), msg = $("#secMsg"), ask = $("#secAsk"), pw = $("#secPassword");
  let known = [], freshUntil = 0, password = false, busy = false, answer = null;

  const say = (ok, text) => {
    msg.className = `account-msg ${ok ? "ok" : "err"}`;
    msg.textContent = text;
    msg.hidden = !text;
  };
  const hide = () => {
    value.classList.add("sec-hidden");
    $("#secShow").textContent = "Show";
    $("#secShow").setAttribute("aria-pressed", "false");
  };
  const clear = () => { value.value = ""; hide(); };

  async function call(url, body) {
    let r;
    try {
      r = await fetch(url, body === undefined ? { credentials: "same-origin", cache: "no-store" } : {
        method: "POST", credentials: "same-origin", cache: "no-store",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
    } catch { throw new Error("The console can't be reached. Look at the list before you try again."); }
    if (r.status === 401) { clear(); location.href = "/login"; throw new Error("Please sign in again."); }
    let j = {};
    try { j = await r.json(); } catch {}
    if (!r.ok) {
      const e = new Error(r.status === 429 ? "Too many attempts. Wait a few minutes." : String(j.detail || `That didn't work (${r.status}).`));
      e.status = r.status;
      throw e;
    }
    return j;
  }

  // ── questions ──
  function question(text, yes, danger = false, secret = false) {
    answer?.(false);
    $("#secAskText").textContent = text;
    $("#secYes").textContent = yes;
    $("#secYes").classList.toggle("btn-danger", danger);
    pw.hidden = !secret; pw.value = "";
    ask.hidden = false;
    ask.scrollIntoView({ block: "center" });
    (secret ? pw : $("#secNo")).focus({ preventScroll: true });
    return new Promise((done) => { answer = (ok) => { answer = null; ask.hidden = true; done(ok); }; });
  }
  $("#secNo").addEventListener("click", () => answer?.(false));
  $("#secYes").addEventListener("click", () => answer?.(true));
  ask.addEventListener("keydown", (e) => {
    if (e.key === "Escape") answer?.(false);
    if (e.key === "Enter" && e.target === pw) { e.preventDefault(); answer?.(true); }
  });

  // Is it still him? A passkey, or his password where there is none. False: he gave up.
  async function proven() {
    if (Date.now() < freshUntil - 10000) return true;
    let why = "";
    if (window.alicePasskey?.supported()) {
      try {
        freshUntil = Date.now() + (await window.alicePasskey.fresh()).fresh_for * 1000;
        return true;
      } catch (e) {
        if (!password) throw new Error(e.name === "NotAllowedError" ? "That needs your passkey." : e.message);
        // No passkey here, or he closed it.
      }
    } else if (!password) throw new Error("That needs your passkey, and there are none in this window. Open the console in Safari.");
    for (;;) {
      if (!await question(`${why}Your password, to be sure it's you.`, "Continue", false, true)) return false;
      try {
        const given = pw.value; pw.value = "";
        freshUntil = Date.now() + (await call("/api/account/fresh/password", { password: given })).fresh_for * 1000;
        return true;
      } catch (e) {
        if (e.status !== 403) throw e;
        why = "That wasn't it. ";
      }
    }
  }
  // Once more if the server finds the sign-in too old after all.
  async function change(url, body) {
    if (!await proven()) return null;
    try { return await call(url, body()); }
    catch (e) {
      if (e.status !== 403 || !e.message.startsWith("fresh sign-in")) throw e;
      freshUntil = 0;
      return await proven() ? call(url, body()) : null;
    }
  }
  async function once(work) {
    if (busy) return;
    busy = true; $("#secSave").disabled = true; say(true, "");
    try { await work(); }
    catch (e) { say(false, e.message); }
    finally { busy = false; $("#secSave").disabled = false; pw.value = ""; }
  }

  // ── the list ──
  const when = (s) => new Date(s * 1000).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
  function button(text, label, cls, click) {
    const b = document.createElement("button");
    b.type = "button"; b.className = `btn-link ${cls}`; b.textContent = text; b.setAttribute("aria-label", label);
    b.addEventListener("click", click);
    return b;
  }
  function row(s) {
    const li = document.createElement("li"), what = document.createElement("div");
    const n = document.createElement("span"), d = document.createElement("span");
    what.className = "sec-what"; n.className = "sec-name"; d.className = "dim";
    n.textContent = s.name; d.textContent = `${when(s.saved)} · ${s.bytes} bytes`;
    what.append(n, d);
    li.append(what,
      button("Replace", `Replace ${s.name}`, "", () => { nameField.value = s.name; say(true, ""); $("#secForm").scrollIntoView({ block: "start" }); value.focus({ preventScroll: true }); }),
      button("Delete", `Delete ${s.name}`, "btn-danger", () => once(async () => {
        if (!await question(`Delete ${s.name}? Whatever uses it stops working. The server keeps this one as the previous version.`, "Delete", true)) return;
        const r = await change("/api/secrets/delete", () => ({ name: s.name }));
        if (r) { await load(); say(true, `${s.name} is deleted.`); }
      })));
    return li;
  }
  async function load() {
    const d = await call("/api/secrets");
    known = d.secrets; password = d.password; freshUntil = Date.now() + d.fresh_for * 1000;
    $("#secNames").replaceChildren(...known.map((s) => Object.assign(document.createElement("option"), { value: s.name })));
    $("#secCount").textContent = String(known.length);
    $("#secList").replaceChildren(...known.map(row));
  }

  // ── the form ──
  $("#secForm").addEventListener("submit", (e) => {
    e.preventDefault();
    once(async () => {
      const name = nameField.value.trim();
      if (!/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(name)) throw new Error("A name is one word of letters, digits, dots, dashes and underscores.");
      let replace = known.some((s) => s.name === name);
      const sure = () => question(`Replace ${name}? The one there now is kept as the previous version.`, "Replace");
      if (replace && !await sure()) return;
      const send = () => change("/api/secrets/save", () => ({ name, value: value.value, replace }));
      let r;
      try { r = await send(); }
      catch (err) {
        if (err.status !== 409) throw err;     // saved from elsewhere meanwhile
        if (!await sure()) return;
        replace = true;
        r = await send();
      }
      if (!r) return;
      clear(); nameField.value = "";
      try { await load(); } catch {}
      say(true, `Saved as ${r.name} (${r.bytes} bytes).${r.told ? " Alice knows it's there." : ""}`);
    });
  });
  $("#secShow").addEventListener("click", () => {
    const hidden = value.classList.toggle("sec-hidden");
    $("#secShow").textContent = hidden ? "Show" : "Hide";
    $("#secShow").setAttribute("aria-pressed", String(!hidden));
  });
  $("#secPaste").addEventListener("click", async () => {
    try { value.value = await navigator.clipboard.readText(); say(true, ""); }
    catch { value.focus(); say(false, "I can't get at the clipboard here. Hold the field and choose Paste."); }
  });

  document.addEventListener("console-tab", (e) => {
    if (e.detail.name === "secrets") load().catch((x) => say(false, x.message));
    else { answer?.(false); clear(); nameField.value = ""; say(true, ""); }
  });
  window.addEventListener("pagehide", () => { answer?.(false); clear(); });
})();
