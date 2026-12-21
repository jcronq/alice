// lightbox.js — full-screen media gallery + "never replace the app window"
// guard. Vanilla ESM, no deps; used by <alice-chat>, reusable by any host
// (mount it into a shadow root or into document.body).
//
// Why the guard: in an installed home-screen app (standalone display mode)
// there is no browser chrome and no back button. A same-window link to a
// file (a Download button, a PDF chip, a link in markdown) replaces the app
// document — iOS shows its bare file viewer and the user is stuck until they
// kill the app (Jason, 2026-12-21). ``guardAppNavigation`` retargets such
// links to ``_blank`` at click time (iOS opens those in a sheet / Safari; the
// app stays put). Images and videos never navigate at all: they open the
// MediaViewer below, which is the only place Download / Share live.
//
// Pure helpers are exported for node tests (tests/test_lightbox_helpers.py).

export function isStandaloneDisplay(win) {
  if (!win) return false;
  try {
    if (win.navigator && win.navigator.standalone === true) return true;
    if (typeof win.matchMedia === "function") {
      for (const mode of ["standalone", "fullscreen"]) {
        if (win.matchMedia(`(display-mode: ${mode})`).matches) return true;
      }
    }
  } catch (_) { /* old engines: not standalone */ }
  return false;
}

// Would following this link (``{href, target}`` = the raw attribute values)
// replace the current document?
export function linkReplacesWindow(link) {
  if (!link) return false;
  const href = String(link.href == null ? "" : link.href).trim();
  if (!href || href.startsWith("#")) return false;
  if (/^(javascript|mailto|tel|sms|facetime):/i.test(href)) return false;
  const t = String(link.target || "").trim().toLowerCase();
  return t === "" || t === "_self" || t === "_top" || t === "_parent";
}

// Bubble-phase click guard on ``root`` (a shadow root or element). Runs after
// the link's own handlers, so links that already preventDefault (image →
// viewer) are left alone. Returns an uninstall function.
export function guardAppNavigation(root, win) {
  const w = win || (typeof window !== "undefined" ? window : null);
  const onClick = (e) => {
    if (e.defaultPrevented || !isStandaloneDisplay(w)) return;
    const path = typeof e.composedPath === "function" ? e.composedPath() : [e.target];
    const a = path.find((n) => n && n.tagName === "A" && n.hasAttribute && n.hasAttribute("href"));
    if (!a) return;
    if (!linkReplacesWindow({href: a.getAttribute("href"), target: a.getAttribute("target")})) return;
    a.setAttribute("target", "_blank");
    a.setAttribute("rel", "noopener");
  };
  root.addEventListener("click", onClick);
  return () => root.removeEventListener("click", onClick);
}

// ── Save via the native share sheet ──
// On a phone, Download → ``Content-Disposition: attachment`` opens iOS's
// "open with" sheet, and in the home-screen app there is no way back from it
// (Jason, 2026-12-21, after the viewer landed). Instead, Download fetches the
// bytes and hands a File to ``navigator.share`` → the native share sheet
// (Save Image / Save to Files / AirDrop), which always returns to the app.
// Desktop browsers keep the plain download.
export const SHARE_MAX_BYTES = 64 * 1024 * 1024;

export function prefersShareSave(win) {
  const nav = win && win.navigator;
  if (!nav || typeof nav.share !== "function" || typeof nav.canShare !== "function") return false;
  if (isStandaloneDisplay(win)) return true;
  try {
    return typeof win.matchMedia === "function"
      && win.matchMedia("(hover: none) and (pointer: coarse)").matches;
  } catch (_) { return false; }
}

// A user dismissing the sheet is not a failure.
export function shareWasCancelled(err) {
  return !!err && err.name === "AbortError";
}

// src -> Promise<File|null> (``.settled`` once known), shared by the bubble
// buttons and the viewer.
const _shareFiles = new Map();

