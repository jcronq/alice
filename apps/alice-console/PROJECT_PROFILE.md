# alice-console — project profile

## What this is

Runtime configuration + chat UI for an Alice instance: harness/model/
endpoint selection (structured Config tab), s6 service state, env
credentials, live llama-server Inference tab, and a Chat tab (shared
`<alice-chat>` web component). **One codebase, every host** — host
differences are config only, never feature flags or forks.

## Hosts

| Host | Instance | Port | Unit | Install root | Chat backend |
|------|----------|------|------|--------------|--------------|
| **Bazzite** 10.20.30.199 (test bed) | experimental | 8189 | `alice-console-experimental` | `~/experimental-alice` (plain copy) | `podman-exec` → `experimental-alice` |
| **aimax1** 10.20.30.177 (production) | production | 8089 | `alice-console` | `~/dev/alice/runtime` (git checkout, autopulled) | `statussite` → :8095 |

grand-alice (10.200.0.2) runs no alice-console. Add a host = add a row
to the `case` in `scripts/deploy.sh` + a `console.env` on the host.

## Workflow — Bazzite is the test bed

1. **Change on Bazzite first.** Edit `~/experimental-alice/apps/alice-console`
   there (or deploy a branch to it: `scripts/deploy.sh bazzite <branch-sha>`),
   restart `alice-console-experimental`, try it.
2. **Commit** the change to `apps/alice-console` in jcronq/alice → PR → merge.
   Copy edits made directly on Bazzite back into a branch; `deploy.sh` refuses
   to overwrite uncommitted Bazzite edits (drift check) so they can't be lost.
3. **Deploy the merge commit everywhere**, Bazzite first:
   ```bash
   apps/alice-console/scripts/deploy.sh bazzite <sha>
   apps/alice-console/scripts/deploy.sh aimax1  <sha>
   ```

## Deploy — `scripts/deploy.sh <host> [<commit>]`

Run from a jcronq/alice checkout where `ssh aimax1` works (e.g. the alice
container). One command per host; it:

1. **Drift check.** Hashes the host's files against the commit last deployed
   there (`~/.config/alice-console/deployed-<unit>.commit`); git hosts use
   `git status`. Any on-host edit aborts. `FORCE=1` overrides after tarballing
   the drifted files to `~/backups/alice-console-drift-<host>-<ts>.tgz`.
2. **Ships** `apps/alice-console` + `web_components` at that commit — git
   hosts: `git merge --ff-only`; copy hosts: `git archive | tar -x` and deletes
   files the commit dropped. `venv/`, `screenshots/` and per-host config are
   never touched (config is outside the tree anyway).
3. **Installs the unit** from `systemd/alice-console.service` (`@ROOT@` →
   install root) under the host's unit name; backs up the old one.
   `pip install -r requirements.txt` into the existing venv.
4. **Restarts only when idle** — waits (≤`WAIT_IDLE`, default 600 s) until
   `/healthz` reports `chat_inflight: 0` and the service has no child
   processes (a podman-exec send is a child for the whole Alice turn).
5. **Verifies by hash** — sha256 of every deployed file on disk, plus the
   bytes the running service serves for `/app.js`, `/style.css`, `/login`,
   `/inference_cache.{js,css}`, `/shared/alice-chat/alice-chat.js`, the PWA
   manifest + icons, must
   match the commit. Then writes the deployed-commit marker.

Only the console unit is restarted — never Alice, llama, ComfyUI, manga-ui.

**Caching (no stale JS after a deploy):** `/` and `/login` are rendered with
`?v=<sha256[:12]>` on every local .js/.css URL and sent `Cache-Control: no-cache`;
`alice-chat.js` is served with its relative imports versioned the same way. Versioned
URLs are `private, max-age=31536000, immutable` (`private` keeps them off Cloudflare's
edge); unversioned .js/.css are `no-cache` (ETag revalidation). deploy.sh strips `?v=`
for the byte compare and checks each `/login` version against the commit. The
Cloudflare token in `~/.alice-secrets/cloudflare-access.token` has **no Cache Purge**
permission, which is why every URL a new page loads is a fresh one.

After deploying, run the live check (every view incl. System menu, Inference data, one "ping"):
`python3 apps/alice-console/scripts/verify_live.py --host <host> --out /tmp/shots --ping`.
The Inference header badge says `unknown` on hosts whose llama-servers run
elsewhere (Bazzite → aimax): service state is read with local `systemctl`.

## People & sign-in (multi-user, passkeys)

- `~/.config/alice-console/principals.yaml` (host-only; template
  `config/principals.yaml.example`): `jason` = primary owner (the original
  `auth.json`/`passkeys.json`), `katie` = household (chat in her own
  status-site thread + her own account; everything else 403 server-side).
- **A new route needs a line** in the table of `tests/test_alice_console_isolation_routes.py`:
  who may use it. The test reads the routes from the running console and status site and fails
  without one. If household accounts may use it, try it with somebody else's ids in
  `tests/test_alice_console_isolation_data.py` (a real console and status site, made-up people).
- What a browser keeps is the person's: `app.js` clears it when somebody else signs in, files are
  cached per session cookie, and signing out ends that browser's alerts.
- Add a person: `scripts/add_principal.py katie --email <her CF Access email>`
  → prints a one-time **setup link**. More links / recovery:
  `scripts/setup_link.py <id> [--append ~/.alice-secrets/console-setup-links.txt]`.
  Links are `https://console.jcronq.com/setup#…` and work only from the home
  network (`--break-glass` = a console-home link, for an internet outage).
- **One address, home and away (split-horizon DNS):** `console.jcronq.com`.
  Away: Cloudflare tunnel (Access + passkey). Home: UniFi local DNS record
  (UDM 10.20.30.1) → cozyhem-tls Caddy (jcronq/cozyhem-engine `deploy/tls/Caddyfile`)
  → the console's loopback **home-proxy listener 127.0.0.1:8088** (passkey only,
  no Cloudflare). `backend/serve.py` binds both listeners; `security.via_home_proxy`
  / `via_tunnel` / `is_lan_request` decide the path by the listener, never by
  Host (both paths send `console.jcronq.com`). One RP ID, so one passkey per
  device works both ways. Phones with iCloud Private Relay / private DNS (or
  any client not using the UDM for DNS) take the tunnel at home: still works.
  `console-home.jcronq.com` (public A → LAN IP) = break-glass, its own RP; not
  handed out. `tls/` here is retired.
- `ALICE_CONSOLE_PASSKEY_ONLY=1` in console.env = no passwords anywhere and plain
  http → https://console.jcronq.com. Only flip it once the owner has a passkey on
  console.jcronq.com (`jq '.credentials[].rp_id' passkeys.json`).
- Details + invariants: `security/RED_TEAM.md` → "Multi-user".

## Navigation

Top bar = daily use: **Chat · Tasks · Activity · Alice's published pages**. Everything
else sits behind the avatar menu (`#profileBtn`): Claude plan usage, Profile & sign-in,
Secrets, What Alice knows about you, then **System** → Config / Services / Inference / Models /
Credentials, then Sign out. Phones (≤720px): slim title bar + bottom tab bar
(Chat / Tasks / Activity / Pages sheet), hidden while the keyboard is up.
Code: `frontend/nav.js` (loaded before `app.js`), `backend/nav.py` (`/api/nav/*`).
- **Tasks / Activity are the status site's own Overview tiers**, not a second model: the
  backend reads the snapshot frame of status-site `GET /api/events?k=<status key>`
  (cached 10 s) — Tasks = `your_todo` (kind=woy tasks, PRs/designs to review, hand-zone /
  review-TODO bullets), Activity = `in_flight` + `blocked` + `done_today`. Disjoint by
  construction (the status site splits by who owns the next action).
- **Activity opens with "What you asked for"**: tasks tagged `asked-by-jason`, kept with
  `task request add|note|move` (`src/skills/defaults/task/SKILL.md`), read by
  `src/status_site/sources/asked.py` into `in_flight.asked`. Tiles with more to say are `<details>`
  (`tile()` / `patchList()` in `nav.js`); a refresh patches them in place, so open ones stay open.
  A job's lines are what it says between its steps, filtered in the daemon
  (`src/alice_speaking/internal/job_journal.py`); only for jobs from the owner's own turns.
  Test: `python3 apps/alice-console/scripts/verify_activity_asked.py --out /tmp/activity-asked`.
- **Activity = what Alice is actually doing.** "Running now" leads with Speaking's in-process
  background workers (`bg-<hex>` Agent dispatches): Speaking writes `~/alice-mind/inner/state/workers.json`
  (`src/alice_speaking/internal/worker_state.py`), the status site reads it
  (`src/status_site/sources/bg_workers.py`, via its read-only `/srv/state` mount) into
  `in_flight.workers` / `done_today.workers`. Finished workers show outcome + PR links from their
  REQUIRED-REPORT (any repo). The Activity badge counts them. Also echoes "Waiting on you" (links to Tasks).
  Polls every 10 s while Activity is open and the page visible; 30 s badge poll otherwise.
  Test: `python3 apps/alice-console/scripts/verify_activity_workers.py --out /tmp/activity-shots`.
  **Done today asks** show only their bold verb title (tap → full ask, Tasks-card markdown);
  the status site drops re-posted versions (`waiting-ask "<text>" --replace <id>`, or resolve-old +
  post-new within 10 s) and same-title repeats. Done-today PRs = forge repos +
  `STATUS_SITE_DONE_TODAY_REPOS` (csv, aimax1 compose override); repos the state DB doesn't mirror
  go through `gh`. Pipeline/blocked rows untouched ≥7 days with no worker → collapsed **Stale** group.
  Test: `python3 apps/alice-console/scripts/verify_activity_done_stale.py --out /tmp/activity-done-shots`.
- **Done / Snooze** → `POST /api/nav/task-action` → status-site `/api/woy/action`
  (`task-close` / `task-snooze`, tomorrow 9 AM).
- **Ask Alice about a todo**: tap a waiting card (or its **Ask** button; Done/Snooze and links
  inside the card don't) → Chat with a removable "About: <title>" chip on the composer
  (`<alice-chat>.setAbout({kind, id, title})`). The next send, typed or spoken, carries
  `about: {kind, id}`; the console looks the item up in the sender's own Tasks list
  (`nav.resolve_about`, so title + full text come from the status site, never the browser)
  and forwards `about: {kind: ask|task, id, title, excerpt, text}`. The status site stores
  `about` (no `text`) on the chat row and writes the surface with an `about:` frontmatter line
  (`{"kind", "id", "title"}` JSON) plus "Jason is asking about todo <id>: <title>" and the
  item's full text. The bubble shows the chip; tapping it fires `alice-chat-about-open` →
  Tasks, card highlighted. An owner's reference to an item that's gone is kept and marked
  gone; anyone else's is dropped.
- **Household Tasks**: items with `for: <principal id>` (woy task frontmatter / ask record)
  are that person's. Household sessions get `/api/nav/tasks` (their items only, no notes or
  reviews) and Done/Snooze on those only; the Tasks tab shows once they have any. The owner
  sees everything. Browser pass (local, real `handle_chat`, desktop + iPhone 13, both people):
  `python3 apps/alice-console/scripts/verify_todo_chat.py --out /tmp/todo-chat-shots`.
