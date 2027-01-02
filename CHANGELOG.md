# What's new in Alice

Written for the people who run Alice. Each release says what is new, what
changes for you, and what you have to do. `alice-update` shows you the parts
you don't have yet before it changes anything.

Version numbers: the last number goes up for fixes, the middle one for new
features, and the first one when an update needs real work from you.

## 0.46.0 - not released yet

- **Connect with a friend's Alice.** The two can send each other messages, for example to ask whether Saturday suits; no files, no sign-in, no
  way into your home network. You switch it on in the app under Config, Another Alice; it is off until then. One of you makes an
  invitation, the other enters the code, and you compare a number on the phone. Either side can pause or end it at any time. One of the two
  homes needs a forwarded port. `docs/user/another-alice.md` has the steps.

## 0.45.0 - 2027-01-02

### What's new

- **Pages: texts you and Alice write together.** A plan, a list, a draft: she writes in it and so do you, on the phone or the
  computer. Tap a paragraph to change it or to comment on it; she answers under your comment, and you can go back and forth there.
  What she changed is marked word by word until you have seen it. Words you wrote yourself she doesn't change, she suggests.
  If notifications are on, you get one when she answers, and a tap opens the page at the answer.
  Every version is kept and can be brought back. What you write without a connection is kept on the device and sent later.
  It is on; `"pages": false` under `speaking` in `config/alice.config.json` switches it off. See `docs/user/optional-features.md`.

### What changes for you

- **Pages** is a place of its own in the app, beside Chat, Tasks and Activity. Pages Alice wrote for you before are in it.

### What you have to do

Nothing. If you have set `ALICE_APP_PARTS` yourself, add `pages` to it.

## 0.44.1 - 2027-01-01

### What's new

- **Alice can run on an AI model of your own, without an account.** If you have Ollama, llama.cpp, LM Studio or vLLM on a
  computer at home, a new install asks for it before anything about accounts: "Do you have a model running that she should
  use?" Say yes, type its address and choose the model. The installer sends it a short message, shows the answer and says
  what is wrong if there is none. What you write to Alice then isn't sent to Anthropic or OpenAI. The model has to be one
  that can use tools, with a context window of 49,152 tokens or more, better 65,536, and in practice it needs a graphics
  card. Expect less than with an account: it makes more mistakes and takes longer. The steps are in
  `docs/user/local-model.md`.
- **Or both.** Add an account as well, and Alice talks with that, while your own model does the small jobs, and her thinking if
  you switch it on.
- **She takes as much care as a task needs.** Something small and easy to undo she does at once, with one look whether it
  worked. What people will use she tries the way they will. What is large or hard to undo she also has checked by a second
  instance of herself. She says "done" when she has seen it work, and otherwise what she hasn't checked. For longer work
  you can name the level: Spike, Prototype, Solid or Autonomous. If you don't, she picks one and says which.

### Fixed

- **On ChatGPT or a model of your own, an answer no longer gets lost in the app or comes twice.** Alice sometimes used a tool
  that didn't reach the app, and you saw no answer, or she sent the same message again because she was told it hadn't gone out.
- **The app says when the model can't be reached** or your ChatGPT allowance is used up. Before, the question just stayed
  unanswered there.
- **Text you select in the chat stays selected** while Alice goes on writing, and when her finished answer takes the place of the
  one being written.
- **A tap on a picture in a task opens the picture.** It used to take you to the chat. Pictures that didn't show in tasks
  do now, and none is wider than its card.
- **For people who use a screen reader:** closing a menu no longer makes other things on the page count as closed.

### What changes for you

- Nothing of yours is switched on, off or moved. An install you already have goes on with the account it uses, and isn't
  asked about a model of your own.
- `alice-litellm`, the container that passes requests on to other models, is made anew once. What it has kept stays.

### What you have to do

Nothing. If you want a model of your own on an install you already have, `docs/user/local-model.md` says what to
write where, under "Another model later".

## 0.44.0 - 2026-12-30

### The app

- **Alice has an app.** Chat, tasks, what she is doing, and settings, in the browser of your phone or computer. New
  installs have it at once: the installer prints an address and a one-time code. If you are updating, add it with
  `alice-app on`; Alice restarts once. It answers on your home network only, and nothing in it opens without a
  sign-in. `docs/user/first-ten-minutes.md` has the steps, also for reaching it from anywhere.
