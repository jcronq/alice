# PROJECT_PROFILE.md — jcronq/alice

Short reference for workers (background sub-agents, SM v2 lanes, humans
dropping in on a branch). The daemon reads nothing from this file —
it's a human + worker contract. Keep it terse.

## How to run tests

```
bin/test          # what your change can affect, and a small fixed core
bin/test --all    # everything
```

Run this and nothing by hand beside it: it brings the console's dependencies
and the right browser (without which some 50 browser tests skip in silence), shares
the work out by test over 8 processes, says what it left out, and doesn't test
the same committed tree twice on one machine. Which test uses which file comes
from `scripts/affected_tests.py`; when that can't tell, everything runs.

A browser script that takes long belongs in parts, a test each (see
`TURN_RUNS` in `tests/test_alice_console_voice_playwright.py`). No fixed ports,
nothing outside the test's own folder: others run the same test meanwhile.

Tests have an empty home folder, can't open the live mind, and reach nobody
outside this machine (`conftest.py` at the top; a test that tries fails at its
end). `/state/worker` in our code is a folder of the test's own, and one that
gets at the real one, at signal-cli or at a service fails too
(`tests/live_guard/`): in 2026 a test restarted the live Alice that way. A browser test that opens the status page calls `esm_sh.serve(...)` first
(`tests/esm_sh.py`): React comes from there.

The suite lives under `tests/` and `web_components/*/tests/` and imports from
`src/`; `pyproject.toml` wires the import path. A single file, while working:

```
uv run pytest -q tests/test_background_task_completion.py
```

Lint / typecheck pre-commit hooks are configured in
`.pre-commit-config.yaml` — never pass `--no-verify`.

## Where the daemon lives

Alice runs as a single Docker container (`alice`) on **aimax1**
(10.20.30.177). Supervised by s6-overlay; services include speaking,
thinking, memory worker, cue runner, status site, LiteLLM gateway,
signal-cli RPC, Mosquitto, cozylobe. See `sandbox/docker-compose.yml`
and `sandbox/Dockerfile`.

Repo bind-mounts inside the container:

- Host `/home/cronqj/dev/alice/runtime/` → container `/home/alice/alice`
- Host `~/alice-mind/` → container `/home/alice/alice-mind`

State / scratch (NOT the repo):

- `/state/worker/` — writable work tree + reload sentinel + log files
- `/state/worker/speaking.log` — speaking-daemon log; grep for
  `event":"started"` after a reload to confirm it came back clean

## Reload sentinel path

Code hot-reloads via:

```
echo '{"type":"hot"}' > /state/worker/reload-requested
```

The watcher polls once per second; `event":"reload_requested"` and
then `event":"started"` land in `speaking.log` within ~10 seconds for
a successful hot reload. See `reference_speaking_worker_reload_sentinel`.

A `"type":"hot-internal"` payload is the watcher flag — do NOT write
it from a worker, you want `hot`.

## Deploy

Hot-reload is enough for pure-Python changes. For anything that touches
Dockerfile, s6 service definitions, or the `uv.lock` pin set, a full
rebuild is required:

```
# On aimax1 (NOT inside the container)
cd /home/cronqj/dev/alice/runtime
git pull
bin/alice-deploy
```

Use `alice-deploy`, not `docker compose -f sandbox/docker-compose.yml` by hand:
naming only the base file drops the override and hot-swap files, and the
container comes up with the image's own signal-cli and Claude Code.

This host follows `master`. Other people's installs follow releases through
`bin/alice-update`; see `docs/RELEASING.md`. A change to what an owner's mind
or `alice.env` must contain needs a script in `migrations/`, and one they can
notice needs a line in `CHANGELOG.md`.

Then confirm liveness: `docker logs --tail 50 alice` and
`curl http://127.0.0.1:8080/api/v1/rpc` (should 400-with-RPC-error, not
refuse the connection).

The console's log on aimax1 is in **UTC**, five or four hours ahead of the chat's times:
`journalctl --user -u alice-console --utc --since "2026-12-30 15:09 UTC"`. `stream …` lines are the voice
lines: opened, each sentence's length and how long it took, closed. No words.

## Ports in use

Inside the container (and published to the aimax1 host):

