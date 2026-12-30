# Components

Per-package documentation. One file per top-level package under `src/alice_*`. The stubs in this directory are placeholders — each gets filled in as the corresponding package is touched.

## Files

- `alice_speaking.md` — the Speaking hemisphere (user-facing daemon, turn handling, MCP tooling).
- `alice_thinking.md` — the Thinking hemisphere (background reasoning, vault grooming, wake loop).
- `listening_sounds.md` — small listening sounds in conversation mode (an experiment, off): when, for whom, what was measured.
- `say_as.md` — words the voice would say wrong ("mm", "shh", "hitchhiker"): the list, how to add one, how a hum is made; words said two ways ("live", "read").
- `people.md` — one record for each person: their ways in, ring and roles, the owner (off by default).
- `passages.md` — the mark on a passage of a vault page that says how far out it may go.
- `public_alice.md` — a session of their own for each guest and group, walled off from the home admins' one, and the Signal door (off by default).
- `public_knows.md` — what guests and groups can learn from the notes, by ring, and how she finds out what isn't there (off by default).
- `other_people.md` — what a turn for somebody who isn't the owner may reach (off by default).
- `memory_worker.md` — filing and tidying her notes: one run, its settings, how to see that it gets through.
- `note_owner.md` — whose a note is, where it was heard and how far out it may go: the fields, who sets them, how they get into the vault.
- `outbound_privacy.md` — the check on what Alice sends to others: rules, model, notices, limits.
- `secrets.md` — keys and passwords for the server: how one gets there, who can read it, `alice-secret`.
- `session_fork.md` — finished jobs and thoughts run in a copy of Alice's session (off): record, lock, restarts, what was measured.
- `subject_agents.md` — agents that look after one subject each, with a vault of their own (off): settings, first start, what to watch.
- `talk_session.md` — on a call, a copy of her session for that conversation, from the moment the line opens (off): the first page, sentences that join the running turn, private calls.
- `signal_calls.md` — voice calls on Signal: how they work, switching them on, licence.
- `conversation.md` — the same conversation over a web socket: for the page, an app, any device.
- `kept_audio.md` — keeping the sound of what somebody says to Alice on their own NAS: what never is, where it goes (off by default).
- `text_talk.md` — a text conversation for local apps: protocol, settings, what stays private.
- `sm.md` — the idea state machine.
- `status_site` — Jason's status page + per-item threads; design doc at [`../designs/status-site.md`](../designs/status-site.md).
- `watchers.md` — repository / event watchers that surface work to Thinking and Speaking.

Other packages (`core`, `sm`, `eval`, `indexer`, `metrics`, `kernels.pi`, `prompts`, `skills`, `viewer`) don't have stubs yet — add one here the first time you write a PR that needs to point at one.
