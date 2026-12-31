# Conversation mode over a web socket

Talking with Alice from the page, an app, anything with a microphone, by the same engine as a
[Signal call](signal_calls.md): everything there about hearing, turns, the quick one, who is speaking and
privacy holds here. Why it is built this way: [the design](../designs/conversation-engine.md).

**Off by default**, and for nobody until all of this is true:

- calls are on, and the person is in `speaking.calls.allow` ([how](signal_calls.md#switching-it-on)); a phone isn't needed.
  `"quick": true` there is what makes somebody answer at once;
- the console's `voice.json` (next to `auth.json`) names them as they sign in: `"conversation": {"for": ["<person>"]}`.

It counts from the next conversation. `GET /api/voice/conversation` says `{"on": true}` when both hold.

What differs from a call: nobody rings; no minutes afterwards, because all of it stands in the
chat; no time limit, and quiet doesn't end it; one conversation per person, the newest wins, and a Signal call from them
ends it. The page has a client (`web_components/alice_chat/src/conversation-line.js`), and so has the phone app; what each line can do and what not:
[the table](conversation_lines.md). To try it without either: `apps/alice-console/scripts/conversation_client.py`.

| | |
|---|---|
| `backend/calls/` | the conversation |
| `backend/conversation/door.py`, `sound.py`, `talk.py` | the socket, the sound, what differs |
| `tests/test_console_conversation.py` | a real socket, the real engine, stand-ins for the models |

## Who says hello

Whoever answers, as on the phone, and wherever the conversation is. The engine sees to it (`Call._first_words`); a client does nothing.

- **You have begun it** (a button, a call to her): she says hello, about 0.2 seconds after the line stands. One of "Hey, what's up?",
  "Hi, I'm here.", "Hey there.", "Hi, go ahead."; in the morning also "Good morning." and "Morning, what's up?", in the afternoon "Good
  afternoon.", in the evening "Good evening." and "Evening, what's up?" (`phrases.py`). Never the one you got last time, and never a name:
  others may be in the room. The sound is made beforehand. If you are quicker, she leaves it out; if you speak over it, she stops.
- **She has begun it** (she rings you): she waits for your hello and then says why. If you say nothing for 2.5 seconds, she asks
  "Are you there?" or "Can you hear me?".
- Her greeting isn't in the chat, answers nothing and begins no turn of hers. She knows that she said it, and doesn't greet you again.
- Not after a dropped line: `resume` goes on as if nothing had been. A client that has to begin anew by itself says `"again":true`.
- A wake word is a request, not a hello: whoever builds that doesn't call `_first_words`.

## Leaving it on: waiting for her name

Off by default. In `voice.json`: `"waiting": {"for": ["<person>"], "after_min": 3}`. Their voice has to be enrolled (Config → Voice).
After so many minutes without a word to her she waits: no answer and no sound, until somebody begins a sentence with
"Alice" or taps (`wake`). Then she is in it again, for as long after the last thing she answered.

- What is said meanwhile is looked through for her name in memory and forgotten: not sent anywhere, not in the chat or a log, no clip, no voiceprint.
- If nobody can tell whose voice it was, she says "Yes?" and takes the next sentence, and is careful from then on, until they say that they are alone.
  The voice of somebody else she knows doesn't wake her.
- "Alice, are you listening?" gets an honest answer, whoever asks.
- **The others at home should know before you try it**, and a client has to show that it is on ([why](../designs/conversation-engine.md#left-on-all-day)).

# What a client has to do (protocol v1)

One engine on the server does everything: hearing, whose turn it is, the quick model and Alice
behind it, listening sounds, being interrupted, waiting for her name. A client sends the
microphone and plays what comes back. No turn logic, no speech recognition, no text to speech,
no end-of-turn timers in the client.

`wss://<console>/api/voice/conversation`, with the session cookie, like every other address there.
Text frames are JSON, binary frames are sound. Unknown `type`s are ignored, by both sides.

## Client → server

| Frame | When |
|---|---|
| `{"type":"hello","v":1}` | first. Again after a dropped line: `{"type":"hello","v":1,"resume":"<id>"}`. `"again":true`: the client begins anew by itself, nobody has pressed anything, so nobody is greeted |
| binary | the microphone: PCM, 16-bit little endian, mono, **16000 Hz**, 20 to 100 ms a frame. **All the time**: silence too, and while she speaks. The server's clock for "he has finished" runs on it |
| `{"type":"mute","on":true}` / `false` | the microphone is off. Send no sound meanwhile. What was being said is still answered |
| `{"type":"stop"}` | he tapped "stop": she is quiet at once, and the rest of that answer isn't said |
| `{"type":"wake"}` | he tapped while she was waiting for her name |
| `{"type":"still","ms":1000}` | instead of the sound, once a second, when it has been quiet for 10 s. Before the next sound, the half second in front of it. Only if `ready` said `"still":true` |
| `{"type":"interrupted","on":true}` / `false` | the system has taken the sound away (a call, an alarm, a message read aloud), and has given it back. She waits, and goes on. Not the same as `mute`, and not him speaking |
| `{"type":"echo","on":false}` / `true` | echo cancelling was lost, or is there again |
| `{"type":"bye"}` | he ended it. Then close. What he said last still gets its answer |

## Server → client

| Frame | What to do |
|---|---|
| `{"type":"ready","v":1,"id":"…","resume_s":20,"still":true}` | the microphone may be sent now. Keep `id` |
| binary | her voice: PCM, 16-bit little endian, mono, **24000 Hz**. Queue it and play it without gaps. It comes about 0.5 s ahead of real time, no faster |
| `{"type":"stop"}` | throw away everything not played yet, with a 10 ms fade. Sound after this frame is new: play it |
| `{"type":"words","id":"…","n":7,"text":"It costs $5.","at":[0,210,480],"by":"voice"}` | what to show while she says what comes next: one time (ms) for each word of `text`, counted from the sound after this frame. Show a word when that much of it has been **played**. `id`: of the chat message it belongs to, which may come only when she has said it; `say-…`: it isn't in the chat (a greeting, "still looking"). One text after the other is the answer, spaces included. The same `n` again (after a `stop` or a new line): the same piece once more, don't write it twice. After `stop`, what wasn't shown yet isn't. [More](words_as_spoken.md) |
| `{"type":"state","state":"listening"}` | what to show. Also `hearing`, `thinking`, `speaking`, `waiting` (only her name counts; nothing is kept) |
| `{"type":"heard","text":"how was","state":"hearing"}` | what he is saying, so far: all of it each time, about every 0.4 s. `hearing`, `listening` (a pause, she waits), `sent` (now it comes in the chat). An empty text: it was nothing. Never while she waits for her name |
| `{"type":"over","why":"…"}` | it is over; close. `bye`, `goodbye` (she said it), `elsewhere` (begun on another device), `on_the_phone`, `not_allowed`, `off`, `unavailable`, `error` |

The words, his and hers, are ordinary chat messages as well and come over `GET /api/chat/stream` as always. What was said in private stands there only
for the signed-in person whose conversation it was ([how](signal_calls.md#you-see-the-whole-private-call)).
**The order is the server's**: show them in the order the server lists them and never sort by time. The engine writes his
messages, so a client has no pending copy; one that shows its own first replaces it by the row with the same `client_id`, at that row's place. A message
of his is stored only when she has been heard answering it for about a second, so her words are on the screen before it: it goes above them, where his `heard` text stood. A turn in which
she stays silent is the message "…": show it faintly, it has no sound.
A client without a chat needs neither. Don't read messages aloud that come while a conversation is on.

A stream or socket that is open is checked again every few seconds (`backend/still_here.py`). When the session is
gone (signed out everywhere, person removed, other role) it ends, a socket with code 1008.

## What the client must get right

1. **Echo cancelling, always on.** Browser: `echoCancellation`, `noiseSuppression`, `autoGainControl`
   all true. iOS: `setVoiceProcessingEnabled(true)` on the input node of the *same* `AVAudioEngine`
   that plays her, session `.playAndRecord`, mode `.voiceChat`. If it can't be had, say so in the hello
   (`"echo":"none"`): she then can't be interrupted by voice, only by tapping. The server takes her own
   words out of what it hears, too, but that alone isn't enough.
2. **The microphone stays open while she speaks.** Otherwise she can't be interrupted.
   To get from the device's rate to 16 kHz, filter off what lies above 8 kHz and carry the filter over from one piece to the next
   (`Resampler` in `chat-helpers.js`): else an "s" comes back as another sound.
3. **`stop` at once**, from the socket's own thread, not after the queue has been worked through.
4. **Playing:** begin when 100 ms are there (200 on a mobile network). If it runs dry, wait for 100 ms
   again; never speed up, never skip.
   For a tap on "End" that can be undone, say `interrupted` first and `bye` when it is too late for that.
5. **Dropped line:** connect again by itself after 0.3, 1, 2, 4 s, with `resume`. For 20 s she goes on
   where she was; sound from the gap is lost, don't send it later. An `id` that is too old gets
   `over`/`unavailable`: begin anew, with `"again":true`, if the device still shows that it listens, and never silently with an open microphone.
   A `resume` replaces the old connection at once, also when the server still takes that for alive.
6. **"Listening" is shown only while sound really goes out** and the last `state` allows it.

## Files: books, music

What it does: [here](conversation_audio.md). A client needs nothing for it: the file then comes mixed into her voice, in mono at 24 kHz.

One that can play a file itself says `"player":true` in its hello and gets, for books and music, (server → client): `{"type":"player","op":"load","id":"…","url":"/api/…","at_ms":0,"title":"…"}`, then
`play`, `pause`, `volume` (`gain`, 0 to 1). It fetches the address with its session (ranges work) and plays it **through the same audio engine
as her voice**, so that its echo is cancelled. To jump, or for the next file of a book, it gets another `load`. An address counts as long as that file is on. If it hasn't begun after 15 s, the server gives up.

Client → server: `{"type":"player","id":"…","state":"playing|paused|ended","at_ms":N}` every 5 s and at every change, with the
position really heard; the one after `pause` is where it goes on later. When the system takes the sound away, `interrupted` as always: the server then pauses, and it
stays paused until he says "go on". Short sounds come mixed into her voice for every client, so that they begin at once.

## Not in v1

Opus instead of PCM (v1 needs 256 kbit/s up, 384 down while she speaks; it will be asked for in the
hello, PCM stays); sound over UDP. The server says `v` in `ready`; a client that asks for more gets 1.

## Privacy

The server decides who may hear what, by one rule for the page, the app and calls ([private calls](signal_calls.md#private-calls)): for people on
the private list a conversation is private from the first word, notes included, until they say that somebody is there, or greet them.
The client needs to do nothing for it. No sound is stored, on the server or in the client, unless `keep_audio` is on for them ([kept audio](kept_audio.md)).