export function shareFileFor(win, src, name, {bytes} = {}) {
  if (!src) return Promise.resolve(null);
  if (_shareFiles.has(src)) return _shareFiles.get(src);
  const nav = win.navigator;
  const FileCtor = win.File || (typeof File !== "undefined" ? File : null);
  const p = (!FileCtor || (Number.isFinite(bytes) && bytes > SHARE_MAX_BYTES))
    ? Promise.resolve(null)
    : win.fetch(src, {credentials: "same-origin"})
      .then((r) => {
        const len = Number(r.headers && r.headers.get && r.headers.get("content-length"));
        if (!r.ok || (len > 0 && len > SHARE_MAX_BYTES)) return null;
        return r.blob();
      })
      .then((b) => {
        if (!b || b.size > SHARE_MAX_BYTES) return null;
        const f = new FileCtor([b], name || "file", {type: b.type || "application/octet-stream"});
        return nav.canShare({files: [f]}) ? f : null;
      })
      .catch(() => null);
  p.then((f) => { p.settled = f; });
  _shareFiles.set(src, p);
  return p;
}

// Make ``a`` (a Download link) save through the share sheet where that is the
// better path. ``getItem()`` → {src, name, bytes?} of what to save (``src`` =
// the inline URL, so the File keeps its real image/* type). Falls back to the
// link's own download when the bytes can't be had (too big, fetch failed,
// files not shareable). Returns an uninstall function.
export function wireShareSave(a, getItem, win) {
  const w = win || window;
  const label = a.querySelector(".dl-label, .lb-label");
  const setState = (state) => {
    a.dataset.share = state;
    if (state === "preparing") a.setAttribute("aria-busy", "true");
    else a.removeAttribute("aria-busy");
    if (label) {
      if (!label.dataset.orig) label.dataset.orig = label.textContent;
      label.textContent = state === "preparing" ? "Preparing…"
        : state === "ready" ? "Save" : label.dataset.orig;
    }
  };
  const share = (f) => w.navigator.share({files: [f], title: f.name}).then(
    () => setState(""),
    (err) => {
      if (shareWasCancelled(err)) { setState(""); return; }
      // Typically NotAllowedError: the tap's activation lapsed while the bytes
      // came down. They're cached now — the next tap shares instantly.
      setState("ready");
    });
  const warm = () => {
    if (!prefersShareSave(w)) return;
    const it = getItem();
    if (it && it.src) shareFileFor(w, it.src, it.name, it);
  };
  const onClick = (e) => {
    if (e.defaultPrevented || !prefersShareSave(w)) return;
    const it = getItem();
    if (!it || !it.src) return;
    const p = shareFileFor(w, it.src, it.name, it);
    if (p.settled === null) return;            // known unshareable → plain download
    e.preventDefault();
    if (p.settled) { share(p.settled); return; }
    if (a.dataset.share === "preparing") return;
    setState("preparing");
    p.then((f) => {
      if (f) share(f);
      else setState("failed");                 // next tap: plain download
    });
  };
  a.addEventListener("pointerdown", warm, {passive: true});
  a.addEventListener("click", onClick);
  return () => {
    a.removeEventListener("pointerdown", warm);
    a.removeEventListener("click", onClick);
  };
}

// ── gesture maths ──
export const GESTURE = {
  lockPx: 10,        // movement before a touch commits to an axis
  pageFrac: 0.18,    // horizontal drag (fraction of width) that pages
  closePx: 80,       // upward drag that closes
  flick: 0.45,       // px/ms — a fast flick pages / closes with less travel
  flickMinPx: 30,
  edgeDamp: 0.3,     // rubber band past the first / last item
  maxScale: 4,
};

export function gestureAxis(dx, dy, lock = GESTURE.lockPx) {
  if (Math.hypot(dx, dy) < lock) return null;
  return Math.abs(dx) > Math.abs(dy) ? "x" : "y";
}

// Index after a horizontal drag of ``dx`` px in ``dt`` ms. Left = next.
export function pageAfterSwipe(dx, dt, width, index, count) {
  const v = Math.abs(dx) / Math.max(dt, 1);
  const far = Math.abs(dx) > width * GESTURE.pageFrac;
  const flick = v > GESTURE.flick && Math.abs(dx) > GESTURE.flickMinPx;
  if (!far && !flick) return index;
  const next = dx < 0 ? index + 1 : index - 1;
  return next < 0 || next >= count ? index : next;
}