| Port | Service                                      |
|------|----------------------------------------------|
| 8080 | signal-cli JSON-RPC                          |
| 8081 | Zigbee2MQTT (external, must not collide)     |
| 8095 | status site (http://10.20.30.177:8095)       |
| 4000 | LiteLLM gateway                              |
| 1883 | Mosquitto (external)                         |

New services on aimax1 must avoid these — see
`reference_aimax1_port_8080_signal_cli`.

## Invariants (don't bypass)

- **Never bypass `send_message`.** Speaking's outbound to Signal / CLI
  / Discord / Gmail goes through the `mcp__alice__send_message` tool
  and the daemon's `_send_message` router. Raw `signal-cli`, `curl`
  to the RPC, or `notify` shelling breaks quiet-hours, outbox dedup,
  and surface handling. See `CLAUDE.md § Signal Messaging`.
- **Memory writes go through the memory worker.** Speaking does NOT
  write to `cortex-memory/`, `events.jsonl`, or dailies. Observations
  land in `inner/notes/` via `append_note`; the memory worker drains
  them on its own cadence.
- **Don't lean on Home Assistant.** HA is phasing out; CozyHem is the
  source of truth. See `feedback_dont_lean_on_ha_state`.
- **Thinking designs, Speaking builds.** Thinking has no WebSearch,
  no code-write surface — if a note surfaces a problem that needs
  code, Thinking writes the design and Speaking dispatches the build.
- **Workers emit a REQUIRED-REPORT.** Every background sub-agent run
  ends with a trailing fenced ```json block carrying `kind` +
  evidence (`commit_sha` / `pr_url` / suite counts for code; the
  vault path for research). See
  `src/alice_speaking/worker_report.py`.

## Asking Jason to look at something

He does not review pull requests. What needs his eyes, ears or word goes on
his review list, as a page on the status site with a plain summary, the thing
itself (sound, pictures, video, a link to the live page or game), and Approve /
Ask for changes:

```
bin/status-review add new-map --title "Look at the new map" \
  --summary "The valley map is redrawn, with the river where the story puts it." \
  --ask "Is this the map you want?" \
  --approve-does "The new map replaces the old one in the game." \
  --file "The whole valley=/tmp/map.png" --technical https://github.com/…/pull/12
bin/status-review update new-map --file …   # after changes: back on his list
bin/status-review close new-map             # no longer needed
```

It refuses an item without a plain summary or anything to look at, and a
GitHub address anywhere but `--technical`. Many files with captions: `--from
item.json` (`status-review --help`). His answer comes back as a
`status-review-approve` / `status-review-modify` surface.

**A link sent to the owner must work away from home**, in chat, on Signal or on
a review page. The command prints the page's address: send that one, as printed.
On this host it is on the console, which opens from anywhere behind its sign-in;
the status site itself is on the home network only. Never send an address like
`10.…`, `192.168.…` or `something.local`: give the public one, or attach the
thing itself (`status-chat --attach`). `status-chat`, `status-review` and
`waiting-ask` warn about such an address. The console's address is one line in
`inner/status-server/console-url` in the mind (`src/status_site/public_links.py`),
read on every use.

The site (`alice-status` container) mounts `src/status_site` from the live
checkout: `static/` is live after a pull, Python needs
`docker restart alice-status`, which touches nothing else.

## Secrets

Keys and passwords are files in `~/.alice-secrets`, saved in the console under Secrets. Never `cat`,
print or copy one. Give it to the command that needs it, and only to that:
`bin/alice-secret use github-token --env GH_TOKEN -- gh api user`. More: `docs/components/secrets.md`.

You printed a key, or found one where it doesn't belong? Mark it in the same turn, without the key in the
sentence: `bin/alice-secret mark github yellow --why "It stood in my transcript of 3 May."` Yellow: it stayed
inside our own systems (your own slips are yellow). Red: it got out, or somebody who shouldn't have it has
read it; a logged key is not red unless that log has leaked or somebody else has accessed it.

## Notes on AI models

`inner/models/` in the mind holds one YAML file per model we have tried;
`picks.yaml` there says which one we use for which job. Try, compare, adopt or
drop a model → record it, with the evidence:

```
bin/model-note add some-tts-1 --name "Some TTS 1" --job speech --size "1B, 2 GB"
bin/model-note update some-tts-1 --status "in use" --tested tested \
  --good "Reads dialogue naturally" --speed "4x faster than speech on CPU" \
  --compared "Other TTS" "won 7 of 10 lines" --source "PR 12" --date 2026-01-02
bin/model-note pick speech some-tts-1 --reason "…" --source "…"
bin/model-note check
```

Findings need a source. `--maker` marks what only the maker says; `--private`
keeps an adult or uncensored model off the console page. Never put model notes
in this repo: it is public.

## Off-limits

- **Never force-push** to `master` or any branch tracked by an open
  PR. Use `git push --force-with-lease` on a feature branch only if
  you absolutely must, and only if nobody else is working on it.
- **Never pass `--no-verify`** to `git commit` / `git push`. If a
  hook fails, fix the issue and create a NEW commit — do not amend
  or skip.
- **Never edit `~/.claude/.credentials.json`** or any file under
  `~/.claude/`. OAuth tokens are long-lived; the SDK rotates them on
  its own. See `feedback_use_existing_oauth_token`.
- **Never commit to Speaking's own `.claude/settings.json`** without
  understanding the hook model — hooks fire inside the daemon's
  harness, not inside your subagent. See the Stop-evidence check
  in `_dispatch.py::handle_background_task_complete` for the
  server-side equivalent.

## Where things live

- Worker-report contract — `src/alice_speaking/worker_report.py`
- Sub-agent dispatch (bg-task flow) —
  `src/alice_speaking/daemon.py::_dispatch_subagent` +
  `src/alice_speaking/_dispatch.py::handle_background_task_complete`
- Bg-worker steering inbox — `src/alice_speaking/internal/bg_inbox.py`
  (state at `/state/worker/bg-inbox/<handle>/`), MCP tools
  `steer_worker` / `list_workers` in `src/alice_speaking/tools/workers.py`.
  Dispatch-log rows: `steerable: true, steer_kind: "inbox",
  session_name: null` — NOT Remote-Control targets; the orphan reaper
  uses the inbox `heartbeat` mtime for their liveness.
- Fork of the live session for finished jobs and thoughts (off by default) —
  `src/alice_speaking/session_fork.py`, `docs/components/session_fork.md`. A new per-turn
  field of the daemon goes into `idle_turn_state()` there.
- Subject agents (off by default), a service of their own — `src/alice_subject/`,
  `docs/components/subject_agents.md`. What they start runs in a box the kernel holds (`box.py`);
  code outside it never runs git in a folder they can write in.
- Public Alice and the wall (off) — `src/alice_speaking/wall/`, `docs/components/public_alice.md`. Whatever new way out of the daemon there
  is has to ask `Wall.check(transport, address)`; everything through `OutboxRouter` and `SignalRPC` does already. A new tool for public
  sessions goes into `wall/harness.py` (`OWN`) and `wall/public.py`, and nowhere else.
- The closed room for turns of a home admin who isn't the owner (off) — `src/alice_speaking/home_box/`, `docs/components/home_admin_box.md`.
  Whatever starts a turn says whose it is (`**home_box.kwargs(ctx, …)` at `_run_turn`; a test looks for it). A new tool of hers goes into
  `rights.py`, or it doesn't work in such turns; whatever keeps a request for later keeps `whose` with it. Code outside the room never
  opens a path that somebody in it could have made: `Files` and `Turn.run` do.
- SM v2 code-worker lane — `src/alice_forge/dispatcher/spawn.py`,
  rules in `src/core/agent_library/agents.py`
- The pi shadow (pi on the local model answers the owner's messages too,
  unheard, to compare it with Speaking) — `src/eval/pi_shadow/`, run by hand
  with `bin/alice-shadow`. Records are private and stay in `/state/shadow/`.
  When Speaking condenses her session, pi does too (`condense`, `condensed`);
  after a restart it does what it missed, and `status` counts every message.
  `batch` gives the turns pi has had to Claude Code with pi's model as well, so
  that harness and model can be told apart; `compare` then shows all three.
  Commands that only look really run (`shell.py`), each in a box the kernel locks
  (`shell_box.py`: Landlock, seccomp, and a supervisor that opens the files itself);
  what isn't there says "Not available." A program goes on the list `PROGRAMS` only
  if the records show it is missed; what may never be read is in `withheld.py`.
  A turn that goes round in circles is ended (outcome `loop`). A record names
  the version of the test's rules (`RULES` in `policy.py`: raise it when results
  stop being comparable); `compare` shows one version at a time, and
  `batch --harness pi` runs pi's turns under older rules again.
- Speaking's own operating manual — top-level `CLAUDE.md`
