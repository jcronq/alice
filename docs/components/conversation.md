# Conversation mode over a web socket

Talking with Alice from the page, an app, anything with a microphone, by the same engine as a
[Signal call](signal_calls.md): everything there about hearing, turns, the quick one, who is speaking and
privacy holds here. Why it is built this way: [the design](../designs/conversation-engine.md).

**Off by default**, and for nobody until all of this is true:

- calls are on, and the person is in `speaking.calls.allow` ([how](signal_calls.md#switching-it-on)); a phone isn't needed.
  `"quick": true` there is what makes somebody answer at once;
- the console's `voice.json` (next to `auth.json`) names them as they sign in: `"conversation": {"for": ["<person>"]}`.

It counts from the next conversation. `GET /api/voice/conversation` says `{"on": true}` when both hold.

What differs from a call: nobody rings and nobody is greeted; no minutes afterwards, because all of it stands in the
chat; no time limit, and five quiet minutes end it without a word; one conversation per person, the newest wins, and a Signal call from them
ends it. To try it without a page: `apps/alice-console/scripts/conversation_client.py`.

| | |
|---|---|
| `backend/calls/` | the conversation |
| `backend/conversation/door.py`, `sound.py`, `talk.py` | the socket, the sound, what differs |
| `tests/test_console_conversation.py` | a real socket, the real engine, stand-ins for the models |

## Leaving it on: waiting for her name

Off by default. In `voice.json`: `"waiting": {"for": ["<person>"], "after_min": 3}`. Their voice has to be enrolled (Config → Voice).
After so many minutes without a word to her she waits: no answer and no sound, until somebody begins a sentence with
"Alice" or taps (`wake`). Then she is in it again, for as long after the last thing she answered. Private mode ends when she begins to wait.

- What is said meanwhile is looked through for her name in memory and forgotten: not sent anywhere, not in the chat or a log, no clip, no voiceprint.
- If nobody can tell whose voice it was, she says "Yes?" and takes the next sentence. The voice of somebody else she knows doesn't wake her.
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
| `{"type":"hello","v":1}` | first. Again after a dropped line: `{"type":"hello","v":1,"resume":"<id>"}` |
| binary | the microphone: PCM, 16-bit little endian, mono, **16000 Hz**, 20 to 100 ms a frame. **All the time**: silence too, and while she speaks. The server's clock for "he has finished" runs on it |
| `{"type":"mute","on":true}` / `false` | the microphone is off. Send no sound meanwhile. What was being said is still answered |
| `{"type":"stop"}` | he tapped "stop": she is quiet at once, and the rest of that answer isn't said |
| `{"type":"wake"}` | he tapped while she was waiting for her name |
| `{"type":"bye"}` | he ended it. Then close. What he said last still gets its answer |

## Server → client

| Frame | What to do |
|---|---|
| `{"type":"ready","v":1,"id":"…","resume_s":20}` | the microphone may be sent now. Keep `id` |
| binary | her voice: PCM, 16-bit little endian, mono, **24000 Hz**. Queue it and play it without gaps. It comes about 0.5 s ahead of real time, no faster |
| `{"type":"stop"}` | throw away everything not played yet, with a 10 ms fade. Sound after this frame is new: play it |
| `{"type":"state","state":"listening"}` | what to show. Also `hearing`, `thinking`, `speaking`, `waiting` (only her name counts; nothing is kept) |
| `{"type":"over","why":"…"}` | it is over; close. `bye`, `goodbye` (she said it), `quiet`, `elsewhere` (begun on another device), `on_the_phone`, `not_allowed`, `off`, `unavailable`, `error` |

The words, his and hers, are ordinary chat messages and come over `GET /api/chat/stream` as always.
**The order is the server's**: show them in the order the server lists them and never sort by time. The engine writes his
messages, so a client has no pending copy; one that shows its own first replaces it by the row with the same `client_id`, at that row's place. A turn in which
she stays silent leaves no message.
A client without a chat needs neither. Don't read messages aloud that come while a conversation is on.

## What the client must get right

1. **Echo cancelling, always on.** Browser: `echoCancellation`, `noiseSuppression`, `autoGainControl`
   all true. iOS: `setVoiceProcessingEnabled(true)` on the input node of the *same* `AVAudioEngine`
   that plays her, session `.playAndRecord`, mode `.voiceChat`. If it can't be had, say so in the hello
   (`"echo":"none"`): she then can't be interrupted by voice, only by tapping. The server takes her own
   words out of what it hears, too, but that alone isn't enough.
2. **The microphone stays open while she speaks.** Otherwise she can't be interrupted.
3. **`stop` at once**, from the socket's own thread, not after the queue has been worked through.
4. **Playing:** begin when 100 ms are there (200 on a mobile network). If it runs dry, wait for 100 ms
   again; never speed up, never skip.
5. **Dropped line:** connect again by itself after 0.3, 1, 2, 4 s, with `resume`. For 20 s she goes on
   where she was; sound from the gap is lost, don't send it later. An `id` that is too old gets
   `over`/`unavailable`: begin anew only if he is still looking at it, and never silently with an open microphone.
6. **"Listening" is shown only while sound really goes out** and the last `state` allows it.

## Coming, and ignored until then

**Any audio file**, books and music too (server → client): `{"type":"player","op":"load","id":"…","url":"/api/…","at_ms":0,"title":"…"}`, then
`play`, `pause`, `seek` (`at_ms`), `volume` (`gain`, 0 to 1), `unload`. The client fetches the address with its session (ranges
work, any codec the system plays) and plays it **through the same audio engine as her voice**, so that its echo is cancelled.

Client → server: `{"type":"player","id":"…","state":"playing|paused|ended","at_ms":N}` every 5 s and at every change, with the
position really heard. `{"type":"interrupted","on":true,"at_ms":N}` when the system took the sound away (a call, a spoken
notification) and `"on":false` when it is over. The client pauses by itself only then; everything else is told by the server.
When he speaks the server says `pause`, and `play` only when he has asked for it.

## Not in v1

Opus instead of PCM (v1 needs 256 kbit/s up, 384 down while she speaks; it will be asked for in the
hello, PCM stays); sound over UDP. The server says `v` in `ready`; a client that asks for more gets 1.

## Privacy

It is that of a Signal call, whatever the device: she speaks as with a stranger in the room, without
notes or messages, until he texts "earbuds in" from his own Signal chat. The client needs to do nothing for it.
No sound is stored, on the server or in the client.

## From the phone app

Written by the worker on jcronq/alice-ios, Dec 29. The app's side of v1 is built behind a switch that is off
(`ios/App/Engine.swift`, `ios/AliceCore/Sources/AliceCore/Thin.swift`) and tested only against `ios/tools/fake-engine.py`.
"Documented" = Apple says so; the rest needs his phone.

**Needed, because he wants it on for hours** (phone on the charger, he walks around the house; asked for on Dec 29)

1. **No end because of quiet.** `over`/`quiet` must not come for the app. If a limit has to exist, let the client ask for
   none: `"stay":true` in the hello.
2. **Silence may be left out.** Sound all the time is 115 MB an hour up, over 1 GB a night. Proposal: `ready` has
   `"still":true`; then the client, after 10 s of quiet in `listening` or `waiting`, sends `{"type":"still","ms":1000}` once a
   second instead of the sound, and before the next sound the half second in front of it. The server puts so many ms of
   silence on its clock. No turn is decided by that, only what an empty room costs. The app does it only if `ready` says so.
3. **An outage longer than `resume_s`** (router restarts, he leaves the Wi-Fi). The app says hello again without `resume`, by
   itself, also when nobody looks at it: iOS shows its orange dot and the app its own sign on the lock screen all the
   time, so the microphone isn't open silently. It tries after 0.3, 1, 2, 4, 8 and then every 15 s, for as long as it takes.
   `unavailable` and `error` are treated like a broken line; every other `over` is final. Should she go on with an answer that
   was cut off by this, the server has to do it: a new `id` knows nothing of the old one.
4. **`resume` while the old line still seems to be there.** From Wi-Fi to mobile the old socket dies without a word, and the
   server may notice much later. A `resume` with its `id` has to replace it at once, and must not end as `elsewhere`.

**What iOS does**

- **Something else takes the sound** (a phone call, an alarm, Siri, a message read aloud, another app). Two frames for it, needed for
  audiobooks (Jason, 14:01) and right for every answer. It isn't `mute`, and it isn't him speaking:
  - `{"type":"interrupted","heard_ms":81250}`, the moment iOS says so. `heard_ms`: how much of her voice on this line he has
    really heard. Both sides count the same thing: the sound the server has sent since its last `ready`, all of it, also what a
    `stop` threw away. The app takes off what was still in its cushion and the way to his ear (0.02 s, up to 0.3 with AirPods), so
    it is right to about a tenth of a second. The server pauses there, answers with `stop`, and sends no sound. The app throws away
    what was on its way until it sees that `stop`, or has sent `resumed`. No microphone sound comes meanwhile, so the clock for
    "he has finished" stands still.
  - `{"type":"resumed"}` when microphone and loudspeaker work again. **The book goes on by itself**, from `heard_ms`, or better
    from the beginning of that sentence. If *he* spoke, it is an ordinary turn, and the book waits until he says so.
  - `hello` with `resume` carries `heard_ms` of the line that broke as well: nothing of a book is skipped when the network
    changes. If it is still interrupted then, `interrupted` comes again after `ready`, without `heard_ms`.
  - iOS doesn't say who took the sound, and can't always say when it is over (documented). Then the app tries by itself, first after
    8 s. iOS 27 has new messages for this, with a reason in them; the Mac's Xcode (iOS 18.5) doesn't know them yet.
- **Turned down instead of paused.** Apple has a mode for it (documented, AVAudioSessionTypes.h): with `spokenAudio` an app is "paused
  (via audio session interruption) rather than ducked if another app plays a spoken audio prompt". But a session has one mode,
  and echo cancelling is made for `voiceChat`, which has no such promise. So while the microphone is open the app can't ask for it, and
  iOS has no message that says "you are being turned down". Two ways, both to be tried on his phone:
  (a) see what a spoken notification really does to a session with an open microphone: it may interrupt, and then all is
  well; (b) for a book the server says `{"type":"mode","spoken":true}` and the app tries `spokenAudio` together with voice
  processing. Whether her voice is still kept out of the microphone then isn't known. The app has neither yet.
- **Not done on purpose:** iOS can be asked not to let a ringing phone interrupt (`setPrefersNoInterruptionsFromSystemAlerts`). But
  it silences the ringing itself, and with a conversation that is on for hours he would miss his calls.
- **AirPods taken out:** she would go on through the loudspeaker. Music apps pause there. For a book probably right as well:
  to be decided, `interrupted` could say it (`"why":"headphones"`).
- **Coming back** works by itself while the app is in front. Behind another app or on a locked phone iOS may refuse to start
  the microphone again; then he gets a notification and it goes on when he opens the app.
- **Background:** with the *audio* background mode sound goes on with the screen locked (documented), and so does the line, as
  long as sound runs. A suspended app gets nothing, so a line can go silent for minutes: `resume` or a new hello follows.
- **Echo:** voice processing on the one engine that also plays her. If iOS refuses it, the app tries once more without. The hello
  says `"echo":"none"` if he has switched it off on the Tests page. It can also be lost later, after a
  phone call; a frame for that is missing: `{"type":"echo","on":false}`?
- **Loudspeaker:** voice processing makes playback quieter, by how much differs by phone. With AirPods both directions
  have the sound of a phone call. Both sample rates are converted by iOS; 24000 Hz is fine.
- **How late he hears her:** the cushion of 100 ms (200 on mobile), plus up to 0.3 s with AirPods. If the server has to know what
  he had heard when he spoke over her, take that off, or let the app report it after a `stop`; it knows (`heard_ms`, above).

**Small things**

- A ping every 10 s with 5 s to answer, so a dead line is noticed well within `resume_s`. The server only has to answer pings.
- `state` while she is quieter because he may be speaking: with half a second already sent she can't get quieter at once
  from the server. If it should be at once, a frame `{"type":"volume","to":0.3}` would do; the app has the knob.
- A console without this address answers the socket with 403, like a session that ended. The app then asks `/api/me` which it is.
- A touch while she speaks sends `stop`; while `waiting`, `wake`; otherwise it ends the conversation.
- **To decide with him:** under "Privacy" she speaks as with a stranger in the room. Today the app is his own chat, with his notes
  and messages. Switching the app over would take that away until he texts "earbuds in".
