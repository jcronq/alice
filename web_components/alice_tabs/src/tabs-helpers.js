// tabs-helpers.js — pure logic for <alice-tabs>.
//
// Node- and browser-safe. Zero DOM references so we can unit-test
// behavior in a plain `node` subprocess (matches the alice-chat
// test pattern — see web_components/alice_chat/tests/test_pure_helpers.py).
//
// Everything here is a pure function: inputs → outputs, no side
// effects. The component in alice-tabs.js is the only place that
// touches the DOM.

/**
 * Attribute → key mapping. Tabs are keyed by their `data-tab` string
 * when present, else by their index as a string ("0", "1", ...).
 */
export function tabKey(el, fallbackIndex) {
  if (!el) return null;
  const k = (el.dataset && el.dataset.tab) || el.getAttribute?.("data-tab");
  return k != null && String(k).length > 0 ? String(k) : String(fallbackIndex);
}

/**
 * Human-readable label for a tab. Defaults to the key but a child
 * may override via `data-tab-label`. Used for the visible button
 * text while the key remains stable for events.
 */
export function tabLabel(el, key) {
  if (!el) return key;
  const l = (el.dataset && el.dataset.tabLabel) ||
            el.getAttribute?.("data-tab-label");
  return l && String(l).length > 0 ? String(l) : key;
}

/**
 * Hidden/disabled filter — a tab with `hidden` or `aria-hidden="true"`
 * is skipped by keyboard navigation and is not eligible as the default
 * active tab. `data-tab-disabled` does the same. `null` siblings (eg
 * text nodes) also drop out.
 */
export function isTabCandidate(el) {
  if (!el || el.nodeType !== 1) return false;
  if (el.hidden) return false;
  const aHidden = el.getAttribute?.("aria-hidden");
  if (aHidden === "true") return false;
  const disabled = (el.dataset && el.dataset.tabDisabled) ||
                   el.getAttribute?.("data-tab-disabled");
  if (disabled != null && disabled !== "false") return false;
  return true;
}

/**
 * From a list of slotted children, build the canonical tab list.
 *
 * Returns array of {key, label, el, index}. Skips non-candidates.
 * `index` is the position in the filtered list (not the original
 * DOM order), which is what the keyboard navigator operates on.
 */
export function collectTabs(children) {
  if (!children) return [];
  const list = Array.isArray(children) ? children : Array.from(children);
  const out = [];
  for (let i = 0; i < list.length; i++) {
    const el = list[i];
    if (!isTabCandidate(el)) continue;
    const key = tabKey(el, i);
    const label = tabLabel(el, key);
    out.push({ key, label, el, index: out.length });
  }
  return out;
}

/**
 * Resolve the active key given the current `active` attribute and
 * the canonical tab list.
 *
 *   - If `wanted` matches an existing key, use it.
 *   - Else, fall back to the first tab's key.
 *   - Empty list → null.
 */
export function resolveActiveKey(wanted, tabs) {
  if (!tabs || tabs.length === 0) return null;
  if (wanted != null && String(wanted).length > 0) {
    for (const t of tabs) if (t.key === String(wanted)) return t.key;
  }
  return tabs[0].key;
}

/**
 * Keyboard navigation — compute the NEXT focused index for a given key.
 *
 * `orientation` is "horizontal" or "vertical" and selects which arrow
 * pair cycles between tabs (left/right vs up/down).  Returns:
 *   {type: "move",     index: <n>}  — move focus to index n (wraps)
 *   {type: "activate"}               — Enter / Space on the focused tab
 *   {type: "close"}                  — Delete / Backspace (host decides)
 *   {type: "ignore"}                 — key is not a tab-nav key
 *
 * The caller provides the current focused index; we never modify state.
 */
export function navKeyIntent(ev, orientation, currentIndex, tabCount) {
  if (!ev || tabCount <= 0) return { type: "ignore" };
  const k = ev.key;
  const horiz = orientation !== "vertical";
  const prev = horiz ? "ArrowLeft" : "ArrowUp";
  const next = horiz ? "ArrowRight" : "ArrowDown";
  if (k === prev) {
    const i = (currentIndex - 1 + tabCount) % tabCount;
    return { type: "move", index: i };
  }
  if (k === next) {
    const i = (currentIndex + 1) % tabCount;
    return { type: "move", index: i };
  }
  if (k === "Home") return { type: "move", index: 0 };
  if (k === "End") return { type: "move", index: tabCount - 1 };
  if (k === "Enter" || k === " " || k === "Spacebar") {
    return { type: "activate" };
  }
  if (k === "Delete" || k === "Backspace") {
    return { type: "close" };
  }
  return { type: "ignore" };
}

/**
 * Move a key within an ordered list (drag-reorder). Returns a new
 * array; does not mutate. Out-of-range positions clamp. An unknown
 * key is a no-op.
 */
export function reorder(keys, movedKey, newIndex) {
  if (!Array.isArray(keys)) return [];
  const from = keys.indexOf(movedKey);
  if (from < 0) return keys.slice();
  const to = Math.max(0, Math.min(newIndex, keys.length - 1));
  if (from === to) return keys.slice();
  const out = keys.slice();
  const [item] = out.splice(from, 1);
  out.splice(to, 0, item);
  return out;
}

/**
 * Given the keys before/after a reorder, compute whether anything
 * actually changed. A reorder with identical sequence is a no-op.
 */
export function orderChanged(before, after) {
  if (!Array.isArray(before) || !Array.isArray(after)) return false;
  if (before.length !== after.length) return true;
  for (let i = 0; i < before.length; i++) {
    if (before[i] !== after[i]) return true;
  }
  return false;
}

/**
 * Attribute parser: truthy means "present and not literally false /
 * 0". Handles the HTML idiom where `addable` (no value) == `true`
 * and `addable="false"` == false.
 */
export function attrTruthy(v) {
  if (v == null) return false;
  const s = String(v).toLowerCase();
  if (s === "" || s === "true" || s === "1" || s === "yes") return true;
  return false;
}

/**
 * Pick the index of the key in the tab list, or -1 if absent.
 */
export function indexOfKey(tabs, key) {
  if (!tabs || key == null) return -1;
  for (let i = 0; i < tabs.length; i++) if (tabs[i].key === key) return i;
  return -1;
}

/**
 * Orientation normaliser. Anything that's not literally "vertical"
 * becomes "horizontal". Keeps the component permissive.
 */
export function normaliseOrientation(v) {
  return String(v || "").toLowerCase() === "vertical" ? "vertical" : "horizontal";
}
