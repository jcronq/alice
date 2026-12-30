# What a conversation can do, on every line

There is one conversation, on the server ([why](../designs/conversation-engine.md), [protocol](conversation.md)). The page, the phone
app and a Signal call are *lines* into it. The page and the app still have an engine of their own as well, used by everybody the
server's isn't switched on for. This table says what is the same, taken from the code on 2026-12-30 (app: `jcronq/alice-ios` c6bfa55).

`tests/test_conversation_lines.py` tries every feature on every line through the real engine. A line that lacks one fails there, unless
`EXCEPT` names it with a reason; the page and the app must also know every word of the protocol, or `WORDS_EXCEPT` says why not.

**same**: as the engine does it, for every line. **different**: it is there, in another way. **missing**: it isn't.

| | Page, own engine | **Page, server's** | App, own engine | **App, server's** | **Signal call** |
|---|---|---|---|---|---|
| greeting | missing | same | different: "I'm here. What's up?", only after a bare "Hey Alice" | same | same |
| interrupting | different: his words stop her | same | different: a copy of the page's rules in Swift | same | same |
| listening sounds | same sounds and rules, run in the page | same | missing | same | same |
| still looking | different: after 8 quiet seconds, then 20, 40, every 60 | same: after 3.5 and 9 s, then 20, 40, 60, 60 | missing (PR 4 there adds the page's) | same | same |
| his words as he speaks | same | same | same | missing: when he has finished | – |
| her words as she speaks them | same | same | different: evenly, not with the voice | different: evenly | – |
| Clearing the screen afterwards | – (it is the chat) | – | when the next one begins | when the next one begins | – |
| states | different: also "take your time" in his pauses | same | same, without "waiting" | same | – |
| a tap quiets her | same | same | different: it ends the conversation | same | – |
| mute | same | same | missing | missing | the phone's own |
| playing files | missing | same, mixed into her voice | missing | same, mixed into her voice | same, telephone quality |
| his sound is kept | different: by clip | same | different: by clip | same | same |
| her sound is kept | different: the sentence as made, and how much was played | same: the samples that went out | different: not how much was played | same | same |
| private or careful | missing: like his own chat, whoever is in the room | same | missing | same | same |
| Fireside and table mode | same page, another engine | missing: runs beside it, on the page's own | missing | missing | missing |
| waiting for her name | missing | same | missing | same | missing: ends after 5 quiet minutes |
| a broken line is held | different: his sentence goes another way, by HTTP | same: 20 s, then anew without a greeting | different: said again on the new line | same | Signal's own |
| A quick answer while Alice thinks | missing | same | missing | same | same |
| Ending: quiet | after `conversation_quiet_min` (8 h) | **never** | never | never | after 5 minutes |
| Ending: page hidden, he types | ends | ends | goes on | goes on | – |
| Ending: she says goodbye | missing | same | different: his goodbye ends it | same | same |
| Undo after End | same | same | missing | missing | – |

## Where it is

| | Page, own engine (`alice-chat.js`) | App, own engine (`AliceCore/`) | Engine (`backend/`), for the three others |
|---|---|---|---|
| greeting | – | `Phrases.swift` `here`, `Talk.swift` `helloMs` | `calls/session.py` `_first_words`, `calls/phrases.py` `HELLOS` |
| interrupting | `turn-machine.js`; `_stopSpeaking`, `_duckSpeech` | `TurnMachine.swift`, `Talk.swift` `obey` | `turn-machine.js` in `calls/turn_driver.mjs`; `calls/ear.py`; `_hush` |
| listening sounds | `_convSounds`, `listening-sounds.js` | – | the same file, in `turn_driver.mjs`; `Conversation._listening_sounds` |
| still looking | `_convLooking`, `_convStill`; `chat-helpers.js` `STILL_MS` | – | `calls/session.py` `FILL_AFTER_S`, `_mind`; `phrases.py` `FILLERS` |
| his words as he speaks | `_convBubble` | `Talk.said` | `conversation/talk.py` `_they_say`; page: `conversation-line.js` `onHeard` |
| her words as she speaks them | `as-said.js`, `_asSaid` | `Reveal.swift`, `App/Words.swift` | `calls/answer.py` `words`, `ClientAudio.show`; page: `HerWords`, `_lineSays` ([more](words_as_spoken.md)) |
| mute | `_convSetMuted` | – | `conversation/door.py` `mute`, `ClientAudio.feed` |
| playing files | – | – | `backend/playing/`; `ClientAudio.file_play` |
| his and her sound | `voice.py` `transcribe_file`, `_keep_hers` | the same two | `calls/keep.py` `Keep`. All of them ask `kept_audio.may` |
| private or careful | – | – | `calls/private.py`; `go_private`, `careful` |
| Fireside, table mode | `_firesideStart`, `_tableStart` | – | – |
| waiting for her name | – | – | `conversation/waiting.py` |
| a broken line | `_convStreamLost`, `_convStreamFallback` | `App/Console.swift` `Ears` | `conversation/sound.py` `RESUME_S`; clients: `EngineLine._broken`, `Thin.broken` |
| End, Undo | `_convEnd`, `_convEnded` | `Talk.end` | `door.py` `bye`; Undo is the page's: it waits 4 s with `interrupted` and only then says `bye` |

## Open, because somebody has to decide

- **Fireside and table mode** belong to a page with several people around it, and neither may be kept. The engine would need another *manner*
  (she listens, a small model decides whether she speaks), not only a client. Until then the page's own capture stays for them.
- **Quiet**: the page's own engine ends after `conversation_quiet_min`, the server's never, as the app. The setting does nothing for whoever
  has the server's on. Either it goes, or the engine follows it for every line.
- **A hidden page** ends the conversation, by either engine. The app goes on.
- **Typing** ends it on the page, not in the app. The engine could take what is typed into the conversation.

## Switching it on for one person, and back

In the console's `voice.json`, beside what is there: `"conversation": {"for": ["<console person>"]}`. They must be in
`speaking.calls.allow`, with calls on ([more](conversation.md)). No restart. A page that is open asks when it loads, when he comes back to it
and after each conversation, so reload it once; the app has a switch of its own on its Tests page.

Back: an empty `for`. It counts from the next conversation at once, also for an open page: the server refuses, and the page's own engine takes over
in the same tap.
