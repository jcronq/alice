# PROJECT_PROFILE.md — web_components/alice_chat

Shared `<alice-chat>` custom element for Alice web surfaces. Vanilla
ESM, Shadow DOM, zero framework deps.

## Tests

```
pytest -q web_components/alice_chat/tests/
```

- `test_pure_helpers.py` — pure JS helpers via a node subprocess
- `test_mount.py`        — FastAPI StaticFiles wiring
- `test_component_playwright.py` — browser smoke test (skips when
  Playwright's node driver can't run — e.g. missing libatomic)
- `test_send_hint_playwright.py` — "Enter to send" hint is a tooltip on
  Send (hover + keyboard focus, `aria-describedby`) on fine-pointer
  desktops only; touch devices get no hint. Screenshots:
  `scripts/shoot_send_hint.py --out <dir>`.
- `test_jump_video_playwright.py` — jump-to-latest button + video attach
  flow on every browser that can launch (Chromium desktop, WebKit with an
  iPhone profile), against `tests/fake_backend.py` (LOCAL fake — never a
  live console / live Alice). Backend side: `tests/test_chat_video_attachments.py`.
- `test_fixed_layout_playwright.py` — `fit-viewport` app layout on BOTH hosts
  (real console frontend + fake chat routes; real status-site on a temp dir):
  document never scrolls, only the log does, header/composer pinned, no
  overlap, simulated keyboard (viewport shrink) keeps the composer on the keys
  and the log pinned; iPhone / iPad / desktop WebKit + desktop Chromium.
  `ALICE_CHAT_SHOTS=<dir>` saves light/dark/keyboard screenshots. Status-site
  import needs `ALICE_FORGE_REPOS=jcronq/alice` in the Playwright container.
- `test_mic_mute.py` — conversation-mode Mute: track disabled + frames
  dropped (no VAD / STT), conversation and Alice's playback carry on, an
  open utterance is cut and sent at the press; Media Session
  `togglemicrophone` (headset mute) toggles it. Chromium fake mic + local
  fake backend. `ALICE_CHAT_SHOTS=<dir>` saves muted / unmuted shots.
  Headset press reality (2026-12): Chrome never routes the AirPods press to
  pages (only its own PiP / tray buttons fire `togglemicrophone`); Safari
  has the wiring but behind WebKit's `UseMicrophoneMuteStatusAPI` pref,
  default OFF since Feb 2025 (bugs.webkit.org/287539). The handler is wired
  so it starts working the day a browser turns it on.
- `test_edit_composer_playwright.py` — Edit in the normal composer ("✎ Editing"
  strip, Save, ✕ restores the draft); a queued message leaves the queue when the
  editor opens and is re-queued on Save / ✕; the delivered race falls back to
  rewind/edit; at 390x844 with a simulated keyboard the input and strip stay in
  the visual viewport. Desktop 1440 + phone 390 touch, local fake backend.
- `test_composer_box_playwright.py` — the text box: what it asks of the phone
  keyboard (capitals and correction on, spellcheck off), and its focus ring
  while whole words are inserted and swapped, as a swipe keyboard does.