- **Talking to her** is a switch in the app, under Config, Talking. It says how big the download is and whether your
  computer is fast enough.
- **One line installs everything** on Ubuntu and Debian, Docker included. Tried on Ubuntu 26.04 and 24.04.
- **The chat says when your sign-in for the AI model isn't accepted**, and where to put a new one. Before, it showed
  "working" and never answered.
- **On new installs the ports without a sign-in** (7777, 8080, 8095, 4000) answer on the computer itself only. For an
  older install, put `ALICE_PORTS=local` in `alice.env`; see `docs/user/optional-features.md`. Until you do,
  anybody on your network can use them.
- **Without a sign-in for the AI model she waits** instead of starting over and over, the app says so, and she goes on by
  herself once she has one. An installer that was broken off there goes on where it was when you start it again.

### Background work and your subscription

- **Thinking is off in a new install, and yours to switch on.** It uses the subscription also when nobody is talking
  to Alice, about 230 times a day. Memory, which files her notes, stays on: it uses no AI model.
- **Two switches**, for thinking and for memory: in the app under Config, Background, or with `alice-parts`.
  Each says what it does, what it costs and how it is. They take effect within a minute, without a restart.
- **Memory no longer uses up your subscription by the back door.** It woke Alice for a report about its tidying, up to 48 times
  a day, and for every note of a kind it didn't know. Each time was as dear as an answer to you. On a simulated day with
  100 notes that was 78 times; now it is 4.
- **Notes of every kind are found again.** About a third of what Alice noted down, decisions for example, was put aside
  instead of filed, and her lookup didn't find it. Notes that waited keep their date when they are filed later.
- **Switched off is no longer reported as broken**: not by the alarm about unfiled notes, nor by the nightly check.

### Safer

- **Films, series and books for people who only talk with her.** With the lock for direct messages on, somebody you name can still look up and
  add a film or a series, and have a book sent to their own reading device: three a day, nothing else, and you get one line in the evening.
  Off until you write `speaking.media` and name them under `speaking.other_people.allow`. See `docs/components/media_wishes.md`.
- **A personal note is shown only to whoever told it.** Alice's lookups now ask who will read the answer. You and the people in `private_principals` share the
  notes that concern the house; what one of you told her for themselves alone is used only for them. Old notes, which don't say whose they are, are
  found as before. Who counts as what: `people_rings` in the settings. The index of the notes is built again on the first start, which takes
  some seconds. See `docs/components/note_owner.md`.
- **The status page** gives nothing to who doesn't have its key, also on the home network. Opened with the link
  Alice sent you it works as before. A program of yours that reads anything from it (pages, lists, pictures) has to
  send the key, as `?k=` or in the header `X-Status-Key`; only `/api/health` is open.
  Create its container again instead of only restarting it, or Docker will call it unhealthy (it works all the
  same): the command is under "Operations" in `docs/designs/status-site.md`.
- **Signed out means signed out.** A chat or a voice conversation that is still open somewhere ends within seconds
  when you sign out everywhere else or remove that person. Before, it went on until it was closed.
- **Sign out** ends the session on the server too, so a copy of its cookie is worth nothing. Your other devices stay
  signed in.
- **Recordings from the microphone button** are kept in a folder of whoever is signed in. Under Profile & sign-in
  everybody can listen to and delete their own, and nobody else's. Older ones stay where they are, in yours:
  `apps/alice-console/scripts/count_foreign_clips.py` counts how many of them came from somebody else's sign-in.
- **An ask for somebody else** (`waiting-ask "…" --for katie`) is on that person's list and yours. The mark got lost.
- **Prepared, and off:** a lock for direct messages. With it on, everybody but you and the people in `private_principals`
  can only talk with Alice: no commands, files, notes, jobs, house or messages to others. See `docs/components/other_people.md`.

### What's new

- **In a conversation her words appear as she says them,** like a live transcript, not before. If you interrupt her, they stop where her voice stopped; when the
  conversation is over, the chat has all of the answer, as always. If the sound fails, the text comes all the same. In the phone app too, with its next
  install, and there the conversation screen is empty again afterwards. See `docs/components/words_as_spoken.md`.
- **A restart no longer swallows background work.** Jobs that were running when Alice restarts were put down as finished, and she didn't know. Now they
  count as cut off, and right after the restart she is told which ones, with what they had to do, so that she can take them up again.
