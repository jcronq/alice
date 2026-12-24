// <alice-tabs> — shared dynamic tab bar for Alice web surfaces.
//
// Vanilla web component, Shadow DOM, zero framework deps. Keyboard
// a11y to the WAI-ARIA tabs pattern. Pure logic lives in
// ./tabs-helpers.js so unit tests can exercise it under node.
//
// Slotted content is the source of truth:
//
//   <alice-tabs>
//     <section data-tab="Chat">...</section>
//     <section data-tab="Config">...</section>
//     <section data-tab="Services">...</section>
//   </alice-tabs>
//
// Each slotted child becomes one tab. The visible button label comes
// from `data-tab` (or `data-tab-label` for a prettier override).
//
// Attributes (all optional, strings):
//   active        currently active tab key                 default = first key
//   orientation   "horizontal" | "vertical"                default "horizontal"
//   addable       show "+" button (any truthy value)       default off
//   reorderable   allow drag-reorder                       default off
//   closeable     show X on each tab                       default off
//
// Methods:
//   setActive(key)  — programmatic activation (fires tab-change)
//   refresh()       — rescan slotted children, redraw
//
// Events (CustomEvent, bubbles=true, composed=true):
//   tab-change   detail: {key, previous}         user switched tabs
//   tab-add      detail: {}                      user clicked +
//   tab-close    detail: {key}                   user clicked X on a tab
//   tab-reorder  detail: {order}                 user drag-reordered
//
// No globals. Component is independent per instance.

import {
  collectTabs,
  resolveActiveKey,
  navKeyIntent,
  reorder,
  orderChanged,
  attrTruthy,
  indexOfKey,
  normaliseOrientation,
} from "./tabs-helpers.js";

const HTML = `
<div class="shell" part="shell">
  <div class="tablist" role="tablist" part="tablist">
    <div class="tabs" part="tabs"></div>
    <button type="button" class="btn-add" part="btn-add" hidden
            aria-label="Add tab" title="Add tab">+</button>
  </div>
  <div class="panels" part="panels">
    <slot></slot>
  </div>
</div>
`;

const STYLE = `
:host {
  display: block;
  --at-bg: var(--bg, #0f1116);
  --at-fg: var(--fg, #e8e8ea);
  --at-muted: var(--muted, #8a8a95);
  --at-border: var(--border, rgba(255,255,255,0.08));
  --at-accent: var(--accent, #3a5f8f);
  --at-accent-fg: var(--accent-fg, #fff);
  --at-active-bg: var(--active-bg, rgba(58,95,143,0.18));
  --at-hover-bg: var(--hover-bg, rgba(255,255,255,0.04));
  --at-radius: 8px;
  --at-pad: 10px;
  --at-sans: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
  color: var(--at-fg);
  font-family: var(--at-sans);
  box-sizing: border-box;
}
*, *::before, *::after { box-sizing: inherit; }
.shell {
  display: flex;
  flex-direction: column;
  min-height: 0;
  height: 100%;
  background: var(--at-bg);
}
:host([orientation="vertical"]) .shell {
  flex-direction: row;
}
.tablist {
  display: flex;
  flex-direction: row;
  align-items: stretch;
  gap: 2px;
  border-bottom: 1px solid var(--at-border);
  padding: 0 var(--at-pad);
  min-height: 36px;
  overflow-x: auto;
  scrollbar-width: thin;
}
:host([orientation="vertical"]) .tablist {
  flex-direction: column;
  border-bottom: 0;
  border-right: 1px solid var(--at-border);
  padding: var(--at-pad) 0;
  min-height: 0;
  min-width: 140px;
  overflow-x: visible;
  overflow-y: auto;
}
.tabs {
  display: flex;
  flex-direction: row;
  gap: 2px;
  flex: 1;
  min-width: 0;
}
:host([orientation="vertical"]) .tabs {
  flex-direction: column;
  flex: 1;
}
.tab {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  background: transparent;
  color: var(--at-muted);
  border: 0;
  border-bottom: 2px solid transparent;
  padding: 8px 12px;
  cursor: pointer;
  font: inherit;
  font-size: 0.9rem;
  white-space: nowrap;
  border-radius: var(--at-radius) var(--at-radius) 0 0;
  transition: background 120ms ease, color 120ms ease, border-color 120ms ease;
}
:host([orientation="vertical"]) .tab {
  border-bottom: 0;
  border-left: 2px solid transparent;
  border-radius: 0 var(--at-radius) var(--at-radius) 0;
  justify-content: flex-start;
  width: 100%;
}
.tab:hover { background: var(--at-hover-bg); color: var(--at-fg); }
.tab:focus-visible {
  outline: 2px solid var(--at-accent);
  outline-offset: -2px;
}
.tab[aria-selected="true"] {
  color: var(--at-fg);
  background: var(--at-active-bg);
  border-bottom-color: var(--at-accent);
}
:host([orientation="vertical"]) .tab[aria-selected="true"] {
  border-left-color: var(--at-accent);
  border-bottom-color: transparent;
}
.tab[data-dragging="true"] { opacity: 0.5; }
.tab[data-drop-target="true"] {
  background: var(--at-active-bg);
}
.tab .close {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 16px;
  height: 16px;
  border-radius: 50%;
  background: transparent;
  color: inherit;
  border: 0;
  padding: 0;
  cursor: pointer;
  font-size: 0.8rem;
  opacity: 0.7;
}
.tab .close:hover { background: rgba(255,255,255,0.15); opacity: 1; }
.btn-add {
  background: transparent;
  color: var(--at-muted);
  border: 0;
  cursor: pointer;
  font: inherit;
  font-size: 1.1rem;
  padding: 0 10px;
  align-self: center;
  border-radius: var(--at-radius);
}
.btn-add:hover { background: var(--at-hover-bg); color: var(--at-fg); }
.btn-add[hidden] { display: none; }
.panels {
  flex: 1;
  min-height: 0;
  min-width: 0;
  overflow: auto;
  position: relative;
}
::slotted(*) {
  display: none;
}
::slotted([data-tab-active=""]) {
  display: block;
}
`;

