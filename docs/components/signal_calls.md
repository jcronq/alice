# Signal voice calls

Call Alice on Signal and talk with her, or have her call you. Off by default.

A call is the web console's conversation mode with a phone instead of a browser:
the same speech recognition, the same turn taking (`turn-machine.js`, run in
Node), the same voice, and her answer is the text of a normal turn, spoken while
she writes it. What is said appears in the caller's own chat in the console, like
any voice message there; of her answers, as much as was heard.

```
caller ─ Signal ─ signal-cli ──(call events)──────┐
                      │ starts, one per call      │  apps/alice-console/backend/calls
              signal-call-tunnel ──(sound)──────── bridge ─ session ─ status-site chat ─ Alice
                                                   │
             Alice's daemon ─(who may call, "call Sam", her answers word by word)
```

The parts meet in one directory, `~/.local/state/alice/calls` on the host and
`/state/calls` in the container: `signal-cli.sock`, a `call-<id>.sock` for each
call's sound, `policy.json` (written by the daemon), `rings.json` (whom she has
rung, and for what), `talk-<id>.json` and `minutes.json` (calls whose minutes aren't
written yet), `bridge.sock` (where the daemon asks for a call and passes on
her answers) and `wake.sock` (where the console tells the daemon that something was
just said, or that she can stop thinking about what was said before).
Only the owner of the files can open them.

The console's systemd unit names that directory (`ALICE_CONSOLE_CALLS_DIR`). There is no
default, so a console started by hand or by a test takes no calls and touches nothing there.
Whoever attends to the calls holds a lock on `console.lock`; a second console stays out and
says so in its log. Every five seconds the console looks whether `bridge.sock` is still the
one it made, and makes it again if it was deleted or replaced.

## Who may call

Only people listed in `speaking.calls.allow`, by their id in
`config/principals.yaml`. A caller is recognised by the number or account id
Signal reports, compared with the address book; nothing they say or call
themselves counts. Anyone else is turned away with "busy" and one line in the
console's log. So is a second caller while she is on the phone. If somebody
hides their number, put their Signal account id in the address book too.

## When she calls

`call_person` rings once per request, for up to a minute. She is told to use it
only when somebody on the list asked for a call or in an emergency. The code sees
to the rest:

- Only people on the list can ask for a call, and only for one to themselves. The
  owner can also have her call others on the list. Nobody can from a group chat.
- To read somebody a page of the console she names it in `read_page`. It is made while their phone rings, and "go" starts it; for a page
  that isn't there, or that they may not open, no phone rings. See [conversation_audio.md](conversation_audio.md#pages-of-the-console).
- During quiet hours (23:00 to 08:00 Eastern unless `quiet_hours` says otherwise)
  she calls only for an emergency, or when the person talking to her asks to be
  called right now. In a turn nobody is talking in, such as a thought of her own
  or a finished job, "urgent" counts for nothing: it may come from a text she read.
- The request is written to `rings.json` before the phone rings. A turn that
  failed and runs again, or a restart, doesn't ring a second time. If she can't
  tell whether she has rung, she doesn't.
- By herself she doesn't call anybody she has called in the last ten minutes. An
  emergency may, unless they didn't answer.

If nobody answers she is told, and can write instead.

