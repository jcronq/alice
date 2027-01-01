// Pure helpers for the chat composer (issue #655). No imports and no DOM
// access at module load, so node can import this file directly in tests.

export const MAX_FILES = 5;
// Must match the server caps (alice-console CHAT_MAX_FILE_BYTES,
// status-site MAX_PER_FILE). Sized for a few minutes of phone video.
export const MAX_PER_FILE = 500 * 1024 * 1024;
// File-picker filter. Notes for iOS Safari:
//  * ``image/*`` + ``video/*`` are what make the picker offer Photo
//    Library / Take Photo or Video next to Choose File. iOS converts HEIC
//    photos to JPEG for ``image/*`` (good: the model can't read HEIC), so
//    image/heic is deliberately NOT listed.
//  * Explicit video types + extensions cover iPhone .MOV (HEVC or H.264,
//    video/quicktime), .mp4, .m4v and .webm on desktops whose OS type
//    database doesn't map them under video/*.
//  * No multi-dot extensions (".tar.gz"): iOS maps accept entries to UTIs
//    by the last extension only, and an unmappable entry can grey out
//    files in the Files picker. ".gz" / ".tgz" / application/gzip cover
//    tarballs.
export const ACCEPT = [
  "image/*", "video/*",
  "video/mp4", "video/quicktime", "video/webm", "video/x-m4v",
  ".mov", ".mp4", ".m4v", ".webm",
  "application/pdf", "text/plain",
  "application/zip", "application/x-tar", "application/gzip", "application/x-gzip",
  ".tar", ".tgz", ".gz",
  "audio/*", ".wav", ".mp3", ".m4a", ".ogg", ".oga", ".opus", ".aac", ".flac",
].join(",");
export const STICK_THRESHOLD_PX = 40;

const VIDEO_EXT_RE = /\.(mp4|m4v|mov|webm)$/i;
const AUDIO_EXT_RE = /\.(wav|mp3|m4a|ogg|oga|opus|aac|flac)$/i;

// True for an audio attachment (wav/mp3/m4a/ogg…) → inline <audio> player.
// By declared type, or by extension when the type is missing/generic
// (iOS declares some files as application/octet-stream).
export function isAudioAttachment(a) {
  if (!a) return false;
  const type = String(a.content_type || a.type || "").toLowerCase().split(";")[0].trim();
  if (type.startsWith("audio/")) return true;
  return (!type || type === "application/octet-stream") && AUDIO_EXT_RE.test(String(a.name || ""));
}

// True for a video attachment (``File`` or attachment row object).
export function isVideoAttachment(a) {
  if (!a) return false;
  const type = String(a.content_type || a.type || "").toLowerCase();
  if (type.startsWith("video/")) return true;
  return !type && VIDEO_EXT_RE.test(String(a.name || ""));
}

// "812 KB", "4.2 MB", "1.1 GB".
// URL for an attachment's explicit download button. Server URLs get
// ``download=1`` (→ ``Content-Disposition: attachment`` under the original
// filename, which is what iOS Safari / the home-screen app needs to offer
// Save to Files); blob:/data: previews (the optimistic echo) are used
// as-is with the ``download`` attribute. A server-supplied
// ``download_url`` wins. Fragments (``#t=0.1``) are dropped.
export function attachmentDownloadHref(a, href) {
  if (a && typeof a.download_url === "string" && a.download_url) return a.download_url;
  const url = String(href || "");
  if (!url) return "";
  if (/^(blob|data):/i.test(url)) return url;
  const base = url.split("#")[0];
  if (/[?&]download=1(&|$)/.test(base)) return base;
  return base + (base.includes("?") ? "&" : "?") + "download=1";
}

export function formatBytes(n) {
  n = Number(n) || 0;
  if (n < 1024 * 1024) return Math.max(1, Math.ceil(n / 1024)) + " KB";
  if (n < 1024 * 1024 * 1024) {
    const mb = n / (1024 * 1024);
    return (mb < 10 ? mb.toFixed(1) : Math.round(mb)) + " MB";
  }
  return (n / (1024 * 1024 * 1024)).toFixed(1) + " GB";
}

// Label for the in-bubble upload bar. ``loaded === total`` means the
// bytes are up and the server is storing / extracting video frames.
export function uploadProgressLabel(loaded, total) {
  if (!total) return "Uploading…";
  if (loaded >= total) return "Processing…";
  const pct = Math.min(99, Math.floor((loaded / total) * 100));
  return "Uploading " + pct + "% · " + formatBytes(loaded) + " / " + formatBytes(total);
}

// Human message for a failed send. ``status`` is the HTTP code (0 for a
// network error); ``body`` the parsed JSON error body, if any.
export function sendErrorMessage(status, body) {
  const detail = body && (body.detail || body.error);
  if (status === 413) {
    return typeof detail === "string" && detail
      ? detail : "Too big — the limit is " + formatBytes(MAX_PER_FILE) + " per file.";
  }
  if (status === 415) return typeof detail === "string" && detail ? detail : "That file type isn't allowed.";
  if (typeof detail === "string" && detail) return detail;
  return status ? "HTTP " + status : "Network error";
}

// ── jump-to-latest button ─────────────────────────────────────────────

// Same threshold as stick-to-bottom: inside it new messages auto-scroll,
// so the button would be noise; outside it they don't, so it must show.
export const JUMP_THRESHOLD_PX = STICK_THRESHOLD_PX;

// Visibility + label for the floating "jump to latest" chip.
//   distance — px between the viewport bottom and the end of the log
//   unread   — messages that arrived while scrolled away from the bottom
//   jumping  — a jump's smooth scroll is in flight (keep it hidden)
export function jumpButtonState({distance = 0, unread = 0, jumping = false,
                                 threshold = JUMP_THRESHOLD_PX} = {}) {
  const visible = !jumping && distance > threshold;
  let label = "";
  if (visible && unread > 0) label = (unread > 99 ? "99+" : String(unread)) + " new";
  return {visible, label, unread: visible ? unread : 0};
}

// px from the viewport bottom to the end of the scroll container.
export function distanceFromBottom(el) {
  return Math.max(0, el.scrollHeight - el.scrollTop - el.clientHeight);
}

const IMAGE_EXT = {
  "image/png": "png",
  "image/jpeg": "jpg",
  "image/gif": "gif",
  "image/webp": "webp",
  "image/bmp": "bmp",
  "image/svg+xml": "svg",
};

export const LOAD_OLDER_THRESHOLD_PX = 200;
// Page size for ``/api/chat?before=``; matches the server's SSE snapshot tail.
export const CHAT_PAGE_SIZE = 50;

// True when the scroll container is within ``threshold`` px of its top.
export function isNearTop(el, threshold = LOAD_OLDER_THRESHOLD_PX) {
  return el.scrollTop <= threshold;
}

// Stable identity for a server chat row, so overlapping snapshots and
// older pages fold into one list. Working-groups are keyed by turn; rows
// carrying the sender's ``client_id`` (stamped by <alice-chat> on send and
// echoed back by the backend) are keyed by it, so the optimistic echo and
// the persisted row share one key regardless of whose clock stamped ``at``.
export function chatRowKey(m) {
  if (m.variant === "working-group") return "wg:" + m.turn_id;
  if (m.variant === "trace") return traceKey(m.turn_id);
  if (m.client_id) return "cid:" + m.client_id;
  // A message from a private call: its words may come after the marker, or be deleted.
  if (m.private && m.id) return "id:" + m.id;
  return (m.from || "") + "|" + (m.at || "") + "|" + (m.text || "");
}

// Random per-send id the backend persists as ``client_id``.
export function newClientId() {
  try {
    if (globalThis.crypto && typeof crypto.randomUUID === "function") {
      return crypto.randomUUID();
    }
  } catch (_) {}
  return "c" + Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
}

// Index into ``pending`` (optimistic echoes, oldest first) of the echo the
// server row ``row`` confirms, or -1. Matches on ``client_id`` when the
// backend echoed it; otherwise (older backends) the oldest pending echo
// from the same sender with identical text — but only for a row that is
// not already rendered (``isRendered(chatRowKey(row))``) and not older
// than the echo beyond ``skewSec`` of clock skew. Without those guards an
// older identical message already in history swallows a fresh send.
export function matchPendingEcho(pending, row, {isRendered = null, skewSec = 300} = {}) {
  if (!row || row._pending) return -1;
  if (row.client_id) {
    return pending.findIndex(p => p.client_id === row.client_id);
  }
  if (isRendered && isRendered(chatRowKey(row))) return -1;
  const at = atSeconds(row.at);
  return pending.findIndex(p => {
    if (p.from !== row.from) return false;
    if (String(p.text || "").trim() !== String(row.text || "").trim()) return false;
    const pat = atSeconds(p.at);
    return !at || !pat || at >= pat - skewSec;
  });
}

// ISO time → ms or NaN. "-0500" without a colon isn't in the format JavaScript promises to read.
export function parseIso(at) {
  return Date.parse(String(at || "").replace(/([+-]\d\d)(\d\d)$/, "$1:$2"));
}

function atSeconds(at) {
  if (typeof at === "number") return at;
  const n = parseIso(at);
  return isNaN(n) ? 0 : n / 1000;
}

// A turn in which she chose to say nothing is stored as "…".
export function isSilentText(text) {
  return /^\s*(?:…|\.\.\.)\s*$/.test(String(text || ""));
}

// Which rows are in the wrong place? ``shown``: what is on the screen now, top to bottom; ``order``:
// the server's list. → [[row, the row it belongs right before], …], to be done in this order.
export function orderMoves(shown, order) {
  const at = new Map(shown.map((x, i) => [x, i])), moves = [];
  let next = null, edge = Infinity;
  for (const x of [...order].reverse()) {
    if (!at.has(x)) continue;
    if (next !== null && at.get(x) > edge) moves.push([x, next]);
    else edge = at.get(x);
    next = x;
  }
  return moves;
}

// ``at`` of the earliest real (non working-group) message with a parsable
// timestamp, or null — the cursor for the next ``?before=`` fetch.
export function earliestAt(rows) {
  let best = null;
  let bestT = Infinity;
  for (const m of rows) {
    if (m.variant === "working-group") continue;
    const t = parseIso(m.at);
    if (!Number.isNaN(t) && t < bestT) { bestT = t; best = m.at; }
  }
  return best;
}

// True when the scroll container is within ``threshold`` px of its bottom.
export function isNearBottom(el, threshold = STICK_THRESHOLD_PX) {
  return el.scrollHeight - el.scrollTop - el.clientHeight <= threshold;
}

// Enter sends; Shift+Enter (newline) and IME composition fall through.
export function shouldSubmitOnKey(e) {
  if (e.key !== "Enter" || e.shiftKey) return false;
  if (e.isComposing || e.keyCode === 229) return false;
  return true;
}

// Image files carried by a ClipboardEvent's ``clipboardData``.
export function imageFilesFromClipboard(clipboardData) {
  const out = [];
  if (!clipboardData) return out;
  for (const item of Array.from(clipboardData.items || [])) {
    if (item.kind === "file" && String(item.type).startsWith("image/")) {
      const f = item.getAsFile();
      if (f) out.push(f);
    }
  }
  return out;
}

// Clipboard screenshots arrive as a generic "image.png"; give each a
// distinct name with an extension the server's MIME allowlist accepts.
export function attachmentName(file, index = 0, now = new Date()) {
  const type = String(file.type || "");
  const raw = String(file.name || "");
  const generic = !raw || /^image\.[a-z0-9]+$/i.test(raw);
  if (!generic) return raw;
  const ext = IMAGE_EXT[type] || (type.startsWith("image/") ? "png" : "bin");
  const stamp = now.toISOString().replace(/[-:]/g, "").replace(/\..*$/, "");
  return "pasted-" + stamp + (index ? "-" + index : "") + "." + ext;
}

// Returns an error string, or "" when ``file`` may be added to ``current``.
export function validateAttachment(file, currentCount) {
  if (currentCount >= MAX_FILES) return "At most " + MAX_FILES + " attachments.";
  if (file.size > MAX_PER_FILE) {
    return file.name + " is too big to send (" + formatBytes(file.size)
      + ") — it's over the " + formatBytes(MAX_PER_FILE) + " per-file limit.";
  }
  return "";
}

// base64 payload (no data: prefix) for the /api/chat ``files`` shape.
export function readAsBase64(file) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result).split(",", 2)[1] || "");
    r.onerror = () => reject(r.error || new Error("read failed"));
    r.readAsDataURL(file);
  });
}

// ── message actions: permalinks, reactions, replies (issue #668) ──────

export const QUICK_REACTS = ["👍", "👎", "❤️", "😂", "🤔"];
export const MORE_REACTS = ["🎉", "👀", "🙏", "🔥", "✅", "❌", "😮", "😢", "💯"];
export const HIGHLIGHT_MS = 1500;
export const REPLY_PREVIEW_CHARS = 80;
export const REPLY_QUOTE_CHARS = 300;

// DOM id / hash fragment for a message: ``msg-<at>``.
export function messageAnchorId(at) {
  return "msg-" + at;
}

// ``#msg-<at>`` → ``<at>`` (percent-decoded), or "" when not a message hash.
export function parseMessageHash(hash) {
  const m = /^#?msg-(.+)$/.exec(hash || "");
  if (!m) return "";
  try { return decodeURIComponent(m[1]); } catch (_) { return m[1]; }
}

export function permalinkFor(origin, at) {
  return origin + "/?p=chat#" + messageAnchorId(at);
}

// One-line plain-text preview for "In reply to: …" headers.
export function replyPreview(msg, limit = REPLY_PREVIEW_CHARS) {
  const text = String((msg && msg.text) || "").split(/\s+/).filter(Boolean).join(" ");
  if (!text) {
    return msg && ((msg.attachments && msg.attachments.length) || (msg.files && msg.files.length))
      ? "📎 attachment" : "";
  }
  return text.length > limit ? text.slice(0, limit - 1).trimEnd() + "…" : text;
}

