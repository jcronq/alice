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
