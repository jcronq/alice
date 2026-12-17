// <alice-chat> — shared chat UI for Alice web surfaces.
//
// Vanilla web component, Shadow DOM, zero framework deps. Imports pure
// helpers from ``chat-helpers.js`` and uses bundled ``marked.min.js``
// for mini-markdown rendering.
//
// Attributes (all optional, strings):
//   endpoint     POST URL for sending a message       default "/api/chat"
//   history      GET  URL for fetching history         default = endpoint
//   stream       EventSource URL (SSE)                 default "/api/chat/stream"
//   react-url    POST URL for reaction add/remove      default "/api/chat/react"
//   instance-id  short label shown in the header       default ""
//   channel      channel / room name                   default "default"
//   max-files    override MAX_FILES                    default 5
//   poll-ms      fallback poll interval                default 3000
//
// Methods:
//   refresh()  — re-fetch history and render
//   clear()    — hide messages older than now (local view only)
//   sendText(s)— programmatic send (same path as the composer)
//
// Events (CustomEvent, bubbles=true, composed=true):
//   alice-chat-send   detail: {text, files, replyTo}
//   alice-chat-reply  detail: {row}
//   alice-chat-error  detail: {phase, error}
//
// No globals. Component is independent per instance.

import {
  MAX_FILES,
  MAX_PER_FILE,
  ACCEPT,
  STICK_THRESHOLD_PX,
  LOAD_OLDER_THRESHOLD_PX,
  CHAT_PAGE_SIZE,
  isNearTop,
  isNearBottom,
  chatRowKey,
  newClientId,
  matchPendingEcho,
  earliestAt,
  shouldSubmitOnKey,
  imageFilesFromClipboard,
  attachmentName,
  validateAttachment,
  chatTextToHtml,
  stripLeadingQuoteBlock,
} from "./chat-helpers.js";

const HTML = `
<section class="chat-shell" part="shell">
  <header class="chat-header" part="header">
    <div class="meta">
      <h2 part="title"><slot name="title">Chat</slot></h2>
      <p class="muted">
        <span class="instance" part="instance"></span>
        <span class="sep" aria-hidden="true">·</span>
        <span class="backend" part="backend">connecting…</span>
      </p>
    </div>
    <div class="actions">
      <slot name="actions"></slot>
      <button type="button" class="btn-link" data-action="clear" part="btn-clear">Clear view</button>
    </div>
  </header>
  <div class="chat-log" part="log" role="log" aria-live="polite" aria-relevant="additions"></div>
  <div class="chat-working" part="working" hidden>
    <span class="working-dot" aria-hidden="true"></span>
    <span>Alice is working…</span>
  </div>
  <form class="chat-composer" part="composer" autocomplete="off">
    <div class="attachments" part="attachments" hidden></div>
    <textarea
      part="textarea"
      placeholder="Ask Alice…"
      rows="2"
      aria-label="Message Alice"
      autocorrect="off"
      autocapitalize="off"
      spellcheck="false"></textarea>
    <div class="composer-row">
      <label class="btn-link" part="btn-attach">
        <input type="file" multiple hidden accept="${ACCEPT}">
        Attach
      </label>
      <span class="composer-hint muted">Enter to send · Shift+Enter for newline</span>
      <button type="submit" class="btn-primary" part="btn-send">Send</button>
    </div>
  </form>
</section>
<p class="offscreen" aria-live="polite" data-role="status"></p>
`;

