# `<alice-chat>` — shared chat web component

Vanilla ESM custom element. Zero framework deps. Shadow DOM for CSS
isolation. Intended to replace three independently-drifting chat UIs
(status-site, alice-console production, alice-console experimental)
with a single source of truth.

## Mount

```html
<alice-chat
  endpoint="/api/chat"
  stream="/api/chat/stream"
  history="/api/chat"
  channel="default"
  instance-id="experimental (bazzite)">
</alice-chat>
<script type="module" src="/shared/alice-chat/alice-chat.js"></script>
```

That's the entire integration. The component boots on
`connectedCallback`, fetches history, opens an SSE stream, falls back
to polling, renders messages in the shadow tree, and handles paste +
upload + enter-send + autoscroll on its own.

## Attributes

| Attribute       | Default              | Meaning                         |
|-----------------|----------------------|---------------------------------|
| `endpoint`      | `/api/chat`          | POST URL for sends              |
| `history`       | *same as `endpoint`* | GET URL for history             |
| `stream`        | `/api/chat/stream`   | EventSource URL (SSE)           |
| `react-url`     | `/api/chat/react`    | POST URL for reactions          |
| `channel`       | `default`            | Backend channel name            |
| `instance-id`   | *(empty)*            | Short label for the header      |
| `max-files`     | `5`                  | Attachment cap                  |
| `poll-ms`       | `3000`               | Belt-and-braces poll interval   |

Backend URL attributes trigger a stream-tear-down + reload on change.

## Events

CustomEvent, `bubbles: true, composed: true` (crosses the shadow
boundary — host can listen on the `<alice-chat>` element directly):

- `alice-chat-send`   — `detail: {text, files, replyTo}`
- `alice-chat-reply`  — `detail: {row}`
- `alice-chat-error`  — `detail: {phase, error}`

## Serve

A tiny FastAPI helper mounts the bundle at `/shared/alice-chat`:

```python
from web_components.alice_chat.mount import mount_alice_chat
mount_alice_chat(app)
```

Default prefix is `/shared/alice-chat`. Override via `prefix=` if your
app uses a different canonical path.

## Files

- `src/alice-chat.js`   — the custom element
- `src/chat-helpers.js` — pure helpers (matches `status_site/static/chat-ux.js` API)
- `src/marked.min.js`   — bundled markdown parser
- `src/manifest.json`   — asset listing
- `mount.py`            — FastAPI StaticFiles helper
- `tests/`              — pytest (pure helpers via node)

## Why vanilla?

Both status-site and alice-console are FastAPI + plain HTML. Adding a
framework runtime per host multiplied the attack surface and the
build complexity. A standalone web component drops into any host as
a single `<script type="module">`.

## Phase 1 scope

Experimental alice-console (Bazzite) mounts `<alice-chat>` as a
side-by-side renderer behind a URL flag (`?v=shared`) so Jason can
diff the shared vs. legacy UIs without a cutover. Phase 2 flips the
flag default and removes the legacy chat JS. Phases 3 and 4 migrate
production alice-console and status-site.