- **Review pages** = `/review/<slug>` (`frontend/review.js`, `backend/review.py`): what
  `status-review` put in front of the owner, with its files and his answer. The status site
  keeps the data and takes the answer; the console only proxies, with the shared key kept
  server-side. Owner only. Signed out → `/login?next=/review/<slug>` → back to the page.
  Files stream with byte ranges (iPhones play nothing without) and are never cached publicly.
  Two text files among an item's files turn it into another kind of page (formats in
  `review.js`): `talks.txt` compares versions of a talk blind, `each.txt` takes a verdict for
  every single file, one at a time. What he picks stays in that browser's localStorage, under
  the item's revision (an update of the item starts him afresh), and goes out as the notes of
  one approving answer. The status site's own page knows neither.
  `bug-<n>`, `todo-<id>` and plan notes work too; `task-…` / `ask-…` open the Tasks tab.
- **Links:** `consoleLink()` in `review.js` turns a link to a home-network status site
  (`http://<private address>/?p=…`) into the console's own page, in the chat, Tasks, Activity
  and published pages. A home-only address with no page here is marked "(home network only)".
  Which address Alice's links carry in the first place: `inner/status-server/console-url` in
  the mind (`src/status_site/public_links.py`).
  Test: `python3 apps/alice-console/scripts/verify_review_pages.py --out /tmp/review-shots`.
- **Pages** = status-site `pages.json` (hidden + `index` filtered; >4 → More) rendered from
  `/<slug>.md` (markdown, active HTML stripped client-side). **Live:** the list and the open
  page re-poll every 5 s while the tab is visible (none while hidden; at once on visible);
  the nav re-renders only when slugs/titles change, the open page only when its markdown
  changes (scroll kept, no "Loading…"). Rendering extras: inline-code `#RRGGBB` gets a colour
  chip (▇ cells in that table row take the colour), tables scroll sideways, and relative
  `assets/…` images load via `/api/nav/asset/<path>` (status-site `STATUS_DIR/assets/`,
  images only) as thumbnails that open full size on tap. The status site's own tab row
  polls `pages.json` the same way.
  Test: `python3 apps/alice-console/scripts/verify_live_pages.py --out /tmp/live-pages`.
- **Review pages in Pages**: every `status-review` item is listed by itself, in the More menu and
  the phone sheet, never in the top bar: waiting ones first, then the pages, then answered or
  closed ones, newest first. Five of each kind, the rest on request (`/api/nav/pages?done=<n>`).
  Source: status-site `GET /api/review-items?k=` (`review_items.listing`); a status site without
  it means no reviews here, nothing else changes. Owner only: household gets 403 on the route.
  Test: `python3 apps/alice-console/scripts/verify_pages_reviews.py --out /tmp/pages-reviews`.
- **About you** = `$ALICE_MIND/cortex-memory/people/<user>.md`, read-only.
- **Usage** = Anthropic `/api/oauth/usage`, fetched server-side (token never reaches the browser).
  Token: first non-expired (`expiresAt`) of `ALICE_CONSOLE_CLAUDE_CREDENTIALS` (default
  `~/.alice-claude/.credentials.json:~/.claude/.credentials.json`), then `CLAUDE_CODE_OAUTH_TOKEN`;
  a 401/403 marks that token rejected and the next attempt uses the next one. Never refreshes.
  **Hard floor: ≤1 upstream request per 5 min per process**, success or failure (single-flight lock,
  attempt stamped before sending); failures back off further (429 `Retry-After`, else 5 min doubling
  to 1 h, never under 5 min); last good value served `stale: true`. The browser also asks
  `/api/nav/usage` at most once per 5 min across tabs (localStorage).
  The panel shows the reason (e.g. "Claude login on this host expired") instead of hiding.
  Journal: one `usage fetch via <source> → HTTP <code>` line per upstream call.
- Hosts without a status site (Bazzite) show "Tasks unavailable" instead of empty lists.
- Verify scripts open views with `scripts/_nav.py::open_tab(page, name)` (goes through
  the avatar menu for System views) and wait on `#profileBtn`, not `.tabs`.
- Browser pass (desktop + phone, full page, every view): fakes —
  `python3 apps/alice-console/scripts/verify_nav_redesign.py --out /tmp/nav-shots`; real
  data (read-only) — add `--live-status http://10.20.30.177:8095`.

## Secrets

Avatar menu → **Secrets** (`/#secrets`, owner only): keys and passwords for the server, one locked file
each in `~/.alice-secrets` (`ALICE_SECRETS_DIR`). Values go in and never out. `backend/secrets_page.py`
(routes), `backend/secret_store.py` (files, and `bin/alice-secret`), `frontend/secrets.js`. Never let a
value into a log line, an error, a variable that lives on, or FastAPI's own body check, which quotes it.
A renewed sign-in without signing out: `alicePasskey.fresh()` / `POST /api/account/fresh/password`.
How it all works: `docs/components/secrets.md`. Test:
`python3 apps/alice-console/scripts/verify_secrets_page.py --out /tmp/secrets-shots`.

## Model notes

Avatar menu → **Model notes** (`/#model-notes`, owner only): every AI model we have tried and which
one we use for which job. Not the System → Models tab, which is LiteLLM configuration.
- **Source:** `$ALICE_MIND/inner/models/*.yaml`, read on each open. No copy, no cache; written by
  `bin/model-note` or by hand. Format, checks and the page's view: `backend/model_notes.py`.
- **`private: true`** models leave no trace: no row, count or pick, and any claim in another note that
  names one is dropped. A note with a mistake in it is left out; `model-note check` lists those.
- Hosts without the directory show "No notes yet."
- Browser pass (counts on screen against the files, desktop + phone):
  `python3 apps/alice-console/scripts/verify_model_notes.py --out /tmp/model-notes [--notes <dir>]`.

## Connection mark (top left)

The Alice mark (LCD "a" + cursor, same glyph as the app icon) shows whether a message can
reach her: teal = connected; amber, pulsing, cursor "…" = reconnecting; grey, cursor "×" =
not connected. Tap or keyboard-focus it for the reason. Plain mark on login / setup.
`frontend/connection.js`, no poll of its own: `/api/chat/stream` (open on every tab) carries
a `console.link` frame `{chat, alice}` every 10 s (`main.py:_with_link`). `chat` = the chat
backend's stream is alive; `alice` = the speaking daemon's `speaking-alive` file is < 45 s
old, read from `ALICE_CONSOLE_WORKER_STATE_DIR` (host path of the container's
`/state/worker`; **set it in console.env on any host but aimax1**, otherwise `alice` is
null = unknown and only the first two hops are covered). Blips < 1.2 s show nothing; amber
turns grey after 15 s. Back from the background (> 10 s) or on `online` it opens a new
stream at once; it also restarts streams the browser gave up on (a 502 while the console
restarts). Browser pass: `python3 apps/alice-console/scripts/verify_connection.py --out /tmp/conn-shots`.

## What Alice is doing right now (line at the top of the chat)

One line, always up to date: "Checking the power readings · 2m 5s", "Idle", or that she isn't
responding; tap for the background jobs. Built in code, no model call.
- **Source:** the daemon keeps `~/alice-mind/inner/state/activity.json`
  (`src/alice_speaking/internal/activity.py`): kind of turn, running tool, jobs. Its mtime is the
  heartbeat (5 s); over 30 s old = not responding, and nothing old is shown.
- **Who sees what** (`web_components/alice_chat/activity_view.py`): only the **primary** owner's
  session gets the text, times and jobs. Everyone else, and the status site's own chat page (a
  shared key, no sign-in), gets "Working" / "Idle". CozyHem shows the detail to Jason signed in.
- **Private in the owner's view too:** anyone else's turn, groups, table / fireside mode =
  "In another conversation"; descriptions pass an allow-list filter (names, paths, ids, commands
  and sensitive topics fall back to a fixed phrase). A new project or product name shows up only
  once it's in `_KNOWN_TERMS`.
- **Transport:** `alice.activity` frames on `/api/chat/stream` (`_with_link`), on change (looked at
  every 1 s) and every 10 s. After 25 s of silence the browser says it can't tell.
- Browser pass (fakes, Jason + Katie, phone + desktop):
  `python3 apps/alice-console/scripts/verify_activity_line.py --out /tmp/activity-line`.

## Profile picture

Avatar menu → **Profile & sign-in** → *Choose picture* (iPhone offers camera / photo
library; `accept="image/*,.heic,.heif,.avif"`) → **crop dialog** → *Save* / *Cancel*;
*Remove* goes back to the letter. `backend/avatar.py`, two steps:
1. `POST /api/account/avatar/preview` — bytes are **sniffed; the declared type is advisory
   only**. Decoded with Pillow from a fixed opener list (JPEG incl. MPO — iPhone HDR JPEGs
   carry the gain map as an MPF 2nd image and Pillow calls them MPO; PNG, WebP,
   HEIC/HEIF via `pillow-heif` incl. 10-bit → 8-bit, AVIF (Pillow ≥11.2 native), GIF/
   first frame, BMP, TIFF, JPEG 2000; never EPS etc.). EXIF-rotated, 16-bit → 8-bit, ICC
   (Display P3) → sRGB, ≤1600 px JPEG (PNG if transparent) held **in memory** under a
   per-user token (15 min, one per user, 6 total; a restart = pick again). 25 MB / 100 MP caps.
   Rejects log WARNING `avatar rejected:` with ctype, extension, byte count, first 16 bytes
   hex, detected kind, exception (metadata only) and the message names what was detected.
2. Dialog shows `GET …/preview/<token>` (works for HEIC on every browser): square stage,
   circle mask, drag + pinch (touch) / wheel + slider (desktop) / arrows and +/− (keys).
   `POST /api/account/avatar/save {token, crop:{x,y,w,h}}` (normalized 0-1, clamped) →
   crop → 256 px webp. Nothing is written before Save.
`POST /api/account/avatar` (multipart, center crop, one shot) is kept for API clients.
Stored at `<dir of ALICE_CONSOLE_AUTH>/avatars/<user>.webp` (mode 600) —
aimax1 `~/.config/alice-console/avatars/`, Bazzite
`~/.config/alice-console-experimental/avatars/`. **Each host has its own picture;
nothing syncs them** (upload on each console you use). Served session-gated at
`GET /api/account/avatar?v=<sha256[:12]>`; `/api/me.avatar_version` carries the hash.
`<alice-chat>` renders no user avatars, so the picture is top bar + menu only.
Browser pass (1440 + 390 touch; Cancel, zoom/drag → Save checks the stored crop, HEIC preview when
`pillow-heif` is installed): `python3 apps/alice-console/scripts/verify_avatar.py --out /tmp/avatar-shots`.

## Home-screen app (PWA)