// Component-authored stylesheet (adoptedStyleSheets when supported, else
// <style> inline). Design-token compatible: uses CSS custom properties so
// hosts can override via :host.
const STYLE = `
:host {
  display: block;
  --ac-bg: var(--surface, #0f1116);
  --ac-fg: var(--text, #e8e8ea);
  --ac-muted: var(--muted, #8a8a95);
  --ac-border: var(--border, rgba(255,255,255,0.08));
  --ac-bubble-alice: var(--bubble-alice, #1b1d25);
  --ac-bubble-jason: var(--bubble-jason, #2a3a66);
  --ac-primary: var(--primary, #3a5f8f);
  --ac-primary-fg: var(--primary-fg, #fff);
  --ac-radius: 10px;
  --ac-pad: 12px;
  --ac-mono: ui-monospace, Menlo, Consolas, monospace;
  --ac-sans: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
  color: var(--ac-fg);
  font-family: var(--ac-sans);
  box-sizing: border-box;
}
*, *::before, *::after { box-sizing: inherit; }
.chat-shell {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 300px;
  background: var(--ac-bg);
  border: 1px solid var(--ac-border);
  border-radius: var(--ac-radius);
  overflow: hidden;
}
.chat-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 10px var(--ac-pad);
  border-bottom: 1px solid var(--ac-border);
}
.chat-header h2 { margin: 0; font-size: 1rem; }
.chat-header .meta { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.chat-header .muted { color: var(--ac-muted); font-size: 0.8rem; margin: 0; }
.chat-header .sep { margin: 0 6px; opacity: 0.6; }
.chat-header .backend.err { color: #e06060; }
.chat-header .actions { display: flex; gap: 8px; align-items: center; }
.btn-link {
  background: transparent;
  border: 0;
  color: var(--ac-muted);
  cursor: pointer;
  text-decoration: underline;
  padding: 4px 8px;
  font: inherit;
}
.btn-link:hover { color: var(--ac-fg); }
.btn-primary {
  background: var(--ac-primary);
  color: var(--ac-primary-fg);
  border: 0;
  border-radius: 6px;
  padding: 6px 14px;
  cursor: pointer;
  font: inherit;
}
.btn-primary:disabled { opacity: 0.5; cursor: wait; }
.chat-log {
  flex: 1;
  overflow-y: auto;
  padding: var(--ac-pad);
  display: flex;
  flex-direction: column;
  gap: 8px;
  scrollbar-gutter: stable;
}
.load-older {
  text-align: center;
  color: var(--ac-muted);
  font-size: 0.8rem;
  padding: 4px 0;
}
.chat-bubble {
  max-width: min(680px, 85%);
  padding: 8px 12px;
  border-radius: var(--ac-radius);
  background: var(--ac-bubble-alice);
  word-wrap: break-word;
  overflow-wrap: anywhere;
}
.chat-bubble.jason {
  align-self: flex-end;
  background: var(--ac-bubble-jason);
}
.chat-bubble .ts {
  display: block;
  color: var(--ac-muted);
  font-size: 0.7rem;
  margin-top: 4px;
}
.chat-bubble .body { white-space: pre-wrap; }
.chat-bubble .body p { margin: 0 0 6px 0; }
.chat-bubble .body p:last-child { margin-bottom: 0; }
.chat-bubble .body pre {
  background: rgba(0,0,0,0.3);
  padding: 8px;
  border-radius: 6px;
  overflow-x: auto;
  font-family: var(--ac-mono);
  font-size: 0.85rem;
}
.chat-bubble .body code {
  font-family: var(--ac-mono);
  background: rgba(0,0,0,0.25);
  padding: 1px 4px;
  border-radius: 3px;
}
.chat-bubble .body pre code { background: transparent; padding: 0; }
.chat-bubble .body a { color: #7aa5d6; }
.chat-bubble img.attachment {
  max-width: 100%;
  border-radius: 6px;
  display: block;
  margin-top: 6px;
}
.chat-bubble .bubble-attachments {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 6px;
}
.chat-bubble .attachment-link {
  display: block;
  line-height: 0;
}
.chat-bubble .attachment-link img.attachment {
  max-width: min(280px, 100%);
  max-height: 220px;
  object-fit: cover;
  margin-top: 0;
}
.chat-bubble .bubble-attachment-chip {
  background: rgba(255,255,255,0.08);
  border: 1px solid var(--ac-border);
  border-radius: 999px;
  padding: 2px 10px;
  font-size: 0.75rem;
  color: var(--ac-fg);
  text-decoration: none;
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.chat-bubble a.bubble-attachment-chip:hover {
  background: rgba(255,255,255,0.14);
}
.working-group {
  align-self: center;
  color: var(--ac-muted);
  font-size: 0.85rem;
  border: 1px solid var(--ac-border);
  border-radius: 6px;
  padding: 4px 10px;
  background: rgba(255,255,255,0.03);
}
.working-group .steps { display: flex; flex-direction: column; gap: 2px; padding: 6px 0 0 8px; }
.working-group .step { font-family: var(--ac-mono); font-size: 0.75rem; }
.chat-working {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px var(--ac-pad);
  color: var(--ac-muted);
  font-size: 0.85rem;
  border-top: 1px solid var(--ac-border);
}
.chat-working[hidden] { display: none; }
.working-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--ac-primary);
  animation: ac-pulse 1.2s ease-in-out infinite;
}
@keyframes ac-pulse {
  0%, 100% { opacity: 0.3; transform: scale(0.85); }
  50% { opacity: 1; transform: scale(1.1); }
}
.chat-composer {
  border-top: 1px solid var(--ac-border);
  padding: var(--ac-pad);
  display: flex;
  flex-direction: column;
  gap: 6px;
  background: var(--ac-bg);
}
.chat-composer textarea {
  width: 100%;
  resize: vertical;
  min-height: 60px;
  padding: 8px 10px;
  border-radius: 6px;
  border: 1px solid var(--ac-border);
  background: rgba(255,255,255,0.03);
  color: var(--ac-fg);
  font: inherit;
  font-family: var(--ac-sans);
}
.chat-composer .composer-row {
  display: flex;
  align-items: center;
  gap: 8px;
}
.chat-composer .composer-hint {
  flex: 1;
  color: var(--ac-muted);
  font-size: 0.75rem;
}
.attachments {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.attachments[hidden] { display: none; }
.attachment-chip {
  background: rgba(255,255,255,0.05);
  border: 1px solid var(--ac-border);
  border-radius: 999px;
  padding: 2px 10px;
  font-size: 0.75rem;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.attachment-chip button {
  background: transparent;
  border: 0;
  color: var(--ac-muted);
  cursor: pointer;
  font: inherit;
  padding: 0 2px;
}
.offscreen {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0 0 0 0);
}
`;