Whoever answers says hello first ([the rule](conversation.md#who-says-hello)), so here you do. She listens, and about 0.7 seconds after a "Hello?"
or a name (a little more after a longer hello) she says why she calls; its sound was
made while the phone was ringing. If nobody says anything, she asks after 2.5
seconds whether you are there (a noise makes that up to four), and as long after that she says why
she calls all the same. The hello is noted in the chat, but it is no
message and gets no answer (`is_hello` in `calls/phrases.py` decides, without a model).
If they ask something straight away, that is a message like any other: she waits until
they have finished, says why she calls, and then answers. Said over her first words, a
noise or another "Hello?" only holds her up. If they really cut her off, she knows how
much of it was heard.

**You call while she is calling you.** Yours is taken and hers dropped. After the hellos she
says what she was calling for. Anybody else is told "busy" meanwhile.

## A call that doesn't connect

Sound goes through Signal's relay servers, and signal-cli asks for their
addresses once per call, over a connection that can be dead without its knowing
(`Failed to get TURN server info, returning empty list` in its log). Then nothing
can connect. The caller hears no voice, only their phone still calling, and
nothing can be said to them: there is no path for sound.

signal-call-tunnel notices the empty list, and the console ends the call at once.
An older one doesn't; but a good call is connected within a second of being
accepted, so after 8 seconds the console gives up as well. Then it calls back,
once, saying why. Before it dials it sends a
harmless request (`listDevices`) over the same connection, which shows whether
that is dead and has it replaced. She does this before every call she makes. If
calling back fails too, or their call fails again within three minutes, they get
a short message on Signal instead, also at night. If they hang up first, or call
again while she is dialling, she doesn't call back.

What can't be done from here is to ask a second time for the same call; that
needs a change in signal-cli (`CallManager.getTurnServers`: try again after a
failure). Up to 0.14.11 it is the same as in 0.14.5, so updating doesn't help.

## Minutes after a call

About a minute after a call she writes the person a short message on Signal: what was
decided, what was found out, what she is doing, what is up to them, what stayed open. She
writes it herself, in a turn of her normal session, so she knows what became of the things
she promised. What she is still doing is named as such; she doesn't wait for it.

- **Not after every call.** After a test, a hello or a wrong connection she sends nothing.
  If nobody but her said anything, she isn't even asked.
- **One message, to the person whose phone it was,** in their own Signal chat. Code sees to
  that: in this turn `send_message` works once and for nobody else. A voice that wasn't
  recognised is "somebody".
- **Several calls in a row are one set.** If they ring again before the minutes are out, the
  call goes first and the minutes come after it, for both. While anybody is on the phone no
  minutes are begun, and minutes being written are broken off.
- **At night too,** because they were on the phone a moment ago. If more than an hour has
  passed, say after a breakdown, the usual quiet hours count. After twelve hours they are
  dropped.
- **A restart** of her daemon or the console neither loses them nor sends them twice. Only
  if she is cut off in the very moment of sending, she can't know whether the message left,
  and doesn't send it again. `minutes.json` holds times and names of calls, not what was said.
- She gets what is in the chat about the call: what they said, and of her words what was
  heard. "Can you hear me?" and the bare goodbye aren't in there. For what was private the chat
  has only a marker, and she gets the words from the console. If it doesn't answer, she waits up
  to five minutes for it, then writes what she remembers.

To switch it off: `"minutes": false` next to `allow`.

## If you say something and hang up at once

It counts. Hanging up ends your sentence just as a pause does, and so does a line that
breaks, the time limit or the console being stopped.

- What was heard so far is written down to the end, joined with what she hadn't answered yet,
  and goes to her as the last message of the call, usually within a second. Your next call
  waits for that, in the worst case for a few seconds.
- She does what you asked, or finds it out, and **answers on Signal**, in your own chat. Also
  at night, if the call was less than an hour ago. If there is nothing to say, she sends
  nothing. The minutes come after that and leave out what she has written already.
- If you hang up while she is speaking, or still busy with something you asked, she is told
  how much of it you heard and decides whether the rest is worth a message.
- If you were cut off in the middle of a sentence, she knows. She then asks before she does
  anything that matters.
- "Okay, bye" is in the chat and gets no answer, unless she had just asked you something:
  then "yes, bye" is a yes.
- A noise, a click or half a syllable is no message. A single short word that you begin only
  as you hang up can get lost that way.
- If writing it down takes more than three seconds, the words she had heard by then have to
  do. If the status page is just being restarted, it is tried again for some seconds.

## Privacy

- Nothing is recorded. The sound is never written to disk: the recogniser gets
  each sentence through a file in memory, deleted straight after. When the call is over,
  nothing of it is left once your last words are written down. Calls are kept
  out of the console's clip log and don't train voice recognition, except when somebody
  asks her to learn their voice; then she keeps a voiceprint (below).
- A phone can be on speaker. So during a call she behaves as in a shared voice
  session: no private notes, no note search, the public soul page, and no "yes"
  from a garbled sentence for anything important. Recognising a voice (below)
  changes none of this: a name is a label, not a key. A voice she doesn't know is a
  reason for more care. The only exception are [private calls](#private-calls).
- She reads out only the answers to what was said on that call. A question typed
  in the console before or during it is answered there as always, with the usual
  notification. If one answer covers both, she says it is in the chat.
- Her thinking never leaves the daemon, only the text of her answer does.
- The console takes no call unless the status page confirms that it knows calls.
  An older one would answer with private notes.
- The status page gives the chat to nobody without its key, also not on the home network.
- Calls go through Signal's relay servers, unless you say otherwise about somebody
  (below), so callers don't learn the house's IP address. It adds a little delay.
  The sound is encrypted from end to end either way.

### Private calls

For people named here, by their id, next to `allow`, a call from or to their own number is private **from the first word**:

```json
"private": ["<id>"]
```

Alice may then use her notes, messages and earlier conversations as in their direct chat, their own soul page applies, for the
quick one as well, and what is private may be on the page and be said. What she may *do* is the same as on any
call: a short or garbled sentence approves nothing important. What others told her in confidence stays with them, and she
says no password or account number aloud. Calls with everybody else are careful, as before.

**You say when it isn't private.** Any of this ends it, on the phone, at once and in the middle of her word:

| | |
|---|---|
| "Not private", "somebody's here", "Sam just walked in", "you're on speaker", "earbuds out" | she says nothing about it, or, if you were waiting for an answer, "Sorry, lost my thread for a second." |
| You greet somebody: "Hello Sam", "hey sweetie", "hi there" | she says nothing at all. The greeting decides, not the name: names are often misheard. Greeting her doesn't count, nor "Sam said …" |
| You text "not private" from your own Signal chat | also before a call: then it counts for the next one, for half an hour |

**It comes back** when you say "just us", "she's gone", "we're alone", "private again"; when you say goodbye to whom you
greeted (to all of them, if there were several); or with a text, "private". From another voice, or one she doesn't recognise, the
words don't count, and she asks for the text. Each new call begins private.

Rules in the code decide this, not a model (`said` in `calls/private.py`, with the sentences it is tested on in
`tests/test_calls_private.py`). When in doubt whether you meant that somebody is there, it ends; when in doubt
whether they are gone, it stays careful.

**What doesn't end it: another voice.** A child, a television, a guest who begins to talk, your own voice when it isn't recognised. That is your choice (Dec 29):
voices are told apart too badly for it. So whoever is in the room hears what she says until you say something. Also ended by: the setting being taken away, and the call's end.

When it ends, the page, the hint, everything said since it began and what was promised are taken out of what the quick one
reads, before its next answer. An answer begun in a pause, and what waited to be said, are thrown away; so is what Alice still
writes in a turn that began in private.

A text counts only from your own Signal chat with her, alone in the message: not from a group, the console, somebody else's phone or an
agent's account, not as a reply, with an attachment, or edited. "Just us" and "somebody's here" are ordinary words, so as a text they count only during a call. A 👍 means that it counts.

**Where words of a call are written, and what is there after private mode:**

| | Careful call | In private mode |
|---|---|---|
| the chat log, `.chat*.jsonl` in the mind, and the status page, which shows it | what they said, and what was heard of her | "(said in private)" for both |
| the caller's own chat in the console and the phone app, signed in as themselves | the same | every word of both, see [below](#you-see-the-whole-private-call) |
| `~/.local/share/alice-console/private-calls/` on the console's machine | nothing | every word of both, one folder for each person |
| messages to her, `inner/surface/` and `.handled/` in the mind | the call since her last turn | the same with "(said in private)" for both. She gets the real words over `bridge.sock` |
| a notification of the console | not for what you have heard on the phone, else the beginning | "New message" at most |
| her event log, `speaking.log` | what she wrote, tools with input and result | which tools and when, no words |
| working status and trace in the console | tools with file names and search words | only that she is working |
| logs of note search and note reading, "last read" in the notes | searches aren't possible | nothing |
| `inner/notes/`, the vault, the event log, her list of tasks | what she notes | the same: [below](#what-she-notes-from-a-call) |
| soul pages, console messages and other files of hers | what she writes there | any change to a soul page is refused, and a message with six words in a row of something she looked up or said in private |
| a job she starts, its markers in `inner/notes/` and its task | its description | "something from a phone call"; it ends in a careful turn |
| `talk-*.json`, `minutes.json`, the console's log | times, who, why it ended; if she called, why | the same without why she called, and that private mode went on or off |
| her session with the model (`~/.claude/projects/`), as with every chat | everything | everything |

The minutes, and what she writes after you have hung up, go only into your own Signal chat, as always.

A sentence in which private mode ends, "… oh, hello Sam", counts as private, and so does what she answers to it: nobody knows
where in it the private part was over. A turn of hers on something you said before somebody came in is careful, but her event log
and the working status get no words of it either.

#### What she notes from a call

The same as from a text message, whether the call is private or not: notes, meals, workouts, weights, reminders, tasks. On the call, after
you have hung up, in the minutes, in the copy of her session made for the call ([talk_session.md](talk_session.md)) and in jobs begun there. So it is
in a conversation in the console, with push-to-talk, and in a [text conversation](text_talk.md) in an app.

A note says whose it is, `heard: call`, and how far out it may go ([note_owner.md](note_owner.md)). Without a ring it is `personal`: only you.
If another voice was heard, `of` says whose, or `unknown`. She is told to pick the ring with care, and to leave out what is intimate and of no use later.

Three things about private calls:

- **Nobody else sees that a note comes from one**, except by those fields. Everything others could see (the chat file, logs, the status site)
  has the marker, and a job begun in private has a neutral name there. Code refuses her a console message, an entry on somebody's list, a soul page or a file outside
  her memory that copies six words in a row of it. A **task** she creates by name is on the status page under that name, as from a text message.
- **A job begun there** may note what it finds. Its end is a careful turn, and it leaves no pending-verify note.
- Claude Code's own hook writes a task for every job under its real name; the name is taken out about a second later.

**Fireside is the exception** (`src/alice_speaking/private_notes.py`). Of a Fireside talk code refuses every note, event, task and file of her memory: on the page,
at the end of a job begun there and in that job, and the first time the conversation goes quiet afterwards. Only when you tap that a summary should be saved
may she note it. The event log then says `private_note_refused` and the kind ("meal"), never the text. A shell command is judged by its looks, so a script that writes a note isn't recognised.

#### You see the whole private call

In your own login, on the page and in the app, both halves stand in the chat word for word, with "🔒 only you see this". Nobody else gets
them: not another login, also not another owner's, no address without a login, no notification, no part of Alice that works on
her notes. For everybody and everything else the marker is all there is.

How it works (`backend/calls/kept.py`): the console writes the words into a folder of their own that only its user can open (`0700`,
files `0600`), outside the mind, which is backed up, and outside `~/.local/state/alice`, which Alice's container sees. The systemd unit names it
(`ALICE_CONSOLE_PRIVATE_DIR`; without that, or inside the mind, nothing is kept). When you load the chat, it puts the words in the place of
the marker, for the person of the session only, by the ids of the messages.

- **During a call** your words are there at once. Hers come when she has said them; for a moment you may see the marker.
- **If the folder can't be used**, the chat shows the marker, never an error, and the call goes on. What is said then can't be shown later.
- **Deleting.** Hold or right-click a message of the call, *Delete this call's words*; or *Profile & sign-in → Private calls* for one or all of them. It asks first.
  The marker stays. What Alice herself remembers, and the minutes on Signal, stay too.
- **Reading aloud.** With its loudspeaker on, a page reads new answers aloud, but never one from a private call. A page that was open since before
  this came out would, so it gets the marker until you reload it (`?private=1` in the request says that a page knows better).
- **Such a message can't be edited or sent again**: it would then stand in the chat log as something you typed. If you reply to one, the log has only the marker for the quote.
- **Alice** may ask for the words of a message until she has dealt with it, and for those of a call until its minutes are written, for thirteen hours at most. After that `bridge.sock`
  gives them to nobody. A program that runs as the same user could ask in that time, or read the folder: this protects against other
  people and against what reads the mind, not against somebody who has the machine.
- The quick one starts a new private call without the words of the last one; Alice herself knows them.

A call from before this can be put there by hand: `scripts/import_private_call.py` (`--help`).

**What isn't certain.** Alice herself still knows what was private when the call is careful
again. Code takes out sentences that copy it (six words in a row, compared in memory only, so a
restart of her daemon forgets it). Against saying it in other words, or writing it into a
summary of her session, there is only what she is told. If she answers without the
quick one, not even copies are taken out, because her words are spoken as she writes them.
The quick one can't give anything away: it doesn't have it any more. Earbuds leak sound, and a phone can
change over to its loudspeaker; nobody here can tell.

### Direct calls

`"path"` next to `allow` says how the sound may go, for each person by their id;
it needs a signal-call-tunnel built since this came out (step 1 again):

```json
"path": {"<id>": "direct"}, "vpn": "Teleport"
```

| `path` | The sound goes |
|---|---|
| `relay` (everybody you don't name) | through Signal's servers |
| `direct_first` | straight if possible, else through a server |
| `direct` | straight, or there is no call |

- **`direct` works on your home network and through a VPN into it.** Alice names
  only her private address, takes only private addresses from the phone, of any
  range, and asks no server for anything. A relay, hers or the phone's, is on the
  internet, where such addresses don't exist. If a relay is used all the same, the
  call is ended.
- If there is no direct way within 8 seconds, she ends the call and writes: "Switch
  on Teleport and ring again" (the name is yours to set with `vpn`). She doesn't
  call back and doesn't change to a relay.
- No port has to be opened. Alice's side makes the first step, from her container
  to the phone. So the router has to let the home network reach devices on the VPN,
  and in Signal on the phone *Privacy → Advanced → Always relay calls* has to be off.
- `direct_first` also names the house's public address, to somebody away from home.
- Nobody gets an address before the call has been accepted: not a stranger, and not
  somebody on the list who is turned away because she is on the phone.
- With an older signal-call-tunnel people set to `direct` can't call or be called;
  the console's log says what to do. A `path` nobody knows has the same effect.
- The console's log says which way a call really went: `path:direct` or `path:relay`.

## Who is speaking

If people have enrolled their voices in the console (Config → Voice), she is told
with each sentence who said it, and the chat shows the same name:

| She is told | When | What she does with it |
|---|---|---|
| the name | sure: what this voice has said so far on the call matches at 0.70 or more | may use it; greets somebody who is new on this call |
| probably the name | 0.48 to 0.70 (from 0.52 once it has said 4 s, 0.56 after 10 s) | doesn't say it as if she knew |
| a voice she doesn't know | 4 s of speech or more, and under 0.30 (0.36 after 10 s) | takes more care, doesn't guess |
| somebody on Sam's phone | anything else: too little said, in between, nobody enrolled, or not ready in time | the same; it is never taken for Sam |

Two people in one sentence become two lines, each with its name.

**A voice is judged on the whole call, not sentence by sentence** (`calls/voices.py`). A
short sentence over a phone sounds too little like a voiceprint made at the console.
But everybody on a call speaks into the same phone, so two sentences of it are easy to
compare. Sentences that are alike count as one voice, and its name is decided on all it
has said. Somebody who takes over the phone starts from nothing.

It runs while the words are being transcribed (about 0.05 s for 3 s of speech, 0.1 s for
30 s) and may take 0.1 s longer than they do; then the message goes out without a name.
The voices of a call are kept in memory until it is over. Calls teach it nothing, unless
somebody asks (below), and voices nobody enrolled are not collected. The console's score
file gets the numbers.

### How sure it is

Measured on 108 made-up calls that the limits were not set on: households of four
computer voices, 12 sentences of 1 to 10 s, a simulated room, a phone's noise
suppression, Opus as Signal sets it. Each voice sounds different on the phone than at the
console, as real ones do. "Before" is each sentence by itself. Share of the sentences:

| | Phone | right name | probably right | "unknown voice" | nothing said |
|---|---|---|---|---|---|
| **The owner**, before | at the ear | 51% | 25% | 23% | 0% |
| now | | 64% | 22% | 0% | 15% |
| before | on speaker, 1 m | 29% | 25% | 45% | 0% |
| now | | 28% | 33% | 1% | 38% |
| before | on speaker, 3 m | 16% | 21% | 63% | 0% |
| now | | 6% | 31% | 4% | 58% |

| Who else speaks (all three phones) | gets a name for sure: before / now | "probably": before / now |
|---|---|---|
| a guest | 0.2% / 0% | 2% / 2% |
| the guest most like the owner | 1.7% / 0.5% | 10% / 9% |
| a voice made two thirds of the owner's | 19% / 16% | 23% / 32% |
| the last one, after the owner has spoken | 20% / 18% | 22% / 33% |

- **A guest with somebody's name is worse than an owner who is only "probably".** So the
  limits are as strict as it takes for a wrong name to be no more frequent than before.
  That is why the right name isn't given more often either; what is gone is
  "unknown voice".
- One enrolled person was practically never taken for another.
- A close relative can still get the name. Computer voices say little about real
  relatives or children. Repeat it with `apps/alice-console/scripts/call_voice_eval.py`.

### If it isn't sure often enough

First put the phone nearer. Then let her learn how you sound on the phone.

**Learning a voice on a call.** Say, on a call from your own phone: "Alice, please learn
my voice." You have to be enrolled in the console first (Config → Voice), because that
shows it is you. She says that she begins, then you talk for about 20 seconds, at least
four sentences, with the phone where it usually is. She tells you what came of it.

- She does it only when asked, never by herself, and only for the person whose phone it is.
  A voice that is somebody else's, or that she doesn't know, is turned down. What she
  hears has to match your voiceprint from the console, or nothing is kept.
- She keeps a voiceprint (a row of numbers), no sound, next to the one from the
  console, and uses it only on calls. If the call ends before you heard that it worked,
  nothing is kept. "Stop" or "never mind" while she is learning: nothing either.
- **To delete it**: console, Config → Voice, your name, "Also learned on the phone",
  Delete. The one from the console stays. Deleting the person deletes both.
- In the test the owner's sentences on another day then got the right name 40% of the time
  instead of 31%, and "probably" 33% instead of 28%. Wrong names stayed under what they
  were before.

## Switching it on

You need Signal, the status page and the web console with voice (see
[optional features](../user/optional-features.md)), Node on the console's host,
and Docker with 8 GB of memory free for a few minutes.

**First look at who can reach port 8080.** signal-cli has no password there. Once
calls are set up, any device that reaches the port can have her number call
people, not just send messages.

1. Build the program that carries the sound: `bin/alice-call-tunnel`. It can't
   take more than 8 GB (`MEMORY=…` changes that).
2. In `~/.config/alice/alice.env`: `SIGNAL_CALLS=1`
3. In `config/alice.config.json` in her mind, under `speaking`:
   `"calls": {"enabled": true, "allow": ["<id>", "<id>"]}`. If you recreate the
   container in step 4, this has to come first.
4. Give signal-cli its new start option. A plain restart is not enough. Either
   recreate her container or change the running one, both below.
5. Restart the status page and the console, if they are older than this feature.
   The order doesn't matter.

The console's log then says `calls: on, for …` and `calls: listening for calls`.

### Recreating the container

**This throws away everything that exists only inside the container**: programs
installed by hand, files outside the folders it shares with the host. Look at what
there is first. If any of it matters, save it or use the other way.

```bash
docker diff alice | grep ^A | cut -d/ -f1-5 | sort | uniq -c | sort -rn | head -40
```

From the directory of the code, for her container and no other:

```bash
bin/_alice-replace-hook before &&
ALICE_ROOT=$PWD bash -c '. bin/_alice-env.sh; cd sandbox; docker compose up -d --no-build --no-deps alice' &&
bin/_alice-replace-hook after
```

The first and last lines run your own `config/before-replace.local` and
`config/after-replace.local`, if you have them; see
[updating.md](../user/updating.md#if-you-keep-things-inside-her-container).

She first finishes what she is doing.

### Changing the running container

Nothing is lost, and only signal-cli restarts. For a few seconds she can't send;
messages to her wait at Signal. Two copies of the start script have to change: the
one in use now (`/run`) and the one a `docker restart` begins with (`/etc`).

If `docker exec alice printenv SIGNAL_OUTBOUND_PROXY` says `1` and the container has
no `/etc/s6-overlay/s6-rc.d/signal-outbound-proxy`, recreate it instead: its image is
too old for the new script.

```bash
docker exec -u root alice bash -ec '
  cd /etc/s6-overlay/s6-rc.d/signal-daemon
  [ -e /state/calls/run.before ] || cp -p run /state/calls/run.before
  for d in /etc/s6-overlay/s6-rc.d /run/s6-rc/servicedirs; do
    install -m 755 /home/alice/alice/sandbox/s6/signal-daemon/run $d/signal-daemon/run
  done
  /command/s6-svc -r /run/service/signal-daemon'
```

Then restart her daemon, so that she has the tools for calling:

```bash
echo '{"type":"hot"}' > ~/.local/state/alice/worker/reload-requested
```

The way back is the same with the old script:

```bash
docker exec -u root alice bash -ec '
  for d in /etc/s6-overlay/s6-rc.d /run/s6-rc/servicedirs; do
    install -m 755 /state/calls/run.before $d/signal-daemon/run
  done
  /command/s6-svc -r /run/service/signal-daemon'
```

A container that is recreated later gets the new script by itself, as long as
`SIGNAL_CALLS=1` is set.

### Changing settings, switching off

Changes to `speaking.calls` count from her next turn: who may call, whose calls can be private, the quiet
hours, how long a call may last, whether she writes minutes. **The exception is `enabled`**: calling her works
at once, but her own tools for calling and hanging up are only there after her
daemon has restarted (the `reload-requested` line above).

To switch it off, set `enabled` to `false`; a call that is going on is ended. To
remove it, also take out `SIGNAL_CALLS`, repeat step 4 or go the way back, and run
`bin/alice-call-tunnel --remove`.

## Things to know

- When you call, she says a short hello as soon as you are connected ([which](conversation.md#who-says-hello)). It and the other short
  phrases are made into sound beforehand, when calls are switched on or her voice
  is changed. You can talk over all of it.
- She takes her turn 0.8 seconds after your last word, after 1.5 if the sentence is
  plainly left open ("I went to the shop and…") and after 2 if you end in "uh". How
  long can be [set](#how-soon-she-takes-her-turn). Then come her thinking and about a
  quarter of a second to start speaking. She speaks the first sentence while she is
  writing the next.
- If there is no answer 3.5 seconds after that, she says something short ("One
  moment."), something else after 9 seconds, and "Still looking." or the like 20, 40, 60 and again 60 seconds later; never while you are talking.
  The page's and the app's own engine have theirs: while a tool runs and you have heard nothing for
  8 seconds, "Still looking." or the like, again 20 and 40 seconds later, and then every 60. That is only sound:
  not in the chat, not known to her, and gone as soon as she goes on or you speak.
- **She answers what you are saying, not what you said.** Speak while she is
  thinking or answering, and she is quiet and stops. What you add goes to her
  together with whatever she hasn't answered yet, and with how much of her answer
  you heard. You get one answer, to all of it. Your first real word stops her, while
  you are still speaking; "mhm", "yeah, okay", a cough or a noise don't. If it turns
  out that you said nothing after all, she goes on with the sentence she was in. What
  stops her can be changed, see [below](#what-stops-her).
- If she was in the middle of doing something (a message, a job) when you spoke,
  that is finished first, for up to three seconds. It isn't undone, and she is told
  that it is done, or that she has to check.
- "Can you hear me?" she answers at once by herself; it isn't sent as a message and
  isn't in the chat.
- **What she only writes isn't read out.** What she posts in the chat while she answers by voice (an
  address, a link, a file) stays there. If she says nothing besides, you hear that it is in the chat. Should an
  address, a link or a long code get into something she says, she says "the address in the chat"
  instead (`for_ears` in `speakable.py`); a phone number is read out. "…" makes no sound.
- She hangs up only when you have heard her goodbye. Say something more before that,
  other than goodbye, and she stays on the line.
- The usual speech recogniser likes to write "Ellis" for "Alice" and takes no hints.
  Where you address her that is put right; "I met Ellis" stays.
- A call lasts an hour at most (`"max_minutes"` next to `allow`). She says so about
  two minutes before. She also hangs up when nobody has said anything for five
  minutes, even if she still owes an answer; that one she then writes.
- She does one thing at a time. If she is busy with something long when you
  speak, you have to wait.
- signal-cli calls its call support experimental. It needs 0.14.5 or newer. If
  Alice is a *linked* device rather than having her own number, use 0.14.9 or
  newer: older ones give the wrong device number and the call fails.
- Signal changes its calling now and then. The program from step 1 is pinned to a
  version; if calls stop connecting after an app update, that is the first suspect.
- If the console crashes during a call, the line stays silent until it is back up;
  it then ends the call.

## How long each step takes

The console's log has one line per answer, with times and never words:

```
calls: times {"turn": 1, "pause_ms": 1130, "words_ms": 210, "post_ms": 12, "wake_ms": 15, "think_ms": 2620, "voice_ms": 320, "floor_ms": 3, "quiet_ms": 40, "total_ms": 4350, "way_ms": 410, "way": "echo", "heard_ms": 4760}
```

| Step | From … to … |
|---|---|
| `pause` | the end of their voice … their turn is over |
| `words` | … the whole sentence is transcribed |
| `post` | … it is in the chat |
| `wake` | … Alice's turn begins |
| `think` | … the first sentence of her answer is written |
| `voice` | … it is made into sound |
| `floor` | … the first sound: nobody else is talking |
| `quiet` | … something can be heard in it: speech begins with a little silence |

`total_ms` is what passes on this machine. The caller waits longer, because the sound
is under way to them and back: `way_ms`, and `heard_ms` is both together. `way` says
how that is known:

- `echo`: measured, phones included. On speaker some of her voice comes back, and the
  delay is the way. No sound is kept for it.
- `network`: from WebRTC's numbers, if signal-call-tunnel passes them on. It leaves out
  what the phone itself needs; with a Bluetooth headset or in a car that is a lot.
- `least`: not known. 200 ms is what two of these programs need without any network
  between them; at home it is little more. Over a mobile line or a VPN 350 ms are usual,
  and 600 to 750 when the line stalls now and then, because both sides then hold
  the sound back to play it evenly.

`since_ms` is there if they said more before she could answer: the wait from the first
of what they said that got no answer. `late_ms` means that what they said has
waited so long for a busy console. When the call is over, a line `calls: way {…}` sums up.

`filler_after_ms` is there if she said something short meanwhile, and `not_said`
if the answer was never heard: `overtaken` (they said more) or
`unanswered` (the call ended first). Other lines say how long after the first ring
the call was accepted and connected, when the greeting began, and on a call she made,
when and why she said what she calls for (`they said hello`, `they said something`, `nobody spoke`).

## What stops her

One setting, for calls and for conversation mode in the browser. It counts from the
next call or conversation, without a restart:

```bash
apps/alice-console/scripts/interrupt.sh aimax1            # what is it now?
apps/alice-console/scripts/interrupt.sh aimax1 voice      # change it
```

It is `"interrupt"` in the console's `voice.json`, next to `auth.json`.

| `interrupt` | She stops |
|---|---|
| `word` (default) | at your first word that isn't "mhm", "yeah, okay" or the like |
| `words:2` | at the second one; "stop", "wait" and "no" at once |
| `voice` | at any voice that isn't hers, before a word is known. She goes on with the sentence if nothing comes of it. For four seconds after such a mistake only words count |

Measured on simulated calls, with computer voices and recorded household noises; real
ones will differ:

| | `word` | `voice` |
|---|---|---|
| From the start of your voice until the phone is silent | 0.75 s (9 in 10 under 0.95) | 0.4 s (9 in 10 under 0.65) |
| "Okay", "yeah" or "mhm" stops her | 1 in 13 | 9 in 10 at the ear, 4 in 10 on speaker |
| A cough, laugh, dog, knock, … near the phone stops her | 1 in 16 | 1 in 3, across the room 1 in 8 |
| Her own voice from the phone's speaker stops her | not in 12 minutes | about once a minute at first, on speaker |

After an "mhm" with `voice` she is silent for about 1.7 s. `words:2` takes 1 s and lets
no fewer noises through than `word`. If a phone hardly cancels her voice at all, about
half of your interruptions get lost, with either setting: turn its volume down.

With `word`, two looks in a row at what you have said so far have to find a word. The
first look often takes half an "okay" for another word. Until then she goes on as she is:
the voice detection takes four in ten loud noises for a voice, and she used to get quieter
for each, or silent in the first second of an answer.

How it works on the phone: Silero's voice detection knows a voice from a noise after
about 0.1 s (`calls/ear.py`). Some of her own voice comes back from a phone on speaker;
how loud it does is learned during the call, and her own words are taken out of what is
heard. For the first moments the recogniser is asked every 0.1 s (`stream_stt.py`). What
she had said ahead is taken back from signal-call-tunnel by writing over it
(`calls/audio.py`), so nothing is left to be played but what is on its way to the phone.
In the browser it is loudness that opens the ears, after 0.3 s.

## How soon she takes her turn

```bash
apps/alice-console/scripts/interrupt.sh aimax1 wait 400       # ms after your last word
```

It is `"call_wait_ms"` in the same `voice.json`, 200 to 3000, and counts from the next
call. Without the quick one (below) it is never less than 800: each turn then is work the
big one begins on. A sentence that is left open waits longer whatever is set.

A pause is known by voice detection after 0.16 s. Then the recogniser hears the sentence
through once more and the whole of it is transcribed, so that nothing is left to do
when the turn is over. If you go on, that is thrown away. If your voice is there again when
the time is up, but its words aren't yet, she waits for them, up to 1.5 s.

Until 2026-12-28 the pause was 1.1 to 3 s where 1.1 was meant, for three reasons: a
finished sentence that ends in "like", "for" or "is", or without a full stop, was taken for
an open one; the last word was often heard a second time in the silence after it, as a new
word, and the wait began again; and the end waited for the recogniser's next pass.

## A quick one in front (experimental, off by default)

A second, quick model can hold the conversation while Alice herself stands behind it.
It answers about a second after your words are known, and she gets every turn as well:
she looks things up, does what was asked, corrects, and tells the quick one what to
know. To you they are one person with one voice.

```json
"calls": {"enabled": true, "allow": ["<id>"], "quick": true}
```

`true` means the newest Sonnet; a model's name or an alias such as `haiku-latest` works
too. It counts from the next call. The status page, the console and her daemon all have
to be from after this came out; with an older status page the quick one stays off and
the console's log says so. It uses the console's own Claude login (as reading aloud does).

| | The quick one | Alice behind it |
|---|---|---|
| Sees | rules, how she works, the public soul page, the page for this call, the call so far, who is speaking; on a [private call](#private-calls) your own soul page, [what you two said last](#what-the-quick-one-knows-from-before) and her running jobs | her session, every turn, what was said in her name and how much of it was heard |
| Can | talk, promise to look into something, take a promise back, say goodbye and hang up | everything she can do on a call today |
| Answers with | one or two sentences | nothing, or `<say>` (spoken), `<page>` (what the quick one goes by from now on), `<hint>` (for its next two answers) |

**She begins before you have finished.** When your voice has stopped for 0.1 s, the words are
heard through at once, and as soon as they are there (another 0.1 to 0.4 s) the quick one is
asked with the words heard so far, and the sound of her first two sentences is made. When
your turn is over that answer is used, if nothing changed: the same words (capitals,
commas and "uh" don't matter; whether it is a question does), what she knows is the same,
and she would trust your voice at least as much as the one she took it for. Otherwise it is
thrown away and she starts again, at most eight times per turn. Until your turn is over
nobody hears of it: it isn't in the chat, Alice isn't told, and nothing in it counts as a
promise.

**She may take her turn too soon.** Go on talking and she is quiet. If less than a second of her answer had been heard, and not all of it, it never
was: what you said before and after the pause becomes one message with one answer, and what
she had begun to say isn't in the chat and promises nothing. If somebody else goes on,
that is a message of its own.

**She can stay silent in company.** When several people are there and are plainly talking to
each other, the quick one says nothing. Alice still hears it, is told so, and can speak up if
somebody was waiting for an answer after all. Whether several people are there is judged by
their voices in the last ten messages: two at once, two known people, or a known one and twice
a stranger. Otherwise, and whenever "Alice" is said, the quick one isn't told that she may be
silent, so a call with one person goes as before. If nobody has enrolled a voice in the
console, nobody can tell, and she answers everything.

What code sees to, whatever the models write:

- **One voice.** What Alice wants said waits until nobody is talking. If you speak over it
  before a word was heard, it comes after the next answer. It is said once: what the quick one
  had in an answer already is left out, and cut off, it doesn't begin again by itself.
- **No empty promises.** "I'll check" and the like hand the matter to Alice, and it stays
  open until she has said something about it. If she has nothing to say, you are told so.
  A claim that something is done is replaced by "I'm on it", unless Alice said it was.
  "Never mind" ends her work on it. What she promised before you hung up, she
  [writes](#if-you-say-something-and-hang-up-at-once).
- **Nothing private on the page**, except in [private call](#private-calls). The quick one has no tools and reads no notes or chats.
  The page is written in a turn that runs without notes, like all of a call, and
  sentences that repeat six words in a row from another conversation are taken out of it.
  Retelling in other words isn't caught by that; there she has only her instructions. If
  something else is in the chat, the quick one is told "Something in the chat", no more.
- **If it fails** (no first sentence within three seconds, an error, a rate limit), Alice
  answers that turn herself, as without it. After two failures in a row it is left out for ten
  seconds. The console's log says so. It was two seconds and a minute until a call on Dec 29: two answers came a little
  late, and then every new sentence of his cut off the slow Alice before she had an answer, for half a minute.

### What the quick one knows from before

On a private call she has the last messages between you and Alice in front of her from the first word, word for word: the chat in
the console, direct messages on Signal, earlier calls, in one order and with the time, up to 6,000 characters of the last 24
hours (`calls/tail.py`). Not groups, not other people's messages, not her "…" turns. And the names of the jobs that are running. No model
writes this and nothing keeps a summary. It is read again every 15 seconds. For what is older she asks the slow part, and says so.

When the call is careful she has none of it, from the next answer on. What everybody may know she always has: how she works, what "thinking" and the "…"
are. "Ask thinking" hands over to the slow part. What she doesn't understand she asks once, and then finds out.

Direct messages count from the daemon's first turn after this came out, because older ones aren't marked as direct or group.

Measured on invented messages (6 to 8 requests each, time until the first word, half of them under):

| | nothing | 3,000 | 6,000 | 12,000 characters |
|---|---|---|---|---|
| Sonnet 5.6 | 0.77 s | 1.15 s | 1.07 to 1.39 s, at most 2.0 | 1.17 s |
| Haiku 5.5 | 0.52 s | | 0.65 s, at most 0.67 | |

So the length matters little, and the model much: Sonnet thinks before it speaks, and that can't be switched off. `"quick": "haiku-latest"` is the faster choice;
how well it holds a conversation hasn't been compared.

The log has a line for each answer, without words:
`calls: quick {"turn": 3, "word_ms": 540, "sentence_ms": 760, "all_ms": 840, "ahead_ms": 410, "thrown": 1, "thrown_for": {"went_on": 1}, "marks": ["ASK"]}`.
`ahead_ms`: so long before your turn was over she had begun on this answer (left out if she
hadn't). `thrown`: so many answers begun in the pauses before were for nothing, and why:
`went_on` (you said more), `words` (the whole sentence read differently), `voice` (it was
somebody she trusts less than she had thought), `news` (she had learned something meanwhile),
`failed`. `capped`: the eight were used up. In the line `calls: times`, `begun_ms` is how long
after the end of your voice she began on the answer you got.
In the chat her rows carry `by: quick`.

It costs more: every turn is answered twice.

## Shared with the browser

The console's conversation mode and a call are the same conversation, so what
decides it exists once:

| Shared | Where |
|---|---|
| Whose turn it is, what cuts her off, what is agreement, what goes out | `turn-machine.js` |
| Hearing a voice; splitting a growing answer into sentences | `chat-helpers.js` |
| Speech to text, her voice, clean-up for the ear | `voice.py`, `stream_stt.py`, `vad.py`, `speakable.py` |
| Her answer as the text of the turn, passed on as it is written; ending a turn; what she is told about it | the daemon's `call_answer.py` and `calls.py`, `bridge.sock`, `wake.sock` |

Separate, because the two really differ: a phone's sound goes through a socket and
Python has to play it, the browser plays by itself and gets the words as a draft on
its live stream (`calls/live.py`). The phone waits 0.8 seconds after a finished
sentence, the browser 2.5. The phone greets, fills silence and hangs up. On an iPhone
the browser can't make her voice quieter while it is unclear whether you are
interrupting (with `"interrupt": "voice"` it can: she pauses). A list or table is rewritten for the ear by a model in the browser;
on the phone that would take too long.

In the browser all of this needs calls to be switched on (the two sockets), not a
call. Without them she still answers all you said at once, but her answer is spoken
only when it is complete, and an old turn runs to its end unheard. A console that
reaches her with `podman exec` can't end a turn either; her answers stream there, and
the running turn takes in what you add at its next step.

## Licence

signal-call-tunnel and Signal's RingRTC, which it is built from, are
**AGPL-3.0-only**. Alice is MIT. So Alice neither contains nor ships them: the
repository has a build recipe and two patches (`sandbox/call-tunnel/`, themselves
AGPL), and each owner builds the program on their own machine. It runs as a
separate process that signal-cli starts and that talks over sockets, so Alice's
own code stays MIT. Don't put the finished program in an image or a download
without offering its complete source too. If other people use your copy and you
have changed it further, they are entitled to your changes.

## Tests

`tests/test_alice_console_calls.py` (whole calls against stand-ins for Signal, in
real time, and who is speaking), `tests/test_calls_quick.py` (the quick one and Alice behind it), `tests/test_signal_calls.py` (the daemon's rules, starting
signal-cli), `tests/test_calls_private.py` and `tests/test_signal_calls_private.py` (private mode), `tests/test_call_minutes.py` (the minutes), `tests/test_calls_last_words.py` and `tests/test_call_over.py` (hanging up),
`sandbox/call-tunnel/pair_test.py` (two real tunnels calling each
other on one machine) and `path_test.py` there (which addresses leave, and which
way the sound goes).