- **Her memory gets through its work again.** On a big collection of notes, tidying took longer than a run may and was broken off each time. A run now takes
  seconds. She merges two notes only if their text is the same as well, not for a like title, and never notes that different people may see. An addition she
  notes for a certain page (`Target: page. text`) lands on it. If her memory is on and doesn't get through for two hours, she tells you. Each step of the
  tidying has a switch or a limit of its own: `docs/components/memory_worker.md`.
- **A second folder for her pages about herself.** Alice also writes about how her own memory works, and on a big collection of notes those pages get in
  the way when she looks something up for you. If you make a folder `cortex-memory-research` beside `cortex-memory`, she writes them there from
  then on, and finds them only when she looks for them or nothing else fits. Without the folder nothing changes. See
  `docs/components/memory_worker.md`.
- **Meals, workouts, weights and reminders you tell Alice are kept with what you said.** In `memory/events.jsonl` they often had nothing but
  `note_type: fleeting`; the text stood only in the daily. Now an event has the text, the fields you gave (calories, minutes, pounds), whose it is, and the
  time it happened. Older events stay as they are: `scripts/count_empty_events.py` counts them and says how many the dailies could fill again.
- **Talking to Alice counts like writing to her.** From a call, a private one too, from a conversation in the console and from one in an app she
  notes, logs meals and workouts, sets reminders and makes tasks as from a text message. Such a note is for you only unless she says how far out it may go. Other
  people still see nothing of a private call, and a Fireside talk still leaves nothing. See `docs/components/signal_calls.md`.
- **Longer texts stand on their review page, and can be listened to.** A file called `page.txt` (Markdown) is shown
  on the page itself. A sound made by hand, `read-aloud.mp3` beside it, is what its Read aloud button plays.
- **Read aloud, on any page of the console.** Published pages, review pages with their text and PDF files, what Alice knows about
  you, and Model notes. She reads in the voice you chose. It starts at the tap, goes back 15 seconds, goes faster, and keeps your
  place on every device. For PDFs the console's host needs `poppler-utils`. See `docs/components/read_aloud.md`.
- **"Call me and read it to me."** Any page with a Read aloud button can be read to you on a call or in a voice conversation. It stops when you
  speak and goes on when you say "go on"; "go to the decisions" jumps to that heading. When you remark on something, Alice sees which sentence you
  had just heard. The place is the same as the button's. It works wherever books and music in a conversation are switched on (below).
  See `docs/components/conversation_audio.md`.
- **A safe way to give Alice a key or password, if you run the web console yourself.** The app of an install doesn't have
  this page yet. In the console, under your picture → Secrets. It goes
  straight into a locked file on your server. It doesn't go through a chat, a log or a model, and Alice is only told
  the name. She uses it with `alice-secret`, which keeps the value out of what a command prints. The files are
  in `~/.alice-secrets`; how her container gets to see that folder: `docs/components/secrets.md`.
- **One entry for each service.** The Secrets page lists GitHub and the other services by name, says what each key
  is for and where to get it, and tests a new one before it is saved. Every key has a colour: safe, consider
  swapping, change now, or not checked yet. Alice sets it when she notices something, and tells you once when a
  key has to be changed.
- **A password sent by mistake is cut out.** If somebody writes Alice a password, key or token on Signal or in the
  chat, it is removed before it reaches her, her notes or a log, and she says so. It
  can't catch everything, so don't send her any. To switch it off: `docs/components/secrets.md`.
- **Books, music and sounds in a conversation (off).** While you talk with Alice by voice, she can play an
  audiobook or music from folders you name. It stops when anybody speaks and goes on only when you say "go on",
  and it keeps your place on every device. She knows a book only as far as you have heard it. "Pause" gets a word from
  her at once; when she has something to say, the book stops for it and goes on by itself. Short sounds to compare are
  announced, and "next" plays the next one without a wait. How to switch it on:
  `docs/components/conversation_audio.md`.
- **She answers while she works on something else (off).** When a background job is done, or a thought of hers
  needs doing, she used to deal with it first, and whoever wrote to her meanwhile waited. Now a copy of her can do that
  beside her, and she gets a short record of it. The copy talks to nobody: she herself decides what you hear of it, and
  in a conversation by voice she waits for a pause. Set `session_fork` to `true` under `speaking` in
  `alice.config.json`. How it works, and what it costs: `docs/components/session_fork.md`.