const CSS_SHEET = (() => {
  try {
    const s = new CSSStyleSheet();
    s.replaceSync(STYLE);
    return s;
  } catch {
    return null;
  }
})();

// ``marked`` is bundled next to this file and loaded on first paint; keep
// the shared chat zero-deps at the ESM level and let the component pull
// marked in lazily (so hosts that don't need markdown pay nothing).
let markedPromise = null;
async function _loadMarked(baseUrl) {
  if (markedPromise) return markedPromise;
  markedPromise = (async () => {
    try {
      const src = new URL("./marked.min.js", baseUrl).href;
      await import(/* @vite-ignore */ src);
      // marked exposes a global; tolerate either shape.
      return (globalThis.marked || null);
    } catch {
      return null;
    }
  })();
  return markedPromise;
}

// Render a single message body: markdown via marked when loaded, else
// plain-text escaping via ``chatTextToHtml``.
function renderBody(text, markedRef) {
  const raw = String(text || "");
  // Strip leading `> `-quote block; the shared component shows the
  // quoted preview separately on reply-headers. For Phase 1 we just
  // keep the stripped body and skip the quoted block.
  const {rest} = stripLeadingQuoteBlock(raw);
  if (markedRef && typeof markedRef.parse === "function") {
    try {
      return markedRef.parse(rest, {breaks: true, gfm: true});
    } catch {}
  }
  return chatTextToHtml(rest);
}

// Normalize a message row to the component's internal shape.
//   {from: "jason"|"alice", at, text, id, attachments, variant, steps, turn_id}
function normalizeRow(row) {
  const out = {...row};
  const from = String(out.from || out.role || "").toLowerCase();
  out.from = (from === "jason" || from === "user") ? "jason" : "alice";
  out.text = out.text || out.body || "";
  out.at = out.at || "";
  return out;
}

function parseAt(at) {
  if (typeof at === "number") return at;
  if (typeof at === "string") {
    const n = Date.parse(at);
    if (!isNaN(n)) return n / 1000;
  }
  return 0;
}

