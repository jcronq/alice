// A page: a document its owner and Alice write together. Both write in it, the owner comments on
// a passage, Alice's changes show as a diff until they are seen, and every version is kept.
//
// This file and page.css are a part by themselves: no address, no menu, no other file of the app.
// The app shows it at /#page/<page> (pages.js); anything else can show it in a box of its own:
//
//   const part = AlicePage.mount(box, { page: "garden", source: AlicePage.http("/api/pages") });
//   part.show("c3")      to a comment        part.destroy()    when the box goes
//
// What else ``mount`` takes, all of it optional:
//   onBack()             shows "All pages" and is called by it
//   onQuote({page, title, block, text})   shows "Quote in chat" and is called by it
//   onTitle(title)       the page's title
//   onText()             the text is there, or another one
//   onPicture(img)       a tap on a picture (default: opens it by itself)
//   onLink(a)            may change a link before it is shown
//   onSignedOut()        the server doesn't know this browser any more
//   agent                what the agent is called, unless the pages say so themselves (default "Alice")
// ``box`` may set --sp-bottom: how much of its lower edge something else covers (a tab bar).
// The colours are the app's (--bg, --text, --accent, …; page.css has others for where they aren't).
// Needs ``window.marked``.
//
// ``source`` is where pages come from, so that a page can also live somewhere else:
//   list() → {on, pages, agent}     view(page, tag) → the page with agent, or {same: true}
//   versions(page) → {versions}     version(page, n) → {n, title, blocks, …}
//   act(page, what, body) → {result, page}        create(title, text) → {id}
//   picture(page, src) → address       src: files/…, kept with the page, or assets/…, of the old pages
// A failed call throws an Error with ``status`` (0: no connection). src/core/pages.py has the rules.
(() => {
  "use strict";

  const POLL_MS = 4000, SAVE_MS = 900, AGAIN_MS = 5000, NOTE_MS = 8000, NARROW = 640;
  const MAX_QUOTE = 1500, MAX_PARTS = 8, CONTEXT = 32, MAX_COMMENT = 4000;

  // ─── small things ───
  const el = (tag, attrs = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") n.className = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v === true ? "" : v);
    }
    n.append(...kids.flat(3).filter((x) => x !== null && x !== undefined && x !== false && x !== ""));
    return n;
  };
  const fill = (box, ...kids) => box.replaceChildren(...kids.flat(3).filter((x) => x !== null && x !== undefined && x !== false && x !== ""));
  const button = (text, run, attrs = {}) => el("button", { type: "button", class: "sp-btn", onclick: run, ...attrs }, text);
  const newKey = () => Array.from(crypto.getRandomValues(new Uint8Array(12)), (b) => b.toString(16).padStart(2, "0")).join("");
  const words = (text, most = 90) => { const t = String(text).replace(/\s+/g, " ").trim(); return t.length > most ? `${t.slice(0, most - 1).trimEnd()}…` : t; };
  const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
  const ago = (iso) => {
    const at = Date.parse(iso); if (!at) return "";
    const m = Math.max(0, Math.round((Date.now() - at) / 60000));
    if (m < 1) return "just now";
    if (m < 60) return `${m} min ago`;
    if (m < 60 * 24) return `${Math.round(m / 60)} h ago`;
    const d = new Date(at);
    return d.toLocaleDateString([], { month: "short", day: "numeric", ...(d.getFullYear() === new Date().getFullYear() ? {} : { year: "numeric" }) });
  };
  const still = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
  const toMiddle = (n) => n.scrollIntoView({ block: "center", behavior: still() ? "auto" : "smooth" });
  function flash(nodes) {
    for (const n of nodes) { n.classList.remove("sp-flash"); void n.offsetWidth; n.classList.add("sp-flash"); setTimeout(() => n.classList.remove("sp-flash"), 2200); }
  }

  // ─── markdown → nodes. Text may come from outside: raw HTML is shown as text, and of what
  // is left only plain formatting gets through. Built in a template, where nothing runs. ───
  const TAGS = new Set(("P BR HR H1 H2 H3 H4 H5 H6 UL OL LI A STRONG EM DEL CODE PRE BLOCKQUOTE TABLE THEAD TBODY TR TH TD IMG INPUT").split(" "));
  const escape = (t) => String(t ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  let parser = null;
  function render(md, { picture, onLink } = {}) {
    parser ||= new window.marked.Marked({ gfm: true, renderer: { html: (t) => { const raw = typeof t === "string" ? t : t.text; return /^<br\s*\/?>$/i.test(raw.trim()) ? "<br>" : escape(raw); } } });
    const tpl = document.createElement("template");
    tpl.innerHTML = parser.parse(String(md));
    for (const n of [...tpl.content.querySelectorAll("*")]) {
      if (!TAGS.has(n.tagName)) { n.replaceWith(n.textContent || ""); continue; }
      const href = n.getAttribute("href") || "", src = n.getAttribute("src") || "", alt = n.getAttribute("alt") || "";
      const checked = n.hasAttribute("checked"), start = n.tagName === "OL" ? n.getAttribute("start") : null;
      for (const a of [...n.attributes]) n.removeAttribute(a.name);
      if (start && /^\d{1,9}$/.test(start)) n.setAttribute("start", start);
      if (n.tagName === "INPUT") n.replaceWith(el("span", { class: "sp-box", role: "img", "aria-label": checked ? "done" : "open" }, checked ? "☑" : "☐"));
      if (n.tagName === "A" && /^(https?:\/\/|mailto:|\/?#)/i.test(href)) {
        n.setAttribute("href", href);
        if (!onLink?.(n)?.inApp) { n.target = "_blank"; n.rel = "noopener noreferrer"; }
      }
      if (n.tagName === "IMG") {
        const own = /^(?:\.\/)?((?:files|assets)\/[\w./-]+\.(?:png|jpe?g|gif|webp|avif))$/i.exec(src);
        if (own && picture && !src.includes("..")) { n.src = picture(own[1]); n.alt = alt; n.loading = "lazy"; n.decoding = "async"; }
        else n.replaceWith(el("span", { class: "sp-no-picture" }, `[picture${alt ? `: ${alt}` : ""}]`));
      }
    }
    const box = el("div", { class: "sp-md" });
    box.append(tpl.content);
    // `#C9A35B` shows its colour, and so does a ▇ in the same row of a table.
    for (const c of box.querySelectorAll("code")) {
      const hex = c.textContent.trim();
      if (!/^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i.test(hex) || c.closest("pre")) continue;
      c.prepend(el("span", { class: "sp-chip", style: `background:${hex}`, "aria-hidden": "true" }));
      for (const td of c.closest("tr")?.cells || []) if (/^[▇█■▉◼]+$/.test(td.textContent.trim())) td.style.color = hex;
    }
    for (const t of box.querySelectorAll("table")) { const w = el("div", { class: "sp-wide" }); t.before(w); w.append(t); }
    return box;
  }

  // ─── the text of a block as it is read, and where each character stands ───
  const SKIP = "del.sp-del, .sp-skip";
  const LINES = "P,LI,H1,H2,H3,H4,H5,H6,TD,TH,PRE,BLOCKQUOTE,DIV";
  function textNodes(root) {
    const out = [], walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT, {
      acceptNode: (n) => (n.nodeType === 1 ? (n.matches(SKIP) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_SKIP) : NodeFilter.FILTER_ACCEPT) });
    while (walk.nextNode()) out.push(walk.currentNode);
    return out;
  }
  function index(root) {
    let text = "", line = null;
    const at = [];
    for (const node of textNodes(root)) {
      const here = node.parentElement.closest(LINES);
      if (here !== line && text && !text.endsWith(" ")) { text += " "; at.push([node, 0]); }
      line = here;
      for (let i = 0; i < node.data.length; i++) {
        const space = /\s/.test(node.data[i]);
        if (space && (!text || text.endsWith(" "))) continue;
        text += space ? " " : node.data[i];
        at.push([node, i]);
      }
    }
    return { text, at };
  }

  // ─── passages ───
  // The selection as parts, one for each block it touches.
  function anchorOf(range, bodies) {
    const parts = [];
    for (const [block, body] of bodies) {
      if (!range.intersectsNode(body)) continue;
      const { text, at } = index(body);
      let from = -1, to = -1;
      at.forEach(([node, i], n) => {
        if (range.comparePoint(node, i) >= 0 && range.comparePoint(node, Math.min(i + 1, node.length)) <= 0) { if (from < 0) from = n; to = n + 1; }
      });
      if (from < 0) continue;
      while (text[from] === " " && from < to) from++;
      while (text[to - 1] === " " && to > from) to--;
      if (to > from) parts.push({ block, quote: text.slice(from, to), start: from, before: text.slice(Math.max(0, from - CONTEXT), from), behind: text.slice(to, to + CONTEXT) });
    }
    return parts.length ? { parts } : null;
  }
  const quoteOf = (anchor) => (anchor?.parts || []).map((p) => p.quote).filter(Boolean).join(" … ");
  const alike = (a, b) => { let n = 0; while (n < a.length && n < b.length && a[n] === b[n]) n++; return n; };
  const backwards = (t) => [...t].reverse().join("");
  // Where a part stands now: in its block, else anywhere; the surroundings decide between several.
  // Short words need their surroundings to agree. Two equally good places: it isn't found.
  function locate(part, bodies) {
    const look = (block, body) => {
      const { text, at } = index(body), found = [];
      for (let n = text.indexOf(part.quote); n >= 0; n = text.indexOf(part.quote, n + 1)) {
        const score = alike(backwards(part.before || ""), backwards(text.slice(0, n))) + alike(part.behind || "", text.slice(n + part.quote.length));
        if (part.quote.length >= 12 || score >= 3 || text === part.quote) found.push({ block, body, at, from: n, to: n + part.quote.length, score, far: Math.abs(n - part.start) });
      }
      return found;
    };
    const home = bodies.get(part.block);
    if (!part.quote) return home ? { block: part.block, body: home } : null;
    let found = home ? look(part.block, home) : [];
    const there = found.length > 0;
    if (!there) for (const [block, body] of bodies) if (block !== part.block) found.push(...look(block, body));
    found.sort((a, b) => b.score - a.score || (there ? a.far - b.far : 0));
    if (found.length > 1 && found[0].score === found[1].score && (!there || found[0].far === found[1].far)) return null;
    return found[0] || null;
  }
  function paint(spot, comment) {
    const runs = [];
    for (let n = spot.from; n < spot.to; n++) {
      const [node, i] = spot.at[n], last = runs[runs.length - 1];
      if (last?.node === node) last.to = i + 1;
      else runs.push({ node, from: i, to: i + 1 });
    }
    for (const { node, from, to } of runs.reverse()) {
      if (!node.data.slice(from, to).trim()) continue;
      const rest = from ? node.splitText(from) : node;
      if (to - from < rest.length) rest.splitText(to - from);
      const mark = el("mark", { class: "sp-mark", "data-comment": comment });
      rest.replaceWith(mark); mark.append(rest);
    }
  }

  // ─── what is different, word by word ───
  const WORD = /[\p{L}\p{M}\p{N}_]+|[^\s\p{L}\p{M}\p{N}_]/gu;
  function tokens(root) {
    const out = [];
    for (const node of textNodes(root)) {
      let form = "";
      for (let n = node.parentElement; n && n !== root; n = n.parentElement) if (/^(A|STRONG|EM|CODE|DEL)$/.test(n.tagName)) form += `${n.tagName}${n.getAttribute("href") || ""};`;
      for (const m of node.data.matchAll(WORD)) out.push({ node, from: m.index, to: m.index + m[0].length, text: m[0], key: `${m[0]}\n${form}` });
    }
    return out;
  }
  // → [[same?, a from, a to, b from, b to], …], or null if it is too much to compare
  function compare(a, b) {
    let head = 0, tail = 0;
    while (head < a.length && head < b.length && a[head].key === b[head].key) head++;
    while (tail < a.length - head && tail < b.length - head && a[a.length - 1 - tail].key === b[b.length - 1 - tail].key) tail++;
    const n = a.length - head - tail, m = b.length - head - tail, w = m + 1;
    if (n * m > 6e6) return null;
    const len = new Uint16Array((n + 1) * w);
    for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--)
      len[i * w + j] = a[head + i].key === b[head + j].key ? len[(i + 1) * w + j + 1] + 1 : Math.max(len[(i + 1) * w + j], len[i * w + j + 1]);
    const same = [];
    for (let k = 0; k < head; k++) same.push([k, k]);
    for (let i = 0, j = 0; i < n && j < m;) {
      if (a[head + i].key === b[head + j].key) { same.push([head + i, head + j]); i++; j++; }
      else if (len[(i + 1) * w + j] >= len[i * w + j + 1]) i++;
      else j++;
    }
    for (let k = tail; k > 0; k--) same.push([a.length - k, b.length - k]);
    // Runs; a lone word or comma that stayed between two changes goes with them, so that it reads as phrases.
    const runs = [];
    for (const [i, j] of same) {
      const last = runs[runs.length - 1];
      if (last && last[1] === i && last[3] === j) { last[1]++; last[3]++; } else runs.push([i, i + 1, j, j + 1]);
    }
    const kept = runs.filter(([i, to, j], k) => {
      const edge = (i === 0 && j === 0) || (to === a.length && runs[k][3] === b.length);
      const letters = a.slice(i, to).filter((t) => /[\p{L}\p{N}]/u.test(t.text)).length;
      return edge || letters > 1 || (letters === 1 && to - i > 2);
    });
    const out = [];
    let i = 0, j = 0;
    for (const [i1, i2, j1, j2] of [...kept, [a.length, a.length, b.length, b.length]]) {
      if (i1 > i || j1 > j) out.push([false, i, i1, j, j1]);
      if (i2 > i1) out.push([true, i1, i2, j1, j2]);
      i = i2; j = j2;
    }
    return out;
  }
  const shape = (root) => [...root.querySelectorAll("table")].map((t) => [...t.rows].map((r) => r.cells.length).join()).join("|") + root.querySelectorAll("img").length;
  // ``was`` → ``md`` as one block with the changes marked in it; if most of it is different, one above the other.
  function difference(was, md, opts) {
    const before = render(was, opts), after = render(md, opts);
    const a = tokens(before), b = tokens(after), steps = shape(before) === shape(after) ? compare(a, b) : null;
    const moved = (steps || []).filter((s) => !s[0]).reduce((n, s) => n + s[2] - s[1] + s[4] - s[3], 0);
    if (!steps || !moved || moved > (a.length + b.length) * 0.5) {
      if (steps && !moved && a.length) return el("div", {}, el("p", { class: "sp-tag sp-skip" }, "Only the formatting is different."), after);
      return el("div", {},
        el("div", { class: "sp-before sp-skip" }, el("span", { class: "sp-tag" }, "Before"), before),
        el("div", { class: "sp-after" }, el("span", { class: "sp-tag sp-skip" }, "Now"), after));
    }
    const gone = (i1, i2) => {
      let text = "";
      for (let i = i1; i < i2; i++) {
        const t = a[i], p = a[i - 1];
        if (i > i1) text += p.node === t.node ? t.node.data.slice(p.to, t.from) : " ";
        text += t.text;
      }
      return el("del", { class: "sp-del" }, text);
    };
    for (const [same, i1, i2, j1, j2] of steps.reverse()) {
      if (same) continue;
      let first = null;
      for (let end = j2; end > j1;) {
        let start = end - 1;
        while (start > j1 && b[start - 1].node === b[end - 1].node) start--;
        const { node, from } = b[start], to = b[end - 1].to, rest = from ? node.splitText(from) : node;
        if (to - from < rest.length) rest.splitText(to - from);
        first = el("ins", { class: "sp-ins" });
        rest.replaceWith(first); first.append(rest);
        end = start;
      }
      if (i2 > i1) {
        const d = gone(i1, i2);
        const put = (next) => { const p = next.previousSibling; next.before(...(p?.nodeType === 3 && /\S$/.test(p.data) ? [" "] : []), d, ...(/^\s*[,.;:!?)\]]/.test(next.textContent) ? [] : [" "])); };
        if (first) put(first);
        else if (b[j1]) { const t = b[j1]; put(t.from ? t.node.splitText(t.from) : t.node); }
        else if (b.length) { const t = b[b.length - 1]; if (t.to < t.node.length) t.node.splitText(t.to); t.node.after(" ", d); }
        else after.append(d);
      }
    }
    return after;
  }
  // Of a long text only the sentences that are different; "…" stands for the rest. Does nothing where that
  // wouldn't save much. → was anything left out?
  const LONG = 320, AROUND = 140;
  function shorten(root) {
    const nodes = [], walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let text = "", line = null;
    const edges = [];
    while (walk.nextNode()) {
      const n = walk.currentNode, here = n.parentElement.closest(LINES);
      if (here !== line) { text += "\n"; line = here; }
      nodes.push([n, text.length]);
      if (n.parentElement.closest(".sp-ins, .sp-del")) edges.push([text.length, text.length + n.length]);
      text += n.data;
    }
    if (text.length < LONG || !edges.length || root.querySelector(".sp-before, table, pre")) return false;
    const keep = edges.map(([from, to]) => {
      const before = text.slice(Math.max(0, from - AROUND), from), after = text.slice(to, to + AROUND);
      const start = [...before.matchAll(/[.!?]\s+|\n/g)].at(-1), end = /[.!?](?=\s|$)|\n/.exec(after);
      return [start ? from - before.length + start.index + start[0].length : from - before.length + (from > AROUND ? before.search(/\s/) + 1 : 0),
        end ? to + end.index + end[0].length : to + (after.length < AROUND ? after.length : after.lastIndexOf(" "))];
    });
    const stays = (i) => keep.some(([from, to]) => i >= from && i < to);
    let cut = 0;
    for (let i = 0; i < text.length; i++) if (!stays(i)) cut++;
    if (cut < text.length / 3) return false;
    let gap = false;
    for (const [n, at] of nodes) {
      let out = "";
      for (let i = 0; i < n.length; i++) {
        if (stays(at + i)) { if (gap) out += out || at ? " … " : "… "; gap = false; out += n.data[i]; } else if (n.data[i].trim()) gap = true;
      }
      n.data = out;
    }
    if (gap) nodes.findLast(([n]) => n.data)?.[0].after(" …");
    for (const n of [...root.querySelectorAll("li, p, h1, h2, h3, h4, h5, h6, blockquote, ul, ol")].reverse()) if (!n.textContent.trim()) n.remove();
    return true;
  }
  // The same list src/core/pages.py makes for the owner's last look, between any two versions.
  function between(old, now) {
    const was = new Map(old.blocks.map((b) => [b.id, b.md])), here = new Set(now.blocks.map((b) => b.id));
    const out = old.title === now.title ? [] : [{ id: "title", what: "title", was: old.title }];
    const gone = new Map();
    let after = "";
    for (const b of old.blocks) {
      if (here.has(b.id)) after = b.id;
      else gone.set(after, [...(gone.get(after) || []), { id: b.id, what: "removed", was: b.md, after }]);
    }
    out.push(...(gone.get("") || []));
    for (const b of now.blocks) {
      if (!was.has(b.id)) out.push({ id: b.id, what: "new" });
      else if (was.get(b.id) !== b.md) out.push({ id: b.id, what: "changed", was: was.get(b.id) });
      out.push(...(gone.get(b.id) || []));
    }
    return out;
  }

  // ─── what was written and hasn't arrived yet: kept on this device ───
  class Outbox {
    constructor(page) { this.key = `sp:out:${page}`; this.rows = []; try { this.rows = JSON.parse(localStorage.getItem(this.key)) || []; } catch { /* nothing kept */ } this.kept = true; }
    store() {
      try { if (this.rows.length) localStorage.setItem(this.key, JSON.stringify(this.rows)); else localStorage.removeItem(this.key); this.kept = true; }
      catch { this.kept = false; }
    }
    // One entry for each go at typing: the last words count.
    put(id, what, body) {
      const had = this.rows.find((r) => r.id === id);
      if (had) Object.assign(had, { what, body, n: had.n + 1, bad: "" }); else this.rows.push({ id, what, body, n: 1, bad: "" });
      this.store();
    }
    drop(id, n) { this.rows = this.rows.filter((r) => r.id !== id || (n && r.n !== n)); this.store(); }
  }

  // ─── the page ───
  function mount(host, opts) {
    const { page, source } = opts;
    let agent = opts.agent || "Alice";
    const how = { picture: (src) => source.picture(page, src), onLink: opts.onLink };
    const out = new Outbox(page);
    const root = el("section", { class: "sp", "aria-label": "Page" });
    const top = el("div", { class: "sp-top" }), main = el("div", { class: "sp-main" }), dock = el("div", { class: "sp-dock", hidden: true });
    const live = el("p", { class: "sp-hear", role: "status" });
    root.append(top, main, dock, live);
    host.replaceChildren(root);

    let p = null;              // the page as the server last gave it
    let looking = null;        // null: the page; "history"; or {n, old}: an old version, compared with ``old``
    let versions = [];
    let picked = null;         // {block, anchor}: what the buttons are about; no anchor: the whole block
    let writing = null;        // {block | after, edit, key, base, text, was}: the block being typed in
    let saying = null;         // {block, anchor}: the comment being written beside the text
    let marks = true;          // are the changes shown?
    let status = "", problem = "", note = null, most = 0;
    let read = "", failed = "", sending = false, dead = false, narrow = false, pollT = 0, saveT = 0, noteT = 0, want = opts.comment || "";
    const shown = new Map();   // block element by key, with what it was built from
    const lastRead = (() => { try { return localStorage.getItem(`sp:read:${page}`) || ""; } catch { return ""; } })();

    // ── talking to the server ──
    function take(next) {
      if (!next || next.same || dead) return;
      const first = !p;
      if (p && next.rev < p.rev) return;      // an answer that was overtaken
      p = next;
      if (next.agent) agent = next.agent;
      if (first && p.new) act("opened", {}, true);
      if (first || next.changes.length > most) most = next.changes.length;
      if (!next.changes.length) most = 0;
      draw();
      opts.onTitle?.(p.title);
      const text = `${p.version} ${p.updated}`;
      if (text !== read) { read = text; opts.onText?.(); }
      if (want && there(want)) { const c = want; want = ""; requestAnimationFrame(() => show(c, true)); }
    }
    const there = (id) => p?.comments.some((c) => c.id === id || c.replies.some((r) => r.id === id));
    // What should be shown isn't there, not even in the newest state: then the thread it was in.
    async function search() {
      await load();
      if (!want || dead || !p || document.hidden) return;      // hidden: nothing was asked for; it is when they look
      const c = want.split(".")[0];
      want = "";
      if (there(c)) requestAnimationFrame(() => show(c, true));
    }
    async function load() {
      clearTimeout(pollT);
      if (dead) return;
      if (!document.hidden) {
        try { take(await source.view(page, p?.tag)); failed = ""; }
        catch (e) { trouble(e); }
        flush();
      }
      clearTimeout(pollT);
      if (!dead) pollT = setTimeout(load, POLL_MS);
    }
    function trouble(e) {
      if (e.status === 401) opts.onSignedOut?.();
      failed = e.status === 404 ? "This page isn't there any more." : e.status === 401 ? "You are signed out." : e.status ? e.message : "No connection.";
      if (!p) main.replaceChildren(el("p", { class: "sp-problem" }, failed, " ", button("Try again", load)));
      else head();
    }
    async function act(what, body, quiet = false) {
      try {
        const done = await source.act(page, what, body);
        problem = "";
        take(done.page);
        return done.result || {};
      } catch (e) {
        if (!quiet) { problem = e.status ? e.message : "No connection, so nothing was changed. Try again in a moment."; draw(); }
        if (e.status === 401) opts.onSignedOut?.();
        return null;
      }
    }
    // Sends what was typed, in the order it was written.
    async function flush() {
      if (sending || dead) return;
      sending = true;
      try {
        for (let row; (row = out.rows.find((r) => !r.bad));) {
          const { id, n, what, body } = row;
          head();
          let done;
          try { done = await source.act(page, what, body); }
          catch (e) {
            if (e.status === 401) opts.onSignedOut?.();
            if (!e.status || e.status === 401 || e.status >= 500) { failed = e.status === 401 ? "You are signed out." : "No connection."; setTimeout(flush, AGAIN_MS); break; }
            row.bad = e.message; out.store(); problem = `Not saved: ${e.message}`; break;
          }
          failed = "";
          out.drop(id, n);
          if (done.result?.saved === "beside") say("This part was changed on another device meanwhile. Your words are kept beside it: choose which to use.");
          take(done.page);
        }
      } finally { sending = false; if (!dead) head(); }
    }
    function say(text, undo) {
      clearTimeout(noteT);
      note = { text, undo };
      live.textContent = text;
      noteT = setTimeout(() => { note = null; drawDock(); }, NOTE_MS);
      drawDock();
    }

    // ── typing ──
    function startWriting(block) {
      finish();
      const b = p.blocks.find((x) => x.id === block);
      const row = out.rows.find((r) => r.what === "edit" && r.body.block === block);
      writing = { block, edit: row?.body.edit || newKey(), base: row?.body.base ?? b.rev, text: row?.body.md ?? b.md, was: b.md };
      picked = saying = null;
      draw();
      focusText();
    }
    function startAdding(after) {
      finish();
      writing = { after, key: newKey(), text: "", was: "" };
      picked = saying = null;
      draw();
      focusText();
    }
    function focusText() {
      const t = main.querySelector(".sp-writing textarea, .sp-saying textarea");
      if (!t) return;
      t.focus({ preventScroll: true });
      t.setSelectionRange(t.value.length, t.value.length);
      const r = t.getBoundingClientRect();
      if (r.top < 70 || r.bottom > innerHeight * 0.6) toMiddle(t);
    }
    function keep(done) {
      const w = writing;
      if (!w) return;
      if (w.block) {
        if (w.text === w.was && !w.touched) return;
        w.touched = true;
        const at = p.blocks.findIndex((b) => b.id === w.block);
        out.put(w.edit, "edit", { block: w.block, md: w.text, base: w.base, edit: w.edit, done, after: at > 0 ? p.blocks[at - 1].id : "" });
      } else if (done && w.text.trim()) { out.drop(`${w.key}-draft`); out.put(w.key, "add", { after: w.after, md: w.text, key: w.key }); }
    }
    function typed(text) {
      writing.text = text;
      if (writing.block) keep(false);
      else { try { localStorage.setItem(`sp:new:${page}`, JSON.stringify({ after: writing.after, text })); } catch { /* not kept */ } }
      clearTimeout(saveT);
      saveT = setTimeout(flush, SAVE_MS);
      head();
    }
    function finish() {
      if (!writing) return;
      clearTimeout(saveT);
      keep(true);
      if (!writing.block) { try { localStorage.removeItem(`sp:new:${page}`); } catch { /* fine */ } }
      const w = writing, b = w.block && p.blocks.find((x) => x.id === w.block);
      writing = null;
      if (b && w.touched) b.md = w.text;      // until the server has it
      draw();
      flush();
    }

    // ── comments ──
    function startComment(block, anchor) {
      finish();
      saying = { block, anchor: anchor || { parts: [{ block, quote: "", start: 0, before: "", behind: "" }] } };
      picked = null;
      getSelection()?.removeAllRanges();
      draw();
      focusText();
    }
    function sendComment(text, anchor, to) {
      text = text.trim();
      if (!text) return false;
      const key = newKey();
      out.put(key, "comment", { text, key, ...(anchor ? { anchor } : {}), ...(to ? { to } : {}) });
      saying = null;
      draw();
      flush();
      live.textContent = `Sent to ${agent}.`;
      return true;
    }
    // ``arriving``: they come from outside. Then it jumps: a browser drops a smooth scroll that begins while it loads.
    function show(id, arriving = false) {
      if (dead) return;
      if (!there(id)) { want = id; search(); return; }         // a notification can be ahead of the page
      if (looking) { looking = null; draw(); }
      const c = p.comments.find((x) => x.id === String(id).split(".")[0]);
      // Unfold the way down to it.
      let inside = false;
      for (let m = c.replies.find((r) => r.id === id); m; m = c.replies.find((r) => r.id === m.to)) inside = folded.delete(m.to) || inside;
      if (inside) redraw();
      const n = root.querySelector(id === c.id ? `[data-thread="${c.id}"]` : `[data-message="${CSS.escape(id)}"]`) || root.querySelector(`[data-thread="${c.id}"]`);
      n.closest("details")?.setAttribute("open", "");
      // Its own words in the middle: with everything below it, it can be higher than the screen.
      const said = n.querySelector(".sp-said") || n;
      if (arriving) stayAt(said); else toMiddle(said);
      flash([n]);
      n.focus({ preventScroll: true });
    }
    /** To the middle, and there again when a picture above has come, until they scroll themselves. A browser that is
     *  still loading can go back to the top after the first time, so there are a few. */
    function stayAt(n) {
      const theirs = new AbortController(), { signal } = theirs;
      const go = () => { if (n.isConnected && !signal.aborted) n.scrollIntoView({ block: "center" }); };
      for (const what of ["wheel", "touchstart", "pointerdown", "keydown"]) window.addEventListener(what, () => theirs.abort(), { signal, passive: true });
      for (const img of main.querySelectorAll("img")) if (!img.complete) img.addEventListener("load", go, { once: true, signal });
      go();
      for (const ms of [100, 400, 1000, 1600]) setTimeout(go, ms);
    }
    function showPassage(c) {
      const spot = (c.anchor?.parts || []).map((x) => locate(x, bodies())).find(Boolean);
      if (!spot) return;
      let found = [...main.querySelectorAll(`mark[data-comment="${c.id}"]`)];
      if (!found.length) found = [spot.body.closest(".sp-block")];
      toMiddle(found[0]); flash(found);
    }

    // ── drawing ──
    const bodies = () => new Map([...main.querySelectorAll(".sp-block[data-block] > .sp-body")].map((n) => [n.parentElement.dataset.block, n]));
    const open = (c) => c.state !== "done";
    const who = (by) => (by === "owner" ? "You" : agent);

    function draw() {
      if (dead || !p) return;
      root.classList.toggle("sp-reading", !!looking);
      head();
      if (looking) { drawPast(); drawDock(); return; }
      const keys = [], put = (key, sig, build) => {
        keys.push(key);
        const had = shown.get(key), s = JSON.stringify(sig);
        if (had && had.sig === s && had.node.isConnected) return had.node;
        const node = build();
        node.dataset.key = key;
        shown.set(key, { sig: s, node });
        return node;
      };
      const change = new Map(marks ? p.changes.map((c) => [`${c.what === "removed" ? "gone:" : ""}${c.id}`, c]) : []);
      const at = new Map();    // where each comment's passage is now; needs the blocks to be there
      const rows = [];
      const beside = (after, where) => {
        for (const c of p.changes) if (marks && c.what === "removed" && c.after === after) rows.push(put(`gone:${c.id}`, c, () => goneRow(c)));
        if (writing && !writing.block && writing.after === after) rows.push(put(`new:${writing.key}`, 1, () => editor()));
        if (where) for (const o of p.offers) if (o.block === after) rows.push(put(`offer:${o.id}`, [o, p.blocks.find((b) => b.id === o.block)?.md], () => offerRow(o)));
        if (where && saying?.block === after) rows.push(put(`say:${after}`, saying.anchor, () => composer()));
      };
      if (change.has("title")) rows.push(put("title", change.get("title"), () => titleRow(change.get("title"))));
      beside("", false);
      for (const o of p.offers) if (!p.blocks.some((b) => b.id === o.block)) rows.push(put(`offer:${o.id}`, o, () => offerRow(o)));
      for (const b of p.blocks) {
        const sending = out.rows.find((r) => r.what === "edit" && r.body.block === b.id);
        const md = sending && writing?.block !== b.id ? sending.body.md : b.md;
        if (writing?.block === b.id) rows.push(put(`b:${b.id}`, ["writing", writing.edit], () => editor()));
        else rows.push(put(`b:${b.id}`, [md, b.kind, change.get(b.id), b.by, p.comments.filter(open).map((c) => [c.id, c.anchor])], () => blockRow(b, md, change.get(b.id))));
        beside(b.id, true);
      }
      if (!p.blocks.length && !writing) rows.push(el("p", { class: "sp-quiet" }, "Nothing here yet."));
      rows.push(put("write", [p.blocks.at(-1)?.id || "", !!writing], () => el("p", { class: "sp-end" }, button("+ Write something", () => startAdding(p.blocks.at(-1)?.id || ""), { class: "sp-btn sp-quiet-btn" }))));
      const typing = main.querySelector(".sp-comments")?.contains(document.activeElement) ? document.activeElement : null;
      const text = [...main.querySelectorAll(".sp-comments textarea")].map((t) => [t.dataset.to, t.value, t.selectionStart]);
      arrange(main, [...rows, put("comments", "always", () => el("section", { class: "sp-comments", "aria-label": "Comments" }))]);
      for (const key of [...shown.keys()]) if (!keys.includes(key)) shown.delete(key);
      for (const c of p.comments) at.set(c.id, (c.anchor?.parts || []).map((x) => locate(x, bodies())));
      markAll(at);
      drawComments(at, text, typing?.dataset.to);
      for (const n of main.querySelectorAll(".sp-block")) n.classList.toggle("sp-picked", picked?.block === n.dataset.block);
      drawDock();
    }
    // Put these nodes there, and touch only what is different: a field in use keeps its keyboard.
    function arrange(box, nodes) {
      const want = new Set(nodes);
      for (const n of [...box.childNodes]) if (!want.has(n)) n.remove();
      nodes.forEach((n, i) => { if (box.childNodes[i] !== n) box.insertBefore(n, box.childNodes[i] || null); });
    }

    function head() {
      if (dead || !p) return;
      const waiting = out.rows.filter((r) => !r.bad).length, bad = out.rows.some((r) => r.bad);
      const now = failed && waiting ? `${failed} ${out.kept ? "What you wrote is kept on this device." : "Don't close this page yet."}`
        : failed ? failed : bad ? "Something wasn't saved" : waiting || (writing?.touched && sending) ? "Saving…" : writing?.touched || status ? "Saved" : "";
      if (waiting) status = "x";
      const sig = JSON.stringify([p.title, p.version, p.updated, p.by, p.away, p.blocks[0]?.md, now, problem, looking, out.rows.map((r) => r.bad), ago(p.updated)]);
      if (top.dataset.sig === sig) return;
      top.dataset.sig = sig;
      // A text that begins with its title has it once.
      const first = /^#\s+(.+?)\s*$/.exec(p.blocks[0]?.md || ""), same = !looking && first?.[1].toLowerCase() === p.title.toLowerCase();
      const last = p.version === 1 ? "made" : "changed";
      fill(top,
        el("div", { class: "sp-bar" },
          looking ? button("← Back to the page", () => { looking = null; draw(); }, { class: "sp-btn sp-back" })
            : opts.onBack && button("← All pages", () => opts.onBack(), { class: "sp-btn sp-back" }),
          el("span", { class: `sp-status${failed || bad ? " sp-warn" : ""}` }, now),
          !looking && button("History", history, { class: "sp-btn" }),
          !looking && el("details", { class: "sp-more" }, el("summary", { "aria-label": "More" }, "⋯"), el("div", { class: "sp-menu" },
            button("Change the title", rename), button(p.away ? "Bring it back" : "Put it away", () => act("put-away", { away: !p.away }))))),
        el("h1", { class: `sp-title${same ? " sp-hear" : ""}` }, looking?.title || p.title),
        el("p", { class: "sp-sub" }, looking ? "" : `Version ${p.version} · ${last} by ${p.by === "owner" ? "you" : agent} ${ago(p.updated)}${p.away ? " · put away" : ""}`),
        problem && el("p", { class: "sp-problem", role: "alert" }, problem, " ", button("OK", () => { problem = ""; head(); })),
        ...out.rows.filter((r) => r.bad).map((r) => el("div", { class: "sp-problem" }, el("p", {}, "These words of yours couldn't be saved:"),
          el("pre", {}, r.body.md ?? r.body.text), button("Try again", () => { r.bad = ""; problem = ""; flush(); }), button("Throw them away", () => { out.drop(r.id); problem = ""; draw(); }))),
      );
    }
    function rename() {
      const h = top.querySelector(".sp-title"), input = el("input", { class: "sp-title-in", maxlength: "120", "aria-label": "Title" });
      input.value = p.title;
      let over = false;
      const end = (save) => { if (over) return; over = true; const t = input.value.trim(); top.dataset.sig = ""; if (save && t && t !== p.title) act("rename", { title: t }); else head(); };
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") end(true); if (e.key === "Escape") { e.stopPropagation(); end(false); } });
      input.addEventListener("blur", () => end(true));
      h.replaceWith(input); input.focus(); input.select();
    }

    const seen = (id) => button("✓ Seen", () => markSeen([id]), { class: "sp-btn sp-seen", "aria-label": "Mark this change as seen" });
    async function markSeen(ids) {
      const r = await act("seen", { rev: p.rev, ...(ids ? { ids } : {}) });
      if (!r) return;
      say(r.newer ? "Something changed again just now, and is still marked." : ids ? "Marked as seen." : "All marked as seen.",
        r.undo && (async () => { note = null; await act("unseen", { key: r.undo }); }));
    }
    const LABEL = { new: "New", changed: "Changed" };
    function blockRow(b, md, change) {
      const body = el("div", { class: "sp-body" });
      try { body.append(change?.what === "changed" ? difference(change.was, md, how) : render(md, how)); }
      catch { body.textContent = md; }
      if (!md.trim()) body.append(el("p", { class: "sp-quiet" }, "(empty)"));
      for (const i of body.querySelectorAll("img")) i.addEventListener("click", (e) => { e.stopPropagation(); if (opts.onPicture) opts.onPicture(i); else window.open(i.src, "_blank", "noopener"); });
      const n = p.comments.filter((c) => open(c) && c.anchor?.parts.some((x) => x.block === b.id)).length;
      return el("div", { class: `sp-block${change ? ` sp-changed sp-${change.what}` : ""}`, "data-block": b.id, "data-change": change ? b.id : null },
        body,
        el("div", { class: "sp-side" },
          n > 0 && button(plural(n, "comment"), () => show(p.comments.find((c) => open(c) && c.anchor?.parts.some((x) => x.block === b.id)).id), { class: "sp-btn sp-count" }),
          change && el("span", { class: "sp-tag" }, LABEL[change.what]), change && seen(b.id)),
        button("⋯", () => pick(b.id), { class: "sp-btn sp-handle", "aria-label": "What to do with this part" }));
    }
    const titleRow = (c) => el("div", { class: "sp-gone", "data-change": "title" }, el("span", {}, "The title was: ", el("del", { class: "sp-del" }, c.was)), !looking && seen("title"));
    function goneRow(c) {
      const text = el("div", { class: "sp-before", hidden: true }, render(c.was, how));
      const row = el("div", { class: "sp-gone", "data-change": c.id }, el("span", {}, "Taken out: ", el("del", { class: "sp-del" }, words(render(c.was).textContent, 60))),
        button("Show", (e) => { text.hidden = !text.hidden; e.target.textContent = text.hidden ? "Show" : "Hide"; }), !looking && seen(c.id), text);
      return row;
    }
    function offered(b, o) {
      const whole = () => (b && o.do === "set" ? difference(b.md, o.md, how) : render(o.md, how)), box = el("div", { class: "sp-offered" }, whole());
      if (shorten(box)) box.append(button("Show all of it", () => box.replaceChildren(whole()), { class: "sp-btn sp-v" }));
      return box;
    }
    function offerRow(o) {
      const b = p.blocks.find((x) => x.id === o.block), mine = o.by === "owner";
      const title = mine ? "You wrote this on another device" : o.do === "delete" ? `${agent} suggests taking this part out` : o.do === "add" ? `${agent} suggests adding this` : `${agent} suggests`;
      return el("div", { class: "sp-offer", "data-offer": o.id }, el("p", { class: "sp-tag" }, title),
        o.do === "delete" ? null : offered(b, o),
        o.why && el("p", { class: "sp-why" }, o.why),
        el("div", { class: "sp-row" }, button(o.do === "delete" ? "Take it out" : "Use this", () => act("offer", { offer: o.id, accept: true }), { class: "sp-btn sp-main-btn" }),
          button(mine ? "Throw it away" : "Leave mine", () => act("offer", { offer: o.id, accept: false }))));
    }
    const grow = (t) => { t.style.height = "auto"; t.style.height = `${t.scrollHeight + 2}px`; };
    function editor() {
      const w = writing;
      const t = el("textarea", { class: "sp-text", rows: "1", "aria-label": w.block ? "The text of this part" : "New text", placeholder: w.block ? "" : "Write here" });
      t.value = w.text;
      t.addEventListener("input", () => { grow(t); typed(t.value); });
      t.addEventListener("blur", flush);
      t.addEventListener("keydown", (e) => { if (e.key === "Escape" || (e.key === "Enter" && (e.metaKey || e.ctrlKey))) { e.preventDefault(); e.stopPropagation(); finish(); } });
      requestAnimationFrame(() => grow(t));
      return el("div", { class: "sp-writing", "data-block": w.block || null }, t, el("div", { class: "sp-row" },
        button("Done", finish, { class: "sp-btn sp-main-btn" }),
        button(w.block ? "As it was" : "Cancel", () => { t.value = w.was; if (w.block) { if (w.touched) typed(w.was); } else w.text = ""; finish(); }),
        el("span", { class: "sp-hint" }, "Saved by itself")));
    }
    function box(to, label, placeholder, send) {
      const t = el("textarea", { class: "sp-text", rows: "2", maxlength: String(MAX_COMMENT), "data-to": to, "aria-label": label, placeholder });
      const go = button("Send", () => { const text = t.value; t.value = ""; if (send(text)) grow(t); else t.value = text; }, { class: "sp-btn sp-main-btn" });
      t.addEventListener("input", () => grow(t));
      t.addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); go.click(); } });
      return [t, go];
    }
    function composer() {
      const s = saying, quote = quoteOf(s.anchor);
      const [t, go] = box("new", "Your comment", `What should ${agent} do here?`, (text) => sendComment(text, s.anchor));
      t.addEventListener("keydown", (e) => { if (e.key === "Escape") { e.stopPropagation(); saying = null; draw(); } });
      return el("div", { class: "sp-saying" }, quote && el("blockquote", { class: "sp-quote" }, words(quote, 220)), t,
        el("div", { class: "sp-row" }, go, button("Cancel", () => { saying = null; draw(); })));
    }

    // Passages with an open comment are marked; where the comment is about a whole block, the block is.
    function markAll(at) {
      for (const m of [...main.querySelectorAll("mark.sp-mark")]) { const up = m.parentNode; m.replaceWith(...m.childNodes); up.normalize(); }
      for (const n of main.querySelectorAll(".sp-about")) n.classList.remove("sp-about");
      for (const c of p.comments.filter(open)) for (const part of c.anchor?.parts || []) {
        const spot = locate(part, bodies());
        if (spot?.at) paint(spot, c.id);
        else spot?.body.parentElement.classList.add("sp-about");
      }
      return at;
    }
    const state = (c) => ({ waiting: `Waiting for ${agent}`, working: `${agent} is on it`, done: "Done", failed: "Not answered" })[c.state];
    // A thread is a tree: each reply stands under the message it answers. The first levels are indented; what
    // is deeper stays at the same edge, where a phone has room for it, and says whom it answers.
    const DEEP = 3, folded = new Set();
    let answering = "";
    const under = (c, id) => c.replies.filter((r) => r.to === id);
    const below = (c, id) => under(c, id).reduce((n, r) => n + 1 + below(c, r.id), 0);
    const redraw = () => { drawn = ""; draw(); };
    function message(c, m, depth, extra = []) {
      const mine = m === c || m.by === "owner", n = below(c, m.id), hidden = folded.has(m.id);
      const fold = () => { if (!folded.delete(m.id)) folded.add(m.id); redraw(); };
      const to = depth > DEEP && (m.to === c.id ? c : c.replies.find((r) => r.id === m.to));
      const reply = answering === m.id && box(m.id, `Your reply to ${mine ? "yourself" : agent}`, `Your reply to ${mine ? "this" : agent}`, (text) => { answering = ""; return sendComment(text, null, m.id); });
      return el("div", { class: `sp-msg sp-by-${mine ? "owner" : "alice"}`, "data-message": m.id, tabindex: "-1" },
        el("p", { class: "sp-meta" }, m !== c && !mine && lastRead && m.at > lastRead && el("b", { class: "sp-state" }, "New · "),
          n > 0 ? el("button", { type: "button", class: "sp-name", onclick: fold, "aria-expanded": String(!hidden), "aria-label": `${mine ? "You" : agent}, ${hidden ? "show" : "hide"} ${plural(n, "reply", "replies")}` }, mine ? "You" : agent)
            : el("b", {}, mine ? "You" : agent), ` · ${ago(m.at)}`, m === c && [" · ", v(c.version)], m.made && [" · made ", v(m.made)]),
        to && el("p", { class: "sp-to" }, `to ${to === c || to.by === "owner" ? "you" : agent}: “${words(to.text, 50)}”`),
        el("div", { class: "sp-said" }, mine ? m.text : render(m.text, how)), ...extra,
        el("div", { class: "sp-row sp-turns" },
          (n > 1 || hidden) && button(`${hidden ? "▸ Show" : "▾ Hide"} ${plural(n, "reply", "replies")}`, fold, { class: "sp-btn sp-fold", "aria-expanded": String(!hidden) }),
          answering !== m.id && button("Reply", () => { answering = m.id; redraw(); focusOn(`[data-to="${m.id}"]`); }, { class: "sp-btn sp-answer", "aria-label": `Reply to ${mine ? "your message" : agent}` })),
        reply && el("div", { class: "sp-replying" }, reply[0], el("div", { class: "sp-row" }, reply[1], button("Cancel", () => { answering = ""; redraw(); }))),
        n > 0 && !hidden && el("div", { class: depth < DEEP ? "sp-kids" : "sp-kids sp-flat" },
          depth < DEEP && el("button", { type: "button", class: "sp-line", tabindex: "-1", "aria-hidden": "true", onclick: fold }), under(c, m.id).map((r) => message(c, r, depth + 1))));
    }
    const v = (n, text = `v${n}`) => button(text, () => past(n), { class: "sp-btn sp-v", "aria-label": `Version ${n}` });
    function focusOn(what) { const t = main.querySelector(what); if (!t) return; t.focus({ preventScroll: true }); toMiddle(t); }
    function thread(c, at) {
      const quote = quoteOf(c.anchor), spots = at.get(c.id) || [], found = spots.filter(Boolean).length;
      const lost = spots.length && !found;
      const long = c.state === "working" && Date.now() - Date.parse(c.since) > 30 * 60000;
      return el("article", { class: `sp-thread sp-is-${c.state}`, "data-thread": c.id, tabindex: "-1", "aria-label": `Comment: ${words(c.text, 60)}` },
        quote && el("button", { type: "button", onclick: () => showPassage(c), class: "sp-quote", disabled: lost, title: lost ? null : "Show it in the text" }, words(quote, 200)),
        !quote && c.anchor && !lost && el("button", { type: "button", onclick: () => showPassage(c), class: "sp-quote" }, "About one part of the page"),
        lost && el("p", { class: "sp-tag sp-lost" }, quote ? "Passage changed since. " : "That part is gone. ", v(c.version, `See it in version ${c.version}`)),
        found > 0 && found < spots.length && el("p", { class: "sp-tag sp-lost" }, "Part of the passage has changed since."),
        el("div", { class: "sp-row sp-stands" }, el("b", { class: "sp-state" }, state(c)),
          (c.state === "failed" || long) && button("Ask again", () => act("ask-again", { comment: c.id }), { class: "sp-btn sp-seen" }),
          open(c) && button("It's done", () => act("close-comment", { comment: c.id }), { class: "sp-btn sp-seen" })),
        message(c, c, 0));
    }
    let drawn = "";
    function drawComments(at, texts, focus) {
      const box2 = main.querySelector(".sp-comments"), unsent = out.rows.filter((r) => r.what === "comment");
      const sig = JSON.stringify([p.comments, [...at].map(([k, s]) => [k, s.map(Boolean)]), unsent, p.version, Math.floor(Date.now() / 60000)]);
      if (sig === drawn && box2.childElementCount) return;
      // Not while a word is being put together on a phone's keyboard.
      if (box2.dataset.busy && sig !== drawn) return;
      drawn = sig;
      const openOnes = p.comments.filter(open), done = p.comments.filter((c) => !open(c)).reverse();
      const unfolded = box2.querySelector(".sp-older")?.open;
      const [t, go] = box("page", "Comment on the whole page", `Say something about the whole page to ${agent}`, (text) => sendComment(text, null));
      t.addEventListener("compositionstart", () => { box2.dataset.busy = "1"; });
      t.addEventListener("compositionend", () => { delete box2.dataset.busy; });
      fill(box2, el("h2", {}, "Comments", openOnes.length > 0 && el("span", { class: "sp-tag" }, `${openOnes.length} open`)),
        ...openOnes.map((c) => thread(c, at)),
        ...unsent.map((r) => el("article", { class: "sp-thread" }, el("p", { class: "sp-said" }, r.body.text), el("p", { class: "sp-meta" }, "Not sent yet, kept on this device"))),
        ...done.slice(0, 3).map((c) => thread(c, at)),
        done.length > 3 && el("details", { class: "sp-older", open: unfolded }, el("summary", {}, `Older, done (${done.length - 3})`), ...done.slice(3).map((c) => thread(c, at))),
        el("div", { class: "sp-whole" }, t, el("div", { class: "sp-row" }, go)));
      for (const [to, text, caret] of texts) {
        const f = [...box2.querySelectorAll("textarea")].find((x) => x.dataset.to === to);
        if (!f) continue;
        f.value = text; if (text) grow(f);
        if (focus === to) { f.focus({ preventScroll: true }); f.setSelectionRange(caret, caret); }
      }
    }

    // ── the buttons for a part: at the lower edge on a phone, beside the text on a computer ──
    function pick(block, anchor = null) {
      if (looking || writing?.block === block) return;
      picked = !anchor && picked?.block === block && !picked.anchor ? null : { block, anchor };
      for (const n of main.querySelectorAll(".sp-block")) n.classList.toggle("sp-picked", picked?.block === n.dataset.block);
      drawDock();
    }
    function tools() {
      const { block, anchor } = picked, b = p.blocks.find((x) => x.id === block);
      if (!b) { picked = null; return []; }
      const text = quoteOf(anchor) || main.querySelector(`.sp-block[data-block="${block}"] > .sp-body`) && index(bodies().get(block)).text || "";
      const long = anchor && (quoteOf(anchor).length > MAX_QUOTE || anchor.parts.length > MAX_PARTS);
      return [
        long ? el("span", { class: "sp-hint" }, "Select less to comment") : button("Comment", () => startComment(block, anchor), { class: "sp-btn sp-main-btn" }),
        !anchor && button("Edit", () => startWriting(block)),
        opts.onQuote && button("Quote in chat", () => { picked = null; drawDock(); opts.onQuote({ page, title: p.title, block, text: words(text, MAX_QUOTE) }); }),
        !anchor && el("details", { class: "sp-more sp-up" }, el("summary", { "aria-label": "More" }, "⋯"), el("div", { class: "sp-menu" },
          button("Write below", () => startAdding(block)),
          button("Delete this part", async () => { picked = null; if (await act("remove", { block, base: b.rev })) say("Deleted. It is still in the history."); }, { class: "sp-btn sp-danger" }))),
        button("✕", () => { picked = null; getSelection()?.removeAllRanges(); draw(); }, { "aria-label": "Close" }),
      ];
    }
    const beside = el("div", { class: "sp-tools", role: "toolbar", "aria-label": "What to do with this part", hidden: true });
    root.append(beside);
    // A tap on a button must not take the selection away before it is used.
    for (const n of [dock, beside]) n.addEventListener("mousedown", (e) => { if (!e.target.closest("summary")) e.preventDefault(); });
    function drawDock() {
      if (dead || !p) return;
      const left = looking ? 0 : p.changes.length, row = picked && !looking ? tools() : [];
      beside.hidden = narrow || !row.length;
      if (!beside.hidden) {
        beside.replaceChildren(...row.filter(Boolean));
        const sel = getSelection(), area = picked.anchor && sel?.rangeCount ? sel.getRangeAt(0).getBoundingClientRect() : main.querySelector(`.sp-block[data-block="${picked.block}"]`).getBoundingClientRect();
        const r = root.getBoundingClientRect();
        beside.style.top = `${area.bottom - r.top + 4}px`;
        beside.style.left = `${Math.max(0, Math.min((picked.anchor ? area.left : area.left + 12) - r.left, r.width - beside.offsetWidth - 4))}px`;
      }
      let kids = [];
      if (narrow && row.length) kids = row;
      else if (note) kids = [el("span", { class: "sp-hint" }, note.text), note.undo && button("Undo", note.undo, { class: "sp-btn sp-main-btn" })];
      else if (left && !writing && !saying && !answering) {
        kids = [el("span", { class: "sp-hint sp-left" }, most > left ? `${left} of ${most} left` : plural(left, "change")),
          button("Next", next, { "aria-label": "To the next change" }),
          button(marks ? "Hide" : "Show", () => { marks = !marks; draw(); }, { "aria-label": marks ? "Show the page without marks" : "Show what changed" }),
          button("All seen", () => markSeen(null), { class: "sp-btn sp-main-btn" })];
      }
      dock.hidden = !kids.length;
      dock.replaceChildren(...kids.filter(Boolean));
    }
    function next() {
      if (!marks) { marks = true; draw(); }
      const all = [...main.querySelectorAll("[data-change]")], middle = innerHeight / 2;
      const to = all.find((n) => n.getBoundingClientRect().top > middle + 4 && n !== next.last) || all[0];
      if (to) { next.last = to; toMiddle(to); flash([to]); }
    }

    // ── old versions ──
    const WHY = (v) => ({ created: "the page was made", comment: v.said ? `after your comment “${words(v.said, 50)}”` : "after a comment", chat: "from the chat", edit: "written in the page",
      offer: "suggestion used", restore: `version ${v.restored} once more` }[v.why] || "");
    async function history() {
      finish();
      picked = saying = null;
      try { versions = (await source.versions(page)).versions; } catch (e) { trouble(e); return; }
      looking = "history";
      draw();
      toTop();
    }
    const toTop = () => { const r = root.getBoundingClientRect(); if (r.top < 0) root.scrollIntoView({ block: "start" }); };
    const kept = new Map();
    const version = async (n) => { if (!kept.has(n)) kept.set(n, await source.version(page, n)); return kept.get(n); };
    async function past(n, old = null) {
      try {
        if (!versions.length || versions[0].n < p.version) versions = (await source.versions(page)).versions;
        const v = await version(n), than = old ? await version(old) : null;
        looking = { n, old, v, than, title: v.title };
      } catch (e) { problem = e.status ? e.message : "No connection."; }
      picked = saying = null;
      draw();
      toTop();
    }
    function drawPast() {
      shown.clear(); drawn = "";
      if (looking === "history") {
        main.replaceChildren(el("h2", {}, "History"), el("ol", { class: "sp-versions" }, versions.map((v, i) => el("li", {},
          button([el("b", {}, `Version ${v.n}`), i === 0 && el("span", { class: "sp-tag" }, "now"), el("span", { class: "sp-meta" }, `${who(v.by)}, ${ago(v.at)}`),
            el("span", { class: "sp-why" }, v.note || WHY(v))], () => past(v.n, versions[i + 1]?.n || null), { class: "sp-btn sp-version" })))));
        return;
      }
      const { n, old, v, than } = looking, about = versions.find((x) => x.n === n) || v;
      const choose = (label, value, run, none) => el("label", {}, `${label} `, el("select", { onchange: (e) => run(Number(e.target.value)) },
        none && el("option", { value: "0", selected: !value }, "nothing"), versions.map((x) => el("option", { value: x.n, selected: x.n === value }, `version ${x.n}${x.n === p.version ? " (now)" : ""}`))));
      const changed = than ? between(than, v) : [], of = new Map(changed.filter((c) => c.what === "new" || c.what === "changed").map((c) => [c.id, c]));
      const gone = (after) => changed.filter((c) => c.what === "removed" && c.after === after).map(goneRow);
      fill(main,
        el("div", { class: "sp-past" }, el("p", {}, `${who(about.by)}, ${ago(about.at)}: ${about.note || WHY(about)}`),
          el("div", { class: "sp-row" }, choose("Show", n, (x) => past(x, old === x ? null : old)), choose("compared with", old, (x) => past(n, x || null), true)),
          el("div", { class: "sp-row" }, n !== p.version && button("Restore this version", async () => {
            if (await act("restore", { version: n })) { looking = null; draw(); say(`Version ${n} is back, as version ${p.version}. Nothing is lost: the others are in the history.`); } }, { class: "sp-btn sp-main-btn" }),
          button("All versions", history))),
        ...changed.filter((c) => c.what === "title").map(titleRow), ...gone(""),
        ...v.blocks.flatMap((b) => {
          const c = of.get(b.id);
          return [el("div", { class: `sp-block${c ? ` sp-changed sp-${c.what}` : ""}` }, el("div", { class: "sp-body" }, c?.what === "changed" ? difference(c.was, b.md, how) : render(b.md, how)),
            c && el("div", { class: "sp-side" }, el("span", { class: "sp-tag" }, LABEL[c.what]))), ...gone(b.id)];
        }),
        than && !changed.length && el("p", { class: "sp-quiet" }, "These two read the same."));
    }

    // ── what the fingers do ──
    main.addEventListener("click", (e) => {
      if (looking || e.defaultPrevented) return;
      const mark = e.target.closest("mark.sp-mark");
      if (e.target.closest("a, button, textarea, input, select, summary")) return;
      if (String(getSelection() || "").trim()) return;
      if (mark) { show(mark.dataset.comment); return; }
      const block = e.target.closest(".sp-block[data-block]");
      if (block) pick(block.dataset.block);
      else if (picked) { picked = null; draw(); }
    });
    let selT = 0;
    function selected() {
      clearTimeout(selT);
      selT = setTimeout(() => {
        if (dead || looking || !p) return;
        const s = getSelection(), r = s?.rangeCount && !s.isCollapsed ? s.getRangeAt(0) : null;
        if (!r || !main.contains(r.commonAncestorContainer) || main.querySelector(".sp-comments")?.contains(r.startContainer)) {
          if (picked?.anchor) { picked = null; drawDock(); }
          return;
        }
        const anchor = anchorOf(r, bodies());
        if (anchor) { picked = { block: anchor.parts.at(-1).block, anchor }; drawDock(); }
      }, 250);
    }
    const keys = (e) => { if (e.key === "Escape" && picked) { picked = null; draw(); } };
    const back = () => { if (!document.hidden) (want ? search : load)(); else if (writing) { keep(false); flush(); } };
    const leaving = () => { if (writing) keep(false); try { localStorage.setItem(`sp:read:${page}`, new Date().toISOString().slice(0, 19) + "+00:00"); } catch { /* fine */ } };
    const online = () => { failed = ""; flush(); load(); };
    document.addEventListener("selectionchange", selected);
    document.addEventListener("visibilitychange", back);
    root.addEventListener("keydown", keys);
    window.addEventListener("online", online);
    window.addEventListener("pagehide", leaving);
    const size = new ResizeObserver(() => { const now = root.clientWidth < NARROW; if (now !== narrow) { narrow = now; root.classList.toggle("sp-narrow", now); drawDock(); } });
    size.observe(root);
    // What an earlier visit began to add and didn't finish.
    const unfinished = () => { try { const d = JSON.parse(localStorage.getItem(`sp:new:${page}`)); if (d?.text?.trim() && !writing) { writing = { after: p.blocks.some((b) => b.id === d.after) ? d.after : p.blocks.at(-1)?.id || "", key: newKey(), text: d.text, was: "" }; draw(); } } catch { /* nothing */ } };
    main.append(el("p", { class: "sp-quiet" }, "Loading…"));
    search().then(() => { if (p && !dead) unfinished(); });

    return {
      show, refresh: load,
      destroy() {
        if (dead) return;
        if (p) finish();
        leaving();
        dead = true;
        for (const t of [pollT, saveT, noteT, selT]) clearTimeout(t);
        size.disconnect();
        document.removeEventListener("selectionchange", selected);
        document.removeEventListener("visibilitychange", back);
        window.removeEventListener("online", online);
        window.removeEventListener("pagehide", leaving);
        root.remove();
      },
    };
  }

  // ─── the list of pages ───
  function mountList(host, { source, onOpen, onSignedOut, agent = "Alice" }) {
    let dead = false, timer = 0, sig = "";
    const list = el("div", { class: "sp-list" }), root = el("section", { class: "sp", "aria-label": "Documents" });
    const title = el("input", { maxlength: "120", placeholder: "What is it called?", "aria-label": "Title of the new page" });
    const err = el("p", { class: "sp-problem", hidden: true });
    const make = el("form", { class: "sp-row sp-make", hidden: true }, title, el("button", { class: "sp-btn sp-main-btn" }, "Make it"));
    make.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!title.value.trim()) return;
      try { const { id } = await source.create(title.value.trim(), ""); title.value = ""; onOpen(id); }
      catch (x) { err.hidden = false; err.textContent = x.status ? x.message : "No connection. Try again in a moment."; }
    });
    const card = (x) => {
      const state = [x.new && "New", x.changes && plural(x.changes, "change"), x.offers && plural(x.offers, "suggestion"), x.failed && `${plural(x.failed, "comment")} not answered`].filter(Boolean);
      return el("li", {}, button([el("b", {}, x.title), x.start && el("span", { class: "sp-why" }, x.start),
        el("span", { class: "sp-meta" }, state.map((s) => el("span", { class: "sp-tag sp-news" }, s)), x.waiting > 0 && el("span", { class: "sp-tag" }, `${plural(x.waiting, "comment")} with ${agent}`),
          ` ${x.by === "owner" ? "you" : agent}, ${ago(x.updated)}`)], () => onOpen(x.id), { class: "sp-btn sp-card", "data-slug": x.id }));
    };
    async function load() {
      clearTimeout(timer);
      if (dead) return;
      if (!document.hidden) {
        try {
          const got = await source.list(), { pages } = got;
          agent = got.agent || agent;
          const s = JSON.stringify([pages, Math.floor(Date.now() / 60000)]);
          err.hidden = true;
          if (s !== sig && !dead) {
            sig = s;
            const here = pages.filter((x) => !x.away), away = pages.filter((x) => x.away), was = list.querySelector("details")?.open;
            what.textContent = pages.length ? `Documents you and ${agent} write together.` : "";
            list.replaceChildren(here.length ? el("ul", {}, here.map(card)) : el("p", { class: "sp-quiet" }, `A page is a text you and ${agent} write together: a plan, a list, a draft. Ask ${agent} to write something down with you, or begin one with “New page”.`),
              ...(away.length ? [el("details", { open: was }, el("summary", {}, `Put away (${away.length})`), el("ul", {}, away.map(card)))] : []));
          }
        } catch (e) { if (e.status === 401) onSignedOut?.(); err.hidden = false; err.textContent = e.status ? e.message : "No connection."; }
      }
      if (!dead) timer = setTimeout(load, POLL_MS);
    }
    const what = el("p", { class: "sp-sub" });
    root.append(el("div", { class: "sp-bar" }, what,
      button("New page", () => { make.hidden = !make.hidden; if (!make.hidden) title.focus(); })), make, err, list);
    host.replaceChildren(root);
    load();
    return { refresh: load, destroy() { dead = true; clearTimeout(timer); root.remove(); } };
  }

  // ─── pages kept by the app ───
  function http(base) {
    async function ask(path, body) {
      let r;
      try {
        r = await fetch(base + path, { credentials: "same-origin", ...(body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}) });
      } catch { throw Object.assign(new Error("No connection."), { status: 0 }); }
      const data = await r.json().catch(() => null);
      if (!r.ok) throw Object.assign(new Error(typeof data?.detail === "string" ? data.detail : `The server answered ${r.status}.`), { status: r.status });
      if (!data) throw Object.assign(new Error("No connection."), { status: 0 });
      return data;
    }
    const of = encodeURIComponent;
    return {
      list: () => ask(""), create: (title, text) => ask("", { title, text }),
      view: (page, tag) => ask(`/${of(page)}${tag ? `?tag=${of(tag)}` : ""}`),
      versions: (page) => ask(`/${of(page)}/versions`), version: (page, n) => ask(`/${of(page)}/versions/${n}`),
      act: (page, what, body) => ask(`/${of(page)}/${what}`, body), picture: (page, src) => (src.startsWith("assets/") ? `/api/nav/asset/${src.slice(7)}` : `${base}/${of(page)}/${src}`),
    };
  }

  window.AlicePage = { mount, mountList, http, render, difference, shorten, anchorOf, locate };
})();
