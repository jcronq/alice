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
| `react-url`     | *(empty — off)*      | POST URL for emoji reactions: `{at, emoji, action: add\|remove}` → `{reactions}` |
| `channel`       | `default`            | Backend channel name            |
| `instance-id`   | *(empty)*            | Short label for the header      |
| `max-files`     | `5`                  | Attachment cap                  |
| `poll-ms`       | `3000`               | Belt-and-braces poll interval   |
| `pending-from-history` | off          | Working bar for the newest unanswered question, for backends that don't report running turns (CozyHem) |
| `activity`      | off                  | Reserve the "what Alice is doing" line from the start; it appears anyway once the backend sends `alice.activity` |
| `private-url`   | *(empty — off)*      | The words of private calls: `POST <url>/delete {id}`. Rows with `private` are never read aloud by themselves |
| `mutate-url`    | *(empty — off)*      | POST URL for rewind/edit/delete |
| `fit-viewport`  | off                  | App-like page: lock page scroll while shown; host CSS sizes to `--ac-vvh` (see header comment in `alice-chat.js`) |

Backend URL attributes trigger a stream-tear-down + reload on change.

Property `linkFixer(a)` (optional): called with every link in a rendered
message, to change where it goes. Set it before the component's module loads.

## Events

CustomEvent, `bubbles: true, composed: true` (crosses the shadow
boundary — host can listen on the `<alice-chat>` element directly):

- `alice-chat-send`   — `detail: {text, files, replyTo}`
- `alice-chat-reply`  — `detail: {row}`
- `alice-chat-error`  — `detail: {phase, error}`
- `alice-chat-mutate` — `detail: {action, row, result}`

## Message actions (rewind / edit / delete)

With `mutate-url` set, every persisted bubble gets an action sheet:
long-press (~500 ms, touch — bubbles opt out of iOS text selection /
callout), right-click, or the hover `⋯` button on desktop.

- **Rewind to here** — Alice message: drop everything after it.
  Your message: drop it and everything after, then re-send it.
- **Edit** — Alice message: rewrite it in place. Your message: same as
  rewind, re-sending the edited text.
- **Delete** — remove that one message.

Every action is confirmed against a server dry-run (`action: "preview"`)
and mutates Alice's **real model context**, not just the display:
`POST mutate-url {action, op?, target: {id, client_id, from, at, text},
text?}`. Host side: `history_ops.py` (display log) + the speaking
daemon's `/api/viewer-chat/context` (`src/alice_speaking/context_rewind.py`
— forks the SDK / pi session at a turn boundary; one-deep undo via
`action: "restore"`). The SSE event `{"type": "chat.reset"}` makes every
open tab reload after a mutation.

## Reactions

With `react-url` set, Alice's messages can be reacted to: the row of emoji
at the top of the action sheet (long-press / right-click), or the small
smiley next to the time. It shows under the message and tapping it removes
it; another emoji replaces it. Reactions come with the history as
`row.reactions = {emoji: [{from, at}]}` (Alice's own, on your messages, too).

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
- `history_ops.py`      — display-log side of rewind / edit / delete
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