function fmtWhen(at) {
  const t = parseAt(at);
  if (!t) return "";
  const d = new Date(t * 1000);
  const now = Date.now();
  const diff = Math.abs(now - d.getTime());
  if (diff < 24 * 3600 * 1000) {
    return d.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
  }
  return d.toLocaleString([], {
    month: "short", day: "numeric",
    hour: "2-digit", minute: "2-digit",
  });
}

// ─── the element ─────────────────────────────────────────────────────

export class AliceChatElement extends HTMLElement {
  static get observedAttributes() {
    return [
      "endpoint", "history", "stream", "react-url",
      "instance-id", "channel", "max-files", "poll-ms",
    ];
  }

  constructor() {
    super();
    this._shadow = this.attachShadow({mode: "open"});
    this._shadow.innerHTML = `<style>${STYLE}</style>${HTML}`;
    if (CSS_SHEET) {
      // adopted sheets dedupe cross-instance; prefer when available.
      try {
        this._shadow.adoptedStyleSheets = [CSS_SHEET];
        this._shadow.querySelector("style")?.remove();
      } catch {}
    }
    this._rendered = new Map(); // key -> element
    this._pending = [];         // optimistic echoes awaiting their server row
    this._cutoff = 0;           // epoch-seconds for "clear view"
    this._es = null;
    this._pollTimer = null;
    this._stickToBottom = true;
    this._loadingOlder = false;
    this._attachments = [];
    this._working = false;
    this._ready = false;
    this._marked = null;
  }

  // ── public API ──
  async refresh() { return this._loadHistory(); }
  clear() {
    this._cutoff = Math.floor(Date.now() / 1000);
    const log = this._log;
    if (log) log.innerHTML = "";
    this._rendered.clear();
    this._pending = [];
  }
  async sendText(text, opts = {}) { return this._doSend(text, opts); }

  // ── lifecycle ──
  connectedCallback() {
    if (this._ready) return;
    this._ready = true;
    const r = this._shadow;
    this._log = r.querySelector(".chat-log");
    this._backend = r.querySelector(".backend");
    this._instance = r.querySelector(".instance");
    this._working_el = r.querySelector(".chat-working");
    this._form = r.querySelector(".chat-composer");
    this._textarea = r.querySelector("textarea");
    this._attBox = r.querySelector(".attachments");
    this._status = r.querySelector('[data-role="status"]');
    this._clearBtn = r.querySelector('[data-action="clear"]');
    this._fileInput = r.querySelector('input[type="file"]');

    // Instance label
    const inst = this.getAttribute("instance-id") || "";
    this._instance.textContent = inst || "";

    // Event wiring
    this._form.addEventListener("submit", this._onSubmit.bind(this));
    this._textarea.addEventListener("keydown", (e) => {
      if (shouldSubmitOnKey(e)) {
        e.preventDefault();
        this._form.requestSubmit();
      }
    });
    this._textarea.addEventListener("paste", this._onPaste.bind(this));
    this._fileInput.addEventListener("change", this._onFiles.bind(this));
    this._clearBtn.addEventListener("click", () => this.clear());
    this._log.addEventListener("scroll", () => {
      this._stickToBottom = isNearBottom(this._log, STICK_THRESHOLD_PX);
      if (isNearTop(this._log, LOAD_OLDER_THRESHOLD_PX)) {
        this._loadOlder().catch(() => {});
      }
    });

    _loadMarked(import.meta.url).then((m) => { this._marked = m; });

    // Boot
    this._loadHistory().then(() => this._startStream());
  }

  disconnectedCallback() {
    if (this._es) { try { this._es.close(); } catch {} this._es = null; }
    if (this._pollTimer) { clearInterval(this._pollTimer); this._pollTimer = null; }
  }

  attributeChangedCallback(name) {
    // Backend URLs changed mid-life: tear down + boot again.
    if (!this._ready) return;
    if (["endpoint", "history", "stream"].includes(name)) {
      if (this._es) { try { this._es.close(); } catch {} this._es = null; }
      this._rendered.clear();
      this._pending = [];
      if (this._log) this._log.innerHTML = "";
      this._loadHistory().then(() => this._startStream());
    }
    if (name === "instance-id" && this._instance) {
      this._instance.textContent = this.getAttribute("instance-id") || "";
    }
  }