const SHEET = (() => {
  if (typeof CSSStyleSheet !== "undefined" &&
      "replaceSync" in CSSStyleSheet.prototype) {
    const s = new CSSStyleSheet();
    s.replaceSync(STYLE);
    return s;
  }
  return null;
})();

class AliceTabs extends HTMLElement {
  static get observedAttributes() {
    return ["active", "orientation", "addable", "reorderable", "closeable"];
  }

  constructor() {
    super();
    this._root = this.attachShadow({ mode: "open" });
    if (SHEET) {
      this._root.adoptedStyleSheets = [SHEET];
      this._root.innerHTML = HTML;
    } else {
      this._root.innerHTML = `<style>${STYLE}</style>` + HTML;
    }
    this._tabsEl = this._root.querySelector(".tabs");
    this._addBtn = this._root.querySelector(".btn-add");
    this._slot = this._root.querySelector("slot");
    this._tabs = [];              // {key,label,el,index}
    this._activeKey = null;       // string | null
    this._focusedIndex = 0;       // number — index in filtered list
    this._dragKey = null;         // key currently being dragged
    this._bootstrapped = false;
  }

  connectedCallback() {
    this._addBtn.addEventListener("click", this._onAdd);
    this._tabsEl.addEventListener("click", this._onTabsClick);
    this._tabsEl.addEventListener("keydown", this._onKeyDown);
    this._slot.addEventListener("slotchange", this._onSlotChange);
    this._bootstrapped = true;
    this.refresh();
  }

  disconnectedCallback() {
    this._addBtn.removeEventListener("click", this._onAdd);
    this._tabsEl.removeEventListener("click", this._onTabsClick);
    this._tabsEl.removeEventListener("keydown", this._onKeyDown);
    this._slot.removeEventListener("slotchange", this._onSlotChange);
  }

  attributeChangedCallback(name, oldV, newV) {
    if (!this._bootstrapped || oldV === newV) return;
    if (name === "active") {
      // External change — reflect without re-emitting tab-change.
      this._activeKey = resolveActiveKey(newV, this._tabs);
      this._applyActive();
    } else {
      // Orientation / addable / reorderable / closeable all trigger
      // a redraw; the DOM structure may need new buttons.
      this.refresh();
    }
  }

  // --- public API -------------------------------------------------

  refresh() {
    this._tabs = collectTabs(this.children);
    const wanted = this.getAttribute("active") || this._activeKey;
    const resolved = resolveActiveKey(wanted, this._tabs);
    this._activeKey = resolved;
    this._focusedIndex = Math.max(0, indexOfKey(this._tabs, resolved));
    this._render();
  }

