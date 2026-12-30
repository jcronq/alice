# Public Alice, and the wall

Why it is built like this: [`../designs/public-alice.md`](../designs/public-alice.md). Code: `src/alice_speaking/wall/`,
`src/alice_speaking/infra/signal_door.py`. Tests: `tests/test_public_alice.py` (every day, and attacks),
`test_public_alice_harness.py` (the real Claude Code and Pi in the box), `test_signal_door.py`.

**Off by default.** Two switches, and they don't need each other:

| Switch | Values | Counts from |
|---|---|---|
| `speaking.public_alice` in `alice.config.json` | `off`, `compare`, `on` | the next message. The admin session's tools `hand_over` and `read_outside` are there from the next start |
| `SIGNAL_DOOR=1` in `alice.env`, with `SIGNAL_OUTBOUND_PROXY=1` | the way signal-cli is reached | the next start of the container. What the door refuses goes by the first switch |

`on` needs the record of people switched `on` ([`people.md`](people.md)). Without it the owner is known by the old address book and everybody
else gets "Not right now.". Anything written there that isn't one of the three counts as `on`.

What she knows of the notes there: [`public_knows.md`](public_knows.md), a switch of its own. Without it, nothing.

## Who gets what

- **Home admins, alone with her:** the session there has always been.
- **A guest:** a session of their own. **A group:** one for all in it, home admins too.
- In a public session she has `reply`, `react`, web search, `Read` for files that were sent to it, `ask_subject_agent` if the person's roles allow anything there,
  and in groups `ask_home`, which works only in a home admin's own turn.

## Working from a group

You write "Alice, make the button blue" in a group. Public Alice says "On it.", and your words, with your files, are in the admin session a moment later, joining the turn if she is
talking with you. Progress and results come back into the group with `hand_over`; what is private comes to you.

If she, or a job of hers, has looked into notes or private files for it, or if your order joined a conversation about something else, you see the exact words first, alone. **👍 on that message, or the word *yes*, sends them.** Anything else you write is an
ordinary message: "shorter" gets you a new draft.

Pictures and other files can't be handed over, only text.

## Where things are

| | |
|---|---|
| `/state/worker/public/sessions/<hash>/box/` | what a public session's harness can open: its transcript, copies of files sent to it |
| `…/<hash>/kept/` | `said.jsonl`, `waiting.jsonl` (not answered yet), `session.json`, `name` (whose it is) |
| `/state/worker/public/handover/` | drafts that wait for a yes, and words that wait for the morning, sealed |
| `/state/worker/public/asked/` | open requests to subject agents |
| `/run/alice-door/` | the door's key and signal-cli's socket; only root, signal-cli and the proxy get in |

(`/state/worker` is the daemon's `state_dir`.) A person's folder is deleted 30 days after they were removed from the record; what they said in a group stays in the group's.

## Events in `speaking.log`

`public_turn` (session, how it ended, tokens, time), `public_dropped` (why), `public_reply_stopped`, `public_box_failed`, `home_request`, `handed_over`, `outside_read`,
`wall_refused`, and on `compare` `wall_compare` with `place`: `session` (where a message would have gone), `tool` (what the turn used that wouldn't be there), `send` (to whom she
wouldn't get), `command`. Never a text. The door writes to `/state/daemon/signal-outbound-proxy.log`, lines with `door:`.

## If something is wrong

- **"Not right now."** `public_box_failed`: the kernel can't hold the box (Landlock ABI 6, x86-64). `public_dropped` with "the record can't be asked": `bin/alice-people check`.
- **A program's Signal message doesn't arrive.** The door lets unsigned ones through to home admins only.
- **Back:** `speaking.public_alice: "off"`. The door can stay; it lets everything through then.

## What it doesn't stop

A program can always reach some service on the internet; e-mail and comments on GitHub are recognised by the command only. Whoever may change this code, or is root on the host, can
change the wall. Pages and mail that the admin session reads can carry orders.