  // ── URL + option helpers ──
  get _endpoint() { return this.getAttribute("endpoint") || "/api/chat"; }
  get _historyUrl() { return this.getAttribute("history") || this._endpoint; }
  get _streamUrl() { return this.getAttribute("stream") || "/api/chat/stream"; }
  get _reactUrl() { return this.getAttribute("react-url") || "/api/chat/react"; }
  get _channel() { return this.getAttribute("channel") || "default"; }
  get _maxFiles() {
    const n = parseInt(this.getAttribute("max-files") || "", 10);
    return Number.isFinite(n) && n > 0 ? n : MAX_FILES;
  }
  get _pollMs() {
    const n = parseInt(this.getAttribute("poll-ms") || "", 10);
    return Number.isFinite(n) && n > 0 ? n : 3000;
  }

  // ── history ──
  async _loadHistory() {
    try {
      const r = await fetch(this._historyUrl, {credentials: "same-origin"});
      if (!r.ok) throw new Error("HTTP " + r.status);
      const data = await r.json();
      (data.messages || data.rows || []).forEach(m => this._renderRow(m));
      this._backend.textContent = "live";
      this._backend.classList.remove("err");
    } catch (e) {
      this._backend.textContent = "offline (" + (e.message || e) + ")";
      this._backend.classList.add("err");
      this._emit("alice-chat-error", {phase: "history", error: String(e)});
    }
  }

  async _loadOlder() {
    if (this._loadingOlder) return;
    this._loadingOlder = true;
    try {
      // Only status-site honors ?before=; others simply ignore the param.
      const rows = Array.from(this._rendered.values()).map(el => el._row).filter(Boolean);
      const cursor = earliestAt(rows);
      if (!cursor) return;
      const url = this._historyUrl + (this._historyUrl.includes("?") ? "&" : "?")
        + "before=" + encodeURIComponent(cursor) + "&limit=" + CHAT_PAGE_SIZE;
      const r = await fetch(url, {credentials: "same-origin"});
      if (!r.ok) return;
      const data = await r.json();
      const prev = this._log.scrollHeight;
      (data.messages || data.rows || []).forEach(m => this._renderRow(m, {prepend: true}));
      // Preserve scroll position as new rows prepend. When no new rows
      // landed (empty page, or all dedupe to already-rendered) scrollHeight
      // is unchanged, so touching scrollTop would snap the viewport back
      // to 0 and swallow wheel input at the top of the thread.
      if (this._log.scrollHeight !== prev) {
        this._log.scrollTop = this._log.scrollHeight - prev;
      }
    } catch {}
    finally { this._loadingOlder = false; }
  }

  // ── streaming + fallback poll ──
  _startStream() {
    if (this._es) return;
    try {
      const es = new EventSource(this._streamUrl, {withCredentials: true});
      this._es = es;
      es.addEventListener("message", (ev) => {
        try { this._applyEvent(JSON.parse(ev.data)); } catch {}
      });
      es.addEventListener("error", () => {
        this._backend.textContent = "reconnecting…";
      });
    } catch {
      this._backend.textContent = "no-SSE (polling)";
    }
    // Belt-and-braces poll — status-site's SSE page:chat only fires on
    // deep-dict change, so an identical-looking row between SSE drops
    // could otherwise go un-rendered.
    if (!this._pollTimer) {
      this._pollTimer = setInterval(() => {
        if (document.hidden) return;
        this._loadHistory().catch(() => {});
      }, this._pollMs);
    }
  }

  _applyEvent(payload) {
    if (!payload) return;
    if (payload.type === "chat.message" && payload.row) {
      this._renderRow(payload.row);
      return;
    }
    if (payload.type === "snapshot"
        || payload.type === "section.update"
        || payload.section === "chat"
        || payload.page === "chat") {
      this._loadHistory();
    }
  }