- **On a call, all of her listens from the first second (off).** So far a quick part of her answered, and she herself
  came in only when she had finished what she was doing, sometimes minutes later. Now she can have a session of her own for each conversation,
  which begins when the line opens. Set `own_session` to `true` under `speaking.calls`: `docs/components/talk_session.md`.
- **Private calls: you see all of it, nobody else anything.** In your own login the chat now shows both halves of
  a private call. In the chat log, in messages to Alice and everywhere else stands "(said in private)", now also for
  what you said. You can delete the words of one call or of all, and the sound with them if that is kept (see below).
- **Keep what you say to her, and she to you (off).** The sound of your voice messages, app conversations and your own calls can be
  kept for good in a private folder on your NAS, lossless, with the words, who spoke and when. Everybody has a folder of
  their own there, and only they can list, hear or delete what is in it. Never Fireside, table mode, calls
  with others, or what wasn't meant for her while she waits for her name (`docs/components/kept_audio.md`).
- **Table mode's audio isn't kept any more**, not even for finding out why something was misheard.
- **Whoever answers says hello first.** Begin a conversation with her, by phone or through the conversation engine,
  and she opens it with two to four words, "Hey, what's up?" or "Good morning."; no longer with your name and two sentences. When she
  rings you, she waits for your hello, and asks whether you are there if none comes (`docs/components/conversation.md#who-says-hello`).
- **An Alice who helps in somebody else's house** can change the pages of its Home Assistant, go through setup screens and
  start repairs, when somebody there asks: `tools/household-ha`. Everything is shown first, written down and, except for
  repairs, can be taken back. Passwords stay with the people. Nothing is installed by itself.
- **The web page can use the same conversation as phone calls** (off by default): with `"conversation": {"for": ["<you>"]}` in the console's
  `voice.json`, conversation mode on the page is the one on the server. She says hello, plays files, knows when somebody is in the room, and
  a short break of the network doesn't end it.
- **She says so when a lookup takes long.** In conversation mode by voice you hear a short "Still looking." after
  eight quiet seconds while she uses a tool, and now and then after that. It isn't written in the chat. The phone app needs its own update.
- **Every note says whose it is.** What Alice notes down now carries the person it came from and where she
  heard it: alone, in a group, on a call, by voice, in the game. A meal, a workout or a weight is put down for
  that person, and as "unknown" when she can't tell, no longer as yours. This only records: nobody sees more or less
  than before, and old notes stay as they are. How many have it: `scripts/count_note_owners.py`. More in `docs/components/note_owner.md`.
- **And how far out it may go.** Each note is in a ring: personal, parents, home, family, friends, contributors,
  public. Alice picks it, the inner one if in doubt, and a note may only move inwards unless the person who told it
  asks. Tell her that something is between you two, and it stays personal. For now this too only records. The rings
  are in `src/core/note_rings.yaml`.

### Fixed

- **On ChatGPT or models of your own (through pi) Alice works again after a new build.** The build took the newest version of a
  package that no longer fits her tools, and then every answer failed. It takes the fitting one now. Updating builds anew, so there is nothing to do.
- **A Signal number that was never linked, or a Signal that doesn't answer, no longer keeps Alice from starting.** She goes on without it, says so
  in the app and in her log, and connects by herself when it is there. The installer doesn't ask for a number any more; the steps are in
  `docs/QUICKSTART.md` under "Add Signal".
- **An old computer gets ten minutes for the first start**, not three. If it takes longer still, `alice-up` says which part is missing, that
  nothing is lost and what to type next. Started again, the installer ends with the app and its code, which it left out before.
- **Installing for ChatGPT without its sign-in stops before the long build** and says how to get the sign-in. It used to build everything and
  then fail at the end.
- **A long sentence no longer stops the voice.** After some 15 seconds of talking without a pause the console stood still for 3 to 7 seconds
  while it found out who had spoken. What was said next came late, or never in the phone app. It goes on now meanwhile.
- **A page of the console that is open while you talk with Alice in the phone app stays quiet.** It read her answers out as
  well, and on an iPhone that took the microphone away from the app. What you write or say on the page itself is read out as before.
- **Part of a spoken answer could vanish.** What Alice wrote right before she used a tool, if it was longer than a
  sentence or two, was neither heard nor in the chat. The newest models hand that over only as a summary, in a
  place she didn't look. Now the summary is said, and she is told to use her tools first and answer last.