// Swipe UP closes (dy < 0). Downward drags never close.
export function closesAfterSwipe(dy, dt) {
  if (dy >= 0) return false;
  const up = -dy;
  return up > GESTURE.closePx || (up / Math.max(dt, 1) > GESTURE.flick && up > GESTURE.flickMinPx);
}

export function edgeResist(dx, index, count) {
  const atStart = index <= 0 && dx > 0;
  const atEnd = index >= count - 1 && dx < 0;
  return atStart || atEnd ? dx * GESTURE.edgeDamp : dx;
}

export function pinchScale(startScale, startDist, dist, max = GESTURE.maxScale) {
  if (!(startDist > 0)) return startScale;
  return Math.min(max, Math.max(1, startScale * (dist / startDist)));
}

// Keep a zoomed image covering its box: translate within ±(scaled - box)/2.
export function clampPan(t, size, scale, box) {
  const lim = Math.max(0, (size * scale - box) / 2);
  return Math.min(lim, Math.max(-lim, t));
}

// ── viewer ──
const DL_ICON = "url(\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M12 3v12M6.5 10.5 12 16l5.5-5.5M4 20h16'/%3E%3C/svg%3E\")";
const SHARE_ICON = "url(\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M12 15V3M7.5 7.5 12 3l4.5 4.5M6 11H5v10h14V11h-1'/%3E%3C/svg%3E\")";

export const MEDIA_VIEWER_CSS = `
.lightbox {
  position: fixed; inset: 0; z-index: 1100;
  background: rgba(0,0,0,0.96);
  color: #fff;
  overflow: hidden;
  overscroll-behavior: contain;
  -webkit-user-select: none; user-select: none;
}
.lightbox[hidden] { display: none; }
.lightbox .lb-stage { position: absolute; inset: 0; touch-action: none; }
.lightbox .lb-track { position: absolute; inset: 0; will-change: transform; }
.lightbox .lb-track.anim, .lightbox .lb-slide.anim { transition: transform 220ms ease-out; }
.lightbox .lb-slide {
  position: absolute; inset: 0;
  box-sizing: border-box;
  display: flex; align-items: center; justify-content: center;
  padding: calc(env(safe-area-inset-top, 0px) + 64px) env(safe-area-inset-right, 0px)
           calc(env(safe-area-inset-bottom, 0px) + 16px) env(safe-area-inset-left, 0px);
}
.lightbox .lb-img, .lightbox .lb-video {
  display: block;
  max-width: 100%; max-height: 100%;
  object-fit: contain;
  transform-origin: center center;
}
/* Long-press → native Save Image / Share on iOS. */
.lightbox .lb-img { -webkit-touch-callout: default; -webkit-user-drag: none; }
.lightbox .lb-video { background: #000; width: 100%; }
.lightbox .lb-bar {
  position: absolute; left: 0; right: 0; top: 0;
  display: flex; align-items: center; gap: 8px;
  padding: calc(env(safe-area-inset-top, 0px) + 8px) calc(env(safe-area-inset-right, 0px) + 10px)
           8px calc(env(safe-area-inset-left, 0px) + 12px);
  background: linear-gradient(rgba(0,0,0,0.7), rgba(0,0,0,0));
  z-index: 2;
}
.lightbox .lb-name {
  flex: 1 1 auto; min-width: 0;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  font-size: 0.85rem; opacity: 0.9;
}
.lightbox .lb-count { flex: 0 0 auto; font-size: 0.8rem; opacity: 0.75; font-variant-numeric: tabular-nums; }
.lightbox .lb-btn {
  box-sizing: border-box;
  flex: 0 0 auto;
  min-width: 48px; min-height: 48px;
  display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  padding: 0 12px;
  border-radius: 24px;
  border: 1px solid rgba(255,255,255,0.4);
  background: rgba(255,255,255,0.16);
  color: #fff;
  font: inherit; font-size: 0.85rem; line-height: 1;
  text-decoration: none;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
}
.lightbox .lb-btn[hidden] { display: none; }
.lightbox .lb-btn:focus-visible, .lightbox .lb-nav:focus-visible { outline: 2px solid #7aa5d6; outline-offset: 2px; }
.lightbox .lb-close { font-size: 1.3rem; padding: 0; width: 48px; }
.lightbox .lb-icon {
  width: 20px; height: 20px; flex: 0 0 20px;
  background: currentColor;
  -webkit-mask: var(--lb-icon) center / contain no-repeat;
  mask: var(--lb-icon) center / contain no-repeat;
}
.lightbox .lb-dl .lb-icon { --lb-icon: ${DL_ICON}; }
.lightbox .lb-share .lb-icon { --lb-icon: ${SHARE_ICON}; }
@media (max-width: 520px) {
  .lightbox .lb-btn { padding: 0; width: 48px; }
  .lightbox .lb-label { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
}
.lightbox .lb-nav {
  position: absolute; top: 50%; z-index: 2;
  width: 52px; height: 52px; margin-top: -26px;
  border-radius: 26px;
  border: 1px solid rgba(255,255,255,0.35);
  background: rgba(0,0,0,0.5);
  color: #fff; font-size: 1.8rem; line-height: 1;
  cursor: pointer;
}
.lightbox .lb-prev { left: calc(env(safe-area-inset-left, 0px) + 12px); }
.lightbox .lb-next { right: calc(env(safe-area-inset-right, 0px) + 12px); }
.lightbox .lb-nav[hidden] { display: none; }
/* Touch screens page by swiping; the arrows are for mouse + keyboard. */
@media (hover: hover) and (pointer: fine) { .lightbox .lb-slide { padding-left: 76px; padding-right: 76px; } }
@media (hover: none) and (pointer: coarse) { .lightbox .lb-nav { display: none; } }
`;

