# Turns for other people

Code: `src/alice_speaking/other_people.py`, the gate in `daemon.py` (`_pretooluse_hook`) · Tests: `tests/test_other_people.py`

With the lock on, everybody but the owner and the `private_principals` can talk with Alice in direct messages, and
nothing else: `needed()` lists what is talking, and whatever isn't on that list is refused.

**Off by default.** While it is off nothing is refused. The event log then gets one
`other_person_tool` event for each call that would have been: `person` (id), `tool`, `activity`,
`refused: false`. No text, no path.

```json
{"speaking": {"other_people": {"lock": true, "allow": {"friend": ["send.request"]}}}}
```

`lock` is read when the daemon starts, `allow` at the next turn.

## Whose turn

Somebody else's turn is one that a direct message, their own console thread, a call, a text
conversation, an e-mail, Discord, the game or a peer started, if that person is neither the owner nor
listed in `speaking.cue_runner.private_principals`, nor an agent acting for one of them. Jobs
(`Agent`, `Task`, commands in the background) started in it stay theirs, and so does the turn with
the result. Her own thoughts, timers and house events belong to nobody. Groups have a gate of their own.

If the address book has nobody by the owner's name and the list is empty, nobody can be told from the
owner. Then the rule does nothing and says so in the log.

**Another Alice** (A2A) whose token is known and who is in the address book isn't held; what peers may do is settled
in `a2a-peers.yaml`. A caller without a token is held like anybody else.

**Another household's Alice**, connected in the app, is always held, also while the lock is off, and to less: see [`links.md`](links.md).

Who it is comes from the way in: the number, the sign-in, the token. Nothing in a message or a file changes it.

## What works while the lock is on

- `send_message` to themselves (`self`, or their own name), `react`, `answer_in_chat` (only the text; it exists only
  while the lock is on)
- `WebSearch`; `WebFetch` of a public `https://` page. No addresses in numbers, no names of a home network: many devices
  switch something when a page of theirs is opened
- `Read`, and attaching, for the files that came with their own message. Links and `..` are followed first
- on a call: `end_call`, `learn_voice`, `conversation_audio`, which ask for themselves

## What is refused

| Activity | Tools |
|---|---|
| `server.run` | `Bash`, `Monitor`, `request_host_claude`, the reloads |
| `files` | every other file, and `Write`, `Edit`, `Grep`, `Glob`, `write_file`, `edit_file` |
| `notes` | `search_notes`, `read_*`, `write_directive`, `write_config`, `resolve_surface` |
| `notes.add` | `append_note`: other parts of Alice act on notes |
| `jobs` | `Agent`, `Task`, `steer_worker`, `list_workers`, timers (`CronCreate`, `ScheduleWakeup`) |
| `house` | the arm. Everything else in the house goes through commands |
| `send.others` | `send_message` to anybody else, a number or a group; `call_person` |
| `send.request` | `send_message` to the owner |
| `network.home` | `WebFetch` of anything that isn't plainly public |
| `library.look`, `library.add`, `books.ask` | `find_film_or_series`, `add_film_or_series`, `find_book`, `send_book` |
| `tool.unknown` | everything else: a new tool, a skill, a connector |

A correction the owner sends with "Send now" waits for a turn of his own.

## Exceptions

`allow` gives a person (by address book id) `send.request`, so that Alice can pass a request on, `notes.add`, or films, series and
books with `library.look`, `library.add` and `books.ask` ([`media_wishes.md`](media_wishes.md)). Nothing else can be given, whatever stands there. `may(person, activity)` decides, and permissions per person go there and nowhere else.

## What it doesn't cover

- One session for everybody: what others said, and notes shown in earlier turns, are in her context.
- After a restart in the middle of a turn, the message comes back as a surface, which is a turn of nobody's: nothing is
  refused in it.
- A voice at the owner's own console that nobody enrolled counts as the owner here (`search_notes` does refuse it).
- Harnesses without a tool gate (Hermes). Her own tools ask by themselves there, the harness's own don't.
- On harnesses other than Claude Code `WebFetch` follows a redirect by itself, also to an address at home.