  setActive(key) {
    // Rescan so programmatic activation sees children added this tick
    // (slotchange fires async, after this call's microtask).
    this._tabs = collectTabs(this.children);
    const resolved = resolveActiveKey(key, this._tabs);
    if (resolved == null || resolved === this._activeKey) {
      this._applyActive();
      return;
    }
    const previous = this._activeKey;
    this._activeKey = resolved;
    this._focusedIndex = indexOfKey(this._tabs, resolved);
    this.setAttribute("active", resolved);
    this._render();
    this._emit("tab-change", { key: resolved, previous });
  }

  get active() { return this._activeKey; }
  set active(v) { this.setActive(v); }

  // --- internals --------------------------------------------------

  _render() {
    // Rebuilding the buttons drops keyboard focus; put it back at the end.
    const hadFocus = this._tabsEl.contains(this.shadowRoot.activeElement);
    this._tabsEl.innerHTML = "";
    const orientation = normaliseOrientation(this.getAttribute("orientation"));
    this._tabsEl.setAttribute("aria-orientation", orientation);
    const showAdd = attrTruthy(this.getAttribute("addable"));
    const showClose = attrTruthy(this.getAttribute("closeable"));
    const allowReorder = attrTruthy(this.getAttribute("reorderable"));
    this._addBtn.hidden = !showAdd;

    this._tabs.forEach((t, i) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tab";
      btn.setAttribute("role", "tab");
      btn.setAttribute("data-key", t.key);
      btn.setAttribute("tabindex", t.key === this._activeKey ? "0" : "-1");
      btn.setAttribute("aria-selected", t.key === this._activeKey ? "true" : "false");
      btn.id = this._tabButtonId(t.key);
      const panelId = this._panelId(t.key);
      btn.setAttribute("aria-controls", panelId);

      const label = document.createElement("span");
      label.className = "label";
      label.textContent = t.label;
      btn.appendChild(label);

      if (showClose) {
        const x = document.createElement("button");
        x.type = "button";
        x.className = "close";
        x.setAttribute("aria-label", `Close ${t.label}`);
        x.setAttribute("data-close-key", t.key);
        x.textContent = "×";  // ×
        btn.appendChild(x);
      }

      if (allowReorder) {
        btn.setAttribute("draggable", "true");
        btn.addEventListener("dragstart", this._onDragStart);
        btn.addEventListener("dragover", this._onDragOver);
        btn.addEventListener("dragleave", this._onDragLeave);
        btn.addEventListener("drop", this._onDrop);
        btn.addEventListener("dragend", this._onDragEnd);
      }

      // Slotted panel gets ARIA wiring regardless of style; display is
      // handled by ::slotted([data-tab-active=""]) CSS, see STYLE above.
      try {
        t.el.id = t.el.id || panelId;
        t.el.setAttribute("role", "tabpanel");
        t.el.setAttribute("aria-labelledby", btn.id);
      } catch (_err) { /* ignore — slotted node may not support setAttribute */ }

      this._tabsEl.appendChild(btn);
    });

