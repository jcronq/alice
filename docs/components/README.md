# Components

Per-package documentation. One file per top-level package under `src/alice_*`. The stubs in this directory are placeholders — each gets filled in as the corresponding package is touched.

## Files

- `alice_speaking.md` — the Speaking hemisphere (user-facing daemon, turn handling, MCP tooling).
- `alice_thinking.md` — the Thinking hemisphere (background reasoning, vault grooming, wake loop).
- `listening_sounds.md` — small listening sounds in conversation mode (an experiment, off): when, for whom, what was measured.
- `say_as.md` — words the voice would say wrong ("mm", "shh", "hitchhiker"): the list, how to add one, how a hum is made; words said two ways ("live", "read").
- `other_people.md` — what a turn for somebody who isn't the owner may reach (off by default).
- `links.md` — messages with another household's Alice: the line, the invitation, what a partner's message may do (off by default).
- `media_wishes.md` — films, series and books for people who only talk with her: tools, limits, how to switch it on (off by default).
- `memory_worker.md` — filing and tidying her notes: one run, its settings, how to see that it gets through.
- `note_owner.md` — whose a note is, where it was heard and how far out it may go: the fields, who sets them, how they get into the vault.
- `outbound_privacy.md` — the check on what Alice sends to others: rules, model, notices, limits.
- `pages.md` — documents the owner and Alice write together: files, versions, whose words, comments, the pages from before, mounting one elsewhere.
- `secrets.md` — keys and passwords for the server: how one gets there, who can read it, `alice-secret`.
- `session_fork.md` — finished jobs and thoughts run in a copy of Alice's session (off): record, lock, restarts, what was measured.
- `talk_session.md` — on a call, a copy of her session for that conversation, from the moment the line opens (off): the first page, sentences that join the running turn, private calls.
- `signal_calls.md` — voice calls on Signal: how they work, switching them on, licence.
- `conversation.md` — the same conversation over a web socket: for the page, an app, any device.
- `conversation_lines.md` — what the page, the app and a call can each do in a conversation, where that is in the code, and what differs.
- `words_as_spoken.md` — in a conversation her words appear as she says them: page, app, where the times come from.
- `kept_audio.md` — keeping the sound of what somebody says to Alice on their own NAS: what never is, where it goes (off by default).
- `text_talk.md` — a text conversation for local apps: protocol, settings, what stays private.
- `sm.md` — the idea state machine.
- `status_site` — Jason's status page + per-item threads; design doc at [`../designs/status-site.md`](../designs/status-site.md).
- `watchers.md` — repository / event watchers that surface work to Thinking and Speaking.

Other packages (`core`, `sm`, `eval`, `indexer`, `metrics`, `kernels.pi`, `prompts`, `skills`, `viewer`) don't have stubs yet — add one here the first time you write a PR that needs to point at one.