  // ── rendering ──
  _renderRow(raw, {prepend = false} = {}) {
    const row = normalizeRow(raw);
    const key = chatRowKey(row);
    // The server row confirming one of our optimistic echoes replaces the
    // echo in place (server ``at`` / attachment URLs win) instead of
    // rendering a second bubble — echo and row are stamped by different
    // clocks, so ``from|at|text`` alone can't fold them (queued sends).
    const pi = matchPendingEcho(this._pending, row,
      {isRendered: k => this._rendered.has(k)});
    if (pi !== -1) {
      const echo = this._pending.splice(pi, 1)[0];
      const old = this._rendered.get(echo._key);
      this._rendered.delete(echo._key);
      if (this._rendered.has(key)) { old?.remove(); return; }
      const el = this._makeRowElement(row);
      el._row = row;
      this._rendered.set(key, el);
      if (old && old.parentNode) old.replaceWith(el);
      else this._log.appendChild(el);
      return;
    }
    if (this._rendered.has(key)) return;
    const at = parseAt(row.at);
    if (at && this._cutoff && at < this._cutoff) return;

    const el = this._makeRowElement(row);
    el._row = row;
    this._rendered.set(key, el);
    if (row._pending) this._pending.push({...row, _key: key});
    if (prepend) {
      this._log.insertBefore(el, this._log.firstChild);
    } else {
      this._log.appendChild(el);
      if (this._stickToBottom) {
        this._log.scrollTop = this._log.scrollHeight;
      }
    }
    if (row.from === "alice") {
      this.setWorking(false);
      this._emit("alice-chat-reply", {row});
    }
  }

  _makeRowElement(row) {
    if (row.variant === "working-group") {
      const el = document.createElement("div");
      el.className = "working-group";
      const steps = Array.isArray(row.steps) ? row.steps : [];
      el.innerHTML = `
        <details>
          <summary>${steps.length} tool-call step(s) · ${_esc(fmtWhen(row.at))}</summary>
          <div class="steps"></div>
        </details>`;
      const box = el.querySelector(".steps");
      steps.forEach(s => {
        const d = document.createElement("div");
        d.className = "step";
        d.textContent = s.summary || s.text || JSON.stringify(s);
        box.appendChild(d);
      });
      return el;
    }
    const el = document.createElement("div");
    el.className = `chat-bubble ${row.from}`;
    const body = document.createElement("div");
    body.className = "body";
    body.innerHTML = renderBody(row.text, this._marked);
    const ts = document.createElement("span");
    ts.className = "ts";
    const when = fmtWhen(row.at);
    if (when) {
      const timeEl = document.createElement("time");
      timeEl.dateTime = typeof row.at === "string" ? row.at : "";
      timeEl.textContent = when;
      ts.appendChild(timeEl);
    }
    el.appendChild(body);
    el.appendChild(ts);
    // Attachment strip — images render as inline thumbnails, non-images
    // as a chip with filename + size. ``row.attachments`` is the single
    // source of truth for both live-echo and history-loaded rows: the
    // server's ``url`` field is a session-gated backend path (e.g.
    // ``/api/chat/attachments/<...>``), so thumbnails survive a hard
    // refresh instead of depending on in-memory data URIs. The optional
    // ``_localAttachments`` on the live echo carries blob URLs so the
    // user sees an immediate preview; those get replaced by history-
    // sourced rows on the first ``/api/chat`` poll after send.
    this._appendAttachments(el, ts, row);
    return el;
  }

  // Render image + chip entries for every attachment on ``row``. Called
  // from ``_makeRowElement`` — split out so the live-send path and the
  // history-load path share the same renderer.
  _appendAttachments(el, before, row) {
    const atts = Array.isArray(row && row.attachments) ? row.attachments : [];
    if (!atts.length) return;
    const strip = document.createElement("div");
    strip.className = "bubble-attachments";
    strip.setAttribute("part", "bubble-attachments");
    let rendered = 0;
    for (const a of atts) {
      if (!a || typeof a !== "object") continue;
      const href = a.url || a.previewUrl || "";
      const name = a.name || "attachment";
      const ctype = String(a.content_type || a.type || "").toLowerCase();
      const isImage = ctype.startsWith("image/")
        || (!ctype && _looksLikeImageName(name));
      if (isImage && href) {
        // Anchor so the user can click to open full-size. ``target``
        // keeps the chat page intact; ``rel`` closes the opener.
        const anchor = document.createElement("a");
        anchor.href = href;
        anchor.target = "_blank";
        anchor.rel = "noopener noreferrer";
        anchor.className = "attachment-link";
        const img = document.createElement("img");
        img.className = "attachment";
        img.loading = "lazy";
        img.src = href;
        img.alt = name;
        anchor.appendChild(img);
        strip.appendChild(anchor);
        rendered += 1;
        continue;
      }
      const chip = document.createElement(href ? "a" : "span");
      chip.className = "attachment-chip bubble-attachment-chip";
      if (href) {
        chip.href = href;
        chip.target = "_blank";
        chip.rel = "noopener noreferrer";
      }
      const sizeKb = Number.isFinite(a.bytes) && a.bytes > 0
        ? " · " + Math.max(1, Math.ceil(a.bytes / 1024)) + " KB"
        : "";
      chip.textContent = "📎 " + name + sizeKb;
      strip.appendChild(chip);
      rendered += 1;
    }
    if (rendered) el.insertBefore(strip, before);
  }