- The same short answer to two people within half a minute ("Good night") reached only the first of them.
- **Alice's voice says "mm", "mm-hm", "hm", "shh" and "pff" as sounds.** It used to spell them ("em-em"). "5 mm" is
  now "five millimeters", and "hitchhiker" has its long i. If she says another word wrong, you can teach her without a
  restart: `apps/alice-console/scripts/say-as.sh aimax1 hitchhiker hitch-hiker`. See `docs/components/say_as.md`.
- **Alice's voice says "live", "read", "close" and some 130 other such words the way they are meant**: "I live here"
  and "it's live", "I read it" and "to read". It got about one in four of them wrong.
- **She stops again when you talk over her.** In conversation mode she often didn't notice an ordinary voice, because of the short
  gaps between syllables, and never did if a sound was already there when she began. A quiet echo of her own still doesn't stop her.
- **One answer to what you say, not two.** In conversation mode a message could be answered a second time after a cough or an "okay",
  or when you went on talking for more than 15 seconds.

### What changes for you

- **Nothing of yours is switched on or off by the update.** If thinking ran without your having said so, that is now
  written down in `config/model.yml`. `alice-update --rollback` puts the file back.
- **No address is built in any more.** If you have a robot arm, a face display, an own model server for checking messages from other
  agents, or a backup of the state database over the network, its address has to be in `alice.env`; the names are in
  `config/alice.env.example`. The list of local models (`sandbox/litellm/config.yaml`) starts empty; a list you changed stays.
- **Signing out of the console ends the alerts on that device.** They went on before, with the beginning of
  every answer, whoever used the browser or phone next. "Sign out every other browser and device" and a new
  password end them everywhere else. If you want them back, turn them on again under Account → Notifications.
- **What was left in the browser stays with the person.** An unsent message, a voice clip or a picture of
  somebody who was signed in before is gone when somebody else signs in there.
- **Some names can't be a person's id in `principals.yaml`:** `jason`, `alice`, `user`, `trace`, `status` and
  `reactions`, except for the main owner. They mean something else in the chat; `jason` opened the owner's.
  If somebody has one of them, only the owner can sign in until you give them another.

### What you have to do

Nothing for most. These concern you only if you have such a thing:

- You want the app on an older install: `alice-app on`.
- Thinking uses more of your subscription than you like: `alice-parts thinking off`.
- A program of yours reads the status page: give it the key (see "Safer" above).
- You start the web console yourself, without its systemd unit, and want to see private calls: set
  `ALICE_CONSOLE_PRIVATE_DIR` to a folder outside Alice's mind. `scripts/deploy.sh` does it by itself.
- You follow `master` instead of releases: write `enabled: true` below `thinking:` in `config/model.yml`, or run
  `alice-parts thinking on`, if you want to keep it.

## 0.43.0 - 2026-12-30

Everything since 0.42.0, which came out in May 2026.

### Security fix

If Alice runs on ChatGPT or another model through pi, and is in a Signal group
chat, **update soon**. Her permission check did not run there, so anyone in the
group could get her to run commands on your computer. Until you have updated,
take her out of group chats. Alice on Claude was not affected.

### What's new

- **A second look before she writes in a group.** Alice knows things from private chats. A small
  model now reads every message to a group before it goes out and stops it if it gives something
  private away. You get a notice on Signal with the text; 👍 it within half an hour to let the
  message go after all. If it is somebody else's secret, you only learn that something was stopped.
  A message about your house or its devices you always get to see, and the notice names the
  person it was meant for.
  Messages to groups take one or two seconds longer. It needs a Claude login or an Anthropic
  API key, also when Alice herself runs on ChatGPT. Without one, everything she writes to a
  group is held back; see "What you have to do". Pictures and files are not looked into
  (`docs/components/outbound_privacy.md`).
- **Phone calls (off).** Call Alice on Signal and talk with her, or ask her to call you. Only
  people you list can get through, and nothing is recorded. She speaks while she is still
  working out the rest of her answer, and calls back if a call doesn't connect. This takes some
  skill with Linux: it needs the web console with voice, the status page, and a program you
  build yourself, and signal-cli calls its part experimental. Calls go through Signal's
  servers, or straight between you and her if you prefer. The steps are in
  `docs/components/signal_calls.md`. The next points about calls count only once that is set up.