- `test_reattach_reconnect_playwright.py` — the element taken off the page and
  put back (CozyHem's tabs), background + freeze + network drop, a request that
  never settles, outage banner with retry, pending question after a reload.
- `test_activity_line.py` — the "what Alice is doing" line (`alice.activity`
  events): text, ticking time on the server's clock, jobs on tap, long text,
  and never an old activity once the stream goes quiet or drops. Who may see
  what is decided server-side in `activity_view.py` (`tests/test_activity_view.py`;
  the daemon's half: `tests/test_speaking_activity.py`). Full pages, both
  people: `apps/alice-console/scripts/verify_activity_line.py --out <dir>`.
- `test_send_now_playwright.py` — queued bubble's visible "⚡ Send now" / "✎ Edit"
  buttons (≥40px), POST to `send-now-url` (default: `cancel-url` →
  `/send-now`), "Sending now…" state, 409/error handling, the menu item; and
  the touch composer's typing collapse (iPhone 13 390x844: focused box →
  textarea + inline Send only, attach / voice toolbar / "Alice is speaking…"
  hidden but kept; blur empty → back; desktop never collapses). Pure rules in
  `test_send_now_helpers.py`. Server half: `tests/test_chat_send_now.py`
  (status-site `/api/chat/send-now` → `inner/surface/.inject-*.json` → the
  speaking daemon's mid-turn inbox, `alice_speaking/internal/chat_inject.py`).
- `test_fit_viewport_vv_playwright.py` — the fit-viewport manager against a
  FAKE `window.visualViewport` (iOS event order real browsers can't produce):
  keyboard closes with vv still shrunk/offset and no settled event → full
  height + top 0; settle re-measures; pinch-zoom guard; Android resize.

WebKit needs system libs the alice container lacks. Run it (and the
iPhone / iPad / desktop screenshot pass) in the Playwright image on aimax1:

```
# copy the tree + a static ffmpeg to aimax1:/tmp/x/{repo,ffbin}, then
docker run --rm -v /tmp/x:/work -w /work/repo -e PATH=/work/ffbin:/usr/bin:/bin \
  mcr.microsoft.com/playwright/python:v1.64.1-noble bash -c \
  "pip install -q --break-system-packages playwright==1.64.1 pytest fastapi uvicorn httpx python-multipart pyyaml ruamel.yaml webauthn pywebpush Pillow pillow-heif numpy &&
   python3 -m pytest -q web_components/alice_chat/tests/test_jump_video_playwright.py &&
   python3 web_components/alice_chat/scripts/shoot_video_jump.py --out /work/shots"
```

## Video attachments

- Allowed everywhere: mp4, mov (iPhone HEVC/H.264), m4v, webm; HEIC photos
  (iOS converts to JPEG for `image/*`). Limit **500 MB per file, 5 files**
  (`chat-helpers.js MAX_PER_FILE`, console `CHAT_MAX_FILE_BYTES`,
  status-site `MAX_PER_FILE`). Uploads stream to disk at every hop.
- `video_frames.py` (stdlib) extracts 8 evenly spaced JPEG frames
  (`<video>.frame-NN.jpg`, next to the original) + duration / size / fps,
  and formats the lines Speaking receives (video path, metadata, frame
  paths to Read). Needs `ffmpeg` + `ffprobe` where it runs:
  - **status-site** (`alice-status` container, aimax1 → console statussite
    mode and the status-site chat page): `apk add ffmpeg` in the container
    boot command (host-local `sandbox/docker-compose.override.yml`).
  - **alice-console podman-exec mode** (Bazzite host): host `/usr/bin/ffmpeg`.
  Missing ffmpeg → the video still lands; Speaking is told frames are unavailable.

## Alice's attachments + download buttons

- Alice's replies carry ``attachments`` in the same shape as Jason's uploads
  and render with the same code (images inline, video player, file chips).
  Paths in: Bazzite / podman-exec — ``send_message(attachments=[...])`` →
  daemon copies to ``<outbox>/chat/`` → CLI ``reply`` event → console copies
  out with ``<runtime> cp`` into ``CHAT_ATTACH_DIR``. aimax1 / statussite —
  ``status-chat "text" --attach PATH`` → ``status-uploads/alice/<date>/`` →
  ``/chat-upload/alice/<date>/<file>``.
- File / audio attachments (both sides) get an always-visible ≥44px download
  button → ``<url>?download=1`` → ``Content-Disposition: attachment`` under
  the original filename (console ``/api/chat/attachments`` and status-site
  ``/chat-upload``). Script-capable types (html, svg, unknown) are always
  served as downloads.
- Images and videos have NO download button in the bubble (2026-12-21: a
  same-window download in the iPhone home-screen app replaced the app with
  iOS's bare file viewer — no back button). Tapping an image (or a video's
  caption / ⤢) opens ``src/lightbox.js``'s ``MediaViewer``: full-screen
  gallery of every image + video in the chat, starting at the tapped one.
  Swipe left/right pages (axis-locked, so vertical drags never page), swipe
  UP closes (down never does), ✕ (48px, safe-area aware), Escape, backdrop
  tap; pinch / double-tap zoom on images; ‹ › buttons + arrow keys on
  fine-pointer desktops. Download (and Web Share, when the browser has it —
  iOS: Save Image / Save to Files) live only in the viewer's top bar.
- **Download on a phone = the share sheet** (``wireShareSave`` in lightbox.js;
  2026-12-21: the ``?download=1`` link opened iOS's "open with" sheet, with no
  way back to the home-screen app). On touch screens / the installed app with
  Web Share (``prefersShareSave``), Download — in the viewer and on file /
  audio chips — fetches the inline URL into a ``File`` (≤64 MB; images are
  prefetched when the viewer shows them) and calls ``navigator.share({files})``
  → Save Image / Save to Files. If the tap's activation lapsed while the
  bytes downloaded, the button reads "Save" and the next tap shares at once;
  no Web Share / too big / fetch failed → the plain download (still guarded
  to ``_blank`` in the app). The viewer's separate Share button hides when
  Download already shares. Desktop keeps the plain download.
- Inline bubble images are bare ``<img>`` on touch screens (no ``href``, so
  long-press is iOS's Save to Photos / Copy / Share, not the link menu),
  ``-webkit-touch-callout: default``, and long-press on them never opens the
  bubble's message menu; a tap still opens the viewer.
- **Signed out is said, not swallowed** (2026-12-21: away from home the
  Cloudflare Access session lapsed; every send / transcribe was 302'd to
  cloudflareaccess.com and died as a bare "Load failed" without reaching the
  server). A failed send / clip / history fetch probes ``history`` with
  ``redirect: "manual"`` (``authStateOf``: opaqueredirect or 401/403 =
  signed out) → "Signed out — tap to sign in" banner (``signin-url``, default
  ``/``). Unsent text is parked in localStorage (``alice-chat:unsent:<channel>``)
  and put back in the box after the sign-in navigation (never auto-sent); an
  unsent push-to-talk clip is parked in IndexedDB and offered ("Send it" /
  "Discard"). alice-console's presence beat fires ``alice-auth-lapsed`` on the
  same lapse. Test: ``test_auth_lapse_playwright.py`` (``ALICE_CHAT_ENGINE=webkit``
  in the Playwright image for iPhone 13 WebKit).
- ``guardAppNavigation`` (lightbox.js): in standalone display mode
  (``navigator.standalone`` / ``display-mode: standalone|fullscreen``) any
  same-window link clicked inside the chat is retargeted to ``_blank`` at
  click time, so nothing — downloads, PDFs, transcript exports, markdown
  links — can replace the app document. Adding a bundle file: list it in
  ``src/manifest.json`` AND status-site ``_ALICE_CHAT_FILES``.
- Browser pass (real console backend, fakes only):
  ``test_attachment_download_playwright.py`` — download buttons, the viewer
  (gallery order, swipe paging + swipe-up close at iPhone 13 size, real CDP
  touch on Chromium, desktop arrows / keys / backdrop) and the faked
  standalone app (no click replaces the document), and the share-sheet path
  (``share_page``: Web Share faked, records the File handed over; every other
  fixture removes Web Share so the download path stays covered). The fixture
  stubs ``_session_payload`` (multi-user sessions) or ``/`` redirects to
  ``/login`` and every test times out. Run it in the Playwright
  image (above) for the iPhone 13 WebKit profile; ``ALICE_CHAT_SHOTS=<dir>``
  saves full-page shots. Pure gesture / guard rules: ``test_lightbox_helpers.py``.

To actually run the Playwright test you need Chromium installed via
`playwright install chromium`. The test spins up its own FastAPI
server and drives a headless browser against it; it does not need
a live Alice instance.

## Mount from a host app

```python
from web_components.alice_chat.mount import mount_alice_chat
mount_alice_chat(app)  # serves /shared/alice-chat/*
```

## Hosts

Phase 1 integration landed in `apps/alice-console` behind the
`?v=shared` URL flag. Phase 2+ migrate production console and
status-site.

## Invariants

- The component must NOT depend on any framework runtime (no React,
  Preact, Vue, …). It is plain vanilla ESM.
- All DOM lives inside the shadow root; hosts style via CSS custom
  properties (`--surface`, `--bubble-alice`, `--bubble-jason`, …).
- Pure helpers live in `src/chat-helpers.js` and export the same
  names the legacy `status_site/static/chat-ux.js` exports — same
  test coverage can be pointed at either file.
- Backend URLs are attributes (`endpoint`, `history`, `stream`);
  the component is stateless w.r.t. instance / backend.