const TEMPLATE = `
<div class="lightbox" part="lightbox" role="dialog" aria-modal="true" aria-label="Media viewer" hidden>
  <div class="lb-stage"><div class="lb-track"></div></div>
  <div class="lb-bar">
    <span class="lb-name"></span>
    <span class="lb-count" aria-live="polite"></span>
    <button type="button" class="lb-btn lb-share" aria-label="Share" title="Share" hidden>
      <span class="lb-icon" aria-hidden="true"></span><span class="lb-label">Share</span>
    </button>
    <a class="lb-btn lb-dl" part="lightbox-download" role="button">
      <span class="lb-icon" aria-hidden="true"></span><span class="lb-label">Download</span>
    </a>
    <button type="button" class="lb-btn lb-close" aria-label="Close" title="Close">✕</button>
  </div>
  <button type="button" class="lb-nav lb-prev" aria-label="Previous">‹</button>
  <button type="button" class="lb-nav lb-next" aria-label="Next">›</button>
</div>`;

// items: [{kind: "image"|"video", src, name, downloadHref?, poster?}]
export class MediaViewer {
  constructor(container, {win} = {}) {
    this.win = win || window;
    const doc = container.ownerDocument || container;
    const style = doc.createElement("style");
    style.textContent = MEDIA_VIEWER_CSS;
    const holder = doc.createElement("div");
    holder.innerHTML = TEMPLATE.trim();
    this.el = holder.firstElementChild;
    container.appendChild(style);
    container.appendChild(this.el);
    this.stage = this.el.querySelector(".lb-stage");
    this.track = this.el.querySelector(".lb-track");
    this.items = [];
    this.index = 0;
    this._z = {s: 1, tx: 0, ty: 0};
    this._g = null;
    this._noClickUntil = 0;
    this._lastTap = null;
    this._onKey = (e) => this._key(e);
    this._wire();
  }

  get isOpen() { return !this.el.hidden; }

  open(items, index = 0, {returnFocus = null} = {}) {
    this.items = (items || []).filter((it) => it && it.src);
    if (!this.items.length) return;
    this.index = Math.min(Math.max(0, index | 0), this.items.length - 1);
    this._returnFocus = returnFocus;
    this.el.style.backgroundColor = "";
    this.el.hidden = false;
    this._render();
    this.win.addEventListener("keydown", this._onKey, true);
    this.el.querySelector(".lb-close").focus({preventScroll: true});
  }