- **She knows who is speaking on a call.** If people have enrolled their voices in
  the console, she hears who on the phone said what, and the chat shows it. It works
  well near the phone and less well across a room. She goes by all that a voice has said
  on the call, and speaks of an unknown voice only when she has heard enough of it. Say "learn
  my voice" on a call and she learns how you sound on the phone; delete it under Config →
  Voice. None of it changes what she may say on a call.
- **Small listening sounds, as an experiment.** In the console's conversation mode and on calls she
  can make a small "mm-hm" once in a while, when you tell something long. They are real people's
  sounds in the colour of her voice. Off unless you switch it on for somebody
  (`docs/components/listening_sounds.md`).
- **She stops when you speak.** On a call and in conversation mode your first real word
  stops her, while you are still speaking. "Mhm" doesn't. A setting makes her stop at any
  voice instead, or only after two words (`docs/components/signal_calls.md`).
- **The last thing you say counts, even if you hang up at once.** She does what you asked
  and answers on Signal. Until now a sentence was lost if you hung up right after it.
- **When she calls you, you speak first.** She waits for your "Hello?" and then says why
  she calls. If you say nothing, she begins after two and a half seconds.
- **Quicker answers on a call (experimental, off).** With `"quick": true` under
  `speaking.calls` a quick Claude model answers at once, while Alice listens, looks things up and
  corrects it. It begins on its answer while you pause, before it is clear that you have
  finished. When several people are there and talk among themselves, it stays silent.
  It needs a Claude login on the console's computer, and costs more, because every turn is
  answered twice. See `docs/components/signal_calls.md`.
- **Minutes after a call.** About a minute after a phone call she writes you on Signal what
  was decided, found out and left open, if there was anything. `"minutes": false` under
  `speaking.calls` switches it off.
- **Private calls (off).** On a call Alice says nothing from your notes or messages, because
  others may be listening. For people you list under `"private"` in `speaking.calls`, calls are private from the
  first word instead. Tell her when somebody is there ("somebody's here", or just greet them: "Hi Sam"), and she is
  careful until you say "just us". Another voice alone doesn't end it. See `docs/components/signal_calls.md`.
- **A text conversation for local apps (off).** A program on the same machine can hold a live
  conversation in writing between you and Alice, with answers within about a second, while she
  stands behind them as on a call. Switch it on under `speaking.text_talk`; see
  `docs/components/text_talk.md`.
- **No more apology after "call me".** When you ask on Signal to be called and she rings you, that
  counts as her answer.
- **Safe updates.** `alice-update` shows what changed, asks, backs up, updates,
  and goes back to the old version by itself if the new one is not healthy.
  `alice-update --rollback` undoes the last update.
- **Your own steps before Alice's container is replaced.** If you keep things
  that exist only inside it, a script of yours can save them first and stop the
  replacement when that fails. Another can run afterwards. Nothing changes if
  you don't add them; see `docs/user/updating.md`.
- **Model notes.** A page in the console with every AI model you have tried and
  which one suits which job. Alice's workers fill it in as they test models.
- **She does things instead of handing them back.** Before she asks you to look something up or
  click through a menu, she tries it herself, checks that it worked and then tells you. You are
  asked only for what takes a person: a decision, your hands, a login, money. What is hard to
  undo still needs your yes first.
- **Conversations hold together better.** She picks up where she left off after
  a restart, answers requests that a restart cut off, and you can refine a job
  while she is still working on it. On Signal she no longer leaves a question
  hanging, not even one that arrives while she is finishing something else, and gives a
  thumbs up when there is nothing to add.
- **Switch models without losing the thread.** Move Alice from Claude to a model
  that runs through pi, or back, and she goes on with the real conversation
  instead of a short recap. If the new model holds less, she keeps the newest
  part and is told that older messages were left out. To bring one session over
  by hand: `bin/session-import --help`.
- **On Claude, a restart no longer costs her the conversation.** She looked for
  it in the wrong place and started from the recap every time.
- **She sees emoji reactions on Signal**, in groups and direct chats: who
  reacted, with what, and to which message. Most reactions don't set off a
  reply. Yours do in three cases: 👍 on a question she asked is a yes (for
  anything risky or hard to undo she still wants it in words), 👎 means stop or
  that's wrong, and 🤔 asks her to explain better. Other people's reactions in a
  group never start anything.
