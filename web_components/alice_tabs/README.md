# `<alice-tabs>` — shared dynamic tab bar

Vanilla ESM custom element. Zero framework deps. Shadow DOM for CSS
isolation. Second entry in the shared component library (after
[`<alice-chat>`](../alice_chat/README.md)).

## Mount

```html
<alice-tabs active="Chat" addable="true" closeable="true" reorderable="true">
  <section data-tab="Chat">...</section>
  <section data-tab="Config">...</section>
  <section data-tab="Services">...</section>
</alice-tabs>
<script type="module" src="/shared/alice-tabs/alice-tabs.js"></script>
```

Each slotted child becomes one tab, keyed by `data-tab`. The first
visible child is the default active tab; override with the `active`
attribute. Hidden children (`hidden`, `aria-hidden="true"`,
`data-tab-disabled`) are skipped by the tab bar.

## Attributes

| Attribute       | Default      | Meaning                                        |
|-----------------|--------------|------------------------------------------------|
| `active`        | first key    | currently active tab key (reactive)            |
| `orientation`   | `horizontal` | `horizontal` or `vertical` tab bar             |
| `addable`       | *(off)*      | show a "+" button that fires `tab-add`         |
| `reorderable`   | *(off)*      | allow drag-reorder; fires `tab-reorder`        |
| `closeable`     | *(off)*      | each tab gets an X; fires `tab-close`          |

Boolean attributes follow the HTML idiom: bare (`addable`) or
`addable="true"` is on; `addable="false"` / `"0"` is off.

## Events

CustomEvent, `bubbles: true, composed: true` (crosses the shadow
boundary — host can listen on the `<alice-tabs>` element directly):

- `tab-change`   — `detail: {key, previous}`   user switched tabs
- `tab-add`      — `detail: {}`                user clicked the "+"
- `tab-close`    — `detail: {key}`             user clicked the X on a tab
- `tab-reorder`  — `detail: {order}`           user drag-reordered tabs

The component dispatches these; **the host is responsible for the
actual mutation** (appending a child on `tab-add`, removing on
`tab-close`). This keeps the primitive uncoupled from any particular
host's data model — the same way `<alice-chat>` dispatches
`alice-chat-send` without owning the send.

## Keyboard a11y (ARIA tabs pattern)

- Arrow keys: move focus between tabs (left/right horizontal,
  up/down vertical — orientation-aware)
- `Home` / `End`: jump to first / last tab
- `Enter` / `Space`: activate the focused tab
- `Delete` / `Backspace`: close the focused tab (when `closeable`)
- Roving tabindex (only the active tab is in the tab sequence)

Roles: `tablist` on the bar, `tab` on each button, `tabpanel` on each
slotted section, `aria-controls` / `aria-labelledby` wired up.

## Methods

- `setActive(key)` — programmatic activation (fires `tab-change`)
- `refresh()` — rescan slotted children and redraw (automatic on
  `slotchange`, exposed for host-driven rescans)
- `.active` getter/setter — same as `setActive`

## Styling

Design-token compatible. Override via CSS custom properties on the
host:

```css
alice-tabs {
  --bg: #0f1116;
  --fg: #e8e8ea;
  --muted: #8a8a95;
  --border: rgba(255,255,255,0.08);
  --accent: #3a5f8f;
  --active-bg: rgba(58,95,143,0.18);
  --hover-bg: rgba(255,255,255,0.04);
}
```

Shadow parts (for `::part()` targeting): `shell`, `tablist`, `tabs`,
`btn-add`, `panels`.

## Serve

A tiny FastAPI helper mounts the bundle at `/shared/alice-tabs`:

```python
from web_components.alice_tabs.mount import mount_alice_tabs
mount_alice_tabs(app)
```

Default prefix is `/shared/alice-tabs`. Override via `prefix=` if your
app uses a different canonical path.

## Files

- `src/alice-tabs.js`   — the custom element
- `src/tabs-helpers.js` — pure helpers (node-testable)
- `src/manifest.json`   — asset listing
- `mount.py`            — FastAPI StaticFiles helper
- `demo.html`           — manual verification page
- `tests/`              — pytest (mount wiring, pure helpers via node,
                                   Playwright for the full stack)

## Why vanilla?

Both status-site and alice-console are FastAPI + plain HTML. Adding a
framework runtime per host multiplied the attack surface and the
build complexity. A standalone web component drops into any host as
a single `<script type="module">` — same philosophy as `<alice-chat>`.

## Natural first consumer

alice-console currently has an inline tab bar for
Chat/Config/Services/Models/Credentials/Inference. Migrating it to
`<alice-tabs>` is a follow-up phase; this PR ships the component and
mount only.