    this._applyActive();
    if (hadFocus) this._focusIndex(this._focusedIndex);
  }

  _applyActive() {
    const active = this._activeKey;
    // Tab buttons
    for (const btn of this._tabsEl.querySelectorAll(".tab")) {
      const k = btn.getAttribute("data-key");
      const on = k === active;
      btn.setAttribute("aria-selected", on ? "true" : "false");
      btn.setAttribute("tabindex", on ? "0" : "-1");
    }
    // Slotted panels — mark via data-tab-active (which CSS targets).
    for (const t of this._tabs) {
      try {
        if (t.key === active) t.el.setAttribute("data-tab-active", "");
        else t.el.removeAttribute("data-tab-active");
      } catch (_err) { /* ignore */ }
    }
  }

  _tabButtonId(key) {
    const safe = String(key).replace(/[^a-zA-Z0-9_-]/g, "_");
    return `at-tab-${safe}`;
  }
  _panelId(key) {
    const safe = String(key).replace(/[^a-zA-Z0-9_-]/g, "_");
    return `at-panel-${safe}`;
  }

  _emit(type, detail) {
    this.dispatchEvent(new CustomEvent(type, {
      detail, bubbles: true, composed: true,
    }));
  }

  _focusIndex(i) {
    const btns = this._tabsEl.querySelectorAll(".tab");
    if (btns.length === 0) return;
    const clamped = Math.max(0, Math.min(i, btns.length - 1));
    this._focusedIndex = clamped;
    const btn = btns[clamped];
    if (btn) {
      for (const b of btns) b.setAttribute("tabindex", "-1");
      btn.setAttribute("tabindex", "0");
      btn.focus();
    }
  }

  _activateFocused() {
    const t = this._tabs[this._focusedIndex];
    if (t) this.setActive(t.key);
  }

  _closeFocused() {
    const t = this._tabs[this._focusedIndex];
    if (!t) return;
    if (!attrTruthy(this.getAttribute("closeable"))) return;
    this._emit("tab-close", { key: t.key });
  }

  // --- event handlers (arrow fn so `this` binds) ------------------

  _onAdd = (ev) => {
    ev.preventDefault();
    this._emit("tab-add", {});
  };

  _onSlotChange = () => {
    this.refresh();
  };

  _onTabsClick = (ev) => {
    const closeEl = ev.target.closest?.("[data-close-key]");
    if (closeEl) {
      ev.stopPropagation();
      const key = closeEl.getAttribute("data-close-key");
      this._emit("tab-close", { key });
      return;
    }
    const tab = ev.target.closest?.(".tab");
    if (!tab) return;
    const key = tab.getAttribute("data-key");
    if (key == null) return;
    this._focusedIndex = indexOfKey(this._tabs, key);
    this.setActive(key);
  };

  _onKeyDown = (ev) => {
    const orientation = normaliseOrientation(this.getAttribute("orientation"));
    const intent = navKeyIntent(ev, orientation, this._focusedIndex, this._tabs.length);
    if (intent.type === "ignore") return;
    ev.preventDefault();
    if (intent.type === "move") {
      this._focusIndex(intent.index);
    } else if (intent.type === "activate") {
      this._activateFocused();
    } else if (intent.type === "close") {
      this._closeFocused();
    }
  };

  // --- drag reorder ----------------------------------------------

  _onDragStart = (ev) => {
    const key = ev.currentTarget.getAttribute("data-key");
    this._dragKey = key;
    ev.currentTarget.setAttribute("data-dragging", "true");
    try {
      ev.dataTransfer.effectAllowed = "move";
      ev.dataTransfer.setData("text/plain", key);
    } catch (_err) { /* some browsers/tests have no dataTransfer */ }
  };

  _onDragOver = (ev) => {
    if (this._dragKey == null) return;
    ev.preventDefault();
    try { ev.dataTransfer.dropEffect = "move"; } catch (_e) {}
    ev.currentTarget.setAttribute("data-drop-target", "true");
  };

  _onDragLeave = (ev) => {
    ev.currentTarget.removeAttribute("data-drop-target");
  };

  _onDrop = (ev) => {
    ev.preventDefault();
    ev.currentTarget.removeAttribute("data-drop-target");
    if (this._dragKey == null) return;
    const overKey = ev.currentTarget.getAttribute("data-key");
    const before = this._tabs.map(t => t.key);
    const toIdx = indexOfKey(this._tabs, overKey);
    const after = reorder(before, this._dragKey, toIdx);
    if (!orderChanged(before, after)) return;
    this._applyOrder(after);
    this._emit("tab-reorder", { order: after.slice() });
  };

  _onDragEnd = (ev) => {
    ev.currentTarget.removeAttribute("data-dragging");
    this._dragKey = null;
    for (const el of this._tabsEl.querySelectorAll("[data-drop-target]")) {
      el.removeAttribute("data-drop-target");
    }
  };

  _applyOrder(keys) {
    // Reorder the slotted children in light-DOM order so the host sees
    // them in the new order on the next refresh. We only move elements
    // we originally collected — slotted-but-not-candidate nodes stay put.
    const byKey = new Map();
    for (const t of this._tabs) byKey.set(t.key, t.el);
    // Remove then re-append in the new order. Light-DOM mutation; the
    // MutationObserver on <slot> will refire slotchange and refresh.
    for (const k of keys) {
      const el = byKey.get(k);
      if (el && el.parentNode === this) this.appendChild(el);
    }
  }
}

if (typeof customElements !== "undefined" && !customElements.get("alice-tabs")) {
  customElements.define("alice-tabs", AliceTabs);
}

export { AliceTabs };