iPhone: Safari → Share → Add to Home Screen (log in once inside the app; it has
its own cookie jar). `frontend/manifest.webmanifest` (name "Alice", standalone,
`start_url`/`scope` `/`) + icons in `frontend/icons/` (regenerate with
`scripts/make_icons.py`, Pillow, committed PNGs) + apple-* meta tags in both
`index.html` and `login.html`. Manifest + icons are public
(`backend/main.py:_PWA_FILES`, `security.PUBLIC_PATHS`, deploy.sh `SERVED`).
**Cloudflare Access** still answers them with a login redirect for a browser
that isn't signed in to Access; the manifest link is
`crossorigin="use-credentials"` so the CF_Authorization cookie rides along
(manifests are fetched cookieless by default), and iOS installs from the apple-*
tags regardless. The only service worker is `/sw.js`, for push (below): no
fetch handler, nothing cached → no stale UI after a deploy. Safe areas: the header
carries `env(safe-area-inset-top)` as a top border (its colour runs under the
black-translucent status bar), `body.app-page::before` keeps that strip opaque
while a view scrolls, the bottom bar pads `safe-area-inset-bottom` (the only
place the bottom inset is applied). **Full height:** iOS 26 standalone launches with a viewport short by the
status bar and paints *nothing* below that edge (black band) until the document is
screen-tall; then it grows the viewport to the full screen and fires `resize`. The
fitted Chat layout makes `body` position:fixed, so the document was only the short
viewport (#1045 grew the fixed body by the gap instead → bar pushed into the unpainted
strip, labels clipped, band kept). `nav.js` sets `html.pwa-standalone` (only when
`navigator.standalone`, i.e. iOS home-screen) and style.css gives `<html>`
`min-height: min(100lvh, calc(100% + env(safe-area-inset-top)))` — screen-tall, never
taller than the viewport once full, so nothing scrolls. On phones `<alice-chat>`'s own header (`::part(header)`) is
hidden; *Clear chat view* is in the avatar menu while on Chat.
Browser passes (390x844, iPhone insets, standalone):
`python3 apps/alice-console/scripts/verify_pwa_standalone.py --out /tmp/pwa-shots`;
full-screen / no band / keyboard (390x844 + 430x932 with the iOS short-viewport quirk
simulated for real — short painted viewport, vh/lvh = screen, grows once the document
is screen-tall; screenshots composited on a black screen — + 1440):
`python3 apps/alice-console/scripts/verify_ios_fullscreen.py --out /tmp/ios-fs-shots`.

## Inside the iPhone app (jcronq/alice-ios)

The app is a frame: one conversation screen, and behind its "More" button these same pages, each in a
web view of its own. It is known by its user agent (`AliceApp/1`); nothing is allowed because of it.
- `frontend/in_app.js` + `html.in-app` in `style.css`: no header, tab bar or second title, black, no
  microphone in the chat (the app is the microphone). `activateTab()` returns false when the view opens
  as the app's next screen; whoever calls it and then does something there passes that as `hand`.
- `GET /api/nav/app`: what the app lists, with the numbers of what waits. **A new view appears in the
  app by itself** when it is in `APP_MENU` / `APP_SETTINGS` (`backend/nav.py`) and `index.html` has its
  `data-panel`. `secrets` is in the list already and waits for its panel.
- Test: `python3 apps/alice-console/scripts/verify_in_app.py --out /tmp/in-app-shots`. Its fakes are also
  what the app's simulator tests run against.

## Push notifications (Web Push)

Jason's iPhone gets a notification when Alice posts in the chat and no console
page of his is in view. `backend/push.py` + `frontend/push.js` + `frontend/sw.js`.

- **Turn on (iPhone):** the home-screen app (iOS doesn't allow web push in Safari
  tabs) → avatar → Profile & sign-in → Notifications → **Turn on** → Allow →
  **Send test**. Permission can only be asked from a tap. For Safari, denied,
  plain-http and unsupported, the UI explains the situation and shows no button.
- **Worker:** `/sw.js`, scope `/` (`Service-Worker-Allowed: /`, `no-cache`),
  public like `app.js` so update checks never trip on the session. Handles
  `push` (title "Alice", body = plain-text preview ≤140 chars, `tag:
  alice-chat` so a newer one replaces the older) and `notificationclick`
  (focus an open console and `postMessage` it, else open `/?m=<row id>#chat`;
  `push.js` switches to Chat and scrolls to that row; a message that links to exactly one
  review page opens `/review/<slug>` instead; signed out, both come back after sign-in). **No fetch handler.**
- **VAPID key:** generated on first use, `vapid.json` next to the auth file
  (mode 600, never in git): aimax1 `~/.config/alice-console/`, Bazzite
  `~/.config/alice-console-experimental/`. The public half is served at
  `GET /api/push/vapid-public-key` (public route). Deleting the file means every
  device has to turn notifications on again.
- **Subscriptions:** `push-subscriptions.json` next to the auth file (mode 600):
  `{id, user, endpoint, keys, label, created, last_ok}`. Owner-scoped routes
  under `/api/push/` (list, subscribe, unsubscribe, `subscriptions/<id>/delete`,
  `test`). Endpoints must be a real push service (`*.push.apple.com`,
  `fcm.googleapis.com`, Mozilla, WNS). The server POSTs to them, so this blocks
  SSRF. A 404/410 from the push service prunes the device.
- **When it sends:** while any subscription exists, a watcher in the console
  process polls the newest 30 chat rows every 4 s (status-site `/api/chat` paged,
  or the podman-exec log). The first poll only seeds. Each new finished Alice
  row (replies and status posts; not trace cards or drafts) triggers a push,
  **unless** a console page of that user reported `visible` within 40 s. Pages
  post `/api/push/presence` on visibilitychange / pagehide, and every 15 s while
  visible. **At most one push per device per 30 s.** Replies inside the window
  replace the pending one, which goes out when the window closes if he still
  isn't looking. Send test skips both gates.
- **Per host:** each console is its own push origin with its own key and
  devices. Push needs https. On a plain-http URL (Bazzite LAN, aimax1
  `http://10.20.30.177:8089`) the section says so and shows no button. The
  watcher idles when nobody is subscribed.
- Browser pass (fakes, 390 + 1440, no real push service):
  `python3 apps/alice-console/scripts/verify_push.py --out /tmp/push-shots`

## Chat rewind / edit / delete

