// "Secrets": one entry for each service Alice has a key for (backend/secrets_page.py).
// A value goes in by one request and never comes out.
//
// The value is only ever in its field and in that request: not in a variable that
// outlives it, a log, the address or the browser's storage. A field is emptied when it
// is saved, when he leaves the view and when the page goes.
//
// A tap on Save always ends in a box right at the button: saved, not saved, or what it
// is waiting for. If he leaves before that, a bar on the next view says nothing was saved.
// Questions are asked in the page: the app's web view has no confirm().
(() => {
  "use strict";
  const $ = (s) => document.querySelector(s);
  const ask = $("#secAsk"), askText = $("#secAskText"), yes = $("#secYes"), no = $("#secNo"), pw = $("#secPassword");
  const left = $("#secLeft");
  const WAIT_PASSKEY = 60000, WAIT_SERVER = 45000, LEFT = "secrets-not-saved";
  const RED = "red", STATES = { works: "Works", refused: "Refused", unclear: "Couldn't be tested", untested: "Not tested" };
  let data = null, freshUntil = 0, password = false, open = null, answer = null;
  let job = null;               // the attempt that is running: {what, sent, stop}
  const slots = new Map();      // service id → the box at its button; outlives a new list

  // ── small things ──
  function el(tag, props = {}, ...kids) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (k === "class") e.className = v;
      else if (k in e && k !== "list") e[k] = v;
      else e.setAttribute(k, v);
    }
    e.append(...kids.filter((x) => x !== null && x !== undefined));
    return e;
  }
  const btn = (text, click, cls = "btn-link", label = "") => {
    const b = el("button", { type: "button", class: cls }, text);
    if (label) b.setAttribute("aria-label", label);
    b.addEventListener("click", click);
    return b;
  };
  const when = (s) => new Date(s * 1000).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
  const active = () => !!$('[data-panel="secrets"].active');
  const keep = (what) => { try { what ? localStorage.setItem(LEFT, what) : localStorage.removeItem(LEFT); } catch {} };  // the service's name only
  const slot = (id) => { if (!slots.has(id)) slots.set(id, el("div", { role: "status", "aria-live": "assertive" })); return slots.get(id); };
  const fields = () => [...document.querySelectorAll(".sec-value")];
  const hide = (f) => { f.classList.add("sec-hidden"); const b = f.secShow; b.textContent = "Show"; b.setAttribute("aria-pressed", "false"); };
  const clear = () => fields().forEach((f) => { f.value = ""; f.secNote.textContent = ""; if (f.dataset.plain === undefined) hide(f); });

  function show(at, kind, title, text = "", acts = [], quiet = false) {
    const box = el("div", { class: `sec-result ${kind}` }, el("strong", {}, `${{ ok: "✓ ", bad: "✕ ", warn: "! ", busy: "… " }[kind]}${title}`));
    if (text) box.append(el("p", {}, text));
    if (acts.length) box.append(el("div", { class: "sec-acts" }, ...acts));
    at.replaceChildren(box);
    if (active()) box.scrollIntoView({ block: "nearest" });
    else if (kind !== "busy" && !quiet) bar(kind, `${job ? `${job.what}: ` : ""}${title}. ${text}`);
  }
  function bar(kind, text) {
    left.className = `sec-left ${kind}`;
    $("#secLeftText").textContent = text;
    left.hidden = false;
  }
  $("#secLeftOk").addEventListener("click", () => { left.hidden = true; });
  $("#secLeftGo").addEventListener("click", () => { left.hidden = true; window.consoleActivateTab("secrets"); });

  // ── the server ──
  function lost(e) { const x = new Error(e.name === "TimeoutError" ? "The console didn't answer." : "The console can't be reached."); x.lost = true; return x; }
  async function call(url, body) {
    const opts = { credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(WAIT_SERVER) };
    let r, j = {};
    try {
      r = await fetch(url, body === undefined ? opts : { ...opts, method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      if (r.ok) j = await r.json();
      else try { j = await r.json(); } catch {}
    } catch (e) { throw lost(e); }
    if (r.status === 401) {
      if (job) keep(job.what);
      clear(); location.href = "/login";
      throw new Error("Please sign in again.");
    }
    if (!r.ok) {
      const e = new Error(r.status === 429 ? "Too many attempts. Wait a few minutes." : typeof j.detail === "string" ? j.detail : `That didn't work (${r.status}).`);
      e.status = r.status;
      throw e;
    }
    return j;
  }

  // ── questions, at the button ──
  function question(at, text, go, { danger = false, secret = false } = {}) {
    answer?.(false);
    askText.textContent = text;
    yes.textContent = go;
    yes.classList.toggle("btn-danger", danger);
    pw.hidden = !secret; pw.value = "";
    at.replaceChildren(ask);
    ask.hidden = false;
    ask.scrollIntoView({ block: "center" });
    (secret ? pw : no).focus({ preventScroll: true });
    return new Promise((done) => { answer = (ok) => { answer = null; ask.hidden = true; done(ok); }; });
  }
  no.addEventListener("click", () => answer?.(false));
  yes.addEventListener("click", () => answer?.(true));
  ask.addEventListener("keydown", (e) => {
    if (e.key === "Escape") answer?.(false);
    if (e.key === "Enter" && e.target === pw) { e.preventDefault(); answer?.(true); }
  });
  const gaveUp = () => Object.assign(new Error("You stopped before it was done."), { gaveUp: true });

  // Is it still him? A passkey, or his password. Whatever happens with the passkey's
  // window, he sees that nothing is done yet and has a way on.
  function passkey(at) {
    const stop = new AbortController();
    return new Promise((done, fail) => {
      const end = (f, x) => { clearTimeout(timer); job && (job.stop = null); stop.abort(); f(x); };
      const timer = setTimeout(() => end(fail, new Error("The passkey window didn't answer.")), WAIT_PASSKEY);
      if (job) job.stop = () => end(fail, gaveUp());
      show(at, "busy", "Nothing is saved yet", "Waiting for your passkey. If no window opens, go on here.", [
        ...(password ? [btn("Use my password", () => end(fail, new Error("")), "btn-primary")] : []),
        btn("Cancel", () => end(fail, gaveUp()))]);
      window.alicePasskey.fresh(stop.signal).then((r) => end(done, r), (e) => end(fail, e));
    });
  }
  async function proven(at) {
    if (Date.now() < freshUntil - 10000) return;
    let why = "";
    if (window.alicePasskey?.supported()) {
      try {
        freshUntil = Date.now() + (await passkey(at)).fresh_for * 1000;
        return;
      } catch (e) {
        if (e.gaveUp) throw e;
        if (!password) throw new Error(`${e.name === "NotAllowedError" ? "The passkey was refused or closed." : e.message || "The passkey didn't work."} This needs your passkey. Try again, or open the console in Safari.`);
        // No passkey here, or he closed it.
      }
    } else if (!password) throw new Error("This needs your passkey, and there are none in this window. Open the console in Safari.");
    for (;;) {
      if (!await question(at, `${why}Nothing is saved yet. Your password, to be sure it's you.`, "Continue", { secret: true })) throw gaveUp();
      try {
        const given = pw.value; pw.value = "";
        freshUntil = Date.now() + (await call("/api/account/fresh/password", { password: given })).fresh_for * 1000;
        return;
      } catch (e) {
        if (e.status !== 403) throw e;
        why = "That wasn't it. ";
      }
    }
  }
  // Once more if the server finds the sign-in too old after all.
  async function change(at, busy, url, body) {
    const send = () => {
      show(at, "busy", busy[0], busy[1]);
      if (job) job.sent = true;
      return call(url, body());
    };
    await proven(at);
    try { return await send(); }
    catch (e) {
      if (e.status !== 403 || !e.message.startsWith("fresh sign-in")) throw e;
      freshUntil = 0;
      if (job) job.sent = false;
      await proven(at);
      return send();
    }
  }

  // One attempt at a time. It can't end without a word: whatever `work` does, the box
  // at the button says how it went. `work` shows success itself.
  async function attempt(what, at, not, work) {
    if (job) {
      show(at, "bad", not, `${job.what} isn't finished. Finish or cancel that first.`);
      return;
    }
    job = { what, sent: false, stop: null };
    document.querySelectorAll(".sec-save").forEach((b) => { b.disabled = true; });
    try { await work(); }
    catch (e) {
      if (at.querySelector(".ok")) return;
      show(at, "bad", not, e.message || "Something went wrong in this page. Reload it and try again.", [], e.gaveUp);
    } finally {
      job = null; pw.value = "";
      document.querySelectorAll(".sec-save").forEach((b) => { b.disabled = false; });
      if (!at.querySelector(".sec-result:not(.busy)")) show(at, "bad", not, "It ended without an answer. Try again.");
      if (!fields().some((f) => f.value)) keep("");
    }
  }
  // The answer got lost on the way. Look whether the value arrived.
  async function arrived(find, before) {
    try { await load(); } catch { throw new Error("The console can't be reached, so it isn't known whether it was saved. Look here again when it is back."); }
    const now = find();
    if (now?.saved && now.saved !== before) return;
    throw new Error("The connection was lost before it arrived. Try again.");
  }

  // ── a field ──
  function valueField(id, label, kind, state) {
    const long = kind === "block" || kind === "google-json";
    const f = el(long ? "textarea" : "input", { id, class: "code sec-value sec-hidden", placeholder: state === "set" ? "Saved. Paste a new one to replace it." : " " });
    if (long) f.rows = 4; else { f.type = "text"; f.enterKeyHint = "done"; }
    for (const [k, v] of Object.entries({ autocomplete: "off", autocapitalize: "none", autocorrect: "off", spellcheck: "false", "data-1p-ignore": "", "data-lpignore": "true", "data-gramm": "false" })) f.setAttribute(k, v);
    const plain = kind === "text" || kind === "url";
    f.secShow = btn("Show", () => {
      const hidden = f.classList.toggle("sec-hidden");
      f.secShow.textContent = hidden ? "Show" : "Hide";
      f.secShow.setAttribute("aria-pressed", String(!hidden));
    }, "btn-link", `Show ${label}`);
    f.secShow.setAttribute("aria-pressed", "false");
    const note = el("p", { class: "dim sec-hint", role: "status" });
    const paste = btn("Paste", async () => {
      try { f.value = await navigator.clipboard.readText(); note.textContent = f.value.trim() ? "Pasted. Not saved yet." : "There is nothing to paste."; f.dispatchEvent(new Event("input", { bubbles: true })); }
      catch { f.focus(); note.textContent = "I can't get at the clipboard here. Hold the field and choose Paste."; }
    }, "btn-link", `Paste ${label}`);
    f.secNote = note;
    if (plain) { f.classList.remove("sec-hidden"); f.dataset.plain = ""; }
    return [f, el("div", {}, el("div", { class: "sec-row" }, el("label", { htmlFor: id }, label), el("span", { class: "sec-tools" }, paste, plain ? null : f.secShow)), f, note)];
  }
  // From the first letter on he may believe it's saved; the mark goes when it is.
  document.addEventListener("input", (e) => {
    if (!e.target.classList?.contains("sec-value")) return;
    if (!e.target.value) { if (!fields().some((f) => f.value)) keep(""); return; }
    keep(e.target.closest("[data-service]")?.dataset.name || "Your key");
  });

  // ── a service ──
  function savedText(r) {
    const known = r.told ? " Alice knows it's there." : " Alice couldn't be told; tell her yourself.";
    return `${r.check.text}${r.same ? " It is the same value as before, so its colour stays." : ""}${known}`;
  }
  function saveService(s, at, form, anyway = false) {
    return attempt(s.name, at, "Not saved", async () => {
      const inputs = [...form.querySelectorAll(".sec-value")];
      const given = () => Object.fromEntries(inputs.filter((f) => f.value.trim()).map((f) => [f.dataset.field, f.value]));
      const missing = s.fields.filter((f) => !f.optional && f.state !== "set" && f.state !== "unknown" && !inputs.find((i) => i.dataset.field === f.id).value.trim());
      if (!Object.keys(given()).length || missing.length) {
        const f = inputs.find((i) => i.dataset.field === (missing[0] || s.fields[0]).id);
        f.focus({ preventScroll: true });
        throw new Error(`${missing.length && Object.keys(given()).length ? `"${missing[0].label}" is` : s.fields.length > 1 ? "The fields are" : "The field is"} empty. Paste it first.`);
      }
      const before = s.saved, id = s.id;
      let r;
      try {
        r = await change(at, s.testable ? [`Testing it with ${s.name}`, "It is saved after that. Stay here for a moment."] : ["Saving", "Stay here for a moment."],
          "/api/secrets/service/save", () => ({ service: id, values: given(), anyway }));
      } catch (e) {
        if (!e.lost) throw e;
        await arrived(() => data.services.find((x) => x.id === id), before);
        clear();
        return show(at, "ok", "Saved", "The answer got lost on the way, but the new value is on the server.");
      }
      if (!r.saved) {
        const again = btn("Save it anyway", () => saveService(s, at, form, true));
        return show(at, "bad", "Not saved", `${r.check.text}${s.set ? " The one on the server stays as it is." : ""}`, [again]);
      }
      clear(); keep(""); left.hidden = true;
      const say = () => (r.check.state === "refused" ? show(at, "warn", "Saved, but it doesn't work", savedText(r)) : show(at, "ok", "Saved", savedText(r)));
      say();      // first the answer, then the list
      try { await load(); } catch {}
      say();
    });
  }
  function testService(s, at) {
    return attempt(s.name, at, "Not tested", async () => {
      show(at, "busy", `Asking ${s.name}`);
      const r = await call("/api/secrets/service/test", { service: s.id });
      try { await load(); } catch {}
      show(at, r.check.state === "works" ? "ok" : "bad", { works: "Tested", refused: "Refused" }[r.check.state] || "Not tested", r.check.text);
    });
  }
  function deleteService(s, at) {
    return attempt(s.name, at, "Not deleted", async () => {
      if (!await question(at, `Delete the key for ${s.name}? Whatever uses it stops working. The server keeps it as the previous version.`, "Delete", { danger: true })) throw gaveUp();
      await change(at, ["Deleting"], "/api/secrets/service/delete", () => ({ service: s.id }));
      try { await load(); } catch {}
      show(at, "ok", `The key for ${s.name} is deleted`);
      if (!at.isConnected || !at.offsetParent) bar("ok", `The key for ${s.name} is deleted.`);
    });
  }
  function oldKey(s, at) {
    const box = el("div", { class: "sec-result bad" }, el("strong", {}, "The old key still has to go"),
      el("p", {}, `It got out, so it must be deleted at ${s.name} too. Until then whoever has it can use it.`));
    const go = (gone) => attempt(s.name, at, "Not closed", async () => {
      const r = await change(at, [`Asking ${s.name} about the old key`], "/api/secrets/service/old", () => ({ service: s.id, gone }));
      try { await load(); } catch {}
      show(at, r.closed ? "ok" : "bad", r.closed ? "The old key is gone" : "The old key isn't gone", r.text);
    });
    box.append(el("div", { class: "sec-acts" }, s.manage ? link(s.manage, `Delete it at ${s.name}`) : null,
      s.old.tested ? btn("Check that it's gone", () => go(false), "btn-primary") : btn("I deleted it there", () => go(true), "btn-primary")));
    return box;
  }
  const link = (href, text) => el("a", { href, target: "_blank", rel: "noopener noreferrer", class: "sec-link" }, `${text} ↗`);
  const dots = (title, items) => (items.length ? [el("h4", {}, title), el("ul", { class: "sec-dots" }, ...items.map((t) => el("li", {}, t)))] : []);

  function opened(s) {
    const at = slot(s.id), form = el("form", { class: "sec-form", noValidate: true });
    form.setAttribute("autocomplete", "off");
    for (const f of s.fields) {
      const [input, box] = valueField(`sec-${s.id}-${f.id}`, f.label + (f.optional && s.fields.length > 1 ? " (not needed)" : ""), f.kind, f.state);
      input.dataset.field = f.id;
      form.append(box);
    }
    form.append(el("button", { type: "submit", class: "btn-primary sec-save" }, "Save"));
    form.addEventListener("submit", (e) => { e.preventDefault(); saveService(s, at, form); });
    return el("div", { class: "sec-open" },
      s.old ? oldKey(s, at) : null,
      el("p", { class: "sec-why" }, s.for),
      s.get ? link(s.get, `${s.fields.some((f) => f.kind === "password") ? "Change it at" : "Get a new one at"} ${s.name}`) : null,
      ...dots("It needs these rights", s.rights), form, at,
      s.set ? el("div", { class: "sec-small" }, s.testable ? btn("Test the saved one", () => testService(s, at)) : null, btn("Delete", () => deleteService(s, at), "btn-link btn-danger", `Delete the key for ${s.name}`)) : null,
      ...dots("Where it is used", s.used),
      ...dots("What happened", s.history.map((h) => `${when(h.at)}: ${h.text}`)));
  }
  function stateLine(s) {
    if (!s.set) return el("span", { class: "sec-state" }, "Not set");
    const c = s.check, no = c?.state === "refused";
    return el("span", { class: `sec-state${no ? " no" : ""}` },
      c ? `${no ? "✕ " : c.state === "works" ? "✓ " : ""}${STATES[c.state]}${c.state === "untested" ? "" : `, ${when(c.at)}`}` : "Not tested");
  }
  function card(s) {
    const red = s.mark?.colour === RED, isOpen = open === s.id;
    const li = el("li", { class: red ? "sec-red" : "" });
    li.dataset.service = s.id; li.dataset.name = s.name;
    const head = el("button", { type: "button", class: "sec-head", "aria-expanded": String(isOpen) },
      el("span", { class: "sec-what" }, el("span", { class: "sec-name" }, s.name), stateLine(s)),
      s.mark ? el("span", { class: `sec-chip ${s.mark.colour}` }, s.mark.word) : null);
    head.addEventListener("click", () => toggle(s.id));
    li.append(head);
    if (s.mark) li.append(el("p", { class: "sec-why" }, `${s.mark.why}${s.mark.at ? ` (${when(s.mark.at)})` : ""}`));
    if (s.old && !isOpen) li.append(btn("The old key still has to be deleted", () => toggle(s.id), "btn-primary"));
    else if (red && !isOpen) li.append(btn("Replace it now", () => { toggle(s.id); li.ownerDocument.querySelector(`[data-service="${s.id}"] .sec-value`)?.focus(); }, "btn-primary", `Replace the key for ${s.name} now`));
    if (isOpen) li.append(opened(s));
    return li;
  }
  function toggle(id) {
    const at = open && slot(open), was = data.services.find((s) => s.id === open);
    if (job) return show(slot(open || id), "bad", "Not finished", `${job.what} is still being worked on. Finish or cancel that first.`);
    if (at && fields().some((f) => f.value && f.closest("[data-service]"))) {
      clear(); keep("");
      bar("bad", `${was.name}: nothing was saved. You closed it before you tapped Save.`);
    }
    if (at) at.replaceChildren();
    open = open === id ? null : id;
    render();
    document.querySelector(`[data-service="${id}"]`)?.scrollIntoView({ block: "nearest" });
  }
  const rank = (s) => (s.mark?.colour === RED ? 0 : s.old ? 1 : s.check?.state === "refused" ? 2 : s.mark?.colour === "yellow" ? 3 : !s.set ? 4 : s.mark?.colour === "grey" ? 5 : 6);

  // ── something else ──
  const [otherValue, otherBox] = valueField("secValue", "Key or password", "block", "none");
  $("#secOtherValue").append(otherBox);
  $("#secOtherSlot").replaceWith(slot(""));
  const nameField = $("#secName");
  const asName = (t) => t.trim().replace(/\s+/g, "-");
  const serviceFor = (n) => data?.services.find((s) => { const x = n.toLowerCase(); return s.files.includes(x) || x === s.id || x === asName(s.name).toLowerCase() || (x.startsWith(s.id) && /^[-_.]?(api[-_.]?)?(token|key|password)$/.test(x.slice(s.id.length))); });
  nameField.addEventListener("input", () => {
    const n = asName(nameField.value), s = n && serviceFor(n);
    $("#secNameHint").textContent = s ? `${s.name} has its own entry in the list.` : n && n !== nameField.value ? `It will be called ${n}.` : "";
  });
  $("#secForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const at = slot("");
    attempt("Your key", at, "Not saved", async () => {
      const name = asName(nameField.value);
      if (!name) { nameField.focus({ preventScroll: true }); throw new Error("It needs a name. Say what it is for."); }
      if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(name)) throw new Error("The name can have letters, digits, spaces, dots and dashes, and begins with a letter or a digit.");
      if (!otherValue.value.trim()) { otherValue.focus({ preventScroll: true }); throw new Error("The field is empty. Paste the key first."); }
      const s = serviceFor(name);
      if (s) {
        return show(at, "bad", "Not saved", `${s.name} has its own entry, where it is tested as well. Paste it there.`, [btn(`Open ${s.name}`, () => { clear(); keep(""); at.replaceChildren(); $("#secAddBox").open ||= !s.set && !s.offer; if (open !== s.id) toggle(s.id); })]);
      }
      const find = () => [...data.secrets, ...data.managed].find((x) => x.name === name);
      const before = find()?.saved;
      let replace = !!find();
      const sure = async () => { if (!await question(at, `Replace ${name}? The one there now is kept as the previous version.`, "Replace")) throw gaveUp(); };
      if (replace) await sure();
      const send = () => change(at, ["Saving", "Stay here for a moment."], "/api/secrets/save", () => ({ name, value: otherValue.value, replace }));
      let r;
      try {
        try { r = await send(); }
        catch (err) {
          if (err.status !== 409) throw err;     // saved from elsewhere meanwhile
          await sure();
          replace = true;
          r = await send();
        }
      } catch (err) {
        if (!err.lost) throw err;
        await arrived(find, before);
        r = { name, told: true };
      }
      clear(); nameField.value = ""; $("#secNameHint").textContent = ""; keep("");
      const say = () => show(at, "ok", `Saved as ${r.name}`, r.told ? "Alice knows it's there." : "Alice couldn't be told; tell her yourself.");
      say();
      try { await load(); } catch {}
      say();
    });
  });
  function plain(s, mine) {
    const at = slot(`:${s.name}`), row = el("div", { class: "sec-plain" },
      el("div", { class: "sec-what" }, el("span", { class: "sec-name" }, s.name), el("span", { class: "dim" }, mine ? s.what : `${when(s.saved)} · ${s.bytes} bytes`)));
    if (s.mark) row.append(el("span", { class: `sec-chip ${s.mark.colour}` }, s.mark.word));
    if (!mine) row.append(
      btn("Replace", () => { nameField.value = s.name; $("#secForm").scrollIntoView({ block: "start" }); otherValue.focus({ preventScroll: true }); }, "btn-link", `Replace ${s.name}`),
      btn("Delete", () => attempt(s.name, at, "Not deleted", async () => {
        if (!await question(at, `Delete ${s.name}? Whatever uses it stops working. The server keeps this one as the previous version.`, "Delete", { danger: true })) throw gaveUp();
        await change(at, ["Deleting"], "/api/secrets/delete", () => ({ name: s.name }));
        await load();
        show(at, "ok", "Deleted"); show(slot(""), "ok", `${s.name} is deleted`);
      }), "btn-link btn-danger", `Delete ${s.name}`));
    return el("li", {}, row, s.mark ? el("p", { class: "sec-why" }, `${s.mark.why} (${when(s.mark.at)})`) : null, mine ? null : at);
  }

  // ── the list ──
  function render() {
    const mine = data.services.filter((s) => s.set || s.offer).sort((a, b) => rank(a) - rank(b));
    const more = data.services.filter((s) => !s.set && !s.offer);
    const typed = fields().filter((f) => f.value).map((f) => [f.id, f.value]);    // a new list doesn't empty a field
    $("#secServices").replaceChildren(...mine.map(card));
    $("#secAdd").replaceChildren(...more.map(card));
    $("#secAddBox").hidden = !more.length;
    $("#secList").replaceChildren(...data.secrets.map((s) => plain(s, false)));
    $("#secCount").textContent = data.secrets.length || "";
    $("#secManaged").replaceChildren(...data.managed.map((s) => plain(s, true)));
    $("#secManagedCount").textContent = String(data.managed.length);
    $("#secManagedBox").hidden = !data.managed.length;
    for (const [id, v] of typed) if (document.getElementById(id)) document.getElementById(id).value = v;
    if (job) document.querySelectorAll(".sec-save").forEach((b) => { b.disabled = true; });
  }
  async function load() {
    const d = await call("/api/secrets");
    data = d; password = d.password; freshUntil = Date.now() + d.fresh_for * 1000;
    $("#secLoad").hidden = true; $("#secBody").hidden = false;
    render();
  }
  function enter() {
    load().catch((e) => {
      $("#secLoad").replaceChildren(el("strong", {}, "The list can't be shown"), el("p", {}, `${e.message} Nothing can be saved until it is.`), btn("Try again", enter, "btn-primary"));
      $("#secLoad").hidden = false; $("#secBody").hidden = true;
    });
  }

  // Leaving before it is saved: the field is emptied, and he is told.
  function leave() {
    const f = fields().find((x) => x.value);
    const what = f ? f.closest("[data-service]")?.dataset.name || "Your key" : job && !job.sent ? job.what : null;
    const sent = job?.sent;
    job?.stop?.(); answer?.(false);
    clear(); nameField.value = ""; $("#secNameHint").textContent = "";
    return sent ? null : what;       // one that is on its way reports when it arrives
  }
  document.addEventListener("console-tab", (e) => {
    if (e.detail.name === "secrets") { if (!job) { slots.forEach((x) => x.replaceChildren()); open = null; if (data) render(); } return enter(); }
    const what = leave();
    keep("");
    if (what) bar("bad", `${what}: nothing was saved. You left before it was done.`);
  });
  window.addEventListener("pagehide", () => { const what = leave(); if (what) keep(what); });
  const before = (() => { try { return localStorage.getItem(LEFT); } catch { return null; } })();
  keep("");
  if (before) bar("bad", `${before}: nothing was saved. The page was closed before it was done.`);
  if (active()) enter();          // reloaded on this view: app.js opened it before this script was there
})();