  close() {
    if (!this.isOpen) return;
    this._pauseAll();
    this.el.hidden = true;
    this.track.textContent = "";
    this.el.style.backgroundColor = "";
    this.win.removeEventListener("keydown", this._onKey, true);
    this._g = null;
    const back = this._returnFocus;
    this._returnFocus = null;
    if (back && typeof back.focus === "function") back.focus({preventScroll: true});
  }

  go(index, {animate = true} = {}) {
    if (index < 0 || index >= this.items.length || index === this.index) {
      this._snapTrack();
      return;
    }
    const dir = index > this.index ? -1 : 1;
    this._pauseAll();
    const finish = () => { this.index = index; this._render(); };
    if (!animate) { finish(); return; }
    this.track.classList.add("anim");
    this.track.style.transform = `translateX(${dir * this.stage.clientWidth}px)`;
    setTimeout(finish, 230);
  }

  next() { this.go(this.index + 1); }
  prev() { this.go(this.index - 1); }

  current() { return this.items[this.index] || null; }

  // ── internals ──
  _wire() {
    const q = (s) => this.el.querySelector(s);
    q(".lb-close").addEventListener("click", () => this.close());
    q(".lb-prev").addEventListener("click", () => this.prev());
    q(".lb-next").addEventListener("click", () => this.next());
    q(".lb-share").addEventListener("click", () => this._share());
    // Phones: Download = fetch + native share sheet (Save Image), never the
    // "open with" sheet; desktop: plain download.
    wireShareSave(q(".lb-dl"), () => this.current(), this.win);
    // Tap on the backdrop (not the picture / player) closes.
    this.stage.addEventListener("click", (e) => {
      if (Date.now() < this._noClickUntil) return;
      const t = e.target;
      if (t === this.stage || t === this.track || (t.classList && t.classList.contains("lb-slide"))) this.close();
    });
    this.stage.addEventListener("touchstart", (e) => this._tStart(e), {passive: true});
    this.stage.addEventListener("touchmove", (e) => this._tMove(e), {passive: false});
    this.stage.addEventListener("touchend", (e) => this._tEnd(e), {passive: false});
    this.stage.addEventListener("touchcancel", () => { this._g = null; this._resetDrag(); });
    this.stage.addEventListener("dblclick", (e) => {
      if (e.target.classList && e.target.classList.contains("lb-img")) this._toggleZoom();
    });
    const share = q(".lb-share");
    // Where Download already opens the share sheet, a second Share is noise.
    share.hidden = !(this.win.navigator && typeof this.win.navigator.share === "function")
      || prefersShareSave(this.win);
  }

