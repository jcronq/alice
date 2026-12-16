// alice-console — SPA controller.
// Plain JS, no framework. Five tabs: chat, config, services, models,
// credentials. Chat is proxied to status-site :8095 (POST and SSE).

(() => {
  "use strict";

  // ─── helpers ───
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));
  const el = (tag, attrs = {}, kids = []) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") n.className = v;
      else if (k === "html") n.innerHTML = v;
      else if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v);
    }
    for (const k of kids) {
      if (k == null) continue;
      if (typeof k === "string") n.appendChild(document.createTextNode(k));
      else n.appendChild(k);
    }
    return n;
  };
  const fmt = (ts) => {
    try {
      const d = new Date(ts);
      if (isNaN(d.getTime())) return String(ts);
      return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    } catch { return String(ts); }
  };
  const api = async (url, opts = {}) => {
    const r = await fetch(url, { credentials: "same-origin", ...opts });
    if (r.status === 401) { location.href = "/login"; throw new Error("401"); }
    if (!r.ok) {
      let msg = r.statusText;
      try { msg = (await r.json()).detail || msg; } catch {}
      throw new Error(`${r.status}: ${msg}`);
    }
    const ct = r.headers.get("content-type") || "";
    return ct.includes("application/json") ? r.json() : r.text();
  };

  // ─── tabs ───
  const tabs = $$(".tab");
  const panels = $$(".tab-panel");
  function activateTab(name) {
    tabs.forEach(t => t.classList.toggle("active", t.dataset.tab === name));
    panels.forEach(p => p.classList.toggle("active", p.dataset.panel === name));
    const hook = TAB_HOOKS[name];
    if (hook) hook();
    history.replaceState(null, "", `#${name}`);
  }
  tabs.forEach(t => t.addEventListener("click", () => activateTab(t.dataset.tab)));

  // ─── auth / me ───
  $("#logoutBtn")?.addEventListener("click", async () => {
    await fetch("/logout", { method: "POST", credentials: "same-origin" });
    location.href = "/login";
  });

  async function loadMe() {
    try {
      const me = await api("/api/me");
      $("#userChip").textContent = me.username + " · " + me.instance;
    } catch (e) {}
  }

  // ─── chat tab ───
  const chatLog = $("#chatLog");
  const chatWorking = $("#chatWorking");
  const chatInput = $("#chatInput");
  const chatForm = $("#chatForm");
  const chatClear = $("#chatClearBtn");
  const chatBackend = $("#chatBackend");
  const chatAttachmentsEl = $("#chatAttachments");
  const chatFileInput = $("#chatFileInput");
  const chatUploadBtn = $("#chatUploadBtn");
  let chatCutoff = 0; // epoch-seconds; only render rows at-or-after this to mirror "clear view"
  // Dedupe key is (who|normalizedText) → list of epoch-seconds timestamps at
  // which we've already rendered a bubble with that signature. A new row with
  // the same signature within DEDUPE_WINDOW_SEC of an existing timestamp is
  // dropped. Using (who|text) rather than (at|who|text) sidesteps the format
  // mismatch between the optimistic send path (epoch int from Date.now()/1000)
  // and the server echo (ISO string); within the same turn they resolve to
  // close-enough epoch values that the window swallows both the duplicate
  // and any subsequent history-refresh re-render.
  let chatRenderedSigs = new Map();
  const DEDUPE_WINDOW_SEC = 60;
  let chatEventSource = null;

  // Pending attachments for the next send. ``{id, file, previewUrl?}``;
  // ``previewUrl`` is an object URL for image thumbnails, revoked on
  // remove / clear. Capped at CHAT_MAX_ATTACHMENTS; oversized files
  // bounce with a chatBackend hint.
  let chatPendingAttachments = [];
  const CHAT_MAX_ATTACHMENTS = 5;
  const CHAT_MAX_ATTACH_BYTES = 100 * 1024 * 1024;

  function _who(row) {
    // status-site rows use `from`: "jason" / "alice". Our optimistic
    // local renders use `role`. Normalize both.
    const from = (row.from || row.role || "").toLowerCase();
    if (from === "jason" || from === "user") return "jason";
    return "alice";
  }

  // Render the chat bubble body as markdown when the ``marked`` lib is
  // loaded (self-hosted, see index.html). Falls back to textContent so
  // the bubble never renders as blank if marked.min.js failed to load.
  // Scoped to chat bubbles only — this is the one place we trust the
  // source enough to render HTML (alice's own stdout, or Jason's own
  // input echoing back). ``marked`` escapes raw HTML by default (the
  // ``renderer.html`` hook is not overridden), so stray ``<script>`` in
  // either side's text stays inert.
  function _renderBubbleBody(text) {
    const src = text || "";
    if (typeof window !== "undefined" && window.marked && typeof window.marked.parse === "function") {
      try {
        const html = window.marked.parse(src, { gfm: true, breaks: true });
        return el("div", { class: "chat-md", html });
      } catch (_err) {
        // fall through to plain-text fallback
      }
    }
    return el("div", { text: src });
  }

  function renderChatMessage(row) {
    const who = _who(row);
    const rawText = (row.text || row.body || "");
    const sig = who + "|" + rawText.trim().normalize("NFC");
    const parsedAt = _parseAt(row.at);
    // Fall back to "now" when the server row lacks a usable `at` so the
    // dedupe window still has a timestamp to compare against.
    const atSec = parsedAt || Math.floor(Date.now() / 1000);
    const prevTs = chatRenderedSigs.get(sig);
    if (prevTs && prevTs.some(t => Math.abs(atSec - t) < DEDUPE_WINDOW_SEC)) return;

    if (parsedAt && chatCutoff && parsedAt < chatCutoff) return;

    if (prevTs) prevTs.push(atSec);
    else chatRenderedSigs.set(sig, [atSec]);

    let node;
    if (row.variant === "working-group") {
      const steps = (row.steps || []).map(s => el("div", { class: "step", text: s.summary || s.text || JSON.stringify(s) }));
      node = el("details", { class: "working-group" }, [
        el("summary", { text: `${(row.steps || []).length} tool-call step(s) · ${fmt(row.at)}` }),
        el("div", { class: "steps" }, steps),
      ]);
    } else {
      // Attachment chips — status-site echoes ``files`` (name list)
      // and ``attachments`` ([{name, url, bytes}]). Optimistic bubbles
      // pass ``_localAttachments`` so the user sees a thumbnail BEFORE
      // the server echo arrives.
      const bodyKids = [_renderBubbleBody(row.text || row.body || "")];
      const attachKids = _renderAttachmentChips(row);
      if (attachKids.length) {
        bodyKids.push(el("div", { class: "bubble-attachments" }, attachKids));
      }
      bodyKids.push(el("span", { class: "ts", text: fmt(row.at) }));
      node = el("div", { class: `chat-bubble ${who}` }, bodyKids);
    }
    _appendInOrder(node, atSec);
    chatLog.scrollTop = chatLog.scrollHeight;
  }

  // Chronological insertion — insert ``node`` so the chat log stays
  // sorted ascending by ``ts`` (epoch-seconds). The DOM is the only
  // source of truth for order here, so each rendered node carries its
  // sort ts on a data attribute. Scanning right-to-left is O(n) in
  // the worst case but near-constant for the normal "append the new
  // row at the end" path. Late-arriving older messages (e.g. a
  // snapshot refetch after a page reload while new messages are still
  // landing, or a future ``?before=`` pagination) slot into the right
  // spot instead of appending to the bottom.
  function _appendInOrder(node, ts) {
    node.dataset.ts = String(ts);
    const children = chatLog.children;
    for (let i = children.length - 1; i >= 0; i--) {
      const cts = parseFloat(children[i].dataset.ts || "0");
      if (cts <= ts) {
        chatLog.insertBefore(node, children[i].nextSibling);
        return;
      }
    }
    chatLog.insertBefore(node, chatLog.firstChild);
  }

  function _renderAttachmentChips(row) {
    const kids = [];
    // 1. Optimistic (local) — pass full File refs with a preview URL.
    for (const a of row._localAttachments || []) {
      if (a.previewUrl) {
        kids.push(el("img", { class: "attach-thumb", src: a.previewUrl, alt: a.file.name, title: a.file.name }));
      } else {
        kids.push(el("span", { class: "attach-chip", text: `📎 ${a.file.name}` }));
      }
    }
    // 2. Server-side — status-site exposes /chat-upload/... URLs.
    for (const a of row.attachments || []) {
      const name = a.name || "attachment";
      if (a.url && /\.(png|jpe?g|gif|webp|bmp|svg)$/i.test(name)) {
        kids.push(el("a", { href: a.url, target: "_blank", rel: "noopener" }, [
          el("img", { class: "attach-thumb", src: a.url, alt: name, title: name }),
        ]));
      } else if (a.url) {
        kids.push(el("a", { class: "attach-chip", href: a.url, target: "_blank", rel: "noopener", text: `📎 ${name}` }));
      } else {
        kids.push(el("span", { class: "attach-chip", text: `📎 ${name}` }));
      }
    }
    // 3. Fallback: ``files`` is a bare name list (e.g. podman-exec).
    if (!row.attachments && Array.isArray(row.files)) {
      for (const name of row.files) {
        kids.push(el("span", { class: "attach-chip", text: `📎 ${name}` }));
      }
    }
    return kids;
  }

  function _parseAt(at) {
    if (typeof at === "number") return at;
    if (typeof at === "string") {
      const n = Date.parse(at);
      if (!isNaN(n)) return n / 1000;
    }
    return 0;
  }

  function clearChatView() {
    chatCutoff = Math.floor(Date.now() / 1000);
    chatLog.innerHTML = "";
    chatRenderedSigs.clear();
  }

  function setWorking(on) {
    chatWorking.hidden = !on;
  }

  function _sortChrono(msgs) {
    // Stable ascending sort by parsed ``at``; rows without a usable
    // timestamp fall to the end so they don't leapfrog real history.
    return (msgs || []).slice().sort((a, b) => {
      const ta = _parseAt(a.at) || Infinity;
      const tb = _parseAt(b.at) || Infinity;
      return ta - tb;
    });
  }

  async function loadChatHistory() {
    try {
      const data = await api("/api/chat");
      _sortChrono(data.messages).forEach(renderChatMessage);
      chatBackend.textContent = "live";
      chatBackend.classList.remove("err");
    } catch (e) {
      chatBackend.textContent = "offline (" + e.message + ")";
    }
  }

  // ─── attachments (paste + file picker) ───
  function _attachmentId() {
    return "att-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 8);
  }

  function _attachmentExt(file) {
    const raw = String(file.name || "");
    const m = /\.[A-Za-z0-9]+$/.exec(raw);
    if (m) return m[0].toLowerCase();
    const t = String(file.type || "");
    if (t.startsWith("image/")) return "." + t.split("/")[1].split("+")[0];
    return "";
  }

  function _attachmentDisplayName(file) {
    const raw = String(file.name || "");
    if (raw && !/^image\.[a-z0-9]+$/i.test(raw)) return raw;
    // Pasted screenshots arrive as generic "image.png"; give them a
    // stamp so multiple pastes don't look identical in the strip.
    const stamp = new Date().toISOString().replace(/[-:]/g, "").replace(/\..*$/, "");
    return "pasted-" + stamp + _attachmentExt(file);
  }

  function _addAttachmentFiles(files) {
    const errs = [];
    for (const raw of Array.from(files || [])) {
      if (chatPendingAttachments.length >= CHAT_MAX_ATTACHMENTS) {
        errs.push(`At most ${CHAT_MAX_ATTACHMENTS} attachments.`);
        break;
      }
      if (raw.size > CHAT_MAX_ATTACH_BYTES) {
        errs.push(`${raw.name || "file"} over ${CHAT_MAX_ATTACH_BYTES / (1024 * 1024)} MB.`);
        continue;
      }
      let file = raw;
      const display = _attachmentDisplayName(raw);
      if (display !== raw.name) {
        try { file = new File([raw], display, { type: raw.type || "application/octet-stream" }); }
        catch { /* older browsers: keep raw */ }
      }
      const entry = { id: _attachmentId(), file, previewUrl: null };
      if ((file.type || "").startsWith("image/")) {
        entry.previewUrl = URL.createObjectURL(file);
      }
      chatPendingAttachments.push(entry);
    }
    _renderAttachmentStrip();
    if (errs.length) {
      chatBackend.textContent = errs[0];
      chatBackend.classList.add("err");
      setTimeout(() => { chatBackend.classList.remove("err"); }, 4000);
    }
  }

  function _removeAttachment(id) {
    const i = chatPendingAttachments.findIndex(a => a.id === id);
    if (i < 0) return;
    const a = chatPendingAttachments[i];
    if (a.previewUrl) URL.revokeObjectURL(a.previewUrl);
    chatPendingAttachments.splice(i, 1);
    _renderAttachmentStrip();
  }

  function _renderAttachmentStrip() {
    if (!chatAttachmentsEl) return;
    chatAttachmentsEl.innerHTML = "";
    if (!chatPendingAttachments.length) {
      chatAttachmentsEl.hidden = true;
      return;
    }
    chatAttachmentsEl.hidden = false;
    for (const a of chatPendingAttachments) {
      const chipKids = [];
      if (a.previewUrl) {
        chipKids.push(el("img", { class: "attach-thumb", src: a.previewUrl, alt: a.file.name }));
      } else {
        chipKids.push(el("span", { class: "attach-icon", text: "📎" }));
      }
      chipKids.push(el("span", { class: "attach-name", text: a.file.name }));
      chipKids.push(el("button", {
        type: "button",
        class: "attach-remove",
        "aria-label": "Remove " + a.file.name,
        title: "Remove",
        onclick: () => _removeAttachment(a.id),
        text: "×",
      }));
      chatAttachmentsEl.appendChild(el("div", { class: "attach-chip-wrap" }, chipKids));
    }
  }

  chatUploadBtn?.addEventListener("click", () => chatFileInput?.click());
  chatFileInput?.addEventListener("change", () => {
    if (chatFileInput.files && chatFileInput.files.length) {
      _addAttachmentFiles(chatFileInput.files);
    }
    chatFileInput.value = ""; // allow re-adding the same file
  });

  chatInput?.addEventListener("paste", (e) => {
    const cd = e.clipboardData;
    if (!cd) return;
    const imgs = [];
    for (const item of Array.from(cd.items || [])) {
      if (item.kind === "file" && String(item.type).startsWith("image/")) {
        const f = item.getAsFile();
        if (f) imgs.push(f);
      }
    }
    if (imgs.length) {
      e.preventDefault(); // suppress literal "image.png" text insert
      _addAttachmentFiles(imgs);
    }
  });

  function startChatStream() {
    if (chatEventSource) return;
    try {
      const es = new EventSource("/api/chat/stream");
      chatEventSource = es;
      es.onmessage = (ev) => {
        try {
          const payload = JSON.parse(ev.data);
          _applyChatEvent(payload);
        } catch {}
      };
      es.onerror = () => {
        chatBackend.textContent = "reconnecting…";
        // Browsers auto-reconnect on SSE errors. Also, poll every 3s
        // as a belt-and-braces so even if SSE gives up, the chat log
        // still refreshes.
      };
    } catch (e) {
      chatBackend.textContent = "no-SSE (polling)";
    }
    // Belt-and-braces poll — status-site's page:chat deep-dict compare
    // only fires on changes; if a status row arrives between SSE drops
    // we'd miss it otherwise.
    setInterval(async () => {
      if (!document.querySelector('.tab-panel[data-panel="chat"]').classList.contains("active")) return;
      await loadChatHistory();
    }, 3000);
  }

  function _applyChatEvent(payload) {
    if (!payload) return;
    if (payload.type === "snapshot") {
      // status-site's SSE snapshot carries section markdown; the
      // chat tab's page:chat update is what we actually need. We
      // sidestep the full A2UI parse by just triggering a refresh.
      loadChatHistory();
      return;
    }
    if (payload.type === "section.update" || payload.section === "chat" || payload.page === "chat") {
      loadChatHistory();
    }
  }

  chatForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = chatInput.value.trim();
    const pending = chatPendingAttachments.slice();
    if (!text && !pending.length) return;
    chatInput.value = "";
    // Optimistic render — carry the attachments so the user sees the
    // thumbnail in the just-sent bubble before the server echoes back.
    renderChatMessage({
      role: "user",
      text,
      at: Math.floor(Date.now() / 1000),
      _localAttachments: pending.map(a => ({ file: a.file, previewUrl: a.previewUrl })),
    });
    setWorking(true);
    // Capture ``start`` BEFORE the POST so the "row newer than our
    // send" check is honest. In podman-exec mode the POST blocks
    // until alice-client finishes (and the reply row is appended
    // before the response returns) — capturing ``start`` in the
    // ``finally`` block would stamp it AFTER the alice row's
    // timestamp, so the comparison would never succeed and the
    // "Alice is working…" indicator would hang until the 3-min
    // timeout. See https://github.com/jcronq/alice (chat bubble bug
    // report, 2026-12-15).
    const start = Math.floor(Date.now() / 1000);
    let inlineReply = null;
    try {
      let resp;
      if (pending.length) {
        const fd = new FormData();
        fd.append("text", text);
        for (const a of pending) fd.append("attachments", a.file, a.file.name);
        resp = await api("/api/chat", { method: "POST", body: fd });
      } else {
        resp = await api("/api/chat", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text }),
        });
      }
      // The server accepted the attachments; clear the composer strip
      // but keep the object URLs alive (the optimistic bubble still
      // references them in the DOM). Dropping URL.revokeObjectURL
      // here is intentional — the bubble owns those previews now.
      chatPendingAttachments = [];
      _renderAttachmentStrip();
      // podman-exec mode returns the alice reply inline, so we can
      // render it + clear the working indicator without waiting for
      // a poll tick. statussite mode returns status-site's own
      // response (no ``reply`` field) — we fall through to polling.
      if (resp && resp.reply && typeof resp.reply === "object") {
        inlineReply = resp.reply;
        if (resp.user) renderChatMessage(resp.user);
        renderChatMessage(inlineReply);
        setWorking(false);
      }
    } catch (e) {
      renderChatMessage({ role: "alice", text: "[alice-console] send failed: " + e.message, at: Math.floor(Date.now() / 1000) });
      setWorking(false);
    }
    if (inlineReply) return;
    // No inline reply (statussite mode or unexpected response). Poll
    // /api/chat every 2s for up to 3 min for the alice-side row.
    const tick = async () => {
      try {
        const data = await api("/api/chat");
        const sorted = _sortChrono(data.messages);
        const latest = sorted.slice().reverse().find(m => _who(m) !== "jason");
        if (latest && _parseAt(latest.at) >= start) {
          sorted.forEach(renderChatMessage);
          setWorking(false);
          return;
        }
        sorted.forEach(renderChatMessage);
      } catch {}
      if (Math.floor(Date.now() / 1000) - start < 180) setTimeout(tick, 2000);
      else setWorking(false);
    };
    setTimeout(tick, 1500);
  });
  chatClear.addEventListener("click", clearChatView);
  chatInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); chatForm.requestSubmit(); }
  });

  // ─── config tab (structured forms) ───
  //
  // Three sub-sections: models (model.yml), providers (pi-models.json),
  // principals (principals.yaml). Each section:
  //   - loads a structured payload from /api/config/<kind>/structured
  //   - renders a form with proper controls (dropdowns, toggles, …)
  //   - applies via /api/config/<kind>/apply or .../apply-hemisphere
  //
  // The raw file view is kept as an Advanced read-only <details>
  // collapse under each section — the form is the editor, the raw
  // view is just a mapping check.

  const configApplyResult = $("#configApplyResult");

  // The two sources of model-combobox options besides pi-models and
  // the hardcoded Claude slugs.
  let piModelsCache = null;  // last-loaded providers (structured shape)
  let litellmModelsCache = null;  // last /v1/models list
  let modelsCache = null;  // last /api/config/model-yml/structured
  let principalsCache = null;

  function flashApplyResult(ok, msg) {
    configApplyResult.hidden = false;
    configApplyResult.className = ok ? "config-apply-result ok" : "config-apply-result err";
    configApplyResult.textContent = msg;
    setTimeout(() => {
      if (configApplyResult.textContent === msg) configApplyResult.hidden = true;
    }, 6000);
  }

  // ---- Section switcher ----
  $$(".config-section-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const name = btn.dataset.section;
      $$(".config-section-btn").forEach(b => b.classList.toggle("active", b === btn));
      $$(".config-section").forEach(s => s.classList.toggle("active", s.dataset.section === name));
      if (name === "models") loadModelsSection();
      if (name === "providers") loadProvidersSection();
      if (name === "principals") loadPrincipalsSection();
    });
  });

  // ============== MODELS (model.yml) ==============
  async function loadModelsSection() {
    // Also pull pi-models + litellm so the model combobox knows what
    // to offer per selected harness/backend.
    const [m, p, lm] = await Promise.all([
      api("/api/config/model-yml/structured"),
      api("/api/config/pi-models/structured").catch(() => ({ providers: [] })),
      api("/api/models").catch(() => ({ litellm: { data: [] } })),
    ]);
    modelsCache = m;
    piModelsCache = p;
    litellmModelsCache = (lm.litellm && lm.litellm.data) || [];
    if (m.error) {
      $("#modelsCards").innerHTML = `<p class="err">${m.error}</p>`;
      return;
    }
    $("#modelsPath").textContent = m.path || "—";
    $("#modelsRaw").textContent = m.raw || "";
    renderModelsCards(m);
  }

  function renderModelsCards(m) {
    const container = $("#modelsCards");
    container.innerHTML = "";
    // Render speaking / thinking / viewer first, then any extras.
    const order = ["speaking", "thinking", "viewer"];
    const seen = new Set();
    for (const name of order) {
      if (m.hemispheres && m.hemispheres[name]) {
        container.appendChild(renderHemiCard(name, m.hemispheres[name], m));
        seen.add(name);
      }
    }
    for (const [name, data] of Object.entries(m.hemispheres || {})) {
      if (seen.has(name)) continue;
      container.appendChild(renderHemiCard(name, data, m));
    }
  }

  function renderHemiCard(name, data, m) {
    const card = el("div", { class: "hemi-card", "data-hemi": name });
    const header = el("div", { class: "hemi-card-head" }, [
      el("h3", { text: titleCase(name) }),
      el("span", { class: "muted dim", text: data.known ? "known" : "extra" }),
    ]);
    card.appendChild(header);

    // State object we mutate on every change.
    // ``enabled`` defaults to true when the key is absent on disk —
    // matches the backend's missing-means-true contract.
    const state = {
      harness: data.harness || "",
      backend: data.backend || "",
      model: data.model || "",
      reasoning_effort: data.reasoning_effort || "",
      streaming: data.streaming,
      enabled: data.enabled !== false,
    };

    // --- Enable / disable toggle (sub-agent gate) ---
    // Lives at the top of the card so the on/off state reads at a
    // glance. Toggling only mutates in-memory state; it's picked up
    // by the same Apply button as every other field on the card.
    function applyDisabledLook() {
      if (state.enabled) {
        card.classList.remove("hemi-card--disabled");
      } else {
        card.classList.add("hemi-card--disabled");
      }
    }
    const enabledCheckbox = el("input", {
      type: "checkbox",
      "data-field": "enabled",
    });
    enabledCheckbox.checked = state.enabled;
    enabledCheckbox.addEventListener("change", (e) => {
      state.enabled = e.target.checked;
      applyDisabledLook();
    });
    const enabledLabel = el("label", { class: "hemi-enable" }, [
      enabledCheckbox,
      el("span", { text: "Enabled — daemon honors this on (re)start" }),
    ]);
    card.appendChild(enabledLabel);
    applyDisabledLook();

    // --- Harness ---
    const harnessChoices = m.harness_choices.slice();
    if (data.custom_harness && data.harness && !harnessChoices.includes(data.harness)) {
      harnessChoices.push(data.harness);
    }
    const harnessSelect = el("select", {
      class: "form-input",
      "data-field": "harness",
      onchange: (e) => {
        state.harness = e.target.value;
        // Reset backend/model to the first valid choice for the new harness.
        const be = (m.backend_choices_by_harness[state.harness] || []);
        state.backend = be[0] || "";
        state.model = "";
        rerender();
      },
    });
    for (const h of harnessChoices) {
      const opt = el("option", { value: h, text: h });
      if (h === state.harness) opt.selected = true;
      harnessSelect.appendChild(opt);
    }
    card.appendChild(formRow("Harness", harnessSelect));

    // --- Backend ---
    const backendSelect = el("select", {
      class: "form-input",
      "data-field": "backend",
      onchange: (e) => { state.backend = e.target.value; state.model = ""; rerender(); },
    });
    function fillBackends() {
      backendSelect.innerHTML = "";
      const choices = (m.backend_choices_by_harness[state.harness] || []).slice();
      if (state.backend && !choices.includes(state.backend)) choices.push(state.backend);
      for (const b of choices) {
        const opt = el("option", { value: b, text: b });
        if (b === state.backend) opt.selected = true;
        backendSelect.appendChild(opt);
      }
    }
    fillBackends();
    card.appendChild(formRow("Backend", backendSelect));

    // --- Model combobox: input + datalist + "Reload options" link ---
    const listId = `models-${name}-dl`;
    const modelInput = el("input", {
      class: "form-input",
      type: "text",
      list: listId,
      value: state.model,
      placeholder: "e.g. claude-opus-4-7 or litellm/qwen-local",
      oninput: (e) => { state.model = e.target.value; },
    });
    const datalist = el("datalist", { id: listId });
    function fillModels() {
      datalist.innerHTML = "";
      for (const opt of modelOptions(state.harness, state.backend, m)) {
        datalist.appendChild(el("option", { value: opt }));
      }
    }
    fillModels();
    const modelRow = formRow("Model", el("div", { class: "combo-wrap" }, [modelInput, datalist]));
    card.appendChild(modelRow);

    // --- Reasoning effort ---
    const reasonSelect = el("select", {
      class: "form-input",
      onchange: (e) => { state.reasoning_effort = e.target.value || null; },
    });
    for (const r of ["", "off", "low", "medium", "high"]) {
      const opt = el("option", { value: r, text: r === "" ? "(unset)" : r });
      if (r === (state.reasoning_effort || "")) opt.selected = true;
      reasonSelect.appendChild(opt);
    }
    card.appendChild(formRow("Reasoning effort", reasonSelect));

    // --- Streaming toggle (tri-state: unset / on / off) ---
    const streamingSelect = el("select", {
      class: "form-input",
      onchange: (e) => {
        if (e.target.value === "") state.streaming = null;
        else state.streaming = (e.target.value === "true");
      },
    });
    for (const [label, val] of [["(unset)", ""], ["on", "true"], ["off", "false"]]) {
      const opt = el("option", { value: val, text: label });
      const current = state.streaming == null ? "" : String(!!state.streaming);
      if (val === current) opt.selected = true;
      streamingSelect.appendChild(opt);
    }
    card.appendChild(formRow("Streaming", streamingSelect));

    // --- Advanced raw subtree ---
    const advanced = el("details", { class: "hemi-advanced" }, [
      el("summary", { text: "Advanced · raw subtree (read-only)" }),
      el("pre", { class: "raw-view", text: data.raw_subtree || "" }),
    ]);
    if (data.extra_fields && data.extra_fields.length) {
      advanced.appendChild(el("p", { class: "muted small-note",
        text: "Unrendered fields: " + data.extra_fields.join(", ") +
              " — preserved on apply via raw subtree round-trip." }));
    }
    card.appendChild(advanced);

    // --- Apply ---
    const svcsLabel = (m.hemisphere_services[name] || []).join(", ") || "no services";
    const warn = el("p", { class: "muted small-note",
      text: `Apply will write only the \`${name}:\` subtree and bounce: ${svcsLabel}` });
    card.appendChild(warn);

    const applyBtn = el("button", {
      class: "btn-primary",
      text: `Apply ${titleCase(name)}`,
      onclick: () => applyHemisphere(name, state, applyBtn),
    });
    const validate = el("p", { class: "validate-warn", "hidden": "" });
    card.appendChild(validate);
    card.appendChild(applyBtn);

    function rerender() {
      // Re-fill backend list & model datalist in place, without
      // nuking the user's pending field edits elsewhere on the card.
      fillBackends();
      modelInput.value = state.model;
      fillModels();
      updateValidate();
    }
    function updateValidate() {
      const expectedBackends = m.backend_choices_by_harness[state.harness] || [];
      if (!state.harness) {
        validate.hidden = false;
        validate.textContent = "Warning: harness is required.";
        applyBtn.disabled = true;
      } else if (state.backend && expectedBackends.length && !expectedBackends.includes(state.backend)) {
        validate.hidden = false;
        validate.textContent = `Warning: backend "${state.backend}" is not standard for harness "${state.harness}".`;
        applyBtn.disabled = false;  // warn but allow — round-trip preserves it
      } else if (!state.model) {
        validate.hidden = false;
        validate.textContent = "Warning: model is empty.";
        applyBtn.disabled = true;
      } else {
        validate.hidden = true;
        applyBtn.disabled = false;
      }
    }
    updateValidate();

    // Keep input listeners in sync with state for validation.
    harnessSelect.addEventListener("change", updateValidate);
    backendSelect.addEventListener("change", updateValidate);
    modelInput.addEventListener("input", updateValidate);

    return card;
  }

  function modelOptions(harness, backend, m) {
    const out = new Set();
    if (harness === "claude-code" && backend === "subscription") {
      (m.claude_code_subscription_models || []).forEach(x => out.add(x));
    }
    if (harness === "pi") {
      // Pi uses pi-models.json registry: every <provider>/<id>.
      const providers = (piModelsCache && piModelsCache.providers) || [];
      for (const p of providers) {
        for (const mo of (p.models || [])) {
          if (mo.id) out.add(`${p.name}/${mo.id}`);
        }
      }
    }
    if (harness === "hermes-agent") {
      // Prefer live LiteLLM list — any backend of hermes-agent can
      // front litellm / an upstream.
      (litellmModelsCache || []).forEach(x => { if (x.id) out.add(x.id); });
    }
    return Array.from(out);
  }

  async function applyHemisphere(name, state, btn) {
    btn.disabled = true;
    try {
      const r = await api("/api/config/model-yml/apply-hemisphere", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ hemisphere: name, data: state }),
      });
      if (r.ok) {
        const bounces = (r.bounced || []).map(b => `${b.name}:${b.ok ? "ok" : "ERR"}`).join(", ") || "none";
        flashApplyResult(true, `Applied ${name}. Bounced: ${bounces}`);
        await loadModelsSection();
      } else {
        flashApplyResult(false, `${r.stage || "error"}: ${r.error}`);
      }
    } catch (e) {
      flashApplyResult(false, "apply failed: " + e.message);
    } finally {
      btn.disabled = false;
    }
  }

  function formRow(label, inputEl) {
    return el("label", { class: "form-row" }, [
      el("span", { class: "form-label", text: label }),
      inputEl,
    ]);
  }

  function titleCase(s) { return s ? s[0].toUpperCase() + s.slice(1) : s; }

  $("#modelsReloadBtn").addEventListener("click", loadModelsSection);

  // ============== PROVIDERS (pi-models.json) ==============
  async function loadProvidersSection() {
    const p = await api("/api/config/pi-models/structured");
    piModelsCache = p;
    if (p.error) {
      $("#providersCards").innerHTML = `<p class="err">${p.error}</p>`;
      return;
    }
    $("#providersPath").textContent = p.path || "—";
    $("#providersRaw").textContent = p.raw || "";
    renderProviderCards(p);
  }

  function renderProviderCards(p) {
    const container = $("#providersCards");
    container.innerHTML = "";
    for (const prov of (p.providers || [])) {
      container.appendChild(renderProviderCard(prov));
    }
    if (!p.providers || !p.providers.length) {
      container.appendChild(el("p", { class: "muted", text: "No providers configured. Click + Add provider." }));
    }
  }

  function renderProviderCard(prov) {
    // Local, mutable copy so inline edits drive state without round-
    // tripping through the server until Apply.
    const state = {
      name: prov.name,
      baseUrl: prov.baseUrl || "",
      api: prov.api || "openai-completions",
      apiKey: "",  // empty = preserve existing
      apiKey_set: !!prov.apiKey_set,
      models: (prov.models || []).map(m => ({ ...m })),
      _extras: prov._extras || {},
    };

    const card = el("div", { class: "provider-card" });
    const head = el("div", { class: "provider-card-head" }, [
      el("h3", { text: state.name || "(new provider)" }),
      el("button", {
        class: "btn-danger btn-link",
        text: "Remove provider",
        onclick: () => confirmModal(
          `Remove provider "${state.name}"?`,
          `All ${state.models.length} model(s) under this provider will be removed from pi-models.json.`,
          () => removeProvider(state.name),
        ),
      }),
    ]);
    card.appendChild(head);

    card.appendChild(formRow("Provider name", el("input", {
      class: "form-input", type: "text",
      value: state.name, readonly: "readonly",
      title: "Rename = remove + add.",
    })));
    const baseUrlInput = el("input", {
      class: "form-input", type: "text",
      value: state.baseUrl,
      oninput: (e) => { state.baseUrl = e.target.value; },
    });
    card.appendChild(formRow("Base URL", baseUrlInput));

    const apiSelect = el("select", {
      class: "form-input",
      onchange: (e) => { state.api = e.target.value; },
    });
    for (const v of ["openai-completions", "anthropic-messages", "ollama"]) {
      const opt = el("option", { value: v, text: v });
      if (v === state.api) opt.selected = true;
      apiSelect.appendChild(opt);
    }
    card.appendChild(formRow("API type", apiSelect));

    const apiKeyRow = el("div", { class: "form-row" }, [
      el("span", { class: "form-label", text: "API key" }),
      el("div", { class: "combo-wrap" }, [
        el("span", { class: "cred-masked",
          text: state.apiKey_set ? "**** (set)" : "(not set)" }),
        el("button", {
          class: "btn-link",
          text: state.apiKey_set ? "Change" : "Set",
          onclick: () => openProviderKey(state, apiKeyRow),
        }),
      ]),
    ]);
    card.appendChild(apiKeyRow);

    // Models table.
    card.appendChild(el("h4", { class: "section-sub-h", text: "Models" }));
    const table = el("table", { class: "models-table" });
    const thead = el("thead", {}, [el("tr", {}, [
      el("th", { text: "id" }),
      el("th", { text: "display name" }),
      el("th", { text: "ctx" }),
      el("th", { text: "max out" }),
      el("th", { text: "in $/tok" }),
      el("th", { text: "out $/tok" }),
      el("th", { text: "" }),
    ])]);
    const tbody = el("tbody");
    table.appendChild(thead); table.appendChild(tbody);
    function renderRows() {
      tbody.innerHTML = "";
      state.models.forEach((m, i) => tbody.appendChild(renderModelRow(m, i)));
    }
    function renderModelRow(m, i) {
      return el("tr", {}, [
        cellInput(m, "id", "e.g. qwen-local"),
        cellInput(m, "name", "Display name"),
        cellInputNum(m, "contextWindow"),
        cellInputNum(m, "maxTokens"),
        cellInputNum(m, "input_cost"),
        cellInputNum(m, "output_cost"),
        el("td", {}, [el("button", {
          class: "btn-danger btn-link",
          text: "Remove",
          onclick: () => {
            state.models.splice(i, 1);
            renderRows();
          },
        })]),
      ]);
    }
    function cellInput(obj, key, placeholder) {
      return el("td", {}, [el("input", {
        class: "form-input mini", type: "text",
        value: obj[key] == null ? "" : obj[key],
        placeholder: placeholder || "",
        oninput: (e) => { obj[key] = e.target.value; },
      })]);
    }
    function cellInputNum(obj, key) {
      return el("td", {}, [el("input", {
        class: "form-input mini", type: "number",
        value: obj[key] == null ? "" : obj[key],
        oninput: (e) => {
          const v = e.target.value;
          obj[key] = v === "" ? null : Number(v);
        },
      })]);
    }
    renderRows();
    card.appendChild(table);

    const addModelBtn = el("button", {
      class: "btn-link",
      text: "+ Add model",
      onclick: () => {
        state.models.push({
          id: "", name: "", contextWindow: 32768, maxTokens: 4096,
          input_cost: 0, output_cost: 0, reasoning: false, _extras: {},
        });
        renderRows();
      },
    });
    card.appendChild(addModelBtn);

    const applyBtn = el("button", {
      class: "btn-primary", text: "Apply provider",
      onclick: () => applyProvider(state, applyBtn),
    });
    card.appendChild(applyBtn);
    return card;
  }

  async function removeProvider(name) {
    if (!piModelsCache) return;
    const next = {
      providers: piModelsCache.providers.filter(p => p.name !== name),
    };
    try {
      const r = await api("/api/config/pi-models/apply", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(next),
      });
      if (r.ok) {
        flashApplyResult(true, `Removed provider ${name}.`);
        await loadProvidersSection();
      } else {
        flashApplyResult(false, `${r.stage || "error"}: ${r.error}`);
      }
    } catch (e) { flashApplyResult(false, "remove failed: " + e.message); }
  }

  function openProviderKey(state, row) {
    const modal = $("#credsModal");
    modal.dataset.context = "provider";
    $("#credsModalKey").textContent = `${state.name} apiKey`;
    $("#credsModalInput").value = "";
    $("#credsModalInput").type = "password";
    $("#credsModalReveal").checked = false;
    modal.hidden = false;
    setTimeout(() => $("#credsModalInput").focus(), 20);
    // Save listener for the provider context — owned here so the
    // default Credentials-tab listener (filtered by data-context)
    // doesn't fire for provider edits.
    const saveBtn = $("#credsModalSave");
    const handler = (ev) => {
      ev.preventDefault();
      const v = $("#credsModalInput").value;
      if (!v) { alert("Value required."); return; }
      state.apiKey = v;
      state.apiKey_set = true;
      const span = row.querySelector(".cred-masked");
      if (span) span.textContent = "**** (pending apply)";
      cleanup();
    };
    const cancelHandler = () => cleanup();
    const cleanup = () => {
      modal.hidden = true;
      modal.dataset.context = "credentials";
      saveBtn.removeEventListener("click", handler);
      $("#credsModalCancel").removeEventListener("click", cancelHandler);
    };
    saveBtn.addEventListener("click", handler);
    $("#credsModalCancel").addEventListener("click", cancelHandler, { once: true });
  }

  async function applyProvider(state, btn) {
    if (!piModelsCache) return;
    // Build full providers list with our updated one swapped in.
    const providers = piModelsCache.providers.map(p => (
      p.name === state.name ? state : p
    ));
    btn.disabled = true;
    try {
      const r = await api("/api/config/pi-models/apply", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ providers }),
      });
      if (r.ok) {
        flashApplyResult(true, `Applied provider ${state.name}. ${r.note || ""}`);
        await loadProvidersSection();
      } else {
        flashApplyResult(false, `${r.stage || "error"}: ${r.error}`);
      }
    } catch (e) {
      flashApplyResult(false, "apply failed: " + e.message);
    } finally {
      btn.disabled = false;
    }
  }

  $("#addProviderBtn").addEventListener("click", () => {
    if (!piModelsCache) return;
    // Modal for new provider name/baseUrl via confirm-style flow.
    const name = prompt("New provider name (immutable id):");
    if (!name) return;
    const baseUrl = prompt("Base URL (e.g. http://alice-litellm:4000/v1):") || "";
    const next = {
      providers: [
        ...piModelsCache.providers,
        {
          name, baseUrl,
          api: "openai-completions",
          apiKey: "",
          models: [],
        },
      ],
    };
    api("/api/config/pi-models/apply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(next),
    }).then((r) => {
      if (r.ok) {
        flashApplyResult(true, `Added provider ${name}.`);
        loadProvidersSection();
      } else { flashApplyResult(false, `${r.stage || "error"}: ${r.error}`); }
    }).catch(e => flashApplyResult(false, "add failed: " + e.message));
  });

  $("#providersReloadBtn").addEventListener("click", loadProvidersSection);

  // ============== PRINCIPALS (principals.yaml) ==============
  async function loadPrincipalsSection() {
    const p = await api("/api/config/principals/structured");
    principalsCache = p;
    if (p.error) {
      $("#principalsCards").innerHTML = `<p class="err">${p.error}</p>`;
      return;
    }
    $("#principalsPath").textContent = p.path || "—";
    $("#principalsRaw").textContent = p.raw || "";
    renderPrincipalCards(p);
  }

  function renderPrincipalCards(p) {
    const container = $("#principalsCards");
    container.innerHTML = "";
    for (const pr of (p.principals || [])) {
      container.appendChild(renderPrincipalCard(pr));
    }
    if (!p.principals || !p.principals.length) {
      container.appendChild(el("p", { class: "muted", text: "No principals defined. Click + Add principal." }));
    }
  }

  // All principal cards share a single working state so one "Apply
  // all" button writes the whole file atomically.
  function currentPrincipalStates() {
    return $$(".principal-card").map(c => c.__state);
  }

  function renderPrincipalCard(pr) {
    const state = {
      id: pr.id,
      display_name: pr.display_name || "",
      acts_on_behalf_of: pr.acts_on_behalf_of || "",
      slash_commands: pr.slash_commands || "",
      channels: (pr.channels || []).map(c => ({ ...c })),
      _extras: pr._extras || {},
    };
    const card = el("div", { class: "principal-card" });
    card.__state = state;

    const head = el("div", { class: "principal-card-head" }, [
      el("h3", { text: state.id }),
      el("button", {
        class: "btn-danger btn-link",
        text: "Remove",
        onclick: () => confirmModal(
          `Remove principal "${state.id}"?`,
          `This will drop the ${state.id} entry from principals.yaml on the next Apply all.`,
          () => { card.remove(); flashApplyResult(true, `Removed ${state.id} locally. Click Apply all to persist.`); },
        ),
      }),
    ]);
    card.appendChild(head);

    card.appendChild(formRow("ID", el("input", {
      class: "form-input", type: "text",
      value: state.id, readonly: "readonly",
      title: "Immutable — rename is remove + add.",
    })));
    card.appendChild(formRow("Display name", el("input", {
      class: "form-input", type: "text",
      value: state.display_name,
      oninput: (e) => { state.display_name = e.target.value; },
    })));
    card.appendChild(formRow("Acts on behalf of", el("input", {
      class: "form-input", type: "text",
      value: state.acts_on_behalf_of,
      placeholder: "(usually empty; set for proxy principals like host_agent)",
      oninput: (e) => { state.acts_on_behalf_of = e.target.value; },
    })));

    // slash_commands — string 'all' / 'none' / 'allowlist:<csv>'.
    const slashSelect = el("select", {
      class: "form-input",
      onchange: (e) => { state.slash_commands = e.target.value; },
    });
    for (const v of ["", "all", "none"]) {
      const opt = el("option", { value: v, text: v === "" ? "(unset)" : v });
      if (v === state.slash_commands) opt.selected = true;
      slashSelect.appendChild(opt);
    }
    // Allow custom value (e.g. a list) to round-trip.
    if (state.slash_commands && !["", "all", "none"].includes(String(state.slash_commands))) {
      const opt = el("option", { value: state.slash_commands,
        text: `custom: ${JSON.stringify(state.slash_commands)}` });
      opt.selected = true;
      slashSelect.appendChild(opt);
    }
    card.appendChild(formRow("Slash commands", slashSelect));

    // Channels table.
    card.appendChild(el("h4", { class: "section-sub-h", text: "Channels" }));
    const table = el("table", { class: "channels-table" });
    table.appendChild(el("thead", {}, [el("tr", {}, [
      el("th", { text: "transport" }),
      el("th", { text: "address" }),
      el("th", { text: "durable" }),
      el("th", { text: "preferred" }),
      el("th", { text: "" }),
    ])]));
    const tbody = el("tbody");
    table.appendChild(tbody);
    function renderChannelRows() {
      tbody.innerHTML = "";
      state.channels.forEach((c, i) => tbody.appendChild(renderChannelRow(c, i)));
    }
    function renderChannelRow(c, i) {
      const transportSelect = el("select", {
        class: "form-input mini",
        onchange: (e) => { c.transport = e.target.value; },
      });
      for (const t of ["signal", "gmail", "cli", "a2a", "discord"]) {
        const opt = el("option", { value: t, text: t });
        if (t === c.transport) opt.selected = true;
        transportSelect.appendChild(opt);
      }
      if (c.transport && !["signal", "gmail", "cli", "a2a", "discord"].includes(c.transport)) {
        const opt = el("option", { value: c.transport, text: c.transport });
        opt.selected = true;
        transportSelect.appendChild(opt);
      }
      return el("tr", {}, [
        el("td", {}, [transportSelect]),
        el("td", {}, [el("input", {
          class: "form-input mini", type: "text",
          value: c.address || "",
          placeholder: c.transport === "signal" ? "+1..." : "",
          oninput: (e) => { c.address = e.target.value; },
        })]),
        el("td", { class: "center" }, [el("input", {
          type: "checkbox",
          checked: c.durable ? "checked" : null,
          onchange: (e) => { c.durable = e.target.checked; },
        })]),
        el("td", { class: "center" }, [el("input", {
          type: "checkbox",
          checked: c.preferred ? "checked" : null,
          onchange: (e) => { c.preferred = e.target.checked; },
        })]),
        el("td", {}, [el("button", {
          class: "btn-danger btn-link", text: "Remove",
          onclick: () => { state.channels.splice(i, 1); renderChannelRows(); },
        })]),
      ]);
    }
    renderChannelRows();
    card.appendChild(table);
    card.appendChild(el("button", {
      class: "btn-link", text: "+ Add channel",
      onclick: () => {
        state.channels.push({
          transport: "signal", address: "", durable: true, preferred: false,
        });
        renderChannelRows();
      },
    }));

    return card;
  }

  $("#addPrincipalBtn").addEventListener("click", () => {
    const id = prompt("New principal id (e.g. 'alice', 'coworker_xxx'):");
    if (!id) return;
    const display = prompt("Display name:") || id;
    const container = $("#principalsCards");
    const pr = {
      id, display_name: display, acts_on_behalf_of: "",
      slash_commands: "", channels: [], _extras: {},
    };
    container.appendChild(renderPrincipalCard(pr));
    flashApplyResult(true, `Added ${id} locally. Click Apply all to persist.`);
  });

  $("#applyPrincipalsBtn").addEventListener("click", () => {
    const states = currentPrincipalStates();
    confirmModal(
      "Apply principals.yaml?",
      `Write ${states.length} principal(s) back to principals.yaml and bounce alice-speaking?`,
      async () => {
        try {
          const r = await api("/api/config/principals/apply", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ principals: states }),
          });
          if (r.ok) {
            const bounces = (r.bounced || []).map(b => `${b.name}:${b.ok ? "ok" : "ERR"}`).join(", ") || "none";
            flashApplyResult(true, `Applied principals. Bounced: ${bounces}`);
            loadPrincipalsSection();
          } else {
            flashApplyResult(false, `${r.stage || "error"}: ${r.error}`);
          }
        } catch (e) {
          flashApplyResult(false, "apply failed: " + e.message);
        }
      }
    );
  });

  $("#principalsReloadBtn").addEventListener("click", loadPrincipalsSection);

  // ─── services tab ───
  const servicesBody = $("#servicesBody");

  async function loadServices() {
    try {
      const data = await api("/api/services");
      $("#servicesContainer").textContent = data.container;
      servicesBody.innerHTML = "";
      (data.services || []).forEach(s => {
        const stateCls = s.state === "up" ? "up" : s.state === "down" ? "down" : "missing";
        const tr = el("tr", {}, [
          el("td", { text: s.name }),
          el("td", {}, [el("span", { class: "svc-state " + stateCls }, [el("span", { class: "dot" }), s.state])]),
          el("td", { text: s.seconds != null ? String(s.seconds) : "—" }),
          el("td", { text: s.pid != null ? String(s.pid) : "—" }),
          el("td", {}, [actionGroup(s)]),
        ]);
        servicesBody.appendChild(tr);
      });
    } catch (e) {
      servicesBody.innerHTML = `<tr><td colspan="5">load failed: ${e.message}</td></tr>`;
    }
  }

  function actionGroup(svc) {
    const grp = el("div", { class: "svc-actions" });
    if (svc.state !== "up") {
      grp.appendChild(el("button", { text: "Start", onclick: () => doServiceAction(svc.name, "start", false) }));
    }
    if (svc.state === "up") {
      grp.appendChild(el("button", { text: "Restart", onclick: () => doServiceAction(svc.name, "restart", true) }));
      grp.appendChild(el("button", { class: "danger", text: "Stop", onclick: () => doServiceAction(svc.name, "stop", true) }));
    }
    return grp;
  }

  function doServiceAction(name, action, needConfirm) {
    const run = async () => {
      try {
        await api(`/api/services/${encodeURIComponent(name)}/${action}`, { method: "POST" });
      } catch (e) {
        alert(`${name} ${action} failed: ${e.message}`);
      }
      setTimeout(loadServices, 600);
    };
    if (needConfirm) {
      confirmModal(`${action} ${name}?`, `This will ${action} the s6 service inside the alice container.`, run);
    } else { run(); }
  }

  $("#servicesRefreshBtn").addEventListener("click", loadServices);

  // ─── models tab ───
  async function loadModels() {
    const data = await api("/api/models");
    const piGrid = $("#piModelsGrid");
    const liGrid = $("#litellmGrid");
    piGrid.innerHTML = "";
    liGrid.innerHTML = "";
    const pi = data.pi_models?.data || {};
    if (data.pi_models?.error) {
      piGrid.appendChild(el("p", { class: "muted", text: "pi-models.json: " + data.pi_models.error }));
    } else {
      renderPiModels(pi, piGrid);
    }
    if (data.litellm?.error) {
      liGrid.appendChild(el("p", { class: "muted", text: "litellm: " + data.litellm.error }));
    } else {
      renderLiteLLM(data.litellm, liGrid);
    }
  }

  function renderPiModels(pi, grid) {
    const providers = pi.providers || pi.backends || {};
    if (Array.isArray(providers)) {
      providers.forEach(p => grid.appendChild(modelCard(p.name || p.id || "provider", p)));
    } else if (typeof providers === "object") {
      for (const [k, v] of Object.entries(providers)) {
        grid.appendChild(modelCard(k, v));
      }
    }
    // Also render top-level models array if present
    if (Array.isArray(pi.models)) {
      pi.models.forEach(m => grid.appendChild(modelCard(m.name || m.id || "model", m)));
    }
    if (!grid.childNodes.length) {
      grid.appendChild(el("pre", { class: "mono", text: JSON.stringify(pi, null, 2) }));
    }
  }

  function renderLiteLLM(payload, grid) {
    const data = payload.data || [];
    data.forEach(m => {
      const card = el("div", { class: "model-card" }, [
        el("h4", { text: m.id || "(unnamed)" }),
        kvRow2("object", m.object || "model"),
        kvRow2("owned", m.owned_by || "-"),
      ]);
      grid.appendChild(card);
    });
    if (!data.length) {
      grid.appendChild(el("p", { class: "muted", text: "No models reported by litellm. Is the proxy up?" }));
    }
  }

  function modelCard(name, v) {
    const card = el("div", { class: "model-card" }, [el("h4", { text: name })]);
    if (typeof v !== "object" || v === null) {
      card.appendChild(kvRow2("value", String(v)));
      return card;
    }
    for (const k of ["kind", "endpoint", "model", "api_base", "provider", "description"]) {
      if (v[k] != null) card.appendChild(kvRow2(k, String(v[k])));
    }
    if (Array.isArray(v.models)) {
      const sub = el("div", { class: "kv", html: `<span>models</span><span>${v.models.length}</span>` });
      card.appendChild(sub);
      v.models.forEach(m => {
        card.appendChild(el("div", { class: "kv", html: `<span>&nbsp;&nbsp;·</span><span>${m.name || m.id || JSON.stringify(m)}</span>` }));
      });
    }
    return card;
  }

  function kvRow2(k, v) {
    return el("div", { class: "kv" }, [el("span", { text: k }), el("span", { text: v })]);
  }

  // ─── credentials tab ───
  async function loadCredentials() {
    const data = await api("/api/credentials");
    $("#credsEnvFile").textContent = data.env_file || "—";
    const body = $("#credsBody");
    body.innerHTML = "";
    (data.credentials || []).forEach(c => {
      const row = el("tr", {}, [
        el("td", { class: "cred-key", text: c.key }),
        el("td", { class: c.set ? "cred-masked" : "cred-notset", text: c.masked }),
        el("td", {}, [el("button", { class: "btn-link", text: "Change", onclick: () => openCredModal(c.key) })]),
      ]);
      body.appendChild(row);
    });
  }

  function openCredModal(key) {
    const modal = $("#credsModal");
    modal.dataset.context = "credentials";
    $("#credsModalKey").textContent = key;
    $("#credsModalInput").value = "";
    $("#credsModalInput").type = "password";
    $("#credsModalReveal").checked = false;
    modal.hidden = false;
    setTimeout(() => $("#credsModalInput").focus(), 20);
  }
  $("#credsModalCancel").addEventListener("click", () => $("#credsModal").hidden = true);
  $("#credsModalReveal").addEventListener("change", (e) => {
    $("#credsModalInput").type = e.target.checked ? "text" : "password";
  });
  // Note: credsModal is also reused by the Providers tab for the
  // apiKey field. The provider flow sets data-context="provider" and
  // its own saveHandler; this listener only handles the default
  // Credentials-tab context.
  $("#credsModalSave").addEventListener("click", async () => {
    const ctx = $("#credsModal").dataset.context || "credentials";
    if (ctx !== "credentials") return;  // provider flow owns this click
    const key = $("#credsModalKey").textContent;
    const value = $("#credsModalInput").value;
    if (!value) { alert("Value required."); return; }
    try {
      await api("/api/credentials/" + encodeURIComponent(key), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ value }),
      });
      $("#credsModal").hidden = true;
      loadCredentials();
    } catch (e) {
      alert("Save failed: " + e.message);
    }
  });

  $("#restartAliceBtn").addEventListener("click", () => {
    confirmModal(
      "Restart alice container?",
      "Short downtime (~5s). Needed to pick up new env vars.",
      async () => {
        try {
          const r = await api("/api/alice/restart", { method: "POST" });
          alert(r.ok ? "Alice restarted." : "Restart failed: " + (r.stderr || "unknown"));
        } catch (e) { alert("Restart failed: " + e.message); }
      }
    );
  });

  // ─── confirm modal ───
  function confirmModal(title, body, onOk) {
    $("#confirmTitle").textContent = title;
    $("#confirmBody").textContent = body;
    $("#confirmModal").hidden = false;
    const okBtn = $("#confirmOk");
    const cancelBtn = $("#confirmCancel");
    const cleanup = () => {
      $("#confirmModal").hidden = true;
      okBtn.replaceWith(okBtn.cloneNode(true));
      cancelBtn.replaceWith(cancelBtn.cloneNode(true));
    };
    $("#confirmOk").onclick = async () => { cleanup(); await onOk(); };
    $("#confirmCancel").onclick = () => cleanup();
  }

  // ─── shared <alice-chat> renderer toggle ───
  //
  // Phase 1 of the shared-chat micro-frontend migration: the legacy
  // chat JS above and the new <alice-chat> component live side by
  // side. Jason flips between them via a header button or the URL
  // flag ``?v=shared`` (preference is remembered in localStorage).
  // The shared ESM entry is dynamic-imported on first opt-in so the
  // legacy path has zero overhead until requested.
  const SHARED_CHAT_LS_KEY = "alice.console.chat_renderer";
  const sharedChatModuleUrl = "/shared/alice-chat/alice-chat.js";
  let sharedChatLoaded = false;

  function _getSharedChatFlag() {
    try {
      const url = new URL(window.location.href);
      const q = url.searchParams.get("v");
      if (q === "shared") return "shared";
      if (q === "legacy") return "legacy";
    } catch {}
    try {
      return window.localStorage.getItem(SHARED_CHAT_LS_KEY) || "legacy";
    } catch { return "legacy"; }
  }
  function _setSharedChatFlag(v) {
    try { window.localStorage.setItem(SHARED_CHAT_LS_KEY, v); } catch {}
    try {
      const url = new URL(window.location.href);
      url.searchParams.set("v", v);
      window.history.replaceState({}, "", url.toString());
    } catch {}
  }
  function _applySharedChatRenderer() {
    const mode = _getSharedChatFlag();
    const legacy = $("#chatShellLegacy");
    const shared = $("#chatShellShared");
    if (!legacy || !shared) return;
    if (mode === "shared") {
      legacy.hidden = true;
      shared.hidden = false;
      if (!sharedChatLoaded) {
        sharedChatLoaded = true;
        import(sharedChatModuleUrl).catch((e) => {
          sharedChatLoaded = false;
          shared.hidden = true;
          legacy.hidden = false;
          console.error("[alice-console] failed to load shared chat:", e);
        });
      }
    } else {
      legacy.hidden = false;
      shared.hidden = true;
    }
  }
  function _wireSharedChatToggle() {
    const toggle = $("#chatRendererToggle");
    const toggleBack = $("#chatRendererToggleBack");
    if (toggle && !toggle._wired) {
      toggle._wired = true;
      toggle.addEventListener("click", () => { _setSharedChatFlag("shared"); _applySharedChatRenderer(); });
    }
    if (toggleBack && !toggleBack._wired) {
      toggleBack._wired = true;
      toggleBack.addEventListener("click", () => { _setSharedChatFlag("legacy"); _applySharedChatRenderer(); });
    }
  }
  _wireSharedChatToggle();
  _applySharedChatRenderer();

  // ─── tab hooks ───
  const TAB_HOOKS = {
    chat: () => {
      _applySharedChatRenderer();
      if (_getSharedChatFlag() !== "shared") {
        loadChatHistory();
        startChatStream();
      }
    },
    config: () => {
      // Load whichever section is currently active (default: models).
      const active = $(".config-section-btn.active")?.dataset.section || "models";
      if (active === "models") loadModelsSection();
      else if (active === "providers") loadProvidersSection();
      else if (active === "principals") loadPrincipalsSection();
    },
    services: () => { loadServices(); },
    models: () => { loadModels(); },
    credentials: () => { loadCredentials(); },
  };

  // ─── bootstrap ───
  loadMe();
  const initial = (location.hash || "#chat").slice(1);
  activateTab(["chat","config","services","models","credentials"].includes(initial) ? initial : "chat");
})();