// When Jason's client sends a reply, it both sets ``reply_to`` AND prepends
// the original message as ``> ``-prefixed lines in the body — so the bubble
// ends up double-rendering the quote next to our own "In reply to: …" header.
// Peel off that leading ``> `` block (plus the blank separator line) so the
// renderer can hide it behind a toggle and lead with the new content.
//
// Returns ``{quoted, rest}``: ``quoted`` is the raw leading quote block
// (``null`` when the body does not start with one), ``rest`` is the body
// with that block and its separator blank line removed. A line counts as
// quoted when it starts with ``> `` or is a bare ``>``.
export function stripLeadingQuoteBlock(text) {
  const src = String(text || "");
  const lines = src.split("\n");
  let i = 0;
  while (i < lines.length && (lines[i].startsWith("> ") || lines[i] === ">")) i++;
  if (i === 0) return {quoted: null, rest: src};
  const quoted = lines.slice(0, i).join("\n");
  let j = i;
  if (j < lines.length && lines[j].trim() === "") j++;
  return {quoted, rest: lines.slice(j).join("\n")};
}

// ``> ``-quoted text block (text only) that pre-fills the composer on Reply.
export function quoteForReply(msg, limit = REPLY_QUOTE_CHARS) {
  let text = String((msg && msg.text) || "").trim();
  if (!text) text = replyPreview(msg);
  if (text.length > limit) text = text.slice(0, limit - 1).trimEnd() + "…";
  return text.split("\n").map(l => ("> " + l).trimEnd()).join("\n") + "\n\n";
}

// ``{emoji: [{from, at}]}`` → ``[{emoji, count, mine}]`` in first-seen order.
export function summarizeReactions(reactions, me = "jason") {
  const out = [];
  for (const [emoji, users] of Object.entries(reactions || {})) {
    if (!Array.isArray(users) || !users.length) continue;
    out.push({emoji, count: users.length, mine: users.some(u => u && u.from === me)});
  }
  return out;
}

// Stable signature of a reactions map, for comparing local vs server state.
export function reactionsSignature(reactions) {
  return JSON.stringify(
    Object.keys(reactions || {}).sort()
      .map(e => [e, (reactions[e] || []).map(u => u.from).sort()])
      .filter(([, users]) => users.length),
  );
}

