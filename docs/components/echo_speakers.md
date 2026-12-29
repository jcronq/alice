# Alice in an old Echo

An old Amazon Echo that runs [echo-dot-assist](https://github.com/Gamer92000/echo-dot-assist)
instead of Alexa keeps its microphones, its echo canceller and a wake word. With this the web
console holds the conversation: wake word, talk, answer in Alice's voice, and a few seconds in
which she goes on listening without the wake word. Several Echos can take part, each with the
name of its room. Off by default.

**State:** tried against a simulated Echo only (`apps/alice-console/scripts/echo_sim.py`), written
after hassmic's source. A real one will have surprises.

```
Echo (hassmic) ── Wyoming, TCP 16700 ── console (apps/alice-console/backend/echo) ─┬─ status page chat ── Alice
                                                                                   └─ a quick model, for voices she doesn't know
```

## Home Assistant isn't needed

A Wyoming satellite is a server that waits for one client. That client is usually Home
Assistant, but nothing in the protocol asks for it. In hassmic's source (2026-12-29):

- `proto_wyoming.c`: the Echo answers `describe`, and counts as connected after `run-satellite`.
  No key, no name of the client, no other condition.
- `main.c`, `pipeline_start`: a wake word or the button needs only that connection. The sound
  goes over it, and the reply comes back over it as sound, not as an address to fetch.
- Its own test client (`tests/fake_talk_duplex.py`) is a few lines of Python without Home Assistant.

What Home Assistant would do besides, and what is missing without it, stands under
[What Wyoming can't do](#what-wyoming-cant-do).

## Settings

`~/.config/alice-console/echo.yaml` on the console's machine; the systemd unit names it
(`ALICE_CONSOLE_ECHO_CONFIG`). Template: `apps/alice-console/config/echo.yaml.example`. It is read again
within five seconds after a change. No file, `enabled` not `true`, or a mistake in it: off.

| | |
|---|---|
| `echos` | `room`, `address`, and if you like `port` and `name`. Only addresses of the home network are taken, no host names. |
| `people` | Whose voice counts, by their id in `principals.yaml`. They have to be enrolled in the console (Config → Voice). |
| `guest_model` | The quick model that chats with all others. Empty: they are told that she doesn't know their voice. |
| `follow_up_seconds` | How long she listens after an answer without the wake word. 6 unless you say otherwise; 0: not at all. |
| `wake_word` | Second check of the wake word, see [below](#the-wake-word). |

It also needs the status page and Node on the console's machine, as calls do, and a status page that knows the voice
mode `room`: with an older one she says that something is broken. If
[calls](signal_calls.md) are on, she speaks while she still writes; without them, when she has
written all of it.

**On the Echo**, in `/data/local/hassmic/hassmic.conf`, then reboot it:

```sh
PROTO=wyoming
ARGS="-D"
```

`-D` keeps the microphone open while she speaks. Without it there is neither listening on after an
answer nor interrupting by voice.

## Who may do what

| Voice | What happens |
|---|---|
| Surely one of `people` | A normal turn of Alice's, in that person's console chat, like a voice message. |
| A word too short to tell, within 15 s after one of them, nobody else in between | The same, marked "probably". |
| Several people in one sentence, all of them known | A normal turn, in the owner's chat. |
| Anybody else, "probably" included | A chat with the quick model. It has no tools, no notes, no chats, only the public soul page. Nothing of it is written down, and Alice doesn't hear of it. |
| Another voice in the seconds after an answer to somebody known | Nothing. Whoever it is can say the wake word. |

There is no new judgement of voices in this: it is the console's own (`backend/speaker.py`), with its
limits. It is stricter in one point: "probably" somebody isn't enough here.

A normal turn is marked `voice_mode: room`. Every voice mode but the browser's conversation mode counts as one
that others can hear, so what holds there holds here: no notes looked up, no note search,
the public soul page (`cue_query.is_shared_mode`, `soul.for_chat_surface`). She is also told that everybody in the
room hears her, that something private goes to the person's own Signal chat, and that a short or
garbled sentence approves nothing important.

## Privacy

- **When sound leaves the Echo.** From the wake word or the button until the conversation is over: a few
  seconds of silence, "stop", "never mind", "thanks, bye", the mute button. In between the
  microphone stays open, also while she thinks and speaks.
- **What is kept.** No sound: it is in memory only, and nothing is learned from it. What a known
  voice says is in the console's chat, like any voice message. How alike the voice was goes to
  `speaker-scores.jsonl`, as always, without words. Log lines hold no words.
- **The ring.** Blue while she listens, spinning while she thinks, cyan while she speaks. It
  doesn't show that the microphone is open while she speaks.
- **The mute button.** hassmic reads a latch in the Echo's hardware, sends nothing while it is on and shows a red ring.
  Its author hasn't confirmed that the latch cuts the microphones electrically on this model, nor
  tried the latch with this build on an Echo Dot 2. Test it (below). Muting in
  the middle of a sentence takes the sentence back.
- **Who can connect.** This opens no port: the console calls the Echo, at the addresses in the settings.

### What is weak

1. **Plain text.** Wyoming has no encryption. Whoever can listen in on your network hears what is said to
   Alice and what she answers.
2. **No proof of who is who.** There is no key. The console compares the name the Echo gives with `name`, which finds a mix-up, not an attacker. A
   device that takes over the Echo's address could play it recordings of a voice.
3. **The Echo lets anybody in.** Its port is open to the whole network and takes the first client. While the
   console is connected nobody else gets through; when it isn't, anyone can, and would hear what is
   said after the wake word.
   Against all three: put the Echos in a network of their own, where only the console's
   machine reaches them and which has no internet.
4. **A voice isn't a key.** A good recording or an imitation of a known voice is taken for it. Nothing
   that matters should hang on a voice alone. A second voice in a short sentence may go unnoticed.
5. **echo-dot-assist** calls itself unaudited. It runs with much power on a device with microphones.

## What Wyoming can't do

- **The button is only half known.** Pressed while she speaks, it silences her at once, but the Echo
  tells nobody and drops all sound until the run is closed. So after any interruption the run is closed before
  the next answer. After the button the Echo begins a new one by itself and all is well. After an
  interruption by voice it doesn't: that one answer can't be interrupted by voice, and she
  doesn't listen on after it. While she listens or thinks the button does nothing.
- **The wake word during an answer** isn't passed on either. Just talk: her name is a word like any other then.
- **Two Echos that hear the same word** settle it among themselves only in ESPHome mode. Here the
  console does it: both listen, and the one in which the voice stands out more clearly from the room answers.
- No timers on the Echo, no announcements, no do not disturb. She can't begin to speak there by herself.

The smallest cure for the first two would be a line in hassmic: an event to the client when the button or
the wake word cuts a reply. The larger one is **ESPHome mode**. It is encrypted with a key, listens on after an answer, reports the
mute button and settles between Echos, and it doesn't need Home Assistant either: its client library,
`aioesphomeapi`, is a Python package of its own. That hasn't been tried here. Mostly `link.py` and
`sound.py` would change.

## The wake word

The Echo has "Alexa"; Amazon has more to download, but no "Alice". So there is one of our own, and a "Hey Alice"; the Echo can listen for
both. How good they are, how to put them on the Echo, and how to try them with your own voices: `tools/wakeword/README.md`. In short: said near
and in a normal voice, "Alice" is missed about once in eight times by voices it never heard, much more often from across a hard room or softly, and it
wakes by mistake about once an hour while people talk. Of real people it could only be tried on readers of audio books: it missed half.

So the console should look again; in the tests that turned all of 116 false alarms away. Switch on **Voice › Requests ›
Wake word in the request** on the Echo's settings page (`http://<echo>:28931/`) and set `wake_word: alice`.
The first sentence then has to begin with her name, as her own recogniser hears it, and must not be about her
("Alice said it would rain"). If it isn't so, the ring goes out and what was heard is forgotten. That sound has
left the Echo all the same, as far as the console. With only one of the two switched on, every wake word is
refused, or none is checked.

## Trying it

```sh
cd apps/alice-console
# a simulated Echo, told these WAVs; the console's own speech engines; nothing of Alice's is touched
python3 scripts/echo_try.py --say question.wav --say follow-up.wav
# the same against a real Echo, before the console knows about it
python3 scripts/echo_try.py --echo 192.168.1.50 --people sam --speakers ~/.config/alice-console/speakers.json
```

From the end of the voice to her first sound, with the real speech engines on a busy machine and an answer
that is there at once: 1.7 to 2.8 s, 0.8 of it waiting whether more is coming. The time Alice needs to think comes
on top. A voice she doesn't know waits 0.9 to 1.8 s plus the quick model.

## Setting up an Echo Dot 2

It wipes the Echo, and it can end with one that doesn't start any more. What follows is a summary; the
[project's page for this model](https://github.com/Gamer92000/echo-dot-assist/blob/main/devices/biscuit/README.md) counts.

1. Never let it onto Wi-Fi and never set it up with the Alexa app: an update can close the way in.
2. A PC with Linux on the machine itself, and a micro-USB cable that carries data.
3. The unlock, by hand, after [R0rt1z2's thread](https://xdaforums.com/t/unlock-root-twrp-unbrick-amazon-echo-dot-2nd-gen-2016-biscuit.4761416/).
   Its author asks that no script or installer runs it. This is the risky step. Stop when TWRP is running (white ring).
4. `scripts/setup.sh biscuit` of echo-dot-assist: firmware, root (by hand, after the thread), Wi-Fi, installation. Ignore the
   part about adding it to Home Assistant.
5. `PROTO=wyoming` and `ARGS="-D"` in `hassmic.conf`, reboot.
6. A fixed address for it in the router, and no internet.
7. `echo_try.py --echo …`, then the settings above.

**Check the mute button:** with `echo_try.py --verbose` running, mute, say the wake word, press the action button. Nothing
may appear. Unmute, begin a sentence, mute in the middle: nothing may come of it.

**Check that it never reaches Amazon:** look at it from outside, in the router, for a few days: the block for the internet is on,
and its log shows what the Echo tried. A capture of its traffic at the router shows the rest.
hassmic's firewall lets Amazon's programs reach only local addresses, but they may still ask the
name server for Amazon's names, so such questions prove nothing. hassmic itself isn't held back by that firewall, only by
the router.
