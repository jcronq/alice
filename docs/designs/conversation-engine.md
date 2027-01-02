# One conversation, many devices

Wanted: talking with Alice is the same on the web page, in the phone app and on a Signal call. A
quick model answers at once while the slower Alice listens, looks things up and takes over; small
listening sounds; interrupting; waiting for her name. No feature belongs to a device.

**Decision.** The engine of the Signal calls (`apps/alice-console/backend/calls`) is that one
conversation. Everything else is a *line* into it that carries sound and nothing more. Until now
the page has had a second engine in JavaScript, which shares the turn machine but not the rest.

```
phone ── signal-call-tunnel ─ unix socket ┐
page  ── web socket ──────────────────────┤→ hearing → turn taking → quick one ─┐
app   ── web socket ──────────────────────┤   (Silero,  (turn-machine.js  ↑ guides ├→ voice → the same line
Echo  ── Wyoming (PR 1177) ───────────────┘  recogniser) in Node)       Alice ────┘
```

## The line

`WS /api/voice/conversation`: microphone up, her voice down, a handful of words such as `stop`
and `state`. [The protocol, and what a client has to get right](../components/conversation.md).

- **Echo cancelling is the client's job**, because only it knows what its loudspeaker plays and when.
  The engine is the second guard (`ear.py`, `without_hers`): it learns how loud she comes back and takes
  her own words out. A client that can't cancel says so and is deaf while she speaks.
- **Time on a mobile network.** Sound is sent 0.5 s ahead; `stop` throws it away, so that costs nothing
  when she is interrupted. A round trip of 100 ms adds 100 ms to an answer. PCM needs 256 kbit/s up all the
  time, about 115 MB an hour; Opus (about 30) comes before anybody leaves it on for hours away from home.
- **A dropped line** is held for 20 s. She waits with what she has to say; what was said into the gap is
  lost. After that it is as if he had hung up, and she writes what was still open.
- **Who may hear what is decided in one place**, for every line: `calls/private.py` and the list `speaking.calls.private`. For the people on
  it a conversation is private from the first word, like the page's until now, until they say that somebody is there or greet
  them; for everybody else it is careful. A change of that rule is one change. Only the Echo stays stricter for now: anybody in the room can talk to it.

## Moving over, with a way back

1. The engine takes any line; calls as before. The socket and a test client. *Built.*
2. Listening sounds in the engine: the browser's own file, run by the turn driver. *Built*, off for calls.
3. Waiting for her name, first step. *Built*, off.
4. The page, behind the same switch (`"conversation": {"for": [...]}` in `voice.json`). Off, it is as before. *Built*, off. [What each line can do](../components/conversation_lines.md).
5. The app. Then the Echo, which has a line of its own already.
6. When nobody has switched back for a month, the page's own engine goes.

The way back is the switch, per person, from the next conversation on.

## Left on all day

After some minutes in which nobody has talked with her, the conversation is **waiting**. She neither
answers nor makes a sound until somebody it is on for says her name, or taps. Then she is in it again,
until so long after the last thing she answered.

- **What is said meanwhile** goes through the recogniser in this process's memory, only to look for her name.
  It isn't sent to Alice or any model outside, not in the chat, not in a log, no clip, no voiceprint. The words
  are gone when the sentence is.
- **Who wakes her.** The name at the beginning ("Alice, …"), said to her and not about her. If the voice is known
  or probably known, the sentence is her next message. If nobody can tell (too short, or not recognised, which happens to
  people she knows), she only says "Yes?" and takes the next sentence. The voice of somebody else she knows doesn't wake her.
  So a visitor can: then it is a careful conversation like any other, begun by saying her name.
- **The wake word of PR 1177** is a 60 KB model for one Echo's microphone, chosen to miss little, which needs a
  second look by the recogniser anyway. Here that recogniser hears every sentence already, so it decides alone, with the same
  rules for "meant" and "only called". The model becomes useful when a *client* should send nothing at all until it
  hears the name: for battery, data, and because then the sound never leaves the phone. That is the next step.
- **What others in the room must be able to know.** The people who live there are told before it is tried, and
  each can have it off. A visitor sees it on the device: while the microphone is open the screen shows it, never
  black: a ring that is dim in waiting, lit when she listens, with "Only listening for her name". A phone in a
  pocket shows nothing, so there it isn't allowed: the app ends waiting when its screen is covered or off, unless
  the system's own microphone sign is visible. Asking "Alice, are you listening?" gets an honest answer, from
  anybody. When visitors come, the right thing is to switch it off; a voice she has never heard, for longer than a
  minute, could be a reason for her to suggest it. Recording laws differ; nothing is recorded here, but in some
  places listening in by machine may count too.

## Is this meant for her?

While she is in the conversation, the quick one may stay silent when several voices are there, and Alice behind her can still speak up. A
family session on Dec 29 (22 minutes, several people, she was mostly right to be quiet) is the reference. In it voice ID called two of five
sentences "unknown" and one in five "too short", so not being recognised must never be the reason for silence; what was said decides. A question to a child looks
like a question to her. To be measured on that stretch, on this machine only, with the quick model, before this is on for a room full of people.

