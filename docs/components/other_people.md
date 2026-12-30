# Turns for other people

Code: `src/alice_speaking/other_people.py`, the gate in `daemon.py` (`_pretooluse_hook`) · Tests: `tests/test_other_people.py`

`search_notes` refuses in a turn for somebody who may not see the owner's notes. This rule asks the
same question for every other tool.

**Off by default.** While it is off nothing is refused. The event log then gets one
`other_person_tool` event for each call that would have been: `person` (id), `tool`, `activity`,
`refused: false`. No text, no path.

```json
{"speaking": {"other_people": {"lock": true}}}
```

It is read when the daemon starts.

## Whose turn

Somebody else's turn is one that a direct message, their own console thread, a call, a text
conversation, an e-mail, Discord, the game or a peer started, if that person is neither the owner nor
listed in `speaking.cue_runner.private_principals`, nor an agent acting for one of them. Jobs
(`Agent`, `Task`, commands in the background) started in it stay theirs, and so does the turn with
the result. Her own thoughts, timers and house events belong to nobody. Groups have a gate of their own.

If the address book has nobody by the owner's name and the list is empty, nobody can be told from the
owner. Then the rule does nothing and says so in the log.

## What is refused while the lock is on

| Activity | Tools |
|---|---|
| `notes` | `read_memory`, `read_notes`, `read_thoughts`, `read_directive`, `write_directive`, `read_config`, `write_config`, `CronList` |
| `files.private` | any tool that names a file in a private place (`Read`, `Edit`, `Write`, `NotebookEdit`, `write_file`, `edit_file`, attachments of `send_message`), and `Grep`/`Glob` in one or in a folder above one |
| `server.run` | `Bash`, `Monitor`, `request_host_claude` |
| `tool.unknown` | one of Alice's own tools that isn't on the list in `other_people.py` yet |

Private places: the mind, everything in the home directory that begins with a dot or with `private`,
`/state`, `/proc`, Claude Code's folders in `/tmp`, and files that look like credentials. Links and
`..` are followed first. Files that came with that person's own message can be read.

`steer_worker` and `list_workers` know only the jobs that person started. To answer in a console
thread there is `answer_in_chat`, which takes only the text; it exists only while the lock is on.
A correction the owner sends with "Send now" waits for a turn of his own.

**Without the refusal of commands the rest would be worth little:** whoever has `Bash` can read every file.
So one setting covers all of it.

## Permissions later

`needed()` names the activity of a call, `may(person, activity)` decides. `may` says no to
everything today. Permissions per person go there and nowhere else.

## What it doesn't cover

- One session for everybody: what others said, and notes shown in earlier turns, are in her context.
- A timer (`CronCreate`, `ScheduleWakeup`) set in such a turn fires later as a turn of nobody's.
- After a restart in the middle of a turn, the message comes back as a surface, which is nobody's turn either.
- A voice at the owner's own console that nobody enrolled counts as the owner here (`search_notes` does refuse it).
- Harnesses without a tool gate (Hermes). Her own tools ask by themselves there, the harness's own don't.
