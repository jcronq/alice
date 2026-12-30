# A text conversation for local apps

A program on the same machine can hold a live conversation in writing between one person and
Alice, as quick as a phone call. A quick model answers within about a second. The normal
session stands behind it: it reads everything, looks things up, does things, and adds or
corrects. To the person they are one. Off by default.

```
app ── text.sock ── console (apps/alice-console/backend/text_talk) ── talk.sock ── Alice's daemon
                       │                                               (src/alice_speaking/text_talk.py)
                    the quick model
```

It is the pair of a [Signal call](signal_calls.md) with `"quick": true`, without the sound. What
the two share is in `backend/calls/pair.py` and `quick.py`.

## Switching it on

In `alice.config.json`, under `speaking`:

```json
"text_talk": {
  "socket": "/run/user/1000/alice-text/text.sock",
  "allow": ["<principal id>"],
  "quick": true,
  "numbers": {"tempo": 5}
}
```

| | |
|---|---|
| `socket` | Where the app connects. Its folder must be one of its own: the console makes it with mode 700, and refuses one that others can open. Best under `/run/user/<uid>`: gone after a restart of the machine, and not visible in Alice's container. Empty: off. |
| `allow` | Ids in `principals.yaml`. Nobody else, whatever the app says. Empty: off. |
| `quick` | `true` for the newest Sonnet, or a model's name. `false`: Alice answers by herself, which takes ten seconds and more. |
| `numbers` | The names an app may send, and the change that wakes Alice. |

The console finds the folder it shares with the daemon through `ALICE_CONSOLE_TEXT_DIR`, which
the systemd unit sets. A console started any other way has no such conversations. The daemon
takes a change of the settings with its next turn, the console within five seconds after that.

## The protocol

A unix stream socket, one JSON object per line, UTF-8, at most 64 KB a line. Only programs of the
same user get in. Whoever opens a conversation vouches that it is that person, alone. One
conversation at a time.

From the app:

| `op` | fields | |
|---|---|---|
| `open` | `person`, `conversation`, `place` (optional) | First. `conversation`: 1 to 64 of `A-Z a-z 0-9 _ -`. After a restart of the console the same one goes on if it is opened again within a minute. `place`: a short neutral line about where the talk takes place, 160 characters. |
| `said` | `id`, `text` | What the person has written, up to 4000 characters. `id`: a whole number, higher than the last one. |
| `numbers` | `numbers`: a list of `{"name", "value", "trend"}` | `name` from the settings, `value` a whole number, `trend` `up`, `steady` or `down`. Nothing else. |
| `aside` | `text` | Something Alice should know, up to 300 characters. It isn't answered. |
| `end` | | The conversation is over. Closing the connection does the same. |

To the app:

| `op` | fields | |
|---|---|---|
| `opened` | | Now he can write. |
| `says` | `text`, and `to` or `later: true` | A sentence of hers, to be shown at once. `to`: the `id` it answers; with several messages taken together, the last. `later`: Alice adds or corrects something by herself. Sentences are joined with a space. |
| `looking` | `on` | She is looking into something, or has nothing open any more. |
| `done` | `to`, sometimes `cut: true` | The quick answer is over. `cut`: because he has written on. |
| `over` | `why` | `ended`, `switched_off`, `not_allowed`, `restarting` (open it again) or `failed`. Then the connection closes. |
| `error` | `code` | See below. |

Error codes. After these the connection closes: `not_allowed`, `busy` (there is a conversation
already), `unavailable` (Alice's daemon doesn't answer), and `too_long` if a line was over 64 KB.
After these it goes on: `not_open`, `already_open`, `bad_line` (no JSON object with an `op`),
`unknown_op`, `bad_message` (a field is missing, wrong or unknown), `bad_id`, `bad_numbers`,
`too_long`.

Nothing that came in is sent back, neither in an error nor in a log. The one exception is the
number of a message.

```
→ {"op": "open", "person": "sam", "conversation": "evening-7"}
← {"op": "opened"}
→ {"op": "said", "id": 1, "text": "when's the dentist?"}
← {"op": "says", "to": 1, "text": "Hang on, let me look."}
← {"op": "looking", "on": true}
← {"op": "done", "to": 1}
← {"op": "says", "text": "Thursday at nine.", "later": true}
← {"op": "looking", "on": false}
```

Two messages are taken together if no sentence of the answer was there yet. After that, what was
shown counts as said, and the rest is dropped.

Numbers wake Alice when one has changed by as much as the settings say, at most every 15 seconds,
and otherwise every two minutes while numbers come in. Each time is a turn of hers. The quick model sees the
latest ones and is never held up by them; her turn on numbers is broken off when he writes.

## What each of them knows

The quick model gets the core soul page and the person's own; Alice's latest lines from that
person's direct Signal chat, word for word, up to 14, with what they answered; the page she writes; the
conversation so far; the latest numbers; where it takes place. It has no tools, no notes, and
doesn't see asides. When it doesn't know something it says that it is looking, and Alice answers.

When the conversation opens, before anything is written, Alice is asked for the page: what they
talked about today, what is open between them, how the person is, and sentences she has really
said. If he writes before it is there, the quick model goes by her latest lines alone.

If the quick model fails or takes longer than two seconds, Alice answers herself.

## Private

Every such conversation is like the person's own direct chat: their soul page, the notes, the same
rights. What Alice does in it leaves no words in the event log, the working status, the trace or
the note search log. It is not on the status page and not in the console's chat. The turn log gets one line:
"(a text conversation, 12 min, 14 messages)". She notes from it as from a text message; such
a note says whose it is ([note_owner.md](note_owner.md)). Copying six words in a row from it into the console, a soul page or a file outside her
memory is refused, in that turn and in later ones until the daemon restarts; retelling isn't
caught, she is only told not to.

A job she starts in it is a job like any other, under the name "something from a conversation".
What comes of it leaves no words in the entries about the job. The turn in which she
gets it is an ordinary one, though, and is logged like one.

It stays in Alice's own session, like any chat, so she knows of it when the person writes on
Signal afterwards. When the session is condensed she is told to keep one neutral sentence.

When it is over, by `end`, a closed connection, or the setting being taken away, nothing more is shown,
the page and all the quick model knew are gone, and nothing is sent. Alice gets the last words, so
that she knows them.

## Trying it

`apps/alice-console/scripts/text_talk_client.py` types lines and prints how long the answers took.
With `--try <model>` it needs no Alice: the quick model alone, with an invented page.