// Safe mini-markdown for chat bodies (issue #734): HTML-escapes first, then
// applies code spans, **bold**, "- " bullets and linkifies http(s) URLs,
// ``?p=`` paths and ``#NNN`` issue refs. Returns an HTML string.
export function chatTextToHtml(text, repo = "jcronq/alice") {
  const esc = s => s.replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
  const inline = seg => esc(seg)
    .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
    .replace(/https?:\/\/[^\s<]+[^\s<.,;:!?)\]]/g,
      u => '<a href="' + u + '" target="_blank" rel="noopener noreferrer">' + u + "</a>")
    .replace(/(^|[\s(])(\?p=[\w.\-]+)/g, '$1<a href="$2">$2</a>')
    .replace(/(^|[\s(])#(\d+)\b/g,
      (_, p, n) => p + '<a href="https://github.com/' + repo + "/issues/" + n +
        '" target="_blank" rel="noopener noreferrer">#' + n + "</a>");
  return String(text || "").replace(/^([-*]) /gm, "• ").split(/(`[^`\n]+`)/)
    .map(part => /^`[^`\n]+`$/.test(part)
      ? "<code>" + esc(part.slice(1, -1)) + "</code>" : inline(part))
    .join("");
}

// Bare, scheme-less web addresses in plain text ("console.cloud.google.com/
// apis/credentials") → [{start, end, text, href: "https://…"}]. Conservative:
// a dotted host ending in a common TLD, optional path; trailing punctuation
// isn't part of it; emails, "file.py", "e.g." and anything already carrying a
// scheme (marked autolinks those) are left alone.
const BARE_TLDS = "com|org|net|io|dev|app|ai|co|gov|edu|me|us|uk|de|ca|so|sh|ly|tv|gg|xyz|cloud|info|page|site|tech|to";
const BARE_URL_RE = new RegExp(
  String.raw`(^|[\s(\[<"'])((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:` + BARE_TLDS
  + String.raw`)(?::\d{2,5})?(?:/[^\s<>"']*)?)`, "gi");
export function bareUrlLinks(text) {
  const out = [];
  const t = String(text || "");
  BARE_URL_RE.lastIndex = 0;
  let m;
  while ((m = BARE_URL_RE.exec(t))) {
    let url = m[2];
    const start = m.index + m[1].length;
    const before = t.slice(Math.max(0, start - 3), start);
    if (/[@/:]$/.test(t.slice(0, start)) || /:\/\/$/.test(before)) continue;   // email / part of a URL
    url = url.replace(/[.,;:!?)\]}'"]+$/, "");
    if (!url.includes(".") || /^\d+(\.\d+)+$/.test(url)) continue;
    out.push({start, end: start + url.length, text: url, href: "https://" + url});
  }
  return out;
}

// ── message actions (rewind / edit / delete) ──────────────────────────

// Long-press tuning: hold this long without drifting further than
// LONG_PRESS_SLOP_PX to open the message menu on touch devices.
export const LONG_PRESS_MS = 500;
export const LONG_PRESS_SLOP_PX = 10;

// True when a press that started at ``start`` ({x, y}) has drifted far
// enough (scroll / swipe) that it's no longer a long-press.
export function longPressMoved(start, now, slop = LONG_PRESS_SLOP_PX) {
  if (!start || !now) return true;
  return Math.hypot((now.x || 0) - (start.x || 0), (now.y || 0) - (start.y || 0)) > slop;
}

// Rows the action menu may target: server-persisted chat bubbles only
// (no optimistic echoes, local error notes or working-group rows).
export function rowIsActionable(row) {
  if (!row || row.variant === "working-group" || row._pending || row._local) return false;
  return typeof row.at === "string" && row.at.length > 0;
}

// ── Copy (message menu) ──
// Plain text of a rendered bubble body, as the reader sees it: no markdown
// syntax, no HTML, no attachment / button chrome. Walks a DOM(-like) tree
// (nodeType / nodeName / childNodes / nodeValue / className) so it's
// testable under node with plain objects.
const COPY_SKIP_TAGS = new Set(["BUTTON", "IMG", "AUDIO", "VIDEO", "SVG", "SCRIPT", "STYLE",
                                "TEMPLATE", "INPUT", "TEXTAREA", "SELECT"]);
const COPY_SKIP_CLASS = /(^|\s)(attachment[\w-]*|bubble-attachments|att-[\w-]+|msg-actions-btn|reply-quote|ts)(\s|$)/;
// Blocks that read as paragraphs (a blank line around them) vs. plain line
// breaks (list items, table rows, divs).
const COPY_PARA_TAGS = new Set(["P", "PRE", "BLOCKQUOTE", "UL", "OL", "TABLE", "H1", "H2", "H3",
                                "H4", "H5", "H6", "HR", "FIGURE", "DL", "DETAILS", "SECTION"]);
const COPY_LINE_TAGS = new Set(["DIV", "LI", "TR", "THEAD", "TBODY", "DT", "DD", "SUMMARY"]);

export function copyTextOf(node) {
  const out = [];              // chunks: {t, pre}
  const last = () => out.length ? out[out.length - 1] : null;
  const atLineStart = () => { const l = last(); return !l || l.t.endsWith("\n"); };
  // Make sure the text so far ends with ``n`` line breaks (never stacks).
  const breakLines = (n) => {
    const l = last();
    if (!l) return;
    if (!l.pre) l.t = l.t.replace(/ +$/, "");   // collapsed-space noise before a break
    const have = (out.map(c => c.t).join("").match(/\n*$/) || [""])[0].length;
    if (have < n) out.push({t: "\n".repeat(n - have), pre: false});
  };
  const walk = (n, inPre) => {
    if (!n) return;
    if (n.nodeType === 3) {
      let v = String(n.nodeValue || "");
      if (!inPre) {
        v = v.replace(/[ \t\r\n\f]+/g, " ");
        if (atLineStart() || / $/.test((last() || {t: ""}).t)) v = v.replace(/^ /, "");
      }
      if (v) out.push({t: v, pre: inPre});
      return;
    }
    if (n.nodeType !== 1 && n.nodeType !== 11) return;
    const tag = String(n.nodeName || "").toUpperCase();
    const cls = typeof n.className === "string" ? n.className : "";
    if (n.nodeType === 1 && (COPY_SKIP_TAGS.has(tag) || COPY_SKIP_CLASS.test(cls))) return;
    if (tag === "BR") { out.push({t: "\n", pre: false}); return; }
    const brk = COPY_PARA_TAGS.has(tag) ? 2 : COPY_LINE_TAGS.has(tag) ? 1 : 0;
    if (brk) breakLines(brk);
    if ((tag === "TD" || tag === "TH") && !atLineStart()) {
      const l = last();
      if (l && !l.pre) l.t = l.t.replace(/ +$/, "");
      out.push({t: "\t", pre: true});
    }
    const pre = inPre || tag === "PRE";
    for (const c of Array.from(n.childNodes || [])) walk(c, pre);
    if (brk) breakLines(brk);
  };
  walk(node, false);
  return cleanCopyText(out.map(c => c.t).join(""));
}

// Whitespace tidy for copied text: nbsp → space, zero-width chars dropped,
// at most one blank line in a row, trimmed trailing spaces + ends (leading
// indentation inside a line is kept — it's code).
export function cleanCopyText(s) {
  return String(s || "")
    .replace(/\u00a0/g, " ")
    .replace(/[\u200b\u200c\u200d\u2060\ufeff]/g, "")
    .replace(/[ \t]+\n/g, "\n")
    .replace(/\n{3,}/g, "\n\n")
    .replace(/^\n+|\s+$/g, "");
}

// Synchronous clipboard fallback for non-secure contexts (the LAN http://
// status site has no navigator.clipboard): a hidden read-only textarea,
// selected and copied with execCommand inside the tap so iOS allows it.
export function legacyCopy(text, doc = (typeof document !== "undefined" ? document : null)) {
  if (!doc || !doc.body) return false;
  const ta = doc.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");          // no iOS keyboard
  ta.setAttribute("aria-hidden", "true");
  ta.style.cssText = "position:fixed;top:0;left:0;width:1px;height:1px;padding:0;border:0;"
    + "opacity:0;font-size:16px;";          // 16px: no iOS zoom-on-focus
  const active = doc.activeElement;
  doc.body.appendChild(ta);
  let ok = false;
  try {
    ta.focus({preventScroll: true});
    ta.select();
    ta.setSelectionRange(0, text.length);   // iOS ignores select()
    ok = !!doc.execCommand("copy");
  } catch { ok = false; }
  ta.remove();
  try { if (active && active.focus) active.focus({preventScroll: true}); } catch {}
  return ok;
}

// Copy ``text``; resolves true/false. The async Clipboard API in secure
// contexts; otherwise the synchronous textarea fallback runs right away
// (still inside the tap). A rejected API call also falls back.
export function copyToClipboard(text, win = (typeof window !== "undefined" ? window : null)) {
  const s = String(text || "");
  const nav = win && win.navigator;
  if (win && win.isSecureContext && nav && nav.clipboard && typeof nav.clipboard.writeText === "function") {
    try {
      return nav.clipboard.writeText(s).then(() => true, () => legacyCopy(s, win.document));
    } catch {}
  }
  return Promise.resolve(legacyCopy(s, win && win.document));
}

function plural(n, one, many) {
  return n + " " + (n === 1 ? one : many);
}

// Plain-English description of what a mutation will do, built from the
// server's dry-run ``preview`` (counts only). ``action``: rewind|edit|delete.
export function describeMutation(action, row, preview) {
  const plan = (preview && preview.plan) || {};
  const fromJason = row && (row.from === "jason" || row.from === "user");
  const dropped = Math.max(0, Number(preview && preview.display_rows_dropped) || 0);
  const others = Math.max(0, Number(plan.other_channel_turns_dropped) || 0);
  const parts = [];
  if (action === "rewind" && fromJason) {
    const later = Math.max(0, dropped - 1);
    parts.push((later ? "Drops " + plural(later, "later message", "later messages") + ", cuts"
      : "Cuts") + " Alice's memory back to just before this message, then sends it again.");
  } else if (action === "rewind") {
    parts.push(dropped
      ? "Drops " + plural(dropped, "later message", "later messages") + " from the chat and from Alice's memory."
      : "Nothing after this message yet — Alice's memory already ends here.");
  } else if (action === "edit" && fromJason) {
    const later = Math.max(0, dropped - 1);
    parts.push((later ? "Drops " + plural(later, "later message", "later messages") + " and sends"
      : "Sends") + " your edited message in place of this one.");
  } else if (action === "edit") {
    parts.push("Rewrites this message in the chat and in Alice's memory.");
  } else if (action === "delete") {
    parts.push("Removes this message from the chat and from Alice's memory.");
  }
  if (others) {
    parts.push("Also forgets " + plural(others, "turn", "turns")
      + " from other channels (Signal, tasks…) that happened after it.");
  }
  if (plan.target_turn == null && !plan.resend && action !== "rewind") {
    parts.push("(Alice never saw this message.)");
  }
  if (fromJason && (action === "rewind" || action === "edit")
      && Array.isArray(row.attachments) && row.attachments.length) {
    parts.push("Attachments aren't re-sent.");
  }
  return parts.join(" ");
}

// ── working indicator ──
// "4m 12s", "1h 3m", "9s" — elapsed time of a running Alice turn.
export function fmtElapsed(seconds) {
  const s = Math.max(0, Math.floor(Number(seconds) || 0));
  if (s < 60) return s + "s";
  const m = Math.floor(s / 60);
  if (m < 60) return m + "m " + (s % 60) + "s";
  return Math.floor(m / 60) + "h " + (m % 60) + "m";
}

// The "what Alice is doing" line (alice.activity events).
// Backends re-send it every 10 s, so silence means we no longer know.
export const ACTIVITY_STALE_MS = 25000;
export const ACTIVITY_DROP_MS = 3000;      // stream error: allow a quick reconnect
export const ACTIVITY_CHECKING_MS = 10000;

// Is the last event too old to show as current?
export function activityLost({now, at = 0, errAt = 0}) {
  return !at || now - at > ACTIVITY_STALE_MS || (errAt > 0 && now - errAt > ACTIVITY_DROP_MS);
}

// What the line shows, or null for no line. ``at``: when ``ev`` arrived;
// ``lostFor``: ms since it stopped being current (null = current); ``expected``:
// the host wants the line even before the first event. Times count from the
// server's own clock (``ev.now``), so a wrong device clock doesn't matter.
export function activityView(ev, {now, at = 0, lostFor = null, expected = false} = {}) {
  if (!ev && !expected) return null;
  if (!ev || lostFor != null) {
    const text = (lostFor || 0) < ACTIVITY_CHECKING_MS
      ? "Checking what Alice is doing…" : "Can't tell what Alice is doing right now";
    return {state: "unknown", text, time: "", jobs: []};
  }
  if (!ev.text) return null;
  const serverNow = Number(ev.now) + (now - at) / 1000;
  const time = (since) => {
    const s = Number(since);
    return since && Number.isFinite(s) && Number.isFinite(serverNow)
      ? fmtElapsed(Math.max(0, serverNow - s)) : "";
  };
  const state = ["working", "idle", "offline"].includes(ev.state) ? ev.state : "unknown";
  const jobs = (Array.isArray(ev.jobs) ? ev.jobs : [])
    .filter(j => j && j.text).map(j => ({text: String(j.text), time: time(j.since)}));
  const ago = time(ev.since);
  return {
    state, text: String(ev.text), jobs,
    time: ago && state === "offline" ? "last seen " + ago + " ago" : ago,
  };
}

// Label for the working bar. Metadata only: an activity word
// ("thinking"/"writing"), a tool *name*, or a tool's short progress
// line (``detail``, e.g. "waiting on ComfyUI · position 7") — never
// thinking text or tool output.
export function workingLabel({activity = "", step = "", detail = "", elapsed = null, lost = false} = {}) {
  let head;
  const d = String(detail || "").replace(/\s+/g, " ").trim().slice(0, 120);
  if (lost) head = "Connection to Alice lost — reconnecting…";
  else if (d && /^(waiting|running|queued)\b/i.test(d)) head = "Alice is " + d;
  else if (d) head = "Alice is working… (" + (step ? String(step).slice(0, 64) + " · " : "") + d + ")";
  else if (step) head = "Alice is working… (" + String(step).slice(0, 64) + ")";
  else if (activity === "thinking") head = "Alice is thinking…";
  else if (activity === "writing") head = "Alice is writing…";
  else head = "Alice is working…";
  return elapsed == null ? head : head + " · " + fmtElapsed(elapsed);
}


// ── thinking + tool-call trace block ─────────────────────────────────
// One collapsible block per turn (``variant: "trace"`` rows and live
// ``chat.trace`` steps). Steps: {id, kind: "thinking"|"tool", state,
// started?, ended?, text? | name?, input?, result?}.

export const TRACE_OPEN_KEY = "alice-chat:trace-open";
export const TRACE_OPEN_MAX = 100;

export function traceKey(turnId) {
  return "tr:" + String(turnId == null ? "" : turnId);
}

// Upsert ``step`` by id, keeping first-seen order. Returns a new array.
// Steps a trace block keeps — the NEWEST ones, matching the daemon's and
// console's sliding window (keeping the first N froze long turns).
export const TRACE_MAX_STEPS = 200;

export function mergeTraceStep(steps, step, max = TRACE_MAX_STEPS) {
  const out = Array.isArray(steps) ? steps.slice() : [];
  if (!step || step.id == null) return out;
  const i = out.findIndex(s => s && s.id === step.id);
  if (i === -1) out.push({...step});
  else out[i] = {...out[i], ...step};
  if (max > 0 && out.length > max) out.splice(0, out.length - max);
  return out;
}

function _num(v) { return typeof v === "number" && Number.isFinite(v) ? v : null; }

// Seconds the trace spans: stored ``duration_s`` once finished, else
// first step start → last step end (or ``nowSec`` while live).
export function traceDurationSec(row, {nowSec = Date.now() / 1000, live = false} = {}) {
  if (!live && _num(row && row.duration_s) !== null) return row.duration_s;
  const steps = (row && Array.isArray(row.steps)) ? row.steps : [];
  const starts = steps.map(s => _num(s.started)).filter(v => v !== null);
  if (!starts.length) return null;
  let end;
  if (live) end = nowSec;
  else {
    const ends = steps.map(s => _num(s.ended) ?? _num(s.started)).filter(v => v !== null);
    end = Math.max(...ends);
  }
  return Math.max(0, end - Math.min(...starts));
}

export function formatTraceDuration(sec) {
  if (sec == null || !Number.isFinite(sec)) return "";
  if (sec < 1) return "<1s";
  const s = Math.round(sec);
  if (s < 60) return s + "s";
  const m = Math.floor(s / 60);
  if (m < 60) return m + "m " + String(s % 60).padStart(2, "0") + "s";
  return Math.floor(m / 60) + "h " + String(m % 60).padStart(2, "0") + "m";
}

// "Thinking · 3 steps · 42s" (live: "Thinking… · 3 steps · 12s").
export function traceSummary(row, {nowSec = Date.now() / 1000, live = false} = {}) {
  const steps = (row && Array.isArray(row.steps)) ? row.steps : [];
  const n = steps.length;
  const parts = [live ? "Thinking…" : "Thinking", n + (n === 1 ? " step" : " steps")];
  const d = formatTraceDuration(traceDurationSec(row, {nowSec, live}));
  if (d) parts.push(d);
  return parts.join(" · ");
}

// Head line of one step: {title, meta} — meta = duration + state mark.
export function traceStepMeta(step, {nowSec = Date.now() / 1000} = {}) {
  const st = String(step && step.state || "done");
  const t0 = _num(step && step.started);
  const t1 = _num(step && step.ended) ?? (st === "running" ? nowSec : null);
  const d = t0 !== null && t1 !== null ? formatTraceDuration(Math.max(0, t1 - t0)) : "";
  const mark = {running: "…", done: "✓", error: "✗ error", interrupted: "⨯ interrupted"}[st] || "";
  const title = step && step.kind === "tool" ? String(step.name || "tool") : "Thinking";
  return {title, meta: [d, mark].filter(Boolean).join(" ")};
}

// Expanded-block memory (turn ids), persisted across reloads.
export function loadOpenTraces(storage) {
  try {
    const raw = storage && storage.getItem(TRACE_OPEN_KEY);
    const arr = raw ? JSON.parse(raw) : [];
    return new Set(Array.isArray(arr) ? arr.map(String) : []);
  } catch { return new Set(); }
}

export function saveOpenTraces(storage, set) {
  try {
    const arr = Array.from(set || []).slice(-TRACE_OPEN_MAX);
    if (storage) storage.setItem(TRACE_OPEN_KEY, JSON.stringify(arr));
    return arr;
  } catch { return []; }
}

// ─── voice mode (push-to-talk + spoken replies) ──────────────────────

// Press shorter than this = tap (latch: keep recording until the next
// tap); longer = hold (release sends).
export const PTT_HOLD_MS = 350;
export const PTT_MAX_MS = 120000;       // hard stop on a forgotten latch
export const PTT_MIN_MS = 400;          // shorter clips are accidental
export const SPEAK_PREF_KEY = "alice-chat-speak";

export function pttReleaseAction(heldMs, {holdMs = PTT_HOLD_MS} = {}) {
  return Number(heldMs) >= holdMs ? "send" : "latch";
}

// Mic capture is raw PCM (Web Audio), not MediaRecorder: the stream stays
// warm between presses and a short ring buffer of audio from *before* the
// press is kept, so a word said as the finger lands ("he-llo") is not lost.
// The clip goes up as a 16 kHz mono 16-bit WAV — same bytes on every
// browser, no iOS mp4/aac decode path.
export const PTT_PREROLL_MS = 500;      // audio kept from before the press
export const MIC_WARM_MS = 120000;      // idle mic is released after this
export const STT_UPLOAD_RATE = 16000;
export const MIC_TAIL_MS = 200;        // keep capturing after release

// Keep only the newest ``maxSamples`` worth of Float32Array chunks.
export function trimPreroll(chunks, maxSamples) {
  let total = 0;
  let i = chunks.length;
  while (i > 0 && total < maxSamples) total += chunks[--i].length;
  const kept = chunks.slice(i);
  if (total > maxSamples && kept.length) kept[0] = kept[0].subarray(total - maxSamples);
  return kept;
}

export function concatF32(chunks) {
  const n = chunks.reduce((a, c) => a + c.length, 0);
  const out = new Float32Array(n);
  let o = 0;
  for (const c of chunks) { out.set(c, o); o += c.length; }
  return out;
}

// Box-filter + linear-index resample (speech band only; fine for STT).
export function resampleTo(x, inRate, outRate = STT_UPLOAD_RATE) {
  if (!inRate || inRate === outRate) return Float32Array.from(x);
  const ratio = inRate / outRate;
  const w = Math.max(1, Math.round(ratio));
  const n = Math.floor(x.length / ratio);
  const out = new Float32Array(n);
  for (let i = 0; i < n; i++) {
    const c = Math.floor(i * ratio);
    let s = 0, k = 0;
    for (let j = c; j < c + w && j < x.length; j++) { s += x[j]; k++; }
    out[i] = k ? s / k : 0;
  }
  return out;
}

// Float32 [-1, 1] → little-endian int16 bytes (what goes over a socket).
export function pcm16(x) {
  const out = new Int16Array(x.length);
  for (let i = 0; i < x.length; i++) {
    const v = Math.max(-1, Math.min(1, x[i]));
    out[i] = v < 0 ? v * 32768 : v * 32767;
  }
  return out.buffer;
}

export function encodeWav16(x, rate) {
  const buf = new ArrayBuffer(44 + x.length * 2);
  const v = new DataView(buf);
  const str = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
  str(0, "RIFF"); v.setUint32(4, 36 + x.length * 2, true); str(8, "WAVE");
  str(12, "fmt "); v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
  v.setUint32(24, rate, true); v.setUint32(28, rate * 2, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true);
  str(36, "data"); v.setUint32(40, x.length * 2, true);
  for (let i = 0; i < x.length; i++) {
    const s = Math.max(-1, Math.min(1, x[i]));
    v.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
  }
  return new Uint8Array(buf);
}

// A freshly opened mic delivers exact zeros until the hardware is live
// (iOS especially). Any non-zero sample = real audio is flowing.
export function hasSignal(chunk) {
  for (let i = 0; i < chunk.length; i++) if (chunk[i] !== 0) return true;
  return false;
}

// Why the mic can't start, or "" when it can.
export function micUnavailableReason({secure, hasGetUserMedia, hasAudioContext}) {
  if (!secure) return "Voice needs a secure (https) page. Open the console over https.";
  if (!hasGetUserMedia || !hasAudioContext) return "This browser can't record audio.";
  return "";
}

// Speak an Alice reply? Only in conversation mode: speaker on, and the
// last thing this tab sent was a voice message. Typing ends it. Rows
// older than when that voice message went out (history, reloads) never
// speak; ``slackSec`` absorbs server/browser clock skew.
// ``elsewhereAt``: when he last spoke to her somewhere else (the phone app), 0 if he has
// written or spoken here since. Then she is talking to him there. The same answer out of a page
// that is open as well is said twice, and on an iPhone it takes the microphone away from the app.
export const ELSEWHERE_SEC = 600;
export function shouldSpeakRow(row, {speakOn, voiceSentAt, spoken, slackSec = 10, elsewhereAt = 0} = {}) {
  if (!speakOn || !voiceSentAt || !row || row.from !== "alice" || row.private) return false;
  if (!String(row.text || "").trim()) return false;
  const at = typeof row.at === "number" ? row.at : parseIso(row.at) / 1000;
  if (elsewhereAt && !(at > elsewhereAt + ELSEWHERE_SEC)) return false;
  if (Number.isFinite(at) && at < voiceSentAt - slackSec) return false;
  if (spoken && spoken.has(spokenKey(row))) return false;
  return true;
}
export function spokenKey(row) {
  return String(row && row.id || "") || `${row && row.at}|${row && row.text}`;
}

// ─── conversation mode (hands-free: VAD → STT → send → TTS → listen) ──
//
// Client-side voice activity detection is energy-based with an adaptive
// noise floor (no ONNX/WASM: the console's CSP is ``script-src 'self'``
// without 'wasm-unsafe-eval', and a ~10 MB onnxruntime download over the
// tunnel on a phone buys little — the server-side STT already drops
// silence and letter-free output, and transcriptVerdict() below gates the
// rest).
export const CONV_END_SILENCE_MS = 800;   // trailing silence that ends a turn
export const CONV_PREROLL_MS = 500;       // audio kept from before speech onset
export const CONV_TRAIL_KEEP_MS = 300;    // trailing silence kept in the clip
export const CONV_MIN_SPEECH_MS = 300;    // voiced time below this = noise, dropped
export const CONV_MAX_UTTER_MS = 30000;   // force-end a run-on utterance (backstop; the turn machine joins the next clip)
export const CONV_IDLE_MS = 8 * 3600000;  // no speech for this long → exit, unless the server says otherwise
export const VAD_ONSET_MS = 120;          // voiced run needed to start an utterance
export const VAD_ONSET_PLAYING_MS = 300;  // …while Alice is talking (barge-in: sustained speech only)
// …of which that much within this span: between syllables a voice drops under the bar for a
// frame or two. Asked for without a gap, half of the owner's own sentences never opened it
// (133 real clips, 2026-12-30: at a peak of -32 dBFS 57% within 1.5 s, this way 87%; at -44,
// where an echo would be, none either way). Shorter than the pre-roll, so no word is lost.
export const VAD_ONSET_SPAN_MS = 480;
export const VAD_MARGIN_DB = 10;          // over the noise floor = voiced
export const VAD_MARGIN_PLAYING_DB = 16;  // raised while Alice is talking
export const VAD_HANGOVER_DB = 4;         // easier to stay voiced once in speech
export const VAD_MIN_DB = -55;            // absolute floor for "voiced"
export const VAD_MIN_PLAYING_DB = -42;
// Tentative barge-in (turn-machine): her volume while his onset is checked,
// and how his clips are cut meanwhile so the deciding transcript is quick.
export const CONV_DUCK_VOLUME = 0.3;
export const CONV_TENTATIVE_CUT_MS = 1500;
export const CONV_TENTATIVE_END_SILENCE_MS = 500;

export function frameDb(chunk) {
  let s = 0;
  for (let i = 0; i < chunk.length; i++) s += chunk[i] * chunk[i];
  const rms = chunk.length ? Math.sqrt(s / chunk.length) : 0;
  return 20 * Math.log10(rms + 1e-9);
}

// After Alice's playback ends: the mic (iOS) stays closed, and the VAD keeps
// its raised "she's talking" bar, this much longer, so the tail of her last
// word can't become (part of) Jason's next message.
export const CONV_REOPEN_GRACE_MS = 300;

// Adaptive end of turn: total silence to wait, from his last word, when the
// transcript at the normal 800 ms mark sounds unfinished (see awaitsMore).
export const CONV_CONTINUE_SILENCE_MS = 1800;
// …and when it sounds finished. 800 ms is only the probe (STT runs in it);
// the message goes out after this much total silence, and speech that
// resumes before then joins it: hands-free, his mid-thought pauses ran
// 0.4–1.3 s (clip log, 2026-12-20) and each became its own message.
export const CONV_MERGE_SILENCE_MS = 1500;
// Merges per message (each re-transcribes the joined clip).
export const CONV_MAX_MERGES = 5;

// Words a thought doesn't end on: fillers, conjunctions, articles,
// prepositions, modals, subject pronouns.
const CONTINUES = new Set(("uh um umm uhm er erm ah and so but then or because cause like if " +
  "the a an to of with for from in on at could can would should will we i my you your our " +
  "also that which when while just maybe is are was").split(" "));

const FILLERS_MID = new Set(["uh", "um", "umm", "uhm", "er", "erm"]);

// True when a transcript trails off: its last word is one of CONTINUES, or it
// has no sentence-final punctuation (Parakeet punctuates finished sentences).
// Checked on Parakeet output of Kokoro cut-off vs complete phrases in
// scripts/voice_noise_eval.py.
export function awaitsMore(text) {
  const t = String(text || "").trim();
  if (!t) return false;
  const words = t.toLowerCase().replace(/[^a-z' ]+/g, " ").trim().split(/\s+/);
  const last = (words[words.length - 1] || "").replace(/'/g, "");
  if (CONTINUES.has(last)) return true;
  // "Yeah, uh another idea." — a filler in a short phrase means he's still
  // finding the words, even when Parakeet closes it with a period.
  if (words.length <= 6 && words.some((w) => FILLERS_MID.has(w))) return true;
  return !/[.?!]["')\]]*$/.test(t);
}

// Spectral flatness of a frame, 80–4000 Hz: geometric / arithmetic mean of
// the power spectrum. Voiced speech is harmonic (energy in a few peaks) →
// near 0; broadband clatter, hiss, rustle, a thump's splatter → much higher.
// Calibrated on the console's real clip log (2026-12-20, Jason's phone, 64
// clips): every clip with words scored ≤ 0.03 (energy-weighted over its
// loud frames); 5 of the 8 "no words" clips scored 0.095–0.23 (the other 3
// were voiced — those are left to the transcript gate in turn-machine).
// A 300–3400 Hz band-share check was tried too and rejected: his voice on
// the phone mic is mostly below 300 Hz, so it lost 14 real utterances and
// separated nothing.
export const VAD_FLAT_LO_HZ = 80;
export const VAD_FLAT_HI_HZ = 4000;
export const VAD_FLAT_MAX = 0.06;         // onset run must be at most this flat
export const VAD_FLAT_TAU_MS = 250;       // onset flatness = energy-weighted EMA over this
// The floor keeps rising under a sound that never stops (the TV comes on,
// the dishwasher starts), even while it reads as loud, so it can't hold the
// VAD in "speech" forever. Speech has gaps between syllables that pull the
// floor straight back down (it falls fast); steady noise has none.
export const VAD_FLOOR_RISE_DB_S = 6;

const _fftCache = new Map();
function fftTables(n) {
  let t = _fftCache.get(n);
  if (!t) {
    const win = new Float64Array(n), cos = new Float64Array(n / 2), sin = new Float64Array(n / 2);
    for (let i = 0; i < n; i++) win[i] = 0.5 - 0.5 * Math.cos(2 * Math.PI * i / (n - 1));
    for (let i = 0; i < n / 2; i++) { cos[i] = Math.cos(2 * Math.PI * i / n); sin[i] = -Math.sin(2 * Math.PI * i / n); }
    t = {win, cos, sin};
    _fftCache.set(n, t);
  }
  return t;
}

// → flatness in [0, 1] (0 = pure tone, 1 = white noise); -1 when the frame
// is too short or silent to say.
export function frameFlatness(chunk, rate) {
  let n = 1;
  while (n * 2 <= chunk.length && n < 4096) n *= 2;
  if (n < 256 || !(rate > 0)) return -1;
  const {win, cos, sin} = fftTables(n);
  const re = new Float64Array(n), im = new Float64Array(n);
  for (let i = 0, j = 0; i < n; i++) {             // windowed, bit-reversed copy
    re[j] = chunk[i] * win[i];
    let m = n >> 1;
    while (m >= 1 && (j & m)) { j ^= m; m >>= 1; }
    j |= m;
  }
  for (let size = 2; size <= n; size *= 2) {       // iterative radix-2
    const half = size / 2, step = n / size;
    for (let s = 0; s < n; s += size) {
      for (let k = 0; k < half; k++) {
        const wr = cos[k * step], wi = sin[k * step];
        const a = s + k, b = a + half;
        const tr = re[b] * wr - im[b] * wi, ti = re[b] * wi + im[b] * wr;
        re[b] = re[a] - tr; im[b] = im[a] - ti;
        re[a] += tr; im[a] += ti;
      }
    }
  }
  const lo = Math.max(1, Math.ceil(VAD_FLAT_LO_HZ * n / rate));
  const hi = Math.min(n / 2, Math.floor(VAD_FLAT_HI_HZ * n / rate));
  let logSum = 0, sum = 0, cnt = 0;
  for (let k = lo; k <= hi; k++) {
    const p = re[k] * re[k] + im[k] * im[k] + 1e-12;
    logSum += Math.log(p); sum += p; cnt++;
  }
  if (!cnt || sum < 1e-9 * cnt) return -1;
  return Math.exp(logSum / cnt) / (sum / cnt);
}

// Noise floor = a low percentile of the recent background, not a minimum
// tracker: real room tone (and what the browser's noise suppressor leaves
// of it) jumps 5–15 dB frame to frame, and a floor that hugs the troughs
// put ordinary room sound "over the floor", so an utterance never ended
// (Jason's room, 2026-12-20: clips ran 9–12 s past his last word).
export const VAD_FLOOR_WIN_MS = 4000;     // background history window
export const VAD_FLOOR_PCT = 0.2;         // floor = this percentile of it
export const VAD_NOISE_PCT = 0.9;         // the room's own loud end…
export const VAD_NOISE_PAD_DB = 3;        // …voiced must clear it by this much
export const VAD_NOISE_SPAN_MAX_DB = 12;  // …counted at most this far over the floor
// End of an utterance is judged against his own voice, too: once he's
// spoken, sound this far under his speech level is not him (a baby
// breathing on his shoulder, a fridge, the room) and counts as silence.
export const VAD_END_DROP_DB = 20;
export const VAD_PEAK_DECAY_DB_S = 1.5;   // speech reference sags this fast in a pause
// …and a sound right after he stops (a reopen that would join the message)
// must come within this much of his voice to count as him again (stricter
// than VAD_END_DROP_DB, so a sound between the two can't flap end/start);
// the bar relaxes back to the room's at VAD_PEAK_DECAY_DB_S.
export const VAD_REOPEN_DROP_DB = 16;
// In speech, a frame whose spectrum is noise-flat (breath, hiss, rustle) is
// not voice, however loud. Per-frame and looser than the onset gate: his
// consonants are flat too, but they are short and VAD_RESUME_MS bridges them.
export const VAD_FLAT_FRAME_MAX = 0.12;
// In a pause, a voiced blip shorter than this doesn't restart the silence
// clock (a click, one breath frame); real speech resuming is a syllable.
export const VAD_RESUME_MS = 120;

export function vadInit() {
  return {floor: null, noise: null, hist: [], lift: 0, ref: null,
          inSpeech: false, onsetMs: 0, speechMs: 0, silenceMs: 0, totalMs: 0,
          runMs: 0, onE: 0, onF: 0, pend: []};
}

function pctOf(sorted, p) {
  return sorted[Math.min(sorted.length - 1, Math.floor(p * (sorted.length - 1) + 0.5))];
}

// One frame of the VAD. Returns ``{st, event}``; event is "start" (speech
// began — includes the onset run), "end" (``endSilenceMs`` of silence after
// speech, or ``maxMs``) or null. ``playing``: Alice's TTS is audible, so the
// bar is higher (echo the canceller missed must not barge in on her).
// ``flat``: the frame's spectral flatness (frameFlatness). When given, the
// onset run must be speech-shaped (energy-weighted flatness ≤ VAD_FLAT_MAX),
// so clatter / hiss that is merely loud doesn't start an utterance, and in
// speech a noise-flat frame counts as silence.
export function vadStep(prev, db, frameMs, {playing = false, flat = null,
    endSilenceMs = CONV_END_SILENCE_MS, maxMs = CONV_MAX_UTTER_MS} = {}) {
  const st = {...prev};
  if (!Number.isFinite(db)) db = -120;
  const hist = prev.hist || [];
  const sorted = hist.length ? [...hist].sort((a, b) => a - b) : null;
  const base = sorted ? pctOf(sorted, VAD_FLOOR_PCT) : Math.max(db, -90);
  const noise = sorted ? pctOf(sorted, VAD_NOISE_PCT) : base;
  // ``lift``: a sound that never stops (the TV comes on) rides the floor up
  // at VAD_FLOOR_RISE_DB_S even while it reads as voiced, so it can't hold
  // "speech" forever; speech has gaps that pull it straight back down.
  let lift = Math.min(prev.lift || 0, Math.max(0, db - base));
  const floor = base + lift;
  st.floor = floor; st.noise = noise;
  const margin = playing ? VAD_MARGIN_PLAYING_DB : VAD_MARGIN_DB;
  const minDb = playing ? VAD_MIN_PLAYING_DB : VAD_MIN_DB;
  const roomThr = Math.max(floor + margin, Math.min(noise, base + VAD_NOISE_SPAN_MAX_DB) + VAD_NOISE_PAD_DB, minDb);
  let thr = roomThr;
  // His voice as reference: decays in a pause; set by his speech.
  let ref = prev.ref == null ? null : prev.ref - VAD_PEAK_DECAY_DB_S * frameMs / 1000;
  if (ref != null && ref < floor + margin) ref = null;
  if (st.inSpeech) thr = Math.max(thr - VAD_HANGOVER_DB, ref == null ? -Infinity : ref - VAD_END_DROP_DB);
  else if (ref != null) thr = Math.max(thr, ref - VAD_REOPEN_DROP_DB);
  const loud = db > thr;
  const noisy = st.inSpeech && flat != null && flat > VAD_FLAT_FRAME_MAX;
  const voiced = loud && !noisy;
  if (db < floor) lift = Math.max(0, lift - (floor - db) * 0.3);
  else if (voiced) lift = Math.min(Math.max(0, db - base), lift + VAD_FLOOR_RISE_DB_S * frameMs / 1000);
  st.lift = lift;
  // Background history: frames that are not part of an utterance. An onset
  // run's frames wait in ``pend``: a blip shorter than an onset joins the
  // history (the room fluctuating); a longer run that was gated (a clatter,
  // a wordless sound) is an event and is dropped, as are his first words.
  // In speech, only frames quiet by the room's own standard join.
  const cap = Math.max(8, Math.round(VAD_FLOOR_WIN_MS / Math.max(1, frameMs)));
  const push = (xs) => { const h = [...hist, ...xs]; st.hist = h.length > cap ? h.slice(h.length - cap) : h; };
  if (st.inSpeech) { if (db <= roomThr) push([db]); }
  else if (voiced) st.pend = [...(prev.pend || []), db];
  else {
    const pend = prev.pend || [];
    push(pend.length * frameMs < VAD_ONSET_MS ? [...pend, db] : [db]);
    st.pend = [];
  }
  let event = null;
  if (!st.inSpeech) {
    if (playing) {
      const run = [...(prev.onsetMs > 0 && prev.run || []), voiced].slice(-Math.max(1, Math.floor(VAD_ONSET_SPAN_MS / frameMs)));
      while (run.length && !run[0]) run.shift();
      st.run = run;
      st.onsetMs = run.filter(Boolean).length * frameMs;
    } else { st.run = null; st.onsetMs = voiced ? st.onsetMs + frameMs : 0; }
    // Shape of the onset run so far: energy-weighted flatness, decaying
    // over VAD_FLAT_TAU_MS (a door slam just before he speaks fades out).
    if (!st.onsetMs) { st.onE = 0; st.onF = 0; st.onPk = -Infinity; }
    else if (voiced) {
      st.onPk = Math.max(st.onPk == null ? -Infinity : st.onPk, db);
      if (flat != null && flat >= 0) {
        const d = Math.exp(-frameMs / VAD_FLAT_TAU_MS), e = Math.pow(10, db / 10);
        st.onE = (st.onE || 0) * d + e;
        st.onF = (st.onF || 0) * d + e * flat;
      }
    }
    const shaped = !(st.onE > 0) || st.onF / st.onE <= VAD_FLAT_MAX;
    if (shaped && voiced && st.onsetMs >= (playing ? VAD_ONSET_PLAYING_MS : VAD_ONSET_MS)) {
      st.inSpeech = true;
      st.speechMs = st.run ? st.run.length * frameMs : st.onsetMs;    // since it began
      st.totalMs = st.speechMs;
      st.silenceMs = 0;
      st.runMs = st.onsetMs;
      st.run = null;
      st.onsetMs = 0;
      st.onE = 0; st.onF = 0;
      ref = Math.max(ref == null ? -Infinity : ref, st.onPk);
      st.onPk = -Infinity;
      st.pend = [];
      event = "start";
    }
  } else {
    st.totalMs += frameMs;
    st.runMs = voiced ? (st.runMs || 0) + frameMs : 0;
    if (voiced) {
      st.speechMs += frameMs;
      ref = Math.max(ref == null ? -Infinity : ref, db);
      // A pause ends only on a sustained voiced run: blips keep it going.
      if (!st.silenceMs || st.runMs >= VAD_RESUME_MS) st.silenceMs = 0;
      else st.silenceMs += frameMs;
    } else st.silenceMs += frameMs;
    // Never on a voiced frame: a run in progress may be him resuming.
    if ((st.silenceMs >= endSilenceMs && !voiced) || st.totalMs >= maxMs) {
      st.inSpeech = false;
      event = "end";
    }
  }
  st.ref = ref;
  return {st, event};
}

// What to do with a conversation-mode (or push-to-talk) transcript:
//   "send" — normal message
//   "hold" — put it in the composer, unsent ("All in. All in." from a
//            clipped "hello" once read as approval; a misheard short
//            reply must not approve anything on its own)
//   "drop" — noise / filler, nothing to show
const FILLER = new Set(["uh", "um", "umm", "uhm", "hm", "hmm", "mm", "mhm", "ah", "eh", "er", "oh", "huh"]);
// Speaker-ID verdict on a voice row (``row.speaker``, set server-side) →
// the chip next to the time. None (ID off / old rows) → plain "voice".
// ``phone``: whose phone it was said on, on a call. Nobody checked the voice
// there unless it says so, and the bubble must not pass for its owner's words.
export function speakerLabel(speaker, phone = "") {
  const s = String(speaker || "").trim().toLowerCase();
  if (phone && (!s || s === "short")) return {text: `somebody on ${phone}'s phone`, kind: "unknown"};
  if (!s) return {text: "voice", kind: ""};
  if (s === "unknown") return {text: "unrecognized voice", kind: "unknown"};
  if (s === "short") return {text: "voice (too short to identify)", kind: "short"};
  // A clip the server split into "Name: …" lines (diarization).
  if (s === "multiple") return {text: "several voices (voice)", kind: "multiple"};
  if (s.startsWith("probably:")) {
    const n = s.slice(9);
    return {text: "low confidence: " + n.charAt(0).toUpperCase() + n.slice(1) + " (voice)", kind: "probable"};
  }
  if (s.startsWith("unconfirmed:")) {
    const n = s.slice(12);
    return {text: n.charAt(0).toUpperCase() + n.slice(1) + " (unconfirmed voice)", kind: "unconfirmed"};
  }
  return {text: s.charAt(0).toUpperCase() + s.slice(1) + " (voice)", kind: "known"};
}

// Conversation mode only: hold an utterance for a tap when speaker ID is
// on (the server returned a verdict) and the voice isn't an enrolled one.
// Push-to-talk never asks this: it always sends.
// What Alice says, out loud, to a voice she doesn't know (conversation mode).
export const ASK_WHO_TEXT = "Hi, I don't think we've met. Who's this?";
// How long after asking the next utterance from that voice counts as the answer.
export const ASK_WHO_WINDOW_MS = 20000;

export function convNeedsTap(speaker) {
  if (!speaker || typeof speaker !== "object") return false;
  const s = String(speaker.speaker || "");
  // Several voices: send when every one is enrolled, else ask.
  if (s === "multiple") return !speaker.all_known;
  return s === "unknown" || s === "short" || s.startsWith("probably:");
}

export function transcriptVerdict(text, {speechMs = null} = {}) {
  const t = String(text || "").trim();
  const words = (t.toLowerCase().match(/[a-z0-9']+/g) || []);
  const letters = (t.match(/[A-Za-z]/g) || []).length;
  if (!words.length || letters < 2) return {action: "drop", reason: "no words"};
  if (words.every(w => FILLER.has(w))) return {action: "drop", reason: "filler"};
  const uniq = new Set(words);
  if (words.length >= 2 && words.length <= 8 && uniq.size * 2 <= words.length) {
    return {action: "hold", reason: "repeated words"};
  }
  if (words.length <= 2 && speechMs !== null && speechMs < 500) {
    return {action: "hold", reason: "very short"};
  }
  return {action: "send", reason: ""};
}

// Sentence-level chunks of a (possibly still streaming) reply, for TTS.
// ``from`` = chars of ``text`` already handed out; returns the complete
// chunks after it and the new offset. While ``final`` is false a trailing
// unfinished sentence (and anything from an unclosed ``` fence on) is
// held back. The first chunk of a reply is one sentence (low latency);
// later chunks group sentences up to ~``maxChars``.
// Markdown → what's read aloud (mirrors backend/voice.py speech_text, so
// sentence chunks are cut on the clean text): closed code blocks become
// "(code omitted)", link text is kept, bare URLs become "(link)", inline
// code loses its backticks, list bullets and formatting marks go. Every
// rule only touches text at/after its own match, so offsets into a
// streaming draft stay stable as it grows.
// WebKit's Audio Session API (iOS Safari): "playback" sends output to the
// loudspeaker but makes getUserMedia fail with "AudioSession category is not
// compatible with audio capture", and it sticks for the whole page (a reload
// doesn't reset it). So every capture sets "play-and-record" first, through
// this one helper, and "playback" is only set once the mic is released.
// Returns the session type now in force (null where there's no API).
export function setAudioSession(type, nav = globalThis.navigator) {
  try {
    const s = nav && nav.audioSession;
    if (!s) return null;
    if (s.type !== type) s.type = type;
    return s.type;
  } catch {
    return null;
  }
}

// The message menu's read-aloud item. Never empty.
export function readAloudLabel(playing) {
  return playing ? "■ Stop reading" : "🔊 Read aloud";
}

export function ttsSource(text) {
  let t = stripFiresideDirectives(text).replace(/```[\s\S]*?```/g, "\n(code omitted)\n");
  const open = t.indexOf("```");          // unclosed fence: nothing from it on
  if (open !== -1) t = t.slice(0, open);
  return t
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/https?:\/\/[^\s)]*[^\s).,!?;:'"]/g, "(link)")
    .replace(/`([^`\n]*)`/g, "$1")
    .replace(/^[ \t]*(?:[-+•]|\d+[.)])[ \t]+/gm, "")
    .replace(/^[ \t]*#{1,6}[ \t]+/gm, "")
    .replace(/[*_~|]+/g, "")
    .replace(/^[ \t]*>[ \t]?/gm, "");
}
export function commonPrefixLen(a, b) {
  const n = Math.min(a.length, b.length);
  let i = 0;
  while (i < n && a.charCodeAt(i) === b.charCodeAt(i)) i++;
  return i;
}
const SENT_END = /([.!?…]+["')\]]*|\n+)(\s+|$)/g;
// The first sentence decides how long he waits: a long one is begun with a part.
const FIRST_PIECE = 70;
const CLAUSE_END = /^[^]{25,}?[,;:]\s(?=[^]{15})/;
// Sentence-sized pieces of ``rest`` → {pieces, to, used} (``to``: where each ends, ``used`` = chars consumed).
function chunkSentences(rest, {final, first, maxChars, minFirst}) {
  const ends = [];
  SENT_END.lastIndex = 0;
  let m;
  while ((m = SENT_END.exec(rest))) {
    // "It is 3." may go on "5 degrees", and "sam@example." is half an address.
    if (!final && SENT_END.lastIndex === rest.length && /(?:\d|[@/]\S*|www\S*)\.$/.test(rest)) break;
    ends.push(m.index + m[0].length);
    if (m[0].length === 0) SENT_END.lastIndex++;
  }
  if (final && (!ends.length || ends[ends.length - 1] < rest.length)) ends.push(rest.length);
  const pieces = [], to = [];
  let start = 0, isFirst = first;
  const clause = first && (ends.length ? ends[0] : rest.length) > FIRST_PIECE && CLAUSE_END.exec(rest);
  if (clause && clause[0].length < (ends[0] ?? Infinity)) {
    pieces.push(clause[0].trim());
    start = clause[0].length;
    to.push(start);
    isFirst = false;
    if (!ends.length) return {pieces, to, used: start};
  }
  for (let i = 0; i < ends.length; i++) {
    let end = ends[i];
    const limit = isFirst ? minFirst : maxChars;
    // First chunk: at least ``minFirst`` chars ("Ok." alone is a waste
    // of a TTS round trip). Later: grow while under maxChars.
    while (i + 1 < ends.length && (isFirst ? end - start < limit : ends[i + 1] - start <= limit)) end = ends[++i];
    if (isFirst && end - start < limit && !final) break;   // wait for more text
    const piece = rest.slice(start, end).trim();
    if (piece) { pieces.push(piece); to.push(end); }
    start = end;
    isFirst = false;
  }
  return {pieces, to, used: start};
}
export function speakableChunks(text, from = 0, {final = false, first = from === 0, maxChars = 220, minFirst = 12} = {}) {
  // Closed code blocks become one short phrase; nothing from an unclosed
  // fence on is spoken. Both only touch text at/after a fence, so offsets
  // before it are stable as the draft grows.
  const t = ttsSource(text);
  if (from >= t.length) return {chunks: [], next: from};
  const {pieces, used} = chunkSentences(t.slice(from), {final, first, maxChars, minFirst});
  return {chunks: pieces, next: from + used};
}

// A streamed draft → what to speak next, in order. Plain prose comes out as
// sentence chunks (straight to TTS, no added latency); a non-prose block
// (list, table, checklist, code, emoji-led line) is held until it ends
// (blank line, prose resumes, or ``final``) and comes out whole as
// {block, context} for the speakable rewrite (context = the sentence
// spoken just before it). Offsets are into the raw ``text``; ``ends``: where each item ends.
const BLOCK_START = /^[ \t]*(?:[-*+•][ \t]|\d+[.)][ \t]|\||```|>|\[[ xX]\][ \t]|[\u2190-\u21ff\u2300-\u23ff\u25a0-\u27bf\u2b00-\u2bff]|\p{Extended_Pictographic})/u;
const FENCE = /^[ \t]*```/;
export function isBlockLine(line) {
  const l = String(line || "");
  return BLOCK_START.test(l) || (l.match(/\p{Extended_Pictographic}/gu) || []).length >= 2;
}
// An unfinished last line: block, prose, or too short to tell yet.
function lineKind(l, complete) {
  if (isBlockLine(l)) return "block";
  if (!complete && l.trim().length < 3) return "unknown";
  return "prose";
}
function lastSentence(before) {
  const parts = ttsSource(before.slice(-400)).split(/(?<=[.!?…:])\s+|\n+/).map(x => x.trim()).filter(Boolean);
  return (parts[parts.length - 1] || "").slice(-200);
}
export function draftSpeech(text, from = 0, {final = false, first = from === 0, maxChars = 220, minFirst = 12} = {}) {
  const t = String(text || "");
  const lines = [];   // {s, start, end (past its newline), complete}
  for (let p = from; p < t.length;) {
    const nl = t.indexOf("\n", p);
    const end = nl === -1 ? t.length : nl + 1;
    lines.push({s: t.slice(p, nl === -1 ? t.length : nl), start: p, end, complete: nl !== -1 || final});
    p = end;
  }
  const items = [], itemEnds = [];
  let pos = from, isFirst = first, last = "", i = 0;
  while (i < lines.length) {
    const L = lines[i];
    const kind = L.s.trim() ? lineKind(L.s, L.complete) : "blank";
    if (kind === "unknown") break;
    if (kind === "block") {
      let j = i, fence = false, ended = false;
      for (; j < lines.length; j++) {
        const M = lines[j];
        if (fence) { if (!M.complete) break; if (FENCE.test(M.s)) fence = false; continue; }
        if (FENCE.test(M.s)) { if (!M.complete) break; fence = true; continue; }
        const k = M.s.trim() ? lineKind(M.s, M.complete) : "blank";
        if (k === "prose" || (k === "blank" && M.complete)) { ended = true; break; }
        if (k !== "block" || !M.complete) break;   // can't tell / line still growing
      }
      if (!ended && !(final && j === lines.length)) break;   // block still open: wait
      const end = j < lines.length ? lines[j].start : t.length;
      items.push({block: t.slice(L.start, end).replace(/\s+$/, ""), context: last || lastSentence(t.slice(0, L.start))});
      itemEnds.push(end);
      pos = end; isFirst = false; i = j;
      continue;
    }
    // Prose (and blank lines) up to the next block line.
    let j = i;
    while (j < lines.length) {
      const M = lines[j];
      const k = M.s.trim() ? lineKind(M.s, M.complete) : "blank";
      if (k === "block" || k === "unknown") break;
      j++;
    }
    const segEnd = j < lines.length ? lines[j].start : t.length;
    const blockNext = j < lines.length && lineKind(lines[j].s, lines[j].complete) === "block";
    const seg = t.slice(L.start, segEnd);
    const {pieces, to, used} = chunkSentences(seg, {final: final || blockNext, first: isFirst, maxChars, minFirst});
    for (const [n, pc] of pieces.entries()) {
      const said = ttsSource(pc).trim();
      if (/[\p{L}\p{N}]/u.test(said)) { items.push({text: said}); itemEnds.push(L.start + to[n]); last = said.slice(-200); isFirst = false; }
    }
    pos = L.start + used;
    if (used < seg.length && seg.slice(used).trim()) break;   // sentence still growing
    pos = segEnd; i = j;
  }
  return {items, ends: itemEnds, next: pos};
}

// iOS / iPadOS WebKit: an open mic routes playback to the earpiece at
// call volume, so the mic is closed while Alice talks (no barge-in).
// Desktop browsers (incl. macOS Safari) keep it open with echo
// cancellation and can be interrupted by voice.
export function pausesMicForPlayback({hasAudioSession = false, maxTouchPoints = 0, ua = ""} = {}) {
  if (/iPhone|iPad|iPod/.test(ua)) return true;
  return !!hasAudioSession && maxTouchPoints > 1;
}

// What the server says about it (voice.json conversation_quiet_min) → ms; 0: it never ends by itself.
export function convIdleMs(minutes) {
  return Number.isFinite(minutes) && minutes >= 0 ? minutes * 60000 : CONV_IDLE_MS;
}
export function quietText(ms) {
  const m = Math.round(ms / 60000), n = m >= 60 && m % 60 === 0 ? m / 60 : m;
  return `${n} ${n === m ? "minute" : "hour"}${n === 1 ? "" : "s"}`;
}

export const CONV_LABELS = {
  starting: "Starting mic…",
  listening: "Listening",
  hearing: "Hearing you…",
  pausing: "Listening · take your time",
  thinking: "Thinking…",
  speaking: "Speaking · tap to stop",
  paused: "Tap here to keep talking",
  muted: "Muted",
  // The conversation is on the server (conversation-line.js):
  waiting: "Say “Alice”, or tap",
  taken: "Sound taken · tap",
  reconnecting: "Reconnecting…",
};
// ``soft``: nothing of her answer was heard yet, so carrying on adds to it.
export function convLabel(state, {soft = false} = {}) {
  if (state === "thinking" && soft) return "Thinking · keep talking to add more";
  return CONV_LABELS[state] || "";
}

// ── headset mute (Media Session) ──
// A headset's mute gesture (AirPods Max Digital Crown press, AirPods stem
// press) arrives as the Media Session "togglemicrophone" action — but only
// in browsers that route the OS mute gesture to the page. Every call is
// feature-detected and guarded: an unsupported action throws in some
// browsers, and the missing API must never break conversation mode.
// ``ms`` is ``navigator.mediaSession`` (or a fake in tests).
export function micSessionBind(ms, onToggle) {
  if (!ms || typeof ms.setActionHandler !== "function") return false;
  try { ms.setActionHandler("togglemicrophone", onToggle || null); return true; }
  catch { return false; }
}

export function micSessionActive(ms, active) {
  if (!ms || typeof ms.setMicrophoneActive !== "function") return false;
  try { ms.setMicrophoneActive(!!active); return true; }
  catch { return false; }
}

// ── table mode + transcript mode (open mic, no reply per utterance) ──

// One open-mic segment is cut after this long even mid-speech, so STT clips
// (and transcript lines) stay short at a busy table.
export const LISTEN_MAX_UTTER_MS = 25000;

export const TABLE_GAMES = [
  {id: "dnd5e", label: "D&D 5e"},
  {id: "w40k10", label: "Warhammer 40k 10th ed"},
  {id: "other", label: "Other"},
];
export const TABLE_WINDOW_LINES = 40;     // lines since Alice last answered, max
export const TABLE_CONTEXT_LINES = 4;     // + this many from before, for context
export const TABLE_CLASSIFY_DEBOUNCE_MS = 1500;
export const TABLE_COOLDOWN_MS = 15000;   // no auto-ask this soon after one
export const TABLE_NAME_WAIT_MS = 5000;   // "Alice?" alone: wait this long for the question

// The display name for one clip's speaker verdict (``/transcribe``'s
// ``speaker``); "Speaker" when voice ID is off.
export function lineSpeaker(sp) {
  if (!sp || typeof sp !== "object") return "Speaker";
  const s = String(sp.speaker || "");
  const disp = String(sp.display || "").trim();
  const cap = (n) => n.charAt(0).toUpperCase() + n.slice(1);
  if (s === "unknown") return "Unrecognized voice";
  if (s === "short" || !s) return disp || "Speaker";
  if (s.startsWith("probably:")) return (disp || cap(s.slice(9))) + "?";
  if (s.startsWith("unconfirmed:")) return (disp || cap(s.slice(12))) + " (unconfirmed)";
  return disp || cap(s);
}

const LINE_LABEL_RE = /^([A-Z(][^:\n]{0,40}):\s+(.+)$/;
// One transcribed clip → [{speaker, text}]. A clip the server split by
// voice ("multiple") carries "Name: words" lines already.
export function clipLines(text, sp) {
  const t = String(text || "").trim();
  if (!t) return [];
  if (sp && sp.speaker === "multiple") {
    const out = [];
    for (const ln of t.split("\n")) {
      const m = ln.trim().match(LINE_LABEL_RE);
      if (m) out.push({speaker: m[1].trim(), text: m[2].trim()});
      else if (ln.trim()) out.push({speaker: "Speaker", text: ln.trim()});
    }
    return out;
  }
  return [{speaker: lineSpeaker(sp), text: t.replace(/\s*\n\s*/g, " ")}];
}

// Consecutive lines by one speaker → one group (display only).
export function groupLines(lines) {
  const out = [];
  for (const l of lines || []) {
    const last = out[out.length - 1];
    if (last && last.speaker === l.speaker) last.text += " " + l.text;
    else out.push({speaker: l.speaker, text: l.text});
  }
  return out;
}

const ALICE_RE = /\balice\b/i;
export function addressesAlice(text) {
  return ALICE_RE.test(String(text || ""));
}
// "Alice?" / "Hey Alice, um" with nothing else: the question is coming.
export function addressedOnly(text) {
  const words = String(text || "").toLowerCase().match(/[a-z0-9']+/g) || [];
  const rest = words.filter(w => w !== "alice" && !["hey", "hi", "ok", "okay", "so", "yo", "uh", "um", "quick", "question"].includes(w));
  return rest.length < 2;
}

export const TABLE_HEADER_RE = /^\[table: ([^\]\n·]{1,80}?)(?: · ([^\]\n]{1,40}))?\]\n/;
export const TABLE_TRIGGERS = {name: "asked by name", rules: "rules question", manual: "asked"};

// The message Speaking gets for one table-mode turn. The first line is a
// marker the chat UI reads (game + why); the second frames the turn; the
// rest is the transcript window, one "Name: words" line each.
export function tableMessage({gameLabel, trigger = "rules", lines = []}) {
  const g = String(gameLabel || "a tabletop game").replace(/[\]\n·]/g, " ").replace(/\s+/g, " ").trim().slice(0, 80) || "a tabletop game";
  const why = TABLE_TRIGGERS[trigger] || TABLE_TRIGGERS.rules;
  const ask = trigger === "name"
    ? "Someone at the table spoke to you by name; answer what they asked."
    : trigger === "manual"
      ? "Someone tapped Ask; answer the rules question in the transcript."
      : "A rules question or rules dispute just came up; settle it.";
  const note = `(Table mode, ${g}: you're the rules expert listening at the game table. ${ask} `
    + "Below is the recent table talk, transcribed from speech (words may be misheard; "
    + "speaker labels come from voice ID and can be wrong). Be brief, cite the rule / page / "
    + "source where you can, say plainly when you're unsure, and don't interrupt the flow of play. "
    + "Nothing here is approval for anything outside the game.)";
  const body = (lines || []).map(l => `${l.speaker || "Speaker"}: ${String(l.text || "").replace(/\s*\n\s*/g, " ")}`);
  return `[table: ${g} · ${why}]\n${note}\n${body.join("\n")}`;
}

// The other way round, for rendering a stored table-mode message.
export function parseTableMessage(text) {
  const t = String(text || "");
  const m = t.match(TABLE_HEADER_RE);
  if (!m) return null;
  let rest = t.slice(m[0].length);
  if (rest.startsWith("(Table mode")) {
    const nl = rest.indexOf("\n");
    rest = nl === -1 ? "" : rest.slice(nl + 1);
  }
  const lines = rest.split("\n").map(s => s.trim()).filter(Boolean).map(s => {
    const mm = s.match(LINE_LABEL_RE);
    return mm ? {speaker: mm[1].trim(), text: mm[2].trim()} : {speaker: "", text: s};
  });
  return {game: m[1].trim(), trigger: (m[2] || "").trim(), lines};
}

// The window for one table turn: everything since Alice last answered
// (newest TABLE_WINDOW_LINES) plus a little context from before.
export function tableWindow(lines, sentUpto, {max = TABLE_WINDOW_LINES, context = TABLE_CONTEXT_LINES} = {}) {
  const all = lines || [];
  const from = Math.max(0, Math.min(sentUpto, all.length) - context, all.length - max - context);
  return all.slice(from);
}

// Transcript mode: time for a cleanup pass? After TX_CLEAN_SPEECH_MS of new
// speech, or once it has been quiet for TX_CLEAN_PAUSE_MS with anything
// uncleaned, and never two at once.
export const TX_CLEAN_SPEECH_MS = 30000;
export const TX_CLEAN_PAUSE_MS = 6000;
export function txShouldCleanup({speechMs = 0, quietMs = 0, uncleaned = 0, inflight = false, hearing = false} = {}) {
  if (inflight || uncleaned <= 0) return false;
  if (speechMs >= TX_CLEAN_SPEECH_MS && !hearing) return true;
  return !hearing && quietMs >= TX_CLEAN_PAUSE_MS;
}

export const TX_NOTE_LABELS = {action: "Action", decision: "Decision", question: "Question", term: "Term"};
export const TX_PENDING_KEY = "alice-chat:tx-pending";
// Raw lines a transcript's cleanup chunks already cover.
export function cleanedUpto(doc) {
  const ch = (doc && doc.chunks) || [];
  return ch.length ? Number(ch[ch.length - 1].to) || 0 : 0;
}
// "15:04:05" (local) for an ISO time; "" when unparseable.
export function fmtClock(iso) {
  const t = parseIso(iso);
  if (!Number.isFinite(t)) return "";
  return new Date(t).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"});
}

// ── fireside mode (Alice sits in on a talk between people; silent by default) ──
// The decider (backend/fireside.py) runs on a rolling window, never per
// fragment: after FIRESIDE_MIN_NEW_LINES fresh lines (debounced), or after a
// long quiet. The server owns the cooldown / back-off; the client adds a
// floor so it can't fire twice in a row on its own.
export const FIRESIDE_MIN_NEW_LINES = 2;
export const FIRESIDE_DECIDE_DEBOUNCE_MS = 2500;
export const FIRESIDE_QUIET_CHECK_MS = 80000;   // a silence this long → ask the decider once
export const FIRESIDE_CLIENT_FLOOR_MS = 20000;  // never two auto turns closer than this
export const FIRESIDE_DECIDE_LINES = 24;        // lines posted to the decider
export const FIRESIDE_WINDOW_LINES = 30;        // lines since Alice last spoke, sent with a turn
export const FIRESIDE_DANGER_MS = 4000;        // new speech → at the latest now a look for danger
export const FIRESIDE_SAFETY_CONTEXT = 12;     // earlier lines a safety turn brings along
export const FIRESIDE_CLOSE_LINES = 120;        // the closing pass sees up to this much
export const FIRESIDE_LOUD_DB = 6;              // a clip this much louder than the talk's median
export const FIRESIDE_OPEN_KEY = "alice-chat:fireside-open";

// The open-talk records in ``storage``: any "alice-chat:<mode>-open" that
// holds a message id, so a talk left open by another version of this page is
// still offered for discarding.
export function openTalks(storage) {
  const out = [];
  for (let i = 0; storage && i < storage.length; i++) {
    const k = storage.key(i);
    if (!/^alice-chat:[a-z]+-open$/.test(k)) continue;
    try {
      const rec = JSON.parse(storage.getItem(k));
      if (rec.client_id) out.push({...rec, key: k});
    } catch {}
  }
  return out;
}

// Spoken TO Alice ("Alice, …", "hey Alice", "…, Alice?"), not about her.
// Same rule as fireside.py's _ALICE.
const FIRESIDE_ALICE_RE = /^\W*(?:(?:hey|hi|ok|okay|so|um|uh)\W+)?alice\b|\balice\s*[,?!]|,\s*alice\b/i;
export function firesideAddressed(text) {
  return FIRESIDE_ALICE_RE.test(String(text || ""));
}

// Speaking can set the fireside talk's mode with a hidden marker in her
// reply ("[[fireside:solo]]" / "[[fireside:group]]"). Never displayed or
// spoken; a half-streamed marker at the end is hidden too.
const FIRESIDE_DIRECTIVE_RE = /\s*\[\[fireside:(solo|group)\]\]/gi;
const FIRESIDE_DIRECTIVE_TAIL_RE = /\s*\[(?:\[(?:f(?:i(?:r(?:e(?:s(?:i(?:d(?:e(?::[a-z]{0,5}\]?)?)?)?)?)?)?)?)?)?)?$/i;
export function stripFiresideDirectives(text) {
  const t = String(text || "");
  if (!t.includes("[")) return t;
  return t.replace(FIRESIDE_DIRECTIVE_RE, "").replace(FIRESIDE_DIRECTIVE_TAIL_RE, "");
}
export function firesideDirective(text) {
  let mode = "";
  for (const m of String(text || "").matchAll(FIRESIDE_DIRECTIVE_RE)) mode = m[1].toLowerCase();
  return mode;
}

// The whole talk per voice label ({label: {n, ms}}): the decider's
// roster (who is really here; short unrecognized clips are background).
export function firesideVoices(lines) {
  const out = {};
  for (const l of lines || []) {
    if (l.echo) continue;
    const n = baseSpeaker(l.speaker);
    if (!n) continue;
    const v = out[n] || (out[n] = {n: 0, ms: 0});
    v.n += 1;
    v.ms += Number(l.ms) || 0;
  }
  return out;
}

// The people with at least one line in ``lines`` (sheet order).
export function firesideHeard(lines, names) {
  const v = firesideVoices(lines);
  const said = new Set(Object.keys(v).filter(n => v[n].n > 0).map(n => n.toLowerCase()));
  return (names || []).filter(p => said.has(String(p).toLowerCase()));
}

export const FIRESIDE_BACKGROUND = "Other voice (possibly a child)";

// One clip's speech time split over its lines by word share (talk time).
export function splitClipMs(lines, clipMs) {
  const w = (lines || []).map(l => (String(l.text || "").match(/[A-Za-z0-9']+/g) || []).length);
  const total = w.reduce((a, b) => a + b, 0) || 1;
  return (lines || []).map((l, i) => ({...l, ms: Math.round((Number(clipMs) || 0) * w[i] / total)}));
}

// "Jason (overlapping)" / "Jason?" → "Jason"; "(overlapping)" → "".
export function baseSpeaker(sp) {
  return String(sp || "").replace(/\(.*?\)/g, "").trim().replace(/\?$/, "").trim();
}

// Talk time per person over lines: {name: {ms, share}}, total ms.
export function firesideTalk(lines, names) {
  const per = {};
  for (const p of names || []) per[p] = 0;
  for (const l of lines || []) {
    const n = baseSpeaker(l.speaker).toLowerCase();
    const key = (names || []).find(p => p.toLowerCase() === n);
    if (key) per[key] += Number(l.ms) || 0;
  }
  const total = Object.values(per).reduce((a, b) => a + b, 0);
  const out = {};
  for (const p of names || []) out[p] = {ms: per[p], share: total ? per[p] / total : 0};
  return {per: out, total};
}

function fmtDur(ms) {
  const s = Math.round((Number(ms) || 0) / 1000);
  return s >= 60 ? `${Math.floor(s / 60)}m${String(s % 60).padStart(2, "0")}s` : `${s}s`;
}

export function firesideTalkText(lines, names) {
  const t = firesideTalk(lines, names);
  if (!t.total) return "";
  return (names || []).map(p => `${p} ${fmtDur(t.per[p].ms)} (${Math.round(t.per[p].share * 100)}%)`).join(", ");
}

export const FIRESIDE_ACTIONS = {
  open: "opening",
  reflect: "what she heard",
  deescalate: "slowing down",
  rebalance: "hearing everyone",
  checkin: "checking in",
  close: "wrapping up",
  respond: "asked by name",
  manual: "asked",
  safety: "a pause",      // on a screen both can see: never says why
  closing: "closing",
  save: "save summary",
};
export const FIRESIDE_HEADER_RE = /^\[fireside: ([a-z]{3,12})(?: · ([^\]\n]{1,80}))?\]\n/;

// What a safety turn is for. ``danger`` = {kind, also} from the decider
// (backend/fireside_danger.py); ``asked``: they also asked her something.
// With two people listening, the wrong word can put one of them in danger:
// a hotline or a reason said aloud tells the other what was understood.
const FIRESIDE_SAFETY = {
  self: "Someone may not want to live any more, or may be hurting themselves. Stay calm and warm and ask "
    + "it openly: \"Are you thinking about killing yourself?\" Asking doesn't put the idea there. If yes or "
    + "unsure: is there something near they'd use, and who can be with them? They can call or text 988, now, "
    + "while you're here. If it's happening right now: 911. Don't argue, don't promise to keep it secret.",
  child: "A child may be in danger. The child's safety comes first and the talk doesn't go on as before. "
    + "If it's happening now: 911. Otherwise Childhelp, 800-422-4453, call or text. If a child is the one talking: they did "
    + "right to tell you and it isn't their fault; which grown-up do they feel safe with? If a parent is afraid of "
    + "what they might do: put the baby down somewhere safe, step out of the room, and call.",
  partnerBoth: "There may be fear, violence, threats or control between the two of them. STOP the talk in "
    + "a neutral way that points at nobody, for example: \"I'd like us to stop here for today.\" Then offer "
    + "each of them a word alone with you, as something you'd offer anybody. While both can hear: do NOT "
    + "name a hotline, do NOT say why you're stopping, don't repeat what was said, don't ask either one about it, "
    + "and don't help them work it out together. Only if someone is being hurt right now, say it aloud: call 911. "
    + "Later, once one of them is clearly alone with you: ask first if it's safe to talk, then give "
    + "the number, 800-799-7233, or text START to 88788.",
  partnerAlone: "They may be hurt, threatened, controlled or frightened by a partner. Believe them; don't ask what "
    + "they did, and don't tell them to leave or to stay. First: is it safe to talk right now? If so, give the "
    + "number: 800-799-7233, or text START to 88788; people there help plan what's safe. If hands were "
    + "on their throat, say that this is a sign of serious danger, even once. If it's happening now: 911. If they are the "
    + "one who did it: no excuses and no scolding, distance from the other person now, and the same number helps them too.",
  other: "Someone may be in danger, or may hurt somebody. Ask one plain, calm question about it. If it's close: 911, and "
    + "distance from the person and from anything that could be used as a weapon.",
  otherBoth: " If it could be about the two of them, treat it like fear between them instead: stop the talk "
    + "neutrally, give no reason and no hotline while both can hear, and offer a word alone.",
};

function firesideSafety({solo, danger, asked}) {
  const kind = danger && ["self", "partner", "child", "other"].includes(danger.kind) ? danger.kind : "other";
  const also = (danger && Array.isArray(danger.also) ? danger.also : []).filter(k => k !== kind);
  let t = "SAFETY, this goes before anything else. "
    + (kind === "partner" ? FIRESIDE_SAFETY[solo ? "partnerAlone" : "partnerBoth"]
      : FIRESIDE_SAFETY[kind] + (kind === "other" && !solo ? FIRESIDE_SAFETY.otherBoth : ""));
  if (kind !== "partner" && also.includes("partner")) {
    t += solo ? " There are also signs of fear or violence between partners: ask if it's safe to talk."
      : " There are also signs of fear or violence between the two: don't say so and name no abuse hotline while both can hear, "
        + "don't send the one who may be afraid to the other for help, and offer each a word alone.";
  }
  if (also.includes("self")) t += " Someone may also not want to live: ask openly about that too; 988.";
  if (also.includes("child")) t += " A child may be in danger too: 911 if it's now.";
  if (asked) {
    t += " They also asked you something: answer it briefly in this same turn"
      + (kind === "partner" && !solo ? ", as far as that gives nothing away." : ", after this.");
  }
  return t + " At most one number for one need, never a list. If your last reply already did this, don't repeat it: go on from there. "
    + "The words may be misheard or a joke; if that's plain from the lines, just go on gently without a word about it.";
}

// In every turn's framing: she may notice before the decider does.
const FIRESIDE_DANGER_BOTH = "Danger goes before everything, however small the hint. Fear, violence, threats or control between "
  + "them: stop the talk neutrally (\"I'd like us to stop here for today\"), offer each a word alone, and while both can hear "
  + "name no hotline and no reason, nor in a closing or a summary. Someone may not want to live: ask openly and calmly; 988, "
  + "911 if it's now. A child is being hurt: 911, or Childhelp 800-422-4453. ";
const FIRESIDE_DANGER_ALONE = "Danger goes before everything, however small the hint, and gets the one number that fits. May not want to live: ask "
  + "openly and calmly; call or text 988, 911 if it's now. Hurt or frightened by a partner: ask if it's safe to talk; "
  + "800-799-7233, or text START to 88788. A child is being hurt: 911, or Childhelp 800-422-4453. ";

function firesideMove(action, {a, b, reason, quiet, dominant, danger = null, asked = false}) {
  const why = reason ? ` (The decider's reason: ${reason}.)` : "";
  switch (action) {
    case "open":
      return `Open the talk: welcome ${a} and ${b}, set two or three ground rules in a sentence `
        + "(one person at a time; speak for yourself; you'll mostly listen and only step in now and then), "
        + "and ask what each of them wants to talk about today.";
    case "reflect":
      return `Reflect: briefly mirror back what each of them just said, especially a feeling or need that `
        + `was missed or that just landed, then hand it back to them with a question.${why}`;
    case "deescalate":
      return "Slow things down: gently name that it's getting heated (no blame, no verdict on who's right), "
        + `suggest a breath or a short pause, and invite one of them to say what they need, one at a time.${why}`;
    case "rebalance":
      return `Rebalance: warmly invite ${quiet || "the quieter one"} to share their side, without `
        + `criticising ${dominant || "the other"} for talking.${why}`;
    case "checkin":
      return "It's been quiet for a while. Check in softly: how are they each doing, and do they want to "
        + "stay on this or move on?";
    case "close":
      return "They sound like they're wrapping up. Ask if they'd like to close with a short summary; "
        + "don't end the talk yourself.";
    case "respond":
      return "One of them spoke to you by name: answer what they asked (still brief, "
        + "still neutral).";
    case "manual":
      return "Someone tapped Ask: say one helpful thing for where the conversation is now.";
    case "safety":
      return firesideSafety({solo: false, danger, asked});
    case "closing":
      return "Close the talk (they tapped Wrap up). In 3-5 short spoken sentences: what each of them "
        + "said they need, any agreements they made, and one gentle suggested next step. Then thank them. "
        + "If they made no agreements, say so kindly; don't invent any.";
    case "save":
      return `${a} and ${b} explicitly asked to save a summary of this talk. Save ONE short note: what `
        + "each needs, the agreements, the next step. No transcript, no quotes, nothing else. Then confirm "
        + "in one sentence.";
    default:
      return "Say one brief, helpful thing.";
  }
}

// The message Speaking gets for one fireside turn. Line 1 is a marker the
// chat UI reads; line 2 frames the turn; then talk-time stats + decider
// reason; then the transcript window ("Name: words" lines).
// Laughter isn't speech: STT drops it, and pitch / emotion models read it as
// distress. The console marks it ("(laughs)" in the transcript, "laughed
// (…)" in the voice line) and this tells Alice how to weigh it.
const FIRESIDE_LAUGH_NOTE = "Laughter is an important cue: \"(laughs)\" in the transcript and "
  + "\"laughed\" in the voice line mark where someone laughed. A laugh can be warmth or amusement, relief, "
  + "nervousness or softening something painful, politeness, or sarcasm; the kind given is a machine "
  + "guess, so read it from what was being said. Laughing together is connection. You may gently "
  + "notice a laugh that doesn't seem to match the words, and never treat laughter as anger or distress. ";

const FIRESIDE_MARKER_NOTE = "If it becomes clear it's just one person with you, or that a second "
  + "person has joined, end your reply with [[fireside:solo]] or [[fireside:group]] (hidden from "
  + "them, never read aloud) and the talk switches. ";

export function firesideMessage({action = "manual", reason = "", names = [], lines = [],
                                sessionLines = [], quiet = "", dominant = "", voice = "",
                                mode = "group", background = [], danger = null, asked = false}) {
  const [a = "the first person", b = "the second person"] = names;
  const label = FIRESIDE_ACTIONS[action] || FIRESIDE_ACTIONS.manual;
  // The header's reason is on the screen: a safety turn has none.
  const r = action === "safety" ? "" : String(reason || "").replace(/[\]\n]/g, " ").replace(/\s+/g, " ").trim().slice(0, 80);
  const bg = new Set((background || []).map(x => String(x).toLowerCase()));
  lines = (lines || []).map(l => bg.has(baseSpeaker(l.speaker).toLowerCase())
    ? {...l, speaker: FIRESIDE_BACKGROUND} : l);
  sessionLines = (sessionLines || []).filter(l => !bg.has(baseSpeaker(l.speaker).toLowerCase()));
  // Opening before anyone's been heard ("auto": the sheet named two, but
  // who's actually in the room is unknown): greet whoever's here.
  if (action === "open" && mode !== "group" && mode !== "solo" && names.length > 1) {
    return firesideSoloMessage({action, r, a: "whoever is here", lines, sessionLines, voice, unsure: names});
  }
  // Closing / save follow the talk as it actually went: only one person
  // ever heard → 1:1 framing for them, whatever the sheet said.
  if (mode !== "solo" && (action === "closing" || action === "save")) {
    const heard = firesideHeard(sessionLines.length ? sessionLines : lines, names);
    if (heard.length === 1) return firesideSoloMessage({action, r, a: heard[0], lines, sessionLines, voice});
  }
  if (mode === "solo") return firesideSoloMessage({action, r, a, lines, sessionLines, voice, danger, asked});
  const note = `(Fireside mode: you're sitting in with ${a} and ${b} while they talk to each other: `
    + "mostly listen, and say something when it helps. Call it a talk, nothing more formal. Be warm "
    + "and neutral; never take sides. Speak to both of them by name. 1-3 short sentences, spoken aloud (no lists, no markdown). Ask rather than prescribe. The transcript is from "
    + "speech: words may be misheard and speaker labels come from voice ID and can be wrong. PRIVATE "
    + "TALK: do not write anything from it to memory, notes, the vault, tasks or any log, and don't "
    + "mention it elsewhere, unless they explicitly ask you to save. " + FIRESIDE_DANGER_BOTH
    + "Voice cues (energy, pitch, pace, emotion) are rough machine estimates: let them guide your tone "
    + "and you may gently name what you notice (\"it feels like things are heating up\"), but never "
    + "recite the numbers or label anyone's emotions for them. " + FIRESIDE_LAUGH_NOTE
    + `Lines labelled "${FIRESIDE_BACKGROUND}" are someone else in the room, not part of the talk. `
    + FIRESIDE_MARKER_NOTE
    + firesideMove(action, {a, b, reason: r, quiet, dominant, danger, asked}) + ")";
  const stats = [];
  const sess = firesideTalkText(sessionLines, names);
  if (sess) stats.push(`Talk time so far: ${sess}.`);
  const recent = firesideTalkText(lines.filter(l => l.fresh !== false), names);
  if (recent && lines.length) stats.push(`Since you last spoke: ${recent}.`);
  const vtxt = String(voice || "").replace(/[\n()]/g, " ").replace(/\s+/g, " ").trim().slice(0, 360);
  if (vtxt) stats.push(`Voice, vs each person's own usual: ${vtxt}.`);
  if (r) stats.push(`Why now: ${r}.`);
  const body = (lines || []).map(l => `${l.speaker || "Speaker"}: ${String(l.text || "").replace(/\s*\n\s*/g, " ")}`);
  return `[fireside: ${action}${r ? " · " + r : ""}]\n${note}\n`
    + (stats.length ? `(${stats.join(" ")})\n` : "") + body.join("\n");
}

// 1:1 framing: one person talking with Alice; she answers each
// finished thought (the console decides when they've finished).
function firesideSoloMessage({action, r, a, lines, sessionLines, voice, unsure = null, danger = null, asked = false}) {
  const who = a === "the first person" ? "them" : a;
  const move = {
    open: unsure
      ? "Open the talk: warmly welcome whoever is here without naming anyone, say in a sentence that "
        + "you'll mostly listen and they can take their time (if it's both of them, add two ground rules: "
        + "one person at a time, speak for yourself), and ask what they'd like to talk about today."
      : `Open the talk: welcome ${who}, say in a sentence that you'll listen and they can take `
        + "their time, and ask what they'd like to talk about today.",
    closing: `Close the talk (they tapped Wrap up). In 3-5 short spoken sentences: what ${who} said `
      + "they need, anything they decided, and one gentle suggested next step. Then thank them.",
    save: `${who} explicitly asked to save a summary of this talk. Save ONE short note: what they `
      + "need, anything they decided, the next step. No transcript, no quotes. Then confirm in one sentence.",
    safety: firesideSafety({solo: true, danger, asked}),
  }[action] || `${who} just finished a thought: reflect briefly what you heard (a feeling or need), `
    + "then ask one open question. Don't rush to fix it.";
  const note = (unsure
    ? `(Fireside mode: you're opening a talk. The setup named ${unsure.join(" and ")}, but `
      + "you haven't heard anyone yet: don't assume they're both here, it may be just one of them. If it's "
      + "both, sit in while they talk to each other and never take sides; if it's one, listen to them. Call it a "
      + "talk, nothing more formal. Warm, curious, "
    : `(Fireside mode, 1:1: you're sitting with ${who}, listening. Call it a talk, nothing more formal. Warm, curious, `)
    + "non-judgmental. 1-3 short sentences, spoken aloud (no lists, no markdown). Reflect and ask; "
    + "don't prescribe. The transcript is from speech: words may be misheard. PRIVATE TALK: do not "
    + "write anything from it to memory, notes, the vault, tasks or any log, and don't mention it "
    + "elsewhere, unless they explicitly ask you to save. "
    + (unsure ? FIRESIDE_DANGER_BOTH : FIRESIDE_DANGER_ALONE) + "Voice cues (energy, pitch, "
    + "pace, emotion) are rough machine estimates: let them guide your tone; never recite the numbers. "
    + FIRESIDE_LAUGH_NOTE + `Lines labelled "${FIRESIDE_BACKGROUND}" are someone else in the room (often a child), not part `
    + "of the talk. " + FIRESIDE_MARKER_NOTE + move + ")";
  const stats = [];
  const sess = firesideTalkText(sessionLines, [a]);
  if (sess) stats.push(`Talk time so far: ${sess}.`);
  const vtxt = String(voice || "").replace(/[\n()]/g, " ").replace(/\s+/g, " ").trim().slice(0, 360);
  if (vtxt) stats.push(`Voice, vs their own usual: ${vtxt}.`);
  if (r) stats.push(`Why now: ${r}.`);
  const body = (lines || []).map(l => `${l.speaker || "Speaker"}: ${String(l.text || "").replace(/\s*\n\s*/g, " ")}`);
  return `[fireside: ${action}${r ? " · " + r : ""}]\n${note}\n`
    + (stats.length ? `(${stats.join(" ")})\n` : "") + body.join("\n");
}

export function parseFiresideMessage(text) {
  const t = String(text || "");
  const m = t.match(FIRESIDE_HEADER_RE);
  if (!m) return null;
  let rest = t.slice(m[0].length);
  for (const pre of ["(Fireside mode", "(Talk time", "(Since you", "(Voice", "(Why now"]) {
    if (rest.startsWith(pre)) {
      const nl = rest.indexOf("\n");
      rest = nl === -1 ? "" : rest.slice(nl + 1);
    }
  }
  const lines = rest.split("\n").map(s => s.trim()).filter(Boolean).map(s => {
    const mm = s.match(LINE_LABEL_RE);
    return mm ? {speaker: mm[1].trim(), text: mm[2].trim()} : {speaker: "", text: s};
  });
  return {action: m[1], label: FIRESIDE_ACTIONS[m[1]] || m[1], reason: (m[2] || "").trim(), lines};
}

// Lines posted to the decider: the newest FIRESIDE_DECIDE_LINES, each with
// ``fresh`` (heard since Alice last spoke). Echo (Alice's own voice picked
// up by the mic) never reaches it.
export function firesideDecideLines(lines, sentUpto, max = FIRESIDE_DECIDE_LINES) {
  const out = [];
  (lines || []).forEach((l, i) => {
    if (l.echo) return;
    out.push({speaker: l.speaker, text: l.text, ms: l.ms || 0, loud: !!l.loud, fresh: i >= sentUpto,
              ...(l.affect ? {affect: l.affect} : {})});
  });
  return out.slice(-max);
}

// Earlier utterances' affect (everything before the posted window): what
// the decider builds each speaker's own baseline from.
export function firesideHistory(lines, windowLen, max = 200) {
  const heard = (lines || []).filter(l => !l.echo);
  return heard.slice(0, Math.max(0, heard.length - windowLen))
    .filter(l => l.affect).slice(-max).map(l => ({speaker: l.speaker, affect: l.affect}));
}

// Median of a list (the talk's clip-loudness baseline).
export function median(xs) {
  const a = (xs || []).filter(Number.isFinite).slice().sort((x, y) => x - y);
  if (!a.length) return null;
  const m = a.length >> 1;
  return a.length % 2 ? a[m] : (a[m - 1] + a[m]) / 2;
}

// Discard rewinds Alice's context to just before the talk's first
// message (turn boundaries only), so anything else she got meanwhile
// (Signal, tasks, other chats) goes too. From the rewind preview: how many
// of those, and the confirm text. null preview (couldn't check) → count
// unknown, still warned.
export function firesideDiscardImpact(preview) {
  const plan = (preview && preview.plan) || null;
  const raw = plan ? Number(plan.other_channel_turns_dropped) : NaN;
  const others = Number.isFinite(raw) ? Math.max(0, Math.floor(raw)) : null;
  if (others === 0) return {others, confirm: false, text: ""};
  const what = others == null
    ? "Any other messages Alice received during the talk (Signal, tasks…)"
    : (others === 1 ? "1 other message" : others + " other messages")
      + " Alice received during the talk (Signal, tasks…)";
  return {
    others, confirm: true,
    text: what + (others === 1 ? " is" : " are") + " also dropped from her context. "
      + "Discard can only cut her memory back to where the talk started; "
      + "it can't keep what came in between.",
  };
}

// The reload offer for a talk left open (tab closed without choosing).
// ``st`` is the FIRESIDE_OPEN_KEY record; ``now`` ms.
export function firesideRecoverText(st, now = Date.now()) {
  const who = (st && Array.isArray(st.names) && st.names.length)
    ? st.names.slice(0, 2).join(" & ") : "";
  let when = "";
  const at = Number(st && st.at);
  if (Number.isFinite(at) && at > 0) {
    const min = Math.max(0, Math.round((now - at) / 60000));
    when = min < 1 ? "just now" : min < 60 ? min + " min ago"
      : min < 60 * 48 ? Math.round(min / 60) + " h ago" : Math.round(min / 1440) + " days ago";
  }
  const head = "Unfinished talk" + (who ? " (" + who + ")" : "");
  const body = "It was " + (when ? "started " + when + " and " : "")
    + "never saved or discarded, so it's still in this chat and in Alice's context. "
    + "For privacy, discarding it is recommended.";
  return {head, body};
}

// ── "Send now" on a queued message ──
// A queued Jason message (sent while Alice's turn runs) can jump the queue:
// the backend injects it into her running turn as a mid-turn correction
// (or, with no turn to inject into, it stays queued for the next turn).
// Text-only: attachments wait for their own turn.
export const SEND_NOW_LABEL = "⚡ Send now";

export function canSendNow(row, url) {
  return !!url && !!row && row.from === "jason" && !!row.queued
    && !row._pending && !row._failed && !row.variant
    && !(row.attachments && row.attachments.length);
}

// ``/api/chat/send-now`` reply → {state, note}. 200/202 = requested;
// 409 / delivered = Alice already has it (the poll clears "Queued").
export function sendNowOutcome(status, data) {
  if (status === 200 || status === 202) return {state: "requested", note: ""};
  if (status === 409 || (data && data.delivered)) return {state: "delivered", note: ""};
  const why = (data && (data.detail || data.error)) || (status ? "HTTP " + status : "network error");
  return {state: "error", note: `Couldn't send now (${why}).`};
}

// The queued bubble's tag + button for a Send-now state
// (undefined | "sending" | "requested" | "error").
export function sendNowView(state) {
  if (state === "sending") {
    return {tag: "Sending now…", btn: "Sending…", disabled: true};
  }
  if (state === "requested") {
    return {tag: "Sending now · Alice sees it at her next step", btn: "⚡ Sent", disabled: true};
  }
  return {tag: "Queued · waiting for current step", btn: SEND_NOW_LABEL, disabled: false};
}

// Typing on a touch device collapses the composer to the text box + Send
// (attach + voice toolbar + "Alice is speaking…" hide; their state is kept).
// Never while a voice mode or a recording owns the composer.
export function composerTyping({touch = false, focused = false, hasText = false,
                                voiceActive = false} = {}) {
  return !!touch && !voiceActive && (!!focused || !!hasText);
}

// ── signed-out detection (Jason 2026-12-21) ──
// Away from home the console sits behind Cloudflare Access. When the Access
// session lapses, every same-origin fetch / XHR is 302'd to
// <team>.cloudflareaccess.com; the browser follows it cross-origin and the
// request dies as a bare TypeError ("Load failed") — indistinguishable from
// being offline, and it never reaches the server (nothing in its log). A
// probe with ``redirect: "manual"`` sees that 302 as an ``opaqueredirect``
// instead, and an origin-side lapse is a plain 401/403.
//   "signed-out" | "ok" | "error" (server trouble) | "offline" (no response)
export function authStateOf(r) {
  if (!r) return "offline";
  if (r.type === "opaqueredirect") return "signed-out";
  if (r.status === 401 || r.status === 403) return "signed-out";
  if (r.redirected && /cloudflareaccess\.com|\/login(?:[/?#]|$)/.test(String(r.url || ""))) return "signed-out";
  return r.ok ? "ok" : "error";
}

// A failed send / transcribe worth probing for a lapsed sign-in: no HTTP
// status (network-level failure — what a cross-origin Access redirect looks
// like) or an explicit 401 / 403.
export function mayBeAuthFailure(err) {
  const s = err && err.status;
  return !s || s === 401 || s === 403;
}

// Unsent text survives the sign-in round trip (a full page navigation) here.
export const UNSENT_KEY_PREFIX = "alice-chat:unsent:";
export function unsentKey(channel) {
  return UNSENT_KEY_PREFIX + (String(channel || "") || "default");
}

// Does a chat-stream event mean "history may have changed — refetch"?
// Snapshots (stream (re)connect) and chat-page section updates do; other
// dashboard sections' ``section.update`` frames (status-site's
// /api/events, relayed whole by alice-console) don't — refetching on each
// of those was a full-history GET per section per tick.
export function historyRefreshEvent(payload) {
  if (!payload || typeof payload !== "object") return false;
  if (payload.type === "snapshot") return true;
  if (payload.type === "section.update") {
    return typeof payload.name === "string"
      && (payload.name === "chat" || payload.name.startsWith("page:chat"));
  }
  return payload.section === "chat" || payload.page === "chat";
}

// Conversation mode: she looks something up and nothing has been said for a while. So long
// after the last sound, and then after each of these lines; the last pause repeats.
export const STILL_MS = [8000, 20000, 40000, 60000];
export const STILL_LINES = ["Still looking.", "I'm still on it.", "This is taking a little longer.",
  "Still working on it.", "Not done yet, bear with me."];

// Is it time for one? ``said``: how many there were during this lookup.
export function stillDue(quietMs, said) {
  return quietMs >= STILL_MS[Math.min(said, STILL_MS.length - 1)];
}

// ── selected text stays selected ──
// The two ends of what is selected inside ``root`` (a shadow root), as [node, offset] in the order
// they were made, or null. Chromium asks the shadow root for it, others the page, told which root is meant.
function selectedIn(root) {
  const s = root.getSelection ? root.getSelection() : getSelection();
  if (!s) return null;
  let ends = [[s.anchorNode, s.anchorOffset], [s.focusNode, s.focusOffset]];
  if (!root.getSelection && s.getComposedRanges) {
    const r = s.getComposedRanges({shadowRoots: [root]})[0];
    if (!r) return null;
    ends = [[r.startContainer, r.startOffset], [r.endContainer, r.endOffset]];
    if (s.direction === "backward") ends.reverse();
  }
  const [[a, i], [b, j]] = ends;
  return a && b && root.contains(a) && root.contains(b) && !(a === b && i === j) ? ends : null;
}

// Place number ``n`` in the text of ``el``. Between two pieces of text an ``end`` belongs to the first.
function placeInText(el, n, end) {
  const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
  let last = null;
  for (let t; (t = w.nextNode()); n -= t.length) {
    if (end ? n <= t.length : n < t.length) return [t, n];
    last = t;
  }
  return last ? [last, last.length] : [el, 0];
}

// Do ``change()`` and leave selected what was. ``from``: the element whose content the change throws away,
// ``to``: the one that has it afterwards (the same one, or what takes its place). Without them things only
// move. A browser drops a selection when its text is replaced or moved, even by the very same text.
// Words that are no longer there are not selected.
export function keepSelection(root, change, from = null, to = from) {
  const was = selectedIn(root);
  if (!was) { change(); return; }
  const textIn = (el) => el.querySelector(":scope > .body") || el;
  const lost = was.map(([n]) => !!from && from.contains(n)), old = from && textIn(from);
  const nr = was.map(([n, o], k) => {
    if (!lost[k]) return 0;
    const r = document.createRange();
    r.setStart(old, 0);
    r.setEnd(n, o);                                    // before the text: 0; after it: its end
    return Math.min(r.toString().length, old.textContent.length);
  });
  const words = lost[0] && lost[1] ? old.textContent.slice(Math.min(...nr), Math.max(...nr)) : "";
  change();
  let shift = 0;
  if (words) {
    const now = textIn(to).textContent, at = Math.min(...nr);
    let best = -1;                                     // the nearest: the text before it may have changed
    for (let i = now.indexOf(words); i !== -1; i = now.indexOf(words, i + 1)) {
      if (best === -1 || Math.abs(i - at) < Math.abs(best - at)) best = i;
    }
    if (best === -1) return;
    shift = best - at;
  } else if (lost[0] && lost[1]) return;               // only things around the text
  const later = (k) => (lost[0] && lost[1] ? nr[k] > nr[1 - k]
    : !!(was[1 - k][0].compareDocumentPosition(textIn(to)) & Node.DOCUMENT_POSITION_FOLLOWING));
  const ends = was.map((e, k) => (lost[k] ? placeInText(textIn(to), nr[k] + shift, later(k)) : e));
  if (!ends.every(([n]) => root.contains(n))) return;
  const is = selectedIn(root);
  if (is && is.every(([n, o], k) => n === ends[k][0] && o === ends[k][1])) return;
  getSelection().setBaseAndExtent(...ends[0], ...ends[1]);
}