- **No more false "can't reach your assistant".** If your Signal messages reach
  her through another household's Alice, a slow answer is no longer reported as
  a lost message. Both sides need this version for the full benefit.
- **She can look things up in her own notes.** When a message leans on something
  from before, or she is about to state a fact about you or your house, she
  searches what she has written down first. It only works where everyone reading
  the reply may see those notes: never in a group, for other people, or for a
  voice she doesn't know. For direct messages, list who may in
  `speaking.cue_runner.private_principals`.
- **Soul pages.** Short texts about who she is and how she is with each person:
  one for everywhere, one for company, and one per person that is used only when
  they are alone with her. She writes them herself, from what she notices, and
  doesn't ask you first; you can read, change or undo them at any time. On for
  new installs. If you are updating, they stay off until you turn them on. They
  stay on your computer and are not in the git backup of her mind; see
  `docs/user/optional-features.md`.
- **She can work for more than one person.** List their names under
  `agent.works_for` in `personae.yml` in her mind and restart her. Until you do,
  she is told that she is always talking with you, even when someone else writes.
- **More ways to reach her.** Signal group chats, Note to Self if she shares
  your own number, Gmail, and a network connection for apps you write yourself.
- **In the console's conversation mode** she answers what you are saying: speak
  again while she thinks or talks, and she stops and gives one answer to all of it.
  "Mhm" and noises don't stop her.
- **A web console with chat and voice, and a status page.** Both are in the
  code, but the installer does not set them up yet, and they take some skill
  with Linux to run. See `docs/user/optional-features.md`. If your console is
  reachable from anywhere, one setting makes the links she sends you open there.
- **What she wants you to look at is under Pages too.** In the console, every review page shows up
  there by itself: the ones waiting for your answer first, the answered ones at the end.
- **A memory worker** that files and tidies her notes separately from her
  thinking, plus better recall when she answers you.
- **More choice of model.** ChatGPT/Codex subscriptions, models on your own
  hardware through the built-in LiteLLM proxy, and names like `opus-latest`
  that follow the newest Claude model.

### What changes for you

- The image is about 2 GB bigger on disk. It now has the tools Alice's workers use to
  test code and look at web pages (pytest, ruff, uv, and Playwright with a
  browser), so they no longer disappear when the container is recreated.
- Alice now runs as one container called `alice`, plus two small helper
  containers, `alice-litellm` and `alice-litellm-db`.
- Writing `@path` to pull a file into the conversation works in your own
  messages only. In anything else she reads, it is plain text.
- Her models are listed in `config/model.yml` in her mind. The update writes
  this file for you, with the models you were already using.
- She no longer assumes which GitHub repositories are yours.
- Smart-home control through the cozylobe add-on is no longer built in for
  everyone. If you had it, `alice-deploy` stops and tells you how to keep it.
- Your copy of the code moves from following every change to following releases.
- She listens to a CozyHem server only if `COZYHEM_EVENTS_URL` in `alice.env` names one. Until
  now she looked for one on the author's network.

### What you have to do

- If Alice runs on ChatGPT or another model through pi and is in a group chat, update before
  you let her back in; see "Security fix".
- Versions before this one have no `alice-update`. `docs/user/updating.md` says how to get it
  for this first update.
- If you have neither a Claude login nor an Anthropic API key and want her to write in groups,
  put `"privacy_check": {"groups": "off"}` under `speaking` in `config/alice.config.json` in
  her mind. Nothing then checks what she writes there.
- If you gave her mind a git remote, her conversations went there word for word, in
  `inner/state/`. New files there no longer go along, but those already in the repository do
  until you take them out. After the update, in the mind's folder:
  `git rm -r -q --cached inner/state && git commit -q -m "Keep state local" && git push`.
  Older versions stay in its history.
- If you use Alice's GitHub features, set `ALICE_FORGE_REPOS` and
  `ALICE_TRUSTED_AUTHORS` in `~/.config/alice/alice.env`.
- Keep Alice on a network you trust. Anyone who can reach ports 7777, 8080 and
  4000 on her machine can read her activity, send Signal messages as her, or
  use your models. A firewall that only lets your own devices in is enough.
- Set your own `LITELLM_MASTER_KEY` (starting with `sk-`) and
  `LITELLM_UI_PASSWORD` in `alice.env`. The built-in ones are public.

## 0.42.0 - 2026-05-15

The first numbered version.