`POST /api/chat/mutate` (long-press / right-click a chat bubble). The
display log is not the model's context: the console reaches the speaking
daemon's loopback `/api/viewer-chat/context` with
`<runtime> exec <container> python3 -c …` (same passwordless path as the
Services tab), which forks the real session (Claude SDK on aimax1, pi on
Bazzite) at a turn boundary; then the display log is updated — via
status-site `/api/chat/history-op` in statussite mode (status-site owns
`.chat.jsonl`), locally in podman-exec mode. 409 while a turn / send is in
flight. One-deep undo: `{"action": "restore"}`. **Edit happens in the normal
composer**: the message loads into the input (caret at the end) under an "✎ Editing"
strip (quote + status note, ✕ / Escape cancels and restores the pre-edit draft); Send
(labelled Save) runs the edit (Jason's rows are rewound and resent). There is no edit
sheet any more. Browser pass (temp root,
fake session, no live Alice):
`python3 apps/alice-console/scripts/verify_chat_rewind.py --out /tmp/rewind-shots`.

## Reply

Message menu (touch-and-hold / right-click / hover-⋯) → **↩ Reply**, or swipe a bubble right
on touch: a strip above the input shows who + time + a snippet, ✕ cancels. The next send
(typed or spoken) carries `reply_to` (the quoted message's `at`) + `reply_quote` (≤200 chars) +
`reply_label` ("Alice, 9:48 PM", browser local time). The bubble shows the quote; tapping it
highlights the original. Speaking's input starts with `(Replying to Alice, 9:48 PM: "…")`
(podman-exec prompt; status-site surface + stored row). The menu is always available now (Reply
needs neither `mutate-url` nor `voice-url`). Browser pass:
`python3 apps/alice-console/scripts/verify_reply.py --out /tmp/reply-shots`.

## Reactions

Hold one of Alice's messages, or tap the small smiley next to its time → 👍 👎 ❤️ 😂 🤔. It shows
under the message; tap it to take it off, or pick another one instead. `POST /api/chat/react {at, emoji, action}` → the status
site's `/api/chat/react`, so both chats show the same ones (`.chat-reactions.jsonl`), within a few
seconds and without a reload. 👎 (stop, or wrong), 🤔 (unclear, explain it better) and a 👍 on a question
of hers he hasn't answered (a yes, but not for anything destructive, public, costly or hard to undo) start
a turn after 5 s, unless he takes it back or changes it; also later, while that turn still waits. The others don't:
Alice reads "Jason reacted 👍 to your message …" in the recent chat of his next message. She reacts with `status-chat --react 👍 [--at <message_at>]`.
Jason's own thread on a host with a status site only (`/api/me` `chat_react`).

## Queued messages (sent while Alice's turn is running)

Jason's own bubble shows the state; there is no separate "↪ Delivered — queued" Alice
bubble (old stored ones are hidden). A user row with `queued: true` renders dashed and
muted with **⏳ Queued · waiting for current step**. When speaking ingests it, the backend
clears the flag on the same row (same `client_id` key), and `<alice-chat>` swaps that
bubble in place for a normal one, so there's never a second bubble.
- **podman-exec (Bazzite):** the daemon's CLI wire says `queued` (diverted into the running
  turn), then `steered` (delivered at her next step) or `turn_start` (it rolled over into
  its own turn). The console sets/clears `queued` on the stored `chat-podman.jsonl` row and
  pushes the row over SSE. It's only reported while the send is live, so a console restart
  can't leave a bubble stuck.
- **statussite (aimax1):** status-site stores `queued: true` when a chat turn is open in
  `.chat-status.jsonl`. Speaking's surface watcher also writes a `queued` row when a
  status-chat surface lands while any turn holds the lock. `read_chat` reports `queued`
  until the `read` row for that `message_at` exists (written when its turn starts), and
  never for anything older than 1 h.
- **Signal:** the mid-turn stitch reacts ⏳ (`inbound_stitch_ack_emoji`), then 👀 once
  the steer is drained (or the next turn starts, the usual "received").
- Browser pass (both backends, fakes, desktop + phone, full-page screenshots):
  `python3 apps/alice-console/scripts/verify_chat_queued.py --out /tmp/queued-shots`.
- **Edit on a queued bubble takes it out of the queue** the moment the editor opens:
  `POST /api/chat/cancel-queued {target}` (session-gated, Jason's own rows only, never
  gated on a running turn). Send re-queues the edited text as a normal send; ✕
  re-queues the original. 409 `{delivered: true}` = Alice got it first → the edit
  falls back to the rewind/edit path with a note in the strip. Queued messages with
  attachments use the delivered path (files can't be re-sent).
  - podman-exec: the console asks the daemon (`/api/viewer-chat/context`
    `{"action": "retract_queued", "text": <exact prompt>}`) to take the CLI event back
    from the mid-turn inbox (pi: unlink the unclaimed steer file — the extension's
    rename-claim is the arbiter) or the dispatcher queue; the waiting `alice-client`
    gets `retracted` + `done`; the row leaves `chat-podman.jsonl`, SSE `chat.removed`.
  - statussite: status-site `/api/chat/cancel-queued` and Speaking's surface handler
    both `O_EXCL`-claim `inner/surface/.claim-<hash(message_at)>`
    (`src/status_site/chat_claim.py`); the loser backs off. A won cancel archives the
    surface to `.handled/` and drops the row from `.chat.jsonl`.
  - Tests: `tests/test_chat_queued_retract.py`, `tests/test_alice_console_chat_backends.py`,
    `web_components/alice_chat/tests/test_edit_composer_playwright.py` (1440 + 390 touch +
    simulated iOS keyboard; `ALICE_CHAT_SHOTS=<dir>` for screenshots).

## Signal voice calls

`backend/calls/` holds a phone call the way conversation mode does in the browser. Off
until Alice's daemon says who may call; needs `node` on the host and the `statussite`
backend, so aimax1 only. [How it works](../../docs/components/signal_calls.md).

## Conversation mode by the engine of the calls (off)

`backend/conversation/`: a web socket for microphone and voice, so that every device has the same
conversation. The page doesn't use it yet. [What it is, and what a client has to do](../../docs/components/conversation.md) ·
[design](../../docs/designs/conversation-engine.md)

## Voice mode (push-to-talk + spoken replies)

The Chat tab has a mic, a speaker toggle, and a stop button, all in `<alice-chat voice-url="/api/voice">`.
- **Talk:** hold the mic and release to send, or tap to start and tap again to send (2 min cap).
  The browser captures raw PCM with Web Audio and posts a 16 kHz mono WAV to
  `/api/voice/transcribe` (no MediaRecorder, so no per-browser codec). After the first press the
  mic stays **warm** (released after 2 min idle, when the tab hides, and on WebKit before a reply
  plays, because an open mic moves iOS playback to the earpiece). While warm it keeps a 500 ms
  **pre-roll**, so a word said as the finger lands is not cut. The mic turns red only once real
  audio is flowing ("Starting mic…" until then), and capture runs 200 ms past release. The transcript then goes through the normal `POST /api/chat`,
  so it shows as Jason's bubble, marked `input: "voice"` (tagged *voice*).
- **Listen:** Alice's replies to a voice message are read aloud via `/api/voice/speak` (WAV)
  while the speaker toggle is on (the default, kept in localStorage). Typing a message ends
  conversation mode, so replies to typed messages stay silent. Pressing the mic interrupts
  playback.
- **Conversation mode** (the waveform button next to the mic; push-to-talk stays): hands-free,
  like ChatGPT voice. The mic stays open; an energy VAD with an adaptive noise floor
  (`chat-helpers.js vadStep`) starts an utterance after ~120 ms of voice, keeping **500 ms of
  pre-roll**. **Streaming STT (word-based end of turn, 2026-12-20):** from that onset the mic
  PCM streams over `WS /api/voice/stream` (`backend/stream_stt.py`, 16 kHz int16). Every
  400 ms of audio the server runs the current STT engine (whatever `voice.engines()` picks,
  language included) on **only the uncommitted tail** (audio after the last committed word +
  1 s lead-in, Silero-masked; no speech after the committed words → no model run). A word is
  **committed** when two consecutive passes agree (longest common prefix) or it ended 1.5 s
  before the pass's end. Partials carry `words`, `stable` (committed count) and `stable_ms`;
  his bubble shows all words live. His turn ends **`TM_WORD_END_MS` = 2.5 s after the last new
  committed non-filler word** (one constant, no knob; an uncommitted real word holds it ≤ 1 s
  more). Loudness never ends, holds or reopens a turn: breath / baby / hiss make no words; a
  stream with no word is dropped once the VAD goes quiet, or after 6 s. At the end the whole
  stream goes once through the `/transcribe` pipeline (`voice.transcribe_file`: Silero trim,
  STT, speaker ID, diarization, clip log, voice token), so the message and speaker chip come
  from the full clip. No socket / socket dies / no partial for 3 s → back to VAD clips
  (`/transcribe`, 800 ms silence end) for the rest of the session. CPU on aimax1 (Parakeet
  int8, 8 threads, 271 s replay of real clips): per pass p50 113 ms / p90 155 ms, model input
  p50 2.1 s / max 6.2 s, recogniser busy 29% of real time (one pass over the whole 271 s: 9.5 s).
  Tests: `tests/test_alice_console_voice_stream.py`,
  `web_components/alice_chat/tests/test_turn_machine_words.py`; real-engine replay:
  `scripts/conv_stream_replay.mjs`. Each utterance is transcribed and sent
  (marked `input: "voice"`), and Alice's reply is spoken **sentence by sentence**: from live
  drafts as they stream (podman-exec / Bazzite), or the whole reply split into sentences
  (statussite / aimax1, no drafts there). The next sentence is synthesised while the current
  one plays. Then it listens again. A bar above the textarea shows **Listening / Hearing you /
  Thinking / Speaking**; a provisional bubble shows while it hears and transcribes, then the
  transcript lands as a normal bubble tagged *voice*. Ends after **2 min** of quiet, when the
  tab hides, on typing a message, or on a push-to-talk press. The speaker toggle doesn't apply
  (conversation mode always speaks).
  - **Turn-taking** (`web_components/alice_chat/src/turn-machine.js`, 2026-12-20): one pure
    state machine (no DOM, no timers, time injected) owns every rule; the UI and audio code only
    dispatch events (VAD start/end, clip transcribed, window elapsed, reply arrived, TTS
    started/ended, stop / End / Undo taps) and carry out its effects. States: per speaker
    silent → speaking → pausing → done; Alice idle → thinking → reply_queued → speaking; the floor.
    Double-tap the bar (or `localStorage["alice-chat:turn-debug"]="1"`) for a debug strip.
    - **Never held:** every clip is sent, labelled: the name, "low confidence: <guess>"
      (`probably:`), or "unrecognized" (Speaking still gets the "(Speaker: unrecognized…)" note).
      No greyed Tap-to-send bubbles, no spoken "Was that you?" / "Who's this?" in conversation
      mode (naming a voice: Config → Voice → Who is this?).
    - **Clips, not merges:** each VAD segment is transcribed on its own and the utterance is the
      clips stitched by **capture start** (a slow head can't land after its tail). The POST
      carries `voice_tokens: [{token, inherit?}]`; the console resolves them together
      (`speaker.chat_voice_multi`: one name and nothing that disagrees → that name; plus an
      unmatched clip → `probably:`).
    - **Inheritance:** a short / unmatched clip starting ≤ 5 s after a confidently identified one,
      no other voice in between, is that person at low confidence. The client proposes it; the
      server accepts only if its own issue-order record agrees (≤ 15 s, no other verdict between).
    - **Adaptive end of turn:** per speaker, ≈ p90 of his own pauses + 150 ms, clamped
      1.2–3.5 s, default 1.5 s until 4 pauses are known (kept in localStorage across sessions);
      a transcript that trails off (`awaitsMore`: "…kind of", "…is", "…and") waits ≥ 3 s.
    - **She answers the present** (the same rules as on a Signal call): when his window ends the
      message goes out, and until something of the answer is heard the bar says "Thinking · keep
      talking to add more". If he speaks again while she thinks or answers, she is quiet and the
      running turn is ended (`POST /api/chat/cut` → `wake.sock` → the daemon). His new words go
      out by themselves with `spoken_over: {before, heard}`: what is unanswered and what he had
      heard of her. An answer that comes all the same is shown, marked "Not read aloud", never
      spoken. Agreement ("mhm, okay") and noise cut nothing off; words that turn out to be none
      let her go on. Ending a turn needs the status-site chat and calls switched on; with
      podman-exec the old turn takes his words in at its next step. Side effects aren't undone.
    - **Live answer** (status-site chat, calls switched on): the text of a conversation turn is the
      answer. The daemon passes it on as it is written, the console publishes it as `chat.draft`
      on `/api/chat/stream` (`backend/calls/live.py`), and the finished row takes its place.
      Shared with the phone, and what isn't: `docs/components/signal_calls.md`.
    - **Barge-in, every platform (iOS too):** the mic stays open while Alice talks
      (`getUserMedia` echoCancellation + noiseSuppression + autoGainControl on). While she plays
      the VAD needs +16 dB over the floor (and ≥ -42 dBFS) for ≥ 300 ms, so her own audio leaking
      past the canceller doesn't count; sustained speech stops playback (browser pass: 325 ms after
      onset) and becomes his next message. The mic is never cut because she's talking.
    - **Never talks over him:** read-aloud never starts while he's speaking or inside his
      end-of-turn window; it waits for the floor.
    - **Written is written:** what `status-chat` posts in a turn that is answered by voice gets
      `kind: status, written: true` and is never read aloud.
    - **Only replies speak:** chat rows carry `kind: reply|status` (podman-exec: every Alice row
      is a reply; status-site `status-chat` stamps `reply` + `in_reply_to` while a chat turn is
      open, else `status`). Status posts, worker milestones, and a superseded turn's answer are
      shown, never read aloud. Caveat: a background worker's status-chat during an open chat turn
      still reads as a reply.
    - **Bar:** while Alice speaks, the whole left label area ("Speaking · tap to stop") is the stop
      target; End is small on the far right (✕, ≥ 16 px away) and shows "Conversation ended ·
      Undo" for 4 s instead of a confirm. The toolbar wraps instead of overlapping (Attach is an
      icon; Send hides in a voice mode while the composer is empty).
    - Tests: `pytest -q web_components/alice_chat/tests/test_turn_machine.py` (every scenario
      above, table-driven) + `test_composer_toolbar_playwright.py` (no overlap at 320/375/390/430
      px in every mode state). Browser pass (fake mic/STT/TTS, desktop + iPhone UA):
      `python3 apps/alice-console/scripts/verify_turn_taking.py --out /tmp/turn-shots`.
    - **Stream invariant:** the page's open stream is always an open clip of the machine's
      utterance. Any step that drops a still-streaming clip (a rejected probe, a message
      that was only agreement) emits `cancel_stream`, and `_convPcmWords` closes a stream the machine no
      longer tracks. Without that, every later word went into a stream nobody read and the
      mode went deaf after a send (live 2026-12-21). Fuzzed in `test_turn_machine_words.py`;
      browser pass: `python3 apps/alice-console/scripts/verify_conv_rearm.py --out /tmp/rearm-shots`.
    - Table and fireside modes still use their own open-mic loop (iOS pauses the mic there).
  - **Listening sounds** (an experiment, off): once in a while a "mm-hm" where he
    pauses in something long; never before an answer. For whom: `scripts/listening-sounds.sh <host> on jason`.
    [How it works, and what was measured](../../docs/components/listening_sounds.md).
  - **Noise gate** (`backend/vad.py`): every `/transcribe` clip goes through **Silero VAD**
    (MIT, sherpa-onnx, CPU, ~15-35 ms) before STT. Under 0.3 s of speech ⇒ `noise: true`, no STT,
    quietly dropped (outcome `dropped/noise`). Otherwise the clip is **trimmed to Silero's speech
    segments ± 0.3 s**, so a squeal inside a sentence never reaches Parakeet, which turns squeals
    into "Yeah, yeah, yeah, yeah." (5/14 synthetic squeal/laugh/noise clips ungated). Speaker ID
    scores the trimmed clip. Silero threshold **0.2** (not 0.5: 0.5 lost real words under noise).
    `scripts/voice_noise_eval.py`: speech kept 23/24 (the one loss: a breathy voice at SNR 0 dB),
    squeal / laugh / noise gated 14/14. Synthetic squeals are a proxy for a real baby.
  - **Clip log** (`backend/clips.py`): a `/transcribe` clip is kept with its transcript, STT
    ms, speaker verdict, the client's segment timings (mode, speech/preroll/trail ms, why it was
    cut) and its outcome (sent / held / dropped / tap-sent / discarded, reported by the client).
    `~/.local/share/alice-console/voice-clips/<date>/<id>.{wav,json}` (dir 700, files 600; knob
    `ALICE_CONSOLE_VOICE_CLIPS_DIR`), capped at 2 GB (oldest first), behind the session. That folder is
    the primary owner's; anybody else's clips go to `voice-clips-people/<id>/`, by who is signed in.
    Account → Your recordings lists, plays and deletes the caller's own; those from before the
    folders per person are only counted (`scripts/count_foreign_clips.py`). Config → Voice → Voice
    clips shows the count/size and **Delete all clips** (the owner's own). Fake backends keep none unless the knob is set.
    Fireside and table mode keep none. For whom `keep_audio` is on (off by default), what they say to Alice goes to
    their folder on the NAS for good instead: `backend/kept_audio.py`, `docs/components/kept_audio.md`.
  - **Latency** (end of speech → first audio) = end-of-turn wait (his window, 1.2–3.5 s; STT runs inside it) + upload
    (~0.1–0.15 s) + Alice's turn + first-sentence TTS (~0.25–0.3 s) + download. Each turn's
    breakdown is in `<alice-chat>._voiceMetrics`, the `alice-chat-voice-metrics` event, and a
    `console.info` line. `/transcribe` returns `ms` and `/speak` an `X-Voice-Ms` header (model
    time only).
- **Read aloud:** any message (Alice's or Jason's) → message menu (touch-and-hold on a phone,
  right-click or hover-⋯ on desktop) → **🔊 Read aloud**. Same `/speak` (Kokoro), one sentence
  chunk at a time with the next one synthesised while one plays; markdown/code stripped
  client-side (`ttsSource`, mirrors `speech_text`) and a quoted reply-to block skipped. While it
  plays the item reads **■ Stop reading**. The menu opens whenever `voice-url` is set, even
  without `mutate-url` (then it's just Read aloud + Cancel). Bubbles get
  `-webkit-touch-callout: none` + `user-select: none` on touch so the hold opens the menu, not
  iOS's callout/selection. Browser pass:
  `python3 apps/alice-console/scripts/verify_read_aloud.py --out /tmp/read-shots`.
- **Words the voice says wrong** ("mm", "shh", "hitchhiker"): `backend/say_as.py` puts them right in `KokoroTTS.synth`,
  so everywhere and only in the sound. Teach it one: `scripts/say-as.sh <host> hitchhiker hitch-hiker`, no restart.
  Words said two ways ("I live here", "it's live"): `backend/by_context.py`, rules by the neighbouring words; the sentences
  they are held to: `tests/fixtures/homographs.txt`. [How, and how a hum is made](../../docs/components/say_as.md).
- **Speakable rewrite** (`backend/speakable.py`, `POST /api/voice/speakable` → NDJSON sentences):
  every whole-message read (Read aloud, spoken replies, conversation final reply, table,
  fireside) goes through it before `/speak`; on-screen text is unchanged. Plain prose → fast
  path, no model. Otherwise `claude-haiku-5-5` (streamed, credential from the console's env /
  `ALICE_CONSOLE_ENV_FILE`; OAuth tokens need the Claude Code identity block first in `system`)
  rewrites checklists/tables/lists/links for the ear; the client fills the first queue slot
  with sentence one, so audio starts before the rewrite ends. No first sentence in 1.5 s, an
  API error or no credential → deterministic `cleanup()` (✅ → "Done:", table rows → sentences,
  links/paths/code → "on screen"). Cached by text hash. Live conversation-mode drafts go
  through `draftSpeech` (chat-helpers.js): prose sentences straight to `/speak` (no added
  latency); a list/table/checklist/code/emoji-led block is held until it ends (blank line,
  prose resumes, or the final reply), then that block alone goes to `/speakable` with
  `context` = the sentence spoken before it; its sentences are inserted in order ahead of any
  prose queued meanwhile. `/speak` itself applies `cleanup()` only. Fake voice never
  calls the API. Measured (2026-12, aimax1 container): fast path ~0 ms, Haiku first sentence
  520-950 ms, fallback ~0.1 ms plus the failed call's time.
- **Audio attachments** (wav/mp3/m4a/ogg/opus/aac/flac) render as an inline `<audio controls>`
  in the bubble (caption + Download button; starting one clip pauses the others; a format the
  browser can't decode, e.g. Ogg on older iOS, says "use Download"). The src is the normal
  session-gated `/api/chat/attachments/…` URL; both backends answer Range with 206, which
  iOS Safari's `<audio>` needs. Audio types are on the upload allowlists (console
  `_DEFAULT_CHAT_MIME_ALLOW`, status-site `MIME_ALLOWLIST`, picker `ACCEPT`).
- **Config → Voice** (`frontend/voice_config.js`, `/api/voice/voices|preview/<id>|voice`): the
  Kokoro shortlist by v1.0 grade (af_heart A, af_bella A-, af_nicole B-, bf_emma B-, am_michael
  C+, bm_george C, af_sarah C+) plus GPU samples (chatterbox, chatterbox-turbo, qwen3-tts
  serena/aiden) labelled "needs GPU — preview only". ▶ Preview plays one fixed sentence (the
  same one the GPU samples read); "Use this voice" sets the live TTS voice for `/speak` and
  persists it in `voice.json` next to `auth.json` (mode 600; default af_sarah). Kokoro previews
  are rendered at warm-up (or first request) into `~/.cache/alice-console/voice/previews/`,
  keyed by the sentence's hash; GPU samples ship as m4a in `assets/voice-previews/` and are
  served only through the gated preview route. "Open conversation" there says after how much quiet
  conversation mode ends by itself (`conversation_quiet_min` in `voice.json`, minutes, 0: never,
  default 480); the page hears it over `/api/voice/stream`. Browser pass:
  `python3 apps/alice-console/scripts/verify_voice_picker.py --out /tmp/picker-shots`.
- **Speaker ID** (`backend/speaker.py`; Jason and Katie, same trust, plus any number of other household members, e.g. Junie): every `/transcribe` clip is
  also embedded with **3D-Speaker ERes2Net** (VoxCeleb, Apache-2.0, sherpa-onnx, 2 CPU threads,
  p50 34 ms / p95 65 ms per clip) and cosine-scored against the enrolled voiceprints, alongside
  STT. The verdict stays server-side behind a single-use `voice_token` (10 min TTL);
  `POST /api/chat` resolves it, so a message's speaker is the server's verdict on the very clip
  that was transcribed, never a name the client sends. The speaker rides the same path as
  `input: "voice"` (row `speaker`, status-site surface frontmatter `speaker:` + a one-line
  "(Speaker: Katie, identified by voice.)" / "unrecognized voice" note; podman-exec puts the
  note in the prompt). The UI chip reads **Katie (voice)**, **unrecognized voice**, or **voice
  (too short to identify)**. Speech length for the 1.0 s floor is Silero's (gain-invariant), not
  frame energy: hands-free phone audio peaks near -42 dBFS and the old energy floor measured
  0.0 s in 14 s clips.
  - **Policy:** no one enrolled ⇒ ID is off and voice messages look as before. Under **1.0 s of
    speech** ⇒ `short`, not identified (in the eval, sub-second clips would be rejected 50% of
    the time at the threshold). Best score ≥ **0.62** ⇒ that person, else `unknown`.
    Push-to-talk **always sends** (tagged), and so does conversation mode (labelled, see
    Turn-taking). A speaker-ID failure never costs the transcript.
  - **Enrollment:** Config → Voice → Speakers → Enroll (or Re-enroll / Delete) per name; Jason and
    Katie are always listed, anyone else via **+ Add person** (name → slug, display name kept). Read 5
    prompts (tap Record / Stop, ≥1.5 s each); Save posts the clips. The server keeps only the
    L2-normalised mean embedding in `speakers.json` next to `passkeys.json` (mode 600; never
    served; `GET /api/voice/speakers` lists names only), and rejects a clip that doesn't match
    the others (leave-one-out < threshold) by number. Entries from another model show
    "re-enroll".
  - **Threshold** `ALICE_CONSOLE_SPEAKER_THRESHOLD` (default 0.62 = the EER point of
    `scripts/speaker_eval.py` on 28 English Kokoro voices, 6272 trials: EER 0.6%; at 0.62 FAR
    0.6% overall / 2.1% for same-sex same-accent impostors, FRR 0%). **Synthetic voices are only a
    proxy:** they're far more distinct than two people in one house, so retune from
    `speaker-scores.jsonl` (next to `speakers.json`, mode 600: per-clip scores, speech length,
    decision, ms; no audio, no text) once Jason and Katie have enrolled.
  - **Calibration (real phone audio):** Jason's real clips scored 0.73 / 0.75 at 3.6 / 6.4 s but
    0.59 / 0.57 at 1.7 / 1.2 s (him, rejected at a flat 0.62). The bar now depends on length:
    **0.55 under 2.5 s of speech, 0.62 above** (`threshold_for`). A best score from 0.50 up to the
    bar is **`probably:<name>`**: chip "low confidence: Jason (voice)", Speaking is told "probably
    Jason … not certain"; conversation mode sends it like any other. On Kokoro the rule accepts
    100% of genuine clips at 0.9% false accepts overall (1.1% under 2.5 s, 3.2% same-sex
    same-accent; another 2–6% of impostors land in "probably"). With only one person
    enrolled there's no impostor contrast yet, so long clips keep 0.62.
  - **Signal calls** go through the same code with their own bars, `speaker.PHONE` (0.60 at every
    length, `probably:` from 0.48), at most 0.1 s after the transcript (`voice.CALL_NAME_WAIT_S`,
    else no name), no overlap separation, nothing refined or clustered. `calls/voices.py` turns
    the verdicts into who is speaking on the call. Numbers: `docs/components/signal_calls.md`.
  - **"Who said this?"** — every voice message's chip is a button (rows carry `voice_clip`): pick
    Jason / Katie / … / Someone else. A tap in this logged-in console is a confirmation (a spoken
    "yes it's me" never is): the clip goes into that person's voiceprint (`merge_clip`, weighted
    by clip count; a new name starts a person), and history shows the confirmed name
    (`voice-relabels.json`, mode 600, applied in `GET /api/chat`). Clips with a score ≥ 0.75 and
    ≥ 2 s of speech also refine the voiceprint automatically (weight capped at 50).
  - **Unrecognized voices → "Who is this?"** (`backend/clusters.py`): every kept clip with ≥ 1.5 s
    of speech that isn't an enrolled person's joins the nearest cluster (cosine ≥ 0.62 to its
    centroid) or starts one, enrolled or not (`voice-clusters.json`, mode 600). Config → Voice →
    *Who is this?* lists them: ▶ sample (the clearest clip, served only through the gated route),
    a name box (**This is…** enrolls / merges), **Not a person** (TV, radio: those clips are then
    dropped in conversation mode). `POST /api/voice/clusters/<cid>/claim` (a spoken "I'm Junie"
    with that clip's token) labels a cluster **unconfirmed**; a name that matches an enrolled
    person is refused. Conversation mode no longer asks "Who's this?" out loud (since 2026-12-20
    an unknown voice is sent, not held, and Speaking hears it's unrecognized). Unconfirmed voices'
    messages go through, tagged "Junie (unconfirmed voice)", and Speaking is told to treat them as
    an unknown person until Jason / Katie confirm them in Config → Voice.
  - **Per-word speakers** (`backend/diarize.py`): with ID on, clips over **2 s** of audio (or a
    `probably:` verdict) also go through **sherpa-onnx diarization**: pyannote segmentation-3.0 (MIT,
    5.7 MB, sha256-checked into `~/.cache/alice-console/voice/diarize/`) plus the same ERes2Net model,
    with fast clustering (threshold 0.5, speaker count not forced) and min_duration_on/off 0.3/0.5 s.
    It's one instance behind a lock, segment ends are clamped, and the input is 16 kHz mono float32.
    Each local voice (its segments minus overlaps) is embedded and matched with the usual rule. Each
    Parakeet word (onnx-asr `with_timestamps()`, same run as plain STT) goes to the segment it
    overlaps most. A word that is ≥ 50% inside a region where two people overlap is tagged
    **overlapping**, not guessed. With more than one person, the server writes the message as lines
    ("Jason: …\nKatie: …\n(overlapping): …"), and the row's speaker is `multiple` (chip "several
    voices"). Speaking gets a note on what each label means. The lines are trusted only while the
    text is exactly what the server wrote: an edited text → `unknown`. Conversation mode sends a
    split clip like any other (stitched with other clips, its speaker becomes `unknown`). A mixed clip refines no
    voiceprint and joins no cluster. `unknown` / `short` / `multiple` / `overlapping` can't be
    enrolled as names.
    - **Overlap separation** (aimax1 only: `ALICE_CONSOLE_GPU_VOICE_URL`; constant
      `diarize.SEPARATE_OVERLAPS`): each overlapped stretch (±0.15 s, ≤ 2 per clip) goes to
      `gpu_voice.separate()` (SepFormer on the 3070). Each 8 kHz stem is upsampled to 16 kHz,
      transcribed and identified, giving "Jason (overlapping): …" lines. Busy, unreachable, or over the
      **2 s** budget (`SEPARATE_BUDGET_S`) → it stays "(overlapping)". It runs in its own thread and is
      never awaited past the budget.
    - **Latency** (real models, CPU, research clips 3–9 s): diarization 15–100 ms (segmentation
      ~15 ms, the rest per-voice embeddings). It runs alongside STT, so the added wall time is
      0–22 ms. `with_timestamps()` costs the same as plain STT. Each clip's `diar.ms` is in the clip log;
      `/transcribe` returns `speaker.diar_ms`. Separation, when used, adds the GPU round trip
      (~90–300 ms warm), capped at 2 s.
  - Model downloads once (26.5 MB, sha256-checked) into `~/.cache/alice-console/voice/speaker/`
    at warm-up. Browser pass (two fake mics, fake embedder, fake alice-client recording prompts):
    `python3 apps/alice-console/scripts/verify_speaker_id.py --out /tmp/speaker-shots`.
- **Voice modes** (the grid button next to the conversation toggle → a sheet: Conversation /
  Table / Fireside / Transcribe / Transcripts…). Table, Fireside and Transcribe share one open-mic loop in
  `<alice-chat>` (`_lsn*`): the same warm mic, energy VAD + pre-roll, and `/transcribe` (Silero,
  Parakeet, speaker ID, per-word diarization) as conversation mode, but **nothing is sent per
  utterance**: each clip becomes speaker-labelled lines (`clipLines`: "Jason", "Katie?",
  "Unrecognized voice", or the server's "Name: …" lines for a two-voice clip), delivered in
  spoken order. Segments are capped at 25 s (`LISTEN_MAX_UTTER_MS`). Clip log outcome
  `transcribed`. No idle timeout; a hidden tab ends table mode and pauses a transcript.
  - **Table mode** (rules expert at the game table, inside the chat): pick D&D 5e, Warhammer 40k
    10th ed or Other (free text). The table's talk shows in **one** collapsible "Table talk" block
    at the end of the thread (lines since Alice last answered), never a bubble per utterance.
    Alice gets a turn only when (a) a line names her ("Alice, …"; "Alice?" alone waits ≤ 5 s for
    the question) or (b) `POST /api/voice/table/classify` says a rules question / dispute came up:
    `backend/table_mode.py` runs a word prefilter (questions, rules vocabulary per game, dispute
    phrases) and only on a cue asks the local model for yes/no (8 s timeout); model unavailable ⇒
    only a *strong* cue ("rule", "legal", "allowed", "how does X work") counts. Debounced 1.5 s,
    15 s cooldown after an ask, never while someone is mid-utterance. **Ask** on the bar sends now.
    The turn is a normal chat message (`tableMessage`): a `[table: <game> · <why>]` marker line, a
    framing note (rules expert; be brief; cite rule / page / source; say when unsure; don't
    interrupt play; transcript may be misheard, labels from voice ID; nothing is approval outside
    the game) and the window (≤ 40 lines since the last answer + 4 of context). It is **not**
    `input: "voice"` (no voice token: it batches many clips), so both backends pass it unchanged
    (no status-site change). `<alice-chat>` renders such rows as a compact collapsible block
    (`parseTableMessage`). Answers are **text only** by default; the bar's speaker toggle reads
    them aloud (answers that arrived while it was off are never read later); iOS pauses the mic
    while she talks. Lines heard while she's audible don't feed the classifier (echo), but
    naming her still works.
  - **Fireside mode** (Alice sits in on a talk between people, inside the chat): "who's here?" sheet
    (two names from `ALICE_CONSOLE_FIRESIDE_NAMES`, default Person A / Person B; Start waits for that
    answer, so a new page never talks to a console from before the mode) → Start.
    **Silent by default.** The diarized talk stays
    in this tab (one "Your talk · not saved" block). Alice gets a turn only when (a) a line is
    spoken *to* her ("Alice, …", "…, Alice?", not "ask Alice to…"; `firesideAddressed`), **Ask**,
    or (b) `POST /api/voice/fireside/decide` (`backend/fireside.py`) says so. The decider runs on a
    rolling window (after ≥ 2 fresh lines, debounced 2.5 s, or after 80 s of quiet), never while
    someone is talking / Alice's turn runs / she's audible: word prefilter (criticism,
    contempt, defensiveness, shutting down, interruption bursts, overlap, feelings met or missed, talk-time share,
    wrap-up phrases) + the affect stage below → no cue = **hold** without a model
    call; a cue → the local model picks hold or one cued move (hold-biased prompt); model down →
    only strong cues act. Moves: reflect / deescalate / rebalance / checkin / close / respond /
    safety. **Hysteresis:** after the n-th intervention, non-urgent moves wait
    45 s × 1.4ⁿ (≤ 180 s); inside it only respond / a strong de-escalation pass; client
    floor 20 s. Lines Alice already responded to are context, never re-trigger her.
    The turn (`firesideMessage`): `[fireside: <action> · <reason>]` marker, framing (warm, neutral,
    both by name, 1–3 spoken sentences, ask don't prescribe, PRIVATE: write nothing to
    memory/notes unless asked to save, what to do when somebody is in danger), talk time (session + since she last spoke), the voice summary, the decider's reason,
    the window. Opening turn on Start (ground rules, what each wants to talk about). **Wrap up** →
    closing turn (needs, agreements, next step) → sheet: **Save summary** (a save turn: one short
    note, no transcript; then Remove from chat / Keep) or **Discard** (`mutate-url` rewind to the
    session's first message: gone from the display log *and* Alice's real context). The rewind can
    only cut at a turn boundary, so it also drops any Signal / task turns that arrived mid-session
    (removing just the session's turns would mean splicing the transcript, and those turns may have
    seen the session anyway). Discard first asks the rewind **preview**; when
    `other_channel_turns_dropped` > 0 (or the preview fails: count unknown) a confirm names the
    count ("2 other messages Alice received during the talk … are also dropped"); 0 ⇒ no extra
    step. A reload with a session still open (tab closed without choosing) shows a prominent
    **Unfinished talk (Person A & Person B)** sheet: Discard (recommended) is the primary,
    focused button; Keep it in chat is the other; a backdrop tap / Escape doesn't dismiss it, and
    nothing is removed without a tap. A record left by another version of the page
    (`alice-chat:<mode>-open`, `openTalks`) is offered the same way. **Start** also POSTs `/api/voice/fireside/warm`
    (fire-and-forget; one 1 s silent clip through alice-voice-gpu `/emotion`, deduped 30 s), so the
    first clip doesn't lose its affect to the SER cold load (~4 s vs the 2 s budget); the GPU
    service's own 5-min idle unload still applies. Read-aloud **on** by default (bar toggle), never
    over someone mid-utterance. **Privacy:** `/transcribe` keeps no clip (audio/text) and learns no
    voice clusters for `mode: "fireside"`, nor for any mode outside `KEPT_MODES`. Every gate on the
    voice mode (console, daemon, status site) counts a mode it doesn't know as one with others there.
    - **Danger** (`backend/fireside_danger.py`) goes before everything: a question to her, check-in, cooldown,
      client floor, "only speak when we ask". **Words** first (~0.2 ms for a short window; a strong hit is the answer, a weak
      one a reason to ask), then **one small call to the local model** about every window with new speech, asked only this:
      ~0.5 s with swift-qwen4 (several seconds for the first one after it has been idle). It can't wave off a strong hit; without it strong hits
      decide. Kinds: self / partner / child / other (`danger: {kind, also, level, via}`, `asked`: they also asked her something).
      **No answer waits for the model:** a `respond` comes back with `danger_check: "pending"` (after ≤ 2 s if a weak word was
      there), a turn by name gets the words' verdict from `/fireside/voice`, and the page asks `POST /fireside/danger` beside it; what that
      finds becomes a safety turn as soon as nobody talks. It also covers what the decider doesn't see in time (one line, then silence;
      the floor), at most one call per 4 s of talk. The turn (`firesideSafety` in `chat-helpers.js`): with fear or violence between the two she
      stops the talk neutrally and names neither hotline nor reason while both can hear (the bubble says "a pause", without a reason: the
      screen is shared); suicide is asked about openly; alone, the person gets the one fitting number. After a stop for partner / child the
      decider only lets her answer when named (`session.stopped`). Invented sentences, found and look-alikes:
      `tests/fixtures/fireside_danger.json`; put a new miss or false alarm there first, then change the rules.
    - **Affect stage** (`backend/affect.py`): `/transcribe` (fireside clips only) returns `affect`
      per line: RMS energy, F0 median + range (numpy autocorrelation, 70–400 Hz), speech rate,
      gap before the turn (< 0.15 s = cut-in), ~10 ms per clip; plus arousal / valence /
      dominance from alice-voice-gpu `/emotion` (audeering wav2vec2-large-robust-12-ft-emotion-
      msp-dim, CC-BY-NC-SA-4.0, fp16 on the 3070) within a 2 s budget (off / busy / slow →
      prosody only). The decider reads every number against **that speaker's own baseline** (median
      of their earlier utterances, ≥ 3), so a naturally loud voice isn't "angry": flags elevated /
      both rising / withdrawn (quiet + flat/short/slow) / upset (valence down) / cut-ins, and a
      text line ("Kim: energy +7 dB vs their baseline, pitch rising, aroused; Jordan: quieter
      (−6 dB), shorter turns") that goes to the model and to Speaking. Voice alone is never a
      *strong* cue (≤ 3 points), excited-and-positive isn't heat, a withdrawn person's low valence
      isn't heat.
      **Every** fireside turn carries the voice line: decider turns use the verdict's, the others
      (by name, Ask, opening) ask `POST /api/voice/fireside/voice` (no model, ~ms). Early in a
      session (all lines still fresh) the baseline falls back to the speaker's own earlier fresh
      lines, so it's met once they've spoken 3 times; the newest line is read against it. SER
      failures of any kind log `speech emotion skipped (<Type>: <repr>)` and keep prosody.
    - **Session state** (browser memory only; never stored): the decide request carries
      `session` = {mode, instructions, voices (whole-session {label: {n, ms}}), alice_recent
      (her last 2 replies), elapsed_s, pause_s}; the reply's `session` = {mode, instructions,
      people, background}. **Roster:** a given / enrolled name counts on its first line; an
      unrecognized voice only after ≥ 3 clips and > 10 s; the rest (short clips, a toddler) is
      **background**: labelled "Other voice (possibly a child)" to the model and Speaking, out of
      talk time and rebalance. **1:1 (solo) mode:** one name in the sheet, Speaking's
      hidden `[[fireside:solo]]` marker, "it's just me / you and me", or auto (one adult ≥ 95% of
      the talk after 20 s, and no unknown voice with ≥ 6 s of talk). Solo answers each finished
      thought (`respond`, after the 2.5 s endpoint debounce, with the client floor off); a line
      trailing off ("…because", "and", ",") holds until an 8 s pause. A second adult voice reverts
      to group rules whatever was flagged. **Standing instructions** (`solo`, `group`, `quiet` =
      only by name or in danger, `active` = half the cooldown): regex on fresh lines, plus one local
      model call on demand for an instruction-ish line spoken to Alice that no regex caught. The
      model prompt also gets them plus Alice's last replies. **Markers:** Speaking may end a reply
      with `[[fireside:solo]]` / `[[fireside:group]]` (documented in the framing); the component
      strips them from display and TTS (`stripFiresideDirectives`) and sets the mode. The bar reads
      "Fireside · 1:1 · …" / "Fireside · group · …".
    - **Eval** (evaluation-first): `tests/fixtures/fireside_eval.json` — 54 labeled two-speaker
      windows (22+ hold incl. hard negatives, reflect, deescalate, rebalance, close, respond,
      safety, checkin, 8 affect cases) + 7 session cases (`so*`: solo finished / mid-thought,
      second voice joins, child clips stay 1:1, "just you and me", "only speak when we ask" holds an
      escalation but not safety). `python3 scripts/fireside_eval.py [--heuristic]`
      prints label vs decision + speak/hold precision/recall (one sequential pass; the live run
      needs `ALICE_CONSOLE_LLM_PROXY_URL` + key). swift-qwen4 on 2026-12-20: 0 false
      interventions / 54, speak recall 0.93; heuristic-only: 0 false, recall ≥ 0.5 (pinned in
      `tests/test_alice_console_fireside.py`). The prompt and the windows were reworded on 2026-12-28;
      the live pass hasn't been repeated since. ~1 s per model call.
    - Tests: `pytest -q tests/test_alice_console_fireside*.py web_components/alice_chat/tests/test_fireside_helpers.py`
      (+ fireside cases in `test_alice_console_voice_diarize.py`, `/emotion` in
      `test_alice_console_gpu_voice.py`). Browser pass (fake mic, scripted diarized clips with
      affect, fake model, fake alice-client + fake daemon context route; desktop + iPhone):
      `python3 apps/alice-console/scripts/verify_fireside_mode.py --out /tmp/fireside-shots`.

    `POST /api/voice/transcripts/<id>/lines` (append-only, deduped by client id; unsaved lines
    persist in localStorage and are re-sent after a reload). About every **30 s of new speech, or
    after 6 s of quiet**, `POST …/cleanup` (`backend/transcripts.py`) has the local model rewrite
    the not-yet-cleaned raw lines (≤ 80 per call) into clean prose with `**Name:**` labels, margin
    notes (action / decision / question / term) and an updated rolling summary. **Raw is never
    dropped or rewritten**: cleanup output is derived (`chunks` covering raw[from:to], `summary`);
    model down, bad JSON, or a suspicious length (< 20 % / > 3× the raw) ⇒ the chunk is the raw
    lines formatted (`fallback`). **Stop & save** waits for in-flight clips, flushes, cleans the
    rest and runs the final pass (title + summary). Sessions persist in
    `~/.local/share/alice-console/transcripts/<id>.json` (dir 700, files 600); Transcripts… lists
    them (reopen, resume recording into it, `GET …/markdown?download=1`: summary, notes by kind,
    cleaned transcript, raw with times). Clean / Raw toggle in the view.
  - **Local model** (`backend/local_llm.py`): alice-llm-proxy (`ALICE_CONSOLE_LLM_PROXY_URL`, the
    Inference tab's, :4100 on aimax1; both hosts reach it), the first `/v1/models` id containing
    "swift" (`enable_thinking: false`). No new knob. One call per prefilter hit (table) and one per
    cleanup pass (transcript); never per utterance.
  - Tests: `pytest -q tests/test_alice_console_voice_modes.py web_components/alice_chat/tests/test_voice_modes_helpers.py`
    (fake model). Browser pass (fake mic, scripted `/transcribe`, fake alice-client + status-site,
    fake OpenAI-compatible model; desktop + iPhone; full-page screenshots):
    `python3 apps/alice-console/scripts/verify_voice_modes.py --out /tmp/modes-shots`.
- **iOS Audio Session:** WebKit's `navigator.audioSession` in `"playback"` makes getUserMedia
  fail ("AudioSession category is not compatible with audio capture") for the whole page, even
  across reloads. Every capture (push-to-talk, conversation, enrollment) goes through
  `setAudioSession("play-and-record")` (chat-helpers.js) first, and `"playback"` is set only once
  the mic is released (and before voice previews). `voice_config.js` is an ES module so it shares
  the helper. Enrollment errors name the prompt and the length captured; a take that is
  silent or near-empty says "the mic isn't picking anything up" with the session / AudioContext /
  track state, and logs it to the console. Browser pass (an init script makes getUserMedia act like iOS):
  `python3 apps/alice-console/scripts/verify_audio_session.py --out /tmp/session-shots [--webkit]`.
- **Household names** (`backend/names.py`): after STT, capitalized words that are an explicit
  alias (`ALICE_CONSOLE_STT_NAME_FIXES`, e.g. `June=Junie`; default none) or one edit from exactly
  one 5+-letter household name with the same first/last letter are replaced. Names:
  `ALICE_CONSOLE_HOUSEHOLD_NAMES` (default none) + enrolled voices. Clips keep the
  raw text. Both are set per host in `console.env`.
- **Engines** (`backend/voice.py`) run in-process on the **CPU only**, because the GPUs are the
  live LLM resource. STT is NVIDIA Parakeet TDT 0.6B **v2, English-only** (int8 ONNX via
  onnx-asr, 8 threads, CC-BY-4.0 weights); `ALICE_CONSOLE_STT=whisper` falls back to
  faster-whisper `small.en`. Transcription language: `stt_lang` in `voice.json` (beside
  auth.json; re-read per clip, no restart), else `ALICE_CONSOLE_STT_LANG`, else `en`. Any
  non-`en` code switches to the multilingual model (Parakeet v3, which auto-detects; Whisper
  `small` with `language=<code>`), loaded on its first clip. Switch it from the alice
  container: `apps/alice-console/scripts/stt-lang.sh <aimax1|bazzite|all> [en|es]` (no lang =
  show). v3 is not the English default because it answered a clipped "status update" in
  French. Clips
  are padded with 0.5 s of silence, a silent clip never reaches the model, and output with no
  English letters is dropped. TTS is kokoro-onnx, voice from Config → Voice (default `af_sarah`). Models load in a background thread
  at startup and download once into `~/.cache/alice-console/voice/` (Parakeet ~650 MB, Kokoro
  ~340 MB). Warm latency on aimax1 is about 0.1 s STT for a 1-3 s clip and 0.3 s TTS for a short
  sentence. One job of each kind runs at a time. `ALICE_CONSOLE_VOICE=fake|off`.
- **STT eval:** `scripts/stt_eval.py gen --out /tmp/clips` renders Kokoro clips (12 utterances × 4
  voices × clean / tight / onset-chopped 150 and 300 ms / AAC-mp4 / Opus-webm), and
  `scripts/stt_eval.py run --clips /tmp/clips --engine parakeet|whisper|whisper-old` reports word
  accuracy per variant and latency. CPU only.
- **Secure context:** browsers only grant the mic on https (or localhost). Plain
  `http://10.20.30.177:8089` shows "Voice needs a secure (https) page".
  - **Everywhere:** `https://console.jcronq.com`. At home (UniFi local DNS) a real Let's
    Encrypt cert via Cloudflare DNS-01 on the cozyhem-tls Caddy :443 → 127.0.0.1:8088; away
    the Cloudflare tunnel (`tunnel/`, behind Access). Break-glass: `https://console-home.jcronq.com`.
  - **LAN, Bazzite (experimental):** `https://console-bazzite.jcronq.com:8443`. The same Caddy
    image runs as a rootless-podman Quadlet on :8443 → :8189 (no sudo for <1024).
- **GPU speech separation** (`backend/gpu_voice.py` → `gpu_voice/`, the `alice-voice-gpu`
  service on the grandparents' 3070 box over WireGuard): `separate(wav) → [wav, wav]` with
  SepFormer, for a later diarization worker. Not wired into STT; TTS stays Kokoro. Any failure
  raises `GpuVoiceUnavailable`, so callers carry on without it. Service, limits, latency and
  install: `gpu_voice/README.md`. Tests: `tests/test_alice_console_gpu_voice.py` (fake worker +
  fake service).
- Tests: `pytest -q tests/test_alice_console_voice*.py web_components/alice_chat/tests/test_voice_helpers.py`.
  Browser pass (fake mic + fake engines, local temp root):
  `python3 apps/alice-console/scripts/verify_voice.py --out /tmp/voice-shots`.
  Conversation mode (fake mic WAV via `--use-file-for-fake-audio-capture`, fake streaming
  alice-client, fake STT/TTS; screenshots of every state):
  `python3 apps/alice-console/scripts/verify_voice_conversation.py --out /tmp/conv-shots`.

## Per-host config

Lives at **`~/.config/alice-console/console.env`** on each host (systemd
`EnvironmentFile=`), outside the deployed tree. Template with every knob and
its default: `config/console.env.example`. Defaults = aimax1 production, so
aimax1's file is comments-only apart from the GPU separation URL. The knobs that actually differ:

| Knob | aimax1 | Bazzite |
|------|--------|---------|
| `ALICE_CONSOLE_PORT` | 8089 (default) | 8189 |
| `ALICE_CONSOLE_INSTANCE` | production | experimental |
| `ALICE_CONSOLE_CHAT_MODE` | statussite | podman-exec |
| `ALICE_CONSOLE_CONTAINER` / `_CONTAINER_RUNTIME` | alice / docker (`sudo -n`) | experimental-alice / podman |
| `ALICE_CONSOLE_LLAMA_SERVERS` | local :8033/:8034 (default) | same servers with `"host":"10.20.30.177"` |
| `ALICE_REPO`, `ALICE_MIND`, `ALICE_CONSOLE_ENV_FILE`, `ALICE_CONSOLE_AUTH` | defaults | `~/experimental-alice/...` paths |
| `ALICE_CONSOLE_LITELLM_URL` | 127.0.0.1:4000 | 10.20.30.177:4000 |
| `ALICE_CONSOLE_CHAT_ATTACH_DIR` / `_CONTAINER_DIR` | — | host dir / its in-container mount |
| `ALICE_CONSOLE_SKIP_BOUNCE` | — | 1 (no s6 in the podman container) |
| `ALICE_CONSOLE_GPU_VOICE_URL` | http://10.200.0.2:8790 (+ `gpu-voice.token`, 600) | — (no route to 10.200.0.2) |

The hostinfo URL is not a knob: it is `http://<llama host>:9621`, derived
from each `ALICE_CONSOLE_LLAMA_SERVERS` entry. sudo is not a knob: docker
⇒ `sudo -n docker`, podman ⇒ rootless.

## Layout

```
apps/alice-console/
├── backend/main.py, inference_cache.py   # FastAPI app
├── frontend/                              # index/login html, app.js, css
├── config/console.env.example            # per-host knobs (copy to ~/.config/alice-console/console.env)
├── systemd/alice-console.service          # unit template (deploy.sh renders @ROOT@)
├── scripts/deploy.sh                      # one-command deploy + hash verify
├── scripts/verify_local_backends.py       # Playwright, both configs, all fakes
├── scripts/verify_live.py                 # post-deploy live check (tabs, inference, one ping)
├── scripts/verify_*.py                    # older targeted Playwright passes
├── requirements.txt
└── venv/                                  # per host, not in git
```

## Running / testing

```bash
# Unit tests (both chat backends, config parsing, healthz):
pytest -q tests/test_alice_console_*.py
# Browser pass over LOCAL instances in both host configs (fakes only —
# no live Alice, no live LLM). Screenshots of every tab per config:
python3 apps/alice-console/scripts/verify_local_backends.py --out /tmp/console-shots
# Services tab, s6 vs no-s6 container (fake runtime; Bazzite has no s6):
python3 apps/alice-console/scripts/verify_services_no_s6.py --out /tmp/services-shots
# Dev server against this host's config:
cd apps/alice-console && ./venv/bin/uvicorn backend.main:app --port 8089 --reload
```

Never run chat/e2e passes against a live Alice beyond one short "ping".

## Ports

- **8089** aimax1 console, **8189** Bazzite console (bind 0.0.0.0; cloudflared → 127.0.0.1:8089)
- **8088** console home-proxy listener (bind 127.0.0.1 only; the home Caddy's upstream)
- **443** aimax1 — `cozyhem-tls` Caddy (console.jcronq.com at home + console-home → 127.0.0.1:8088)
- **8443 / 8180** Bazzite — `alice-console-tls` Quadlet Caddy (https://console-bazzite.jcronq.com:8443 → :8189; 8180 only redirects)
- 8095 — status-site (statussite chat backend)
- 4000 — LiteLLM (Models tab, read-only); 4100 — alice-llm-proxy
- 9621 — alice-hostinfo on each llama host (GPU pills, progress, cache, spend log)

## Key host paths

- `~/.config/alice-console/console.env` — per-host config (outside the tree)
- `~/.config/alice-console/deployed-<unit>.commit` — last deployed commit
- `~/.config/alice-console/chat-podman.jsonl` — podman-exec chat log
- auth: `ALICE_CONSOLE_AUTH` (aimax1 `~/.config/alice-console/auth.json`)
- `${ALICE_MIND}/config/{model.yml,pi-models.json,principals.yaml}` — editable configs
- `${ALICE_MIND}/inner/status-server/key` — status-site shared key (read-only)

## Invariants

- **Same code on every host.** No `if instance == ...` branches; differences
  go in `console.env`. Keep knobs YAGNI — one per real host difference.
- **Never write plaintext credentials back to the UI.** Only masked values leave the server.
- **Every path requires a valid session cookie** except the explicit allowlist
  `backend/security.py:PUBLIC_PATHS` (login page + assets, `/logout`, `/healthz`,
  passkey login ceremony, static code bundles). Enforced by middleware, so a
  route that forgets `Depends(require_session)` is still gated. Adding to the
  allowlist is a security decision — `tests/test_alice_console_security.py`
  pins it.
- **Diff before apply** on every config write. Parse errors block the write.
- **pi-backed hemispheres only get models pi-models.json registers.** For
  `backend: pi` (or harness `pi`/`pi-mono`) the Model picker shows live
  `litellm/*` / `llm-proxy/*` ids that pi-models.json lacks as disabled
  ("Not in pi-models.json"), and `apply-hemisphere` refuses them
  (`stage: validate`) without writing model.yml — pi crashes every wake on
  an unregistered model (2026-12-21). pi built-ins (`openai-codex/…`, bare
  ids) pass. Logic: `backend/main.py::_pi_model_problem`. Browser pass:
  `python3 apps/alice-console/scripts/verify_config_pi_models.py --out /tmp/pi-model-shots`.
- **sudo docker exec** must stay passwordless on docker hosts — the Services tab assumes it.
- **statussite mode never writes `.chat.jsonl`** — status-site owns it.
- **Inference tab reads metadata only** — never message/prompt content.

## Security (internet exposure via Cloudflare Tunnel)

Cloudflare Access is the first gate; the console's own login must stand on
its own. `backend/security.py`:

- **Session gate** — deny-by-default middleware (above). `/docs`, `/redoc`,
  `/openapi.json` are disabled. `/healthz` returns only `ok` + `chat_inflight`
  (config is on `/api/me`).
- **Cookie** — HttpOnly, SameSite=Strict, 30 days; `Secure` only when the
  browser is on https. cloudflared reaches the console on 127.0.0.1 with
  `X-Forwarded-Proto: https`; uvicorn `--proxy-headers
  --forwarded-allow-ips=127.0.0.1` (in the unit) trusts that from loopback
  only, so a LAN client can't spoof it.
- **CSRF** — unsafe methods with a cross-origin (or `null`) `Origin`/`Referer`
  get 403. No Origin and no Referer = non-browser client, allowed.
- **Brute force** — in-memory, 5 failures / 15 min per client IP, 30 / 15 min
  globally → 429. Client IP is `CF-Connecting-IP` only from a loopback peer.
  Passkey routes are per-IP only, so a password spray that trips the global
  cap can't lock out passkey login.
- **Host allowlist (DNS rebinding)** — IP literals, single-label names,
  `localhost`, `*.local/.lan/.home.arpa/.localdomain/.internal`, `*.jcronq.com`.
  Anything else → 421.
- **Body caps** — public routes 64 KiB (login form, passkey JSON);
  authenticated routes the chat-upload ceiling, `/api/voice/*` one 20 MB clip.
  Enforced on `Content-Length` and on streamed (chunked) bytes → 413.
- **WebSockets** — none today; the middleware closes any WebSocket that is
  cross-origin, on an unknown host, or without a session.
- **Attachments** — never served with an executable/document type (js, html,
  svg, any `*/xml` / `*+xml`, css → `application/octet-stream` + `attachment`),
  and get their own `sandbox` CSP. An upload whose filename implies an active
  type that isn't on the allowlist (`x.html` declared `image/png`) → 415. The status-site proxy path refuses `% ? # \`.
- **Raw config routes** — `pi-models.json` `apiKey` values go out as
  `__redacted_apiKey_<n>__` tokens and are restored on diff/apply.
- **Sign out** — `POST /logout` ends the session itself, so every copy of its cookie:
  its nonce goes (hashed) into `ended-sessions.json` next to the auth file
  (`backend/ended.py`). A renewed cookie keeps the nonce. Other devices stay signed in.
- **Sign out everywhere** — Account tab → `POST /api/account/sessions/revoke`
  rotates `session_key` (kills stolen cookies without a password change).
- **Headers** — strict CSP (`script-src 'self'`, no inline scripts — keep JS in
  files), `frame-ancestors 'none'`, nosniff, `Referrer-Policy: same-origin`,
  `Permissions-Policy: microphone=(self)`, HSTS on https. Chat markdown escapes
  raw HTML (Alice's replies can carry prompt-injected markup).
- **Account tab** — change password (≥12 chars; rotates `session_key`, so every
  other session dies) and passkeys (WebAuthn, py_webauthn). Passkeys live in
  `passkeys.json` next to the auth file (mode 600). rpId is exactly
  `console.jcronq.com` (`security.PASSKEY_RP_ID`, the tunnel hostname) over
  https, or `localhost` from a loopback peer (browser tests). **Every LAN URL
  (http://10.20.30.177:8089, https://console-home.jcronq.com) is
  password-only.**
- Red-team plan for after go-live: `security/RED_TEAM.md` +
  `scripts/redteam_probe.py` (polite, own-hostname only).
- Browser pass (fakes, virtual authenticator):
  `python3 apps/alice-console/scripts/verify_account_security.py --out /tmp/account-shots`

## Inference tab — request attribution

- Slot cards show per-task exact counters from `/slots` plus a **heuristic**
  client guess; the "Recent requests" table reads LiteLLM spend-log
  **metadata** via alice-hostinfo `GET :9621/api/v1/litellm/recent`
  (override with `ALICE_CONSOLE_SPENDLOG_URL`; empty string disables).
- Invariant: never select or render message/response/request-body
  columns. Both sides allowlist columns (`SPENDLOG_COLUMNS` in hostinfo,
  `_SPENDLOG_KEEP` here).
- Every slot tile with a task links to LiteLLM Logs (new tab). In-flight
  tasks have no request id yet (LiteLLM logs on completion); an idle slot
  shows its last finished task (≤15 min) and, once exactly matched, the
  link copies that request id (`task.litellm` / `last_task.litellm`).
  `scripts/verify_litellm_links.py` checks table + tile links.
- `scripts/verify_inference_attribution.py` — read-only Playwright pass
  (sends no inference requests).