  _key(e) {
    if (!this.isOpen) return;
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); this.close(); }
    else if (e.key === "ArrowRight") { e.preventDefault(); this.next(); }
    else if (e.key === "ArrowLeft") { e.preventDefault(); this.prev(); }
  }

  _slide(i) {
    const it = this.items[i];
    const doc = this.el.ownerDocument;
    const slide = doc.createElement("div");
    slide.className = "lb-slide" + (i === this.index ? " current" : "");
    slide.style.transform = `translateX(${(i - this.index) * 100}%)`;
    slide.setAttribute("aria-hidden", i === this.index ? "false" : "true");
    if (it.kind === "video") {
      const v = doc.createElement("video");
      v.className = "lb-video";
      v.controls = true;
      v.playsInline = true;
      v.setAttribute("playsinline", "");
      v.preload = i === this.index ? "auto" : "metadata";
      if (it.poster) v.poster = it.poster;
      v.src = it.src;
      v.setAttribute("aria-label", it.name || "video");
      slide.appendChild(v);
    } else {
      const img = doc.createElement("img");
      img.className = "lb-img";
      img.src = it.src;
      img.alt = it.name || "";
      img.draggable = false;
      slide.appendChild(img);
    }
    return slide;
  }

  _render() {
    this._z = {s: 1, tx: 0, ty: 0};
    this.track.classList.remove("anim");
    this.track.style.transform = "";
    this.track.textContent = "";
    for (const i of [this.index - 1, this.index, this.index + 1]) {
      if (i >= 0 && i < this.items.length) this.track.appendChild(this._slide(i));
    }
    const it = this.current();
    const q = (s) => this.el.querySelector(s);
    q(".lb-name").textContent = it.name || "";
    const n = this.items.length;
    q(".lb-count").textContent = n > 1 ? `${this.index + 1} / ${n}` : "";
    q(".lb-prev").hidden = this.index <= 0;
    q(".lb-next").hidden = this.index >= n - 1;
    const dl = q(".lb-dl");
    dl.href = it.downloadHref || it.src;
    dl.setAttribute("download", it.name || "");
    dl.setAttribute("aria-label", "Download " + (it.name || "file"));
    dl.title = "Download " + (it.name || "file");
    // Never navigate the app window, whatever the display mode says.
    if (isStandaloneDisplay(this.win)) { dl.target = "_blank"; dl.rel = "noopener"; }
    else { dl.removeAttribute("target"); dl.removeAttribute("rel"); }
    dl.dataset.share = "";
    dl.removeAttribute("aria-busy");
    const lab = dl.querySelector(".lb-label");
    if (lab.dataset.orig) lab.textContent = lab.dataset.orig;
    this._prefetchShare(it);
  }

  _curSlide() { return this.track.querySelector(".lb-slide.current"); }
  _curMedia() { const s = this._curSlide(); return s && s.firstElementChild; }

  _pauseAll() {
    for (const v of this.track.querySelectorAll("video")) { try { v.pause(); } catch (_) {} }
  }

  // Web Share with the actual file (iOS: Save Image / Save to Files) needs
  // the bytes in hand at tap time (transient activation), so fetch on open.
  // Videos are fetched only when Download / Share is actually pressed.
  _prefetchShare(it) {
    const nav = this.win.navigator;
    if (!nav || typeof nav.canShare !== "function" || it.kind !== "image") return;
    shareFileFor(this.win, it.src, it.name, it);
  }

  _share() {
    const it = this.current();
    const nav = this.win.navigator;
    if (!it || !nav || typeof nav.share !== "function") return;
    let p;
    const ready = typeof nav.canShare === "function" ? shareFileFor(this.win, it.src, it.name, it).settled : null;
    if (ready) p = nav.share({files: [ready], title: it.name});
    else {
      const raw = it.downloadHref || it.src;
      if (/^(blob|data):/i.test(raw)) return;
      p = nav.share({title: it.name, url: new URL(raw, this.win.location.href).href});
    }
    if (p && p.catch) p.catch(() => {});
  }

  // ── touch ──
  _tStart(e) {
    const t0 = e.target;
    // Native video controls own touches on the player.
    if (t0 && t0.tagName === "VIDEO") { this._g = null; return; }
    const ts = e.touches;
    const cur = this.current();
    if (ts.length === 2 && cur && cur.kind === "image") {
      this._g = {mode: "pinch", d0: dist(ts[0], ts[1]), s0: this._z.s};
      return;
    }
    if (ts.length !== 1) { this._g = null; return; }
    const t = ts[0];
    this._g = {
      mode: this._z.s > 1.01 ? "pan" : "pending",
      x0: t.clientX, y0: t.clientY, t0: Date.now(),
      tx0: this._z.tx, ty0: this._z.ty, dx: 0, dy: 0,
      onImg: !!(t0 && t0.classList && t0.classList.contains("lb-img")),
    };
  }

  _tMove(e) {
    const g = this._g;
    if (!g) return;
    const ts = e.touches;
    if (g.mode === "pinch") {
      if (ts.length < 2) return;
      e.preventDefault();
      this._z.s = pinchScale(g.s0, g.d0, dist(ts[0], ts[1]));
      this._applyZoom();
      return;
    }
    const t = ts[0];
    g.dx = t.clientX - g.x0;
    g.dy = t.clientY - g.y0;
    if (g.mode === "pending") {
      const ax = gestureAxis(g.dx, g.dy);
      if (!ax) return;
      g.mode = ax === "x" ? "page" : "close";
    }
    e.preventDefault();
    if (g.mode === "pan") {
      this._z.tx = g.tx0 + g.dx;
      this._z.ty = g.ty0 + g.dy;
      this._applyZoom();
    } else if (g.mode === "page") {
      this.track.classList.remove("anim");
      this.track.style.transform = `translateX(${edgeResist(g.dx, this.index, this.items.length)}px)`;
    } else if (g.mode === "close") {
      const up = Math.min(0, g.dy);
      const s = this._curSlide();
      if (s) { s.classList.remove("anim"); s.style.transform = `translateY(${up}px)`; }
      const h = this.stage.clientHeight || 1;
      this.el.style.backgroundColor = `rgba(0,0,0,${(0.96 * (1 - Math.min(1, -up / (h * 0.6)))).toFixed(3)})`;
    }
  }

  _tEnd(e) {
    const g = this._g;
    if (!g) return;
    if (e.touches.length) {
      if (g.mode === "pinch") { this._g = null; this._noClickUntil = Date.now() + 350; this._settleZoom(); }
      return;
    }
    this._g = null;
    const dt = Date.now() - g.t0;
    if (g.mode === "pinch") { this._noClickUntil = Date.now() + 350; this._settleZoom(); return; }
    if (g.mode === "pan") { this._noClickUntil = Date.now() + 350; return; }
    if (g.mode === "page") {
      this._noClickUntil = Date.now() + 350;
      const ni = pageAfterSwipe(g.dx, dt, this.stage.clientWidth || 1, this.index, this.items.length);
      if (ni === this.index) this._snapTrack(); else this.go(ni);
      return;
    }
    if (g.mode === "close") {
      this._noClickUntil = Date.now() + 350;
      if (closesAfterSwipe(g.dy, dt)) this._swipeClose(); else this._resetDrag(true);
      return;
    }
    // A tap. Double-tap on the picture toggles zoom.
    if (g.onImg) {
      const now = Date.now();
      const last = this._lastTap;
      if (last && now - last.t < 300 && Math.hypot(g.x0 - last.x, g.y0 - last.y) < 30) {
        this._lastTap = null;
        e.preventDefault();
        this._toggleZoom();
        return;
      }
      this._lastTap = {t: now, x: g.x0, y: g.y0};
    }
  }

  _snapTrack() {
    this.track.classList.add("anim");
    this.track.style.transform = "translateX(0px)";
  }

  _resetDrag(animate) {
    const s = this._curSlide();
    if (s) { s.classList.toggle("anim", !!animate); s.style.transform = "translateX(0%)"; }
    this.el.style.backgroundColor = "";
    this._snapTrack();
  }

  _swipeClose() {
    const s = this._curSlide();
    if (s) {
      s.classList.add("anim");
      s.style.transform = `translateY(${-(this.stage.clientHeight || 800)}px)`;
    }
    this.el.style.backgroundColor = "rgba(0,0,0,0)";
    setTimeout(() => this.close(), 200);
  }

  _toggleZoom() {
    if (this._z.s > 1.01) this._z = {s: 1, tx: 0, ty: 0};
    else this._z = {s: 2.5, tx: 0, ty: 0};
    this._applyZoom();
  }

  _settleZoom() {
    if (this._z.s < 1.05) this._z = {s: 1, tx: 0, ty: 0};
    this._applyZoom();
  }

  _applyZoom() {
    const m = this._curMedia();
    if (!m) return;
    const z = this._z;
    const box = this.stage.getBoundingClientRect();
    z.tx = clampPan(z.tx, m.offsetWidth, z.s, box.width);
    z.ty = clampPan(z.ty, m.offsetHeight, z.s, box.height);
    m.style.transform = z.s > 1.001 ? `translate(${z.tx}px, ${z.ty}px) scale(${z.s})` : "";
  }
}

function dist(a, b) {
  return Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);
}
