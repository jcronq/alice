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
4. The page, behind the same switch (`"conversation": {"for": [...]}` in `voice.json`). Off, it is as today.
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

*Not built yet.* One **player** in the engine for all of it, whatever the length: MP3 (also a book in several files), M4A, M4B, WAV and
what else ffmpeg reads. Play, pause, resume, skip, "where are we". The position is saved on the server per person and file, so it goes on
tomorrow or on another device. She starts it with a command like `status-chat`, with files from her own machine; what was played stands in the chat as an
attachment. She can speak before and after it, and over it with the file turned down.

- **The wire.** Speech stays as it is. A page or app gets an address and plays the file itself, streamed, in the quality it has,
  told by the engine: `player: load / play / pause / seek / volume`. It reports the position it has really played. It must go through the same audio engine
  as her voice, or its echo isn't cancelled. On a call the engine mixes it into her sound, in telephone quality.
- **He speaks**, to anybody: the voice detection says so within 0.1 s, before any word (`Ear.talking`). The file pauses, really, never only
  quieter, book and music alike. It stays paused until he tells her to go on, and resumes exactly where it stopped.
- **The system interrupts** (a call, a spoken notification): the client reports it with the exact position, and its end.
  Only then it goes on by itself, unless he spoke meanwhile.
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

## A background job in the middle of a talk

She has one session, so a finished job's turn makes everybody wait. On Dec 29 one ran for ten minutes and five spoken messages got no answer.
With the quick one somebody answers, but nothing is looked up until the turn ends. What it would take in the daemon:

- *Hold back:* a job's turn doesn't begin while somebody is talking with her, and begins two quiet minutes after. Small, but a talk that is
  left on needs "waiting" to count as quiet, and results come later.
- *Break off:* interrupt a job's turn that is running and run it again later. The interrupt exists for conversations; a job's turn, though, merges, deploys and sends, and twice is worse than late.
- *Better:* such turns hand long work to a worker instead of waiting for it inside the turn. A rule for her, no code.

Not built: the first needs the engine to say when somebody is talking, and helps only turns that haven't begun; the second isn't safe.
