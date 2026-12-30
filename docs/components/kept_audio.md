# Keeping what somebody says to Alice, and she to them

**Off by default.** Switched on for a person, the sound of what they say to Alice is kept for good on
their own storage, in a folder of their own that nobody else can list, hear or delete through the console: lossless (FLAC, 16 kHz, 16-bit, the very samples the server heard), each clip with its
words, speaker, time and client. What Alice says to them lies beside it ([her side](#her-side)).

`backend/kept_audio.py` has the rules (`may` is the one question every line asks), the buffer and the way to the NAS; `backend/calls/keep.py` what of a
call or conversation counts; `tests/test_console_kept_audio.py` holds both to it.
The app on the phone sends its sentences to `/api/voice/stream` and calls their mode `conversation`; the page says `conv`,
and `fireside` or `table` for those. A mode that isn't in `MODES` is never kept.

## Switching it on

In the console's `voice.json`, next to `auth.json`; it counts at once, for a call or conversation from the next one:

```json
"keep_audio": {"for": ["<console person>"], "folder": "/mnt/kept-audio", "buffer_gb": 2}
```

`for` has the names people sign in to the console with. The owner's covers their own calls, also if they have another id there.
`folder` is a private folder on the NAS, with an empty file `.alice-kept-audio` in it. Without that file nothing is
written there, so a NAS that isn't mounted doesn't fill this machine's own disk. Off again: an empty `for`. Leave `folder`,
or "Delete all clips" can't reach what is there.

## What is kept, and what never is

| | |
|---|---|
| Voice messages and conversation mode on the page, conversations in the app | for whoever is in `for` |
| Signal calls | the owner's own, if they are in `for` |
| Calls with anybody else | no. See below |
| Fireside, table mode | never, with any settings. Table mode isn't in the clip log either |
| While she waits for her name | only what turns out to be meant for her. The rest is in memory until then, and gone. "Alice, go on" (with the book) isn't kept either, nor what was being said when they tap to wake her |
| A book or music that she plays, heard by the microphone | no. See below |
| A voice she knows to be somebody else's | no. On the page such a clip goes to the clip log, as before |
| The sentences of a voice lesson on a call | no: she says that she has kept no recording |
| What the app sends while it isn't switched on, or a voice she knows to be somebody else's says there | nothing at all, not in the clip log either |
| Transcribe sessions, clips without words | as before: the clip log on this machine, 2 GB, oldest out first |

Voice ID decides who it is, and it isn't always sure: a sentence it can't place is kept. Not kept because they never become a
sentence in the chat: the "Hello?" when she calls, and "can you hear me?" while she waits.

**A file that plays.** A voice stops it at once. So a stretch counts as somebody's only if there is a voice in it (0.3 s) after
the file has been silent for 0.6 s; the reader coming back from the loudspeaker is over by then. Two limits: a word
that is over as soon as the file ("Stop!") isn't kept, and the first half second of what they say over a book may have
some of the book in it. What another device plays can't be told apart: it is a voice in the room, as a television is.

**Calls with others** can be added later with `"calls_with_notice": ["<person>"]`. She then says "Before we start: I'm recording
this call.", and only what begins two seconds after they have heard that to the end is kept. If they talk over it, nothing of that
call is. Being in `for` doesn't count for their calls. Ask them first.

## Her side

What she says to them is kept by the same rules, in the same folder, one clip per sentence, so that a wrong pronunciation or speech that breaks
off can be listened to. In the record `by` is `alice`, and `conversation` is the same as in theirs (on calls it is `call`); put in order by `ts` it is the conversation.

| | the sound | how much of it was heard |
|---|---|---|
| Calls, conversations by the engine | the samples that went out, 48 kHz; if she was stopped and began the sentence again, both | `outcome`: `played` or `cut`; then `heard_ms`, and `heard`, the words |
| The page | the sentence as it was made, 24 kHz | the page says it: `outcome` and `heard_ms`. None: it was never played (or the page was gone) |
| The app | the same | not said yet: the app would have to post it like the page (`X-Voice-Clip` in the answer of `/api/voice/speak`, then `/api/voice/clips/<id>/outcome`) |

Not kept: what she says where theirs isn't. That is Fireside and table mode (the page says so with every sentence, and the server also keeps none of hers after
one of theirs from there, until they speak to her again), what she answers to a voice she knows to be somebody else's, what she says while she waits for her name or learns a voice,
and what she reads out if nobody has spoken to her for ten minutes. Nor the hello with which she begins, books, music, pages read out on a call, her "mm-hm", or Read aloud.
Nothing learns a voice from it.

## Where it goes, and when the NAS is away

A clip is written to `~/.local/share/alice-console/kept-audio` on this machine (`ALICE_CONSOLE_KEPT_AUDIO_DIR`) and moved by a
thread of its own when it is ten minutes old: written under another name, read back, renamed, and only then deleted here. Nothing else
touches the NAS, so no conversation waits for it. Is it away, clips stay here and are moved when it is back.

**When the buffer is full** (`buffer_gb`, or less than 5 GB free on the disk) new clips are **not kept** until there is room.
What was kept is never deleted for it. The conversation goes on as always; the log says it once, and Config → Voice says how many were lost.

## Whose it is

Each person has a folder, in the buffer and on the NAS: `<folder>/<person>/<YYYY-MM-DD>/<id>.flac` and `.json`. It goes by who was signed in,
or whose call it was, never by whose voice it sounds like. Account → **Your recordings** lists the caller's own, the last 200, calls and conversations among
them (🔒 if it was private), plays them and deletes them one by one or all. Somebody else's answers 404, for the owner too. In Config → Voice the owner sees how many
clips the others have together, and nothing else about them. How full the buffer is counts for all together.

Somebody on `calls_with_notice` who has no sign-in can't delete theirs here. Then it has to be done by hand on the NAS.

## Who can read it

The words lie next to the sound, `<id>.json` beside `<id>.flac`: for ten minutes in the buffer (longer if the NAS is away), then on the
NAS. Folders are 0700 and files 0600, for the account the console runs as. **Also of a private call**: the words of
both are here in plain text. So whoever is that account or root on this machine, or root on the
NAS, can read them, and Alice, if she can sign in there. NFS asks for no password: export the folder to this machine's address only.

In the console only that person's own list leads to them. `GET /api/voice/clips` only counts, and a clip of a call or conversation
doesn't exist for the routes that learn from a clip (`clips.record`; a test tries them). Keep the folder out of file shares and backups.

## Deleting

Nothing is deleted by itself.

**One private call, or all of them.** Who deletes a private call in the console, in the chat or under Account → Private calls, deletes with its
words every clip of that call, hers too, also what they said in it after somebody had come in. The record of a clip says which call it is from (`call`), whose it is
(`whose`, as they sign in) and whether it was said in private; "all" also takes private clips of calls that aren't in the list. If the NAS is away, what is there
goes as soon as it answers, before anything new is moved, also after a restart (`gone` in the `state.json` of their buffer: ids, no words). A single
message deleted in the chat keeps its sound: a message can be several clips. One recording can be deleted under Account → Your recordings.

**Everything.** Config → Voice → **Delete all clips**, or Account → Your recordings, asks first and deletes one's own: clip log, buffer and what is
on the NAS. Nobody can delete the others'. If that is away, Config → Voice says so and it is done as soon as it answers, before anything new goes there. Snapshots
or backups of that folder would survive this: make none.

## Places that say nothing is kept

Written before this existed, and left as they are. The first group stays true with the switch on:

- `backend/conversation/waiting.py`: "I'm only listening for my name. I don't keep anything else you say."
- `backend/calls/learn.py`: "I've kept a voiceprint, no recording."
- Fireside's own note in `alice-chat.js`: "no audio is kept"; `conversation.md`, on waiting.

These are only true while it is off (for the owner's calls and the app):

- `signal_calls.md`, Privacy: "Nothing is recorded"; `docs/user/optional-features.md` and `CHANGELOG.md` (0.43.0), on phone calls
- `docs/designs/conversation-engine.md`: "nothing is recorded here"; the head of `backend/calls/__init__.py`