  // ── send path ──
  async _onSubmit(e) {
    e.preventDefault();
    const text = this._textarea.value.trim();
    if (!text && !this._attachments.length) return;
    this._textarea.value = "";
    const files = this._attachments.slice();
    this._attachments = [];
    if (this._fileInput) this._fileInput.value = "";
    this._renderAttachments();
    await this._doSend(text, {files});
  }

  async _doSend(text, {files = [], replyTo = null} = {}) {
    // optimistic echo — include a blob-URL preview per attachment so the
    // user sees the thumbnail immediately. These blob URLs are gone on
    // reload (they're per-document), but a fresh history fetch will
    // supply server-rendered rows with ``url`` set to the session-gated
    // backend route, which is the source of truth after a refresh.
    const now = Math.floor(Date.now() / 1000);
    const liveAtts = files.map(f => {
      try {
        return {
          name: f.name || "attachment",
          content_type: f.type || "",
          bytes: f.size || 0,
          url: URL.createObjectURL(f),
        };
      } catch {
        return {name: f.name || "attachment", bytes: f.size || 0};
      }
    });
    // ``client_id`` travels with the POST; backends persist it on the
    // row so the echo and the stored row share one identity (see
    // chatRowKey / matchPendingEcho).
    const clientId = newClientId();
    this._renderRow({
      from: "jason", text, at: now,
      attachments: liveAtts,
      id: "local:" + clientId,
      client_id: clientId,
      _pending: true,
    });
    this.setWorking(true);
    this._emit("alice-chat-send", {text, files, replyTo});

    // start-time BEFORE the POST so the polling check compares against
    // a stamp that pre-dates any inline reply row. (podman-exec backends
    // block the POST until the reply row writes — if start were captured
    // AFTER the await, ``latest.at >= start`` would never succeed.)
    const start = Math.floor(Date.now() / 1000);

    // POST shape depends on whether there's any attachment:
    //   - Attachments present → multipart/form-data with ``text`` field +
    //     repeated ``attachments`` file parts. That's the shape every
    //     ``alice-chat``-fronting backend (status-site via alice-console,
    //     podman-exec mode) already parses; sending files as a JSON
    //     base64 array would silently drop them on the backends we ship.
    //   - No attachments → unchanged JSON body, matching the original
    //     plain-text send path.
    let fetchInit;
    if (files.length) {
      const fd = new FormData();
      fd.append("text", text || "");
      if (replyTo) fd.append("reply_to", replyTo);
      fd.append("channel", this._channel);
      fd.append("client_id", clientId);
      files.forEach((f, i) => {
        fd.append("attachments", f, attachmentName(f, i));
      });
      // Don't set Content-Type — the browser adds the boundary itself.
      fetchInit = {method: "POST", credentials: "same-origin", body: fd};
    } else {
      const body = {text, files: [], channel: this._channel, client_id: clientId};
      if (replyTo) body.reply_to = replyTo;
      fetchInit = {
        method: "POST",
        credentials: "same-origin",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(body),
      };
    }

    let inlineReply = null;
    try {
      const r = await fetch(this._endpoint, fetchInit);
      if (!r.ok) throw new Error("HTTP " + r.status);
      const data = await r.json().catch(() => ({}));
      // Backends that return the stored user row (podman-exec) confirm
      // the echo right away instead of waiting for the next poll.
      if (data && data.user && typeof data.user === "object") this._renderRow(data.user);
      if (data && data.reply) inlineReply = data.reply;
    } catch (e) {
      // Restore pending attachments so the user can retry — matches
      // the clear-on-dispatch (not clear-on-success) UX contract.
      if (files.length) {
        this._attachments = files.slice();
        this._renderAttachments();
      }
      this._renderRow({
        from: "alice",
        text: "[alice-chat] send failed: " + (e.message || e),
        at: Math.floor(Date.now() / 1000),
      });
      this.setWorking(false);
      this._emit("alice-chat-error", {phase: "send", error: String(e)});
      return;
    }

    // If the backend returned an inline reply (podman-exec mode), render
    // it now and clear the indicator — no polling needed.
    if (inlineReply) {
      this._renderRow(inlineReply);
      this.setWorking(false);
      return;
    }

    // Otherwise poll /history for up to 3 min until an alice row newer
    // than ``start`` arrives (SSE will usually beat this).
    const deadline = start + 180;
    const tick = async () => {
      try {
        const r = await fetch(this._historyUrl, {credentials: "same-origin"});
        if (r.ok) {
          const data = await r.json();
          const rows = data.messages || data.rows || [];
          rows.forEach(m => this._renderRow(m));
          const found = rows.slice().reverse().find(m => {
            const nr = normalizeRow(m);
            return nr.from === "alice" && parseAt(nr.at) >= start;
          });
          if (found) { this.setWorking(false); return; }
        }
      } catch {}
      if (Math.floor(Date.now() / 1000) < deadline) {
        setTimeout(tick, 1500);
      } else {
        this.setWorking(false);
      }
    };
    setTimeout(tick, 1500);
  }