## Any audio file: sounds, recordings, music, books

*Built, off: [how it works](../components/conversation_audio.md). Where that differs from this section, it is said there.* One **player** in the engine for all of it, whatever the length: MP3 (also a book in several files), M4A, M4B, WAV and
what else ffmpeg reads. Play, pause, resume, skip, "where are we". The position is saved on the server per person and file, so it goes on
tomorrow or on another device. She starts it with a command like `status-chat`, with files from her own machine; what was played stands in the chat as an
attachment. She can speak before and after it. When she speaks in the middle, it stops and goes on after her.

- **The wire.** Speech stays as it is. A page or app gets an address and plays the file itself, streamed, in the quality it has,
  told by the engine: `player: load / play / pause / seek / volume`. It reports the position it has really played. It must go through the same audio engine
  as her voice, or its echo isn't cancelled. On a call the engine mixes it into her sound, in telephone quality.
- **He speaks**, to anybody: the file pauses, really, never only quieter, book and music alike. It stays paused until he tells her to go on, and
  resumes exactly where it stopped. Until 2026-12-30 the voice detection alone decided that, within 0.1 s; it took four in ten loud noises for him.
  Now his first word does, and a stop without any word undoes itself (`docs/components/conversation_audio.md`).
- **The system interrupts** (a call, a spoken notification): the client reports it with the exact position, and its end.
  It stays paused then, too: it goes on only when he says so.
- **Its own voices aren't him.** A narrator is a voice for the detector. The client's echo cancelling, the learned level and, on a call, the known
  sound have to keep the two apart. This is the risky part, to be measured first: a book that pauses for itself is useless.
- She knows title and position, so she can talk about a book up to there and no further.
  Sources later: the audiobooks and Plex on the media server.

## Whispering a word

One side of a talk with somebody else in his ear, Alice silent, and on "what's the word" she says just the word or the number. In the
engine that is a *manner*, not a mode: waiting that listens along. It would share the line, the ear and the voice, and needs
three things: the last minute of his side in memory; a trigger list instead of the name; an answer of one word from the
quick one, begun before he asks. About 0.6 s is the floor (0.25 to know that he has stopped, the first token, the sound). It must hear
only his side, and the other one can't know, so it needs its own decision.

## The slow part, from the first second

*Built, off: [how it works](../components/talk_session.md). It differs from the proposal here in three things: it is a copy of her session, so there is no spare one to keep warm; what
is said joins the running turn at her next tool call, not at once; and the list of what has been done is `said.py` and `one_at_a_time.py`, which know messages and deploys, not devices.*

She has one session, and everything stands in one queue: conversations, messages, finished jobs. Two measurements, Dec 29:

| | in the page, 13:03 | on a call, 15:11 |
|---|---|---|
| she was busy with | a finished job: a turn of ten minutes with tests and a deploy | a finished job that came in 11 s into the call, then somebody's Signal message |
| his first words reached her | at once | 17 s after connecting (what he said before was one message with it) |
| she began on them | never: 108 s later they were filed away (PR 1192) | 13 s after that |
| her first `<say>` | never | 54 s after connecting, 37 s after his first words |
| later | | eight turns in 25 s, each cut off by his next sentence |

**Proposal: a conversation gets a slow session of its own.** Beside the usual one, begun when the line opens and before anything is said.

1. *It knows what she knows.* It begins with the same summary and recent turns with which a restarted daemon begins today, and the same soul page, notes and tools.
   Kept warm: one spare session waits, already loaded, so that nobody waits for the loading.
2. *It never queues.* Finished jobs, thoughts and written messages stay with the usual session and run at the same time. Today `_turn_lock` lets one turn run
   at a time, and much hangs on that: whose turn it is, what may be looked up, where an answer goes. All that has to belong to a turn instead of to the daemon. That is the real work.
3. *It hears every line at once*, as an addition to its running turn and not as a new turn that ends the last one. So eight sentences in a row don't cost eight beginnings.
   Its `<say>` can come at any time; the queue for the voice (`calls/duo.py`) already orders that.
4. *No contradictions, nothing twice.* What changes something in the world (a message, a job, a device) goes through one list both can see, with a key for what is asked; who comes
   second sees that it is done. What was said and done in the conversation is told to the usual session when it ends, and in short at once if it is something the other is working on. The usual session doesn't answer that person elsewhere while they talk.

**A smaller step first, if that takes too long:** a job's turn or a thought doesn't begin while a line is open and somebody has spoken in the last two minutes, unless it is urgent; and sentences that come while she is at work
are added to the running turn. On the 15:11 call the first would have brought her first words to about 20 s instead of 54, by adding up the times above. It doesn't help when a long turn is already running, as at 13:03.

Both change the daemon and need a restart. Interrupting a job's turn that is running isn't safe: such turns merge, deploy and send, and doing that twice is worse than late.
And in any case: such a turn should hand long work to a worker instead of waiting for it.