  setWorking(on) {
    this._working = !!on;
    this._working_el.hidden = !on;
  }

  // ── attachments ──
  _onFiles(ev) {
    const files = Array.from(ev.target.files || []);
    files.forEach(f => this._addAttachment(f));
    ev.target.value = "";
  }

  _onPaste(ev) {
    const files = imageFilesFromClipboard(ev.clipboardData);
    if (!files.length) return;
    // Don't stop the paste event — plain text pastes should still land.
    files.forEach(f => this._addAttachment(f));
  }

  _addAttachment(f) {
    const err = validateAttachment(f, this._attachments.length);
    if (err) {
      this._status.textContent = err;
      return;
    }
    if (f.size > MAX_PER_FILE) { // belt-and-braces; validate already checks
      this._status.textContent = f.name + " is too large";
      return;
    }
    this._attachments.push(f);
    this._renderAttachments();
  }

  _renderAttachments() {
    const box = this._attBox;
    box.innerHTML = "";
    if (!this._attachments.length) { box.hidden = true; return; }
    box.hidden = false;
    this._attachments.forEach((f, i) => {
      const chip = document.createElement("span");
      chip.className = "attachment-chip";
      const label = document.createElement("span");
      label.textContent = (f.name || "file") + " · " + Math.ceil((f.size || 0) / 1024) + " KB";
      const rm = document.createElement("button");
      rm.type = "button";
      rm.setAttribute("aria-label", "Remove attachment");
      rm.textContent = "×";
      rm.addEventListener("click", () => {
        this._attachments.splice(i, 1);
        this._renderAttachments();
      });
      chip.appendChild(label);
      chip.appendChild(rm);
      box.appendChild(chip);
    });
  }

  _emit(name, detail) {
    this.dispatchEvent(new CustomEvent(name, {
      detail, bubbles: true, composed: true,
    }));
  }
}

function _esc(s) {
  return String(s || "").replace(/[&<>"]/g,
    c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
}

const _IMAGE_EXT_RE = /\.(png|jpe?g|gif|webp|bmp|svg)$/i;
function _looksLikeImageName(name) {
  return _IMAGE_EXT_RE.test(String(name || ""));
}

if (!customElements.get("alice-chat")) {
  customElements.define("alice-chat", AliceChatElement);
}

export default AliceChatElement;
