# Books, music and sounds in a conversation

While somebody talks with Alice by voice, on the page, in an app or on a call, she can play them any audio file: an audiobook,
music, a recording, or short sounds one after the other. Why it is built this way: [the design](../designs/conversation-engine.md).

## What it does

- **Somebody speaks, to her or to anybody else: it stops**, with their first word, about half a second after they begin. It never just gets quieter for him.
  A cough, a sneeze, a door or a dog doesn't stop it, nor "yeah" or "okay" alone, which a cough is often taken for (as an answer to a question she
  has just asked they count). Nor does its own sound, coming back from a loudspeaker (`Echo` in `calls/delay.py`). A voice that goes on for a second stops it
  without a word.
- **If it stopped and nothing was said after all, it goes on by itself** two seconds later, from a second and a half before.
- **Once something was said, it goes on only when they say so**, where it stopped. Not after a pause, not when her answer is over, not when a phone call that took
  the sound has ended, not when a broken line is back. A television whose words can be made out counts as somebody: she can't tell it from a guest.
- Measured on 2026-12-30, with recorded noises, computer voices and a simulated phone, the same scenes before (any voice for 0.1 s stopped it) and after:

  | | before | now |
  |---|---|---|
  | a loud noise near the phone stops the book | 132 of 320, all for good | 22 of 320, 13 of them for good |
  | …makes her quieter, silent, or cuts her off | 145 of 320 | 24 of 320 |
  | somebody near the phone stops the book | 105 of 108, after 0.20 s | 105 of 108, after 0.56 s |
  | somebody 2 m away, quietly | 15 of 108 | 15 of 108 |
  | its echo, 12 dB below it | 10 of 12 | 2 of 12 |
  | a television, quiet / louder | 1 of 6 / 4 of 6 | 0 of 6 / 4 of 6 |

  What is left are noises in which the recogniser hears words: mostly sneezes and dogs.
- **The log says what stopped it**: `playing: stopped {"by": "words", "level_db": -31, "voice_ms": 420, "after_s": 95.2}`. `by` is `words`, `voice` (a second of it, no word
  known), `her` (she speaks) or `asked`. A sound that was taken for a voice and didn't stop it: `goes on over a sound`. Never a word of what was said.
- **"Go on", "pause", "go back thirty seconds", "skip ahead a minute", "next chapter", "start the chapter over"** work at once, by rules and without a model
  (`playing/words.py`, English). Up to 15 minutes after it stopped "go on" is enough; later, in another conversation, or while she is answering, it takes
  "go on with the book"; "No, I didn't say anything, keep playing" and "Why did you stop? Go on" count as well. But within half a minute after it stopped, "go on" is enough whatever she is saying. A voice she knows as somebody else's doesn't count. While she waits for her name: "Alice, go on". Everything else, in any words, goes through Alice and her tool `conversation_audio`.
- **The place** is kept per person, on the server, every five seconds. The next conversation, on whatever device, has the last book ready, silent.
- **"Pause" gets "Paused." from her**, made beforehand and said as soon as the word is over, not when the turn is. "Go on" gets no word: the book is the answer.
  Nothing is said when it stops because somebody talks. One short word that sounds like "pause", "stop", "play" or "go on" ("puzzle") is taken for it while something plays and for 15 s after.
- **When she speaks** meanwhile, it stops for that long and goes on half a second later, where it was, because it was she who interrupted. If they say anything
  meanwhile, it stays paused.
- **What can wait doesn't interrupt a book.** What the slower part wants to say (`<say>`) is kept until they speak or pause it. After a minute and a half, or
  more than two turns of theirs, it only goes into the chat. `<say now>` doesn't wait.
- **She knows a book only as far as they have come.** While it plays, it is written down on this machine, ten seconds at a time, and that is what she can look into
  (`text`). What wasn't played isn't there. She is also told never to give away what she knows of a book from elsewhere; that part is an instruction, not a lock.
  After a jump ahead a place counts as reached once half a minute was heard there.
- **Short sounds** (up to 15 s, from a `sounds` folder): one, or up to 12 in a row with a set pause. As they are: no levelling, no fades. She is silent
  over them and until 0.3 s after. A sound that has begun is played to its end; what they say then is an answer and comes to her with the names of the sounds. "Again" repeats
  the last one, or the last row. A book keeps its place meanwhile.
- **Every sound is announced** (`announce`): she says it first, and 0.35 s later the sound begins, the two in one go.
- **"Go" or "next" without a wait.** Rows of sounds can stand ready (`next_up`, or the action `prepare`), decoded and with their announcements made. Then "go", "next",
  "play it" and the like start the next one by rules, for ten minutes after the last one. "Keep. Next." does that too, and what they said about the last one goes
  to the slower part. Nothing of it plays before they say so. If she has just told them to say "go" and "no" was understood, she asks: "Go, or no?"

## Pages of the console

"Call me and read it to me", or in the middle of a conversation "read me the page about the rings". Every text page with a
[Read aloud](read_aloud.md) button can be played like a book, in the same voice and from the same sounds: published pages, review pages, their PDF and text files,
"What Alice knows about you" and Model notes. `kind` is `pages`.

- **Found by title.** `find` lists them, `play` takes words of the title or an id (`pages/review/new-map`). Books and the like come first if no `kind` is given. The documents
  of review pages are looked through too, if no page fits (at most 24 review pages, the ones that wait for an answer first).
- **Only what they may open.** Each page is fetched for a session of whoever is on the line, at that moment, by the console's own rule for `/api/read`. A household account gets none.
  "What Alice knows about you" is read only on a [private call](signal_calls.md#private-calls).
- **It stops when somebody speaks.** "Go on", "pause" and "go back a minute" are as with a book; back and ahead land at the beginning of a sentence.
- **By heading:** "go to the decisions", "next section", "previous section", "start this section over", "back to the beginning". By rules, at once, if
  exactly one heading fits; otherwise it goes to Alice, who has `seek` with `chapter`.
- **What did they mean by that?** `text` gives the sentences they heard last, in the order in which they heard them, each under its heading, the last one where it stopped (two minutes of them,
  or `minutes`; `what` looks for words among them). So "make that one shorter" finds its sentence. She is told so with every message during a page.
- **One place, shared with the page's button,** in both directions. It is kept as the sentence and its heading. If the page has changed since, the changed page is read: from the same
  sentence, or if that is gone from the beginning of its section, else from the beginning. A page that changes while it is being read is read to its end as it was; `play` takes the new one.
- **She calls to read it:** `call_person` with `read_page`. The page is looked for and its beginning made before the phone rings, and nobody is rung for a page that isn't there. When they have picked up and
  she has said why she calls, it stands ready, and "go", "yes", "go ahead" or "read it to me" starts it by rule. It doesn't start by itself: it may be a mailbox, or somebody else.
- **When it starts.** A place that isn't made yet, such as a heading far down, is made before everything else, so nobody waits for what comes before it.
  Measured on 2026-12-30 with the real voice on 4 threads, from the wish to the first sound: 0.0 s for a page made while the phone rang, 0.9 to 1.0 s for one nobody has
  heard yet, 1.5 s if the voice's process has to start first, 1.3 to 1.8 s to a heading that isn't made yet.
- A page made by hand (`read-aloud.mp3`) is played as that. It has a place in seconds, no headings, and `text` has nothing.
- A client that plays files itself gets a page mixed into Alice's sound all the same: there is no file yet while it is being made.

This replaces the makeshift way, sound files of pages in `~/alice-audio/readings` on the console's host, which had to be made by hand and knew neither changes nor headings. Once this is live, the
folder can be deleted, and taken out of `calls.audio` if it is named there.

## One order

Everything they hear stands in one queue, speech and sounds, in the order in which it was asked for (`Call.in_turn`, and before that the big one's own queue in
`calls/duo.py`). A sound is an entry like a sentence (`Speech.run`). What is said after a sound is heard after it.

The tool returns when the sound was heard, or the book has begun. After 20 s it returns anyway and says that it still waits. If they spoke first, it says that nothing, or how much, was heard.
Until then she must not talk about it as if they had.

What was promised counts as done when the turn has played, paused or resumed something. The quick one can't start anything and never says that something comes or plays: such a
sentence is replaced by "One moment." (`quick.check`).

How long they waited is in the console's log, without names: `playing: times {"by": "rule" | "her" | "file", "word_ms": …}`, from their last word to the sound.
Measured on 2026-12-29 with 24 sounds that each took a turn of hers: 8.0 s (median), of which 2.6 s until the quick one answered, 1.0 s until the
turn began, 3.6 s until the tool was called, less than 0.1 s for the tool. On the simulated line, with the measured time for her turn: 4.9 s, and 1.4 s for one that stands ready (0.8 s until the
announcement begins).

## Switching it on

Conversations or calls have to be on for that person. Then (at least one folder has to be named, also if it is only for pages), in `alice.config.json`, with folders as the *console's* machine sees them:

```json
"calls": {"audio": {"for": ["<principal id>"], "books": ["/media/audiobooks"], "music": ["/media/music"], "sounds": ["/media/sounds"]}}
```

The console takes that over within seconds, for the next conversation. Alice's daemon needs a reload to get the tool. It needs `av`, which
the console's `requirements.txt` has. The console only reads the folders. Its own notes are in `audio/` beside `voice.json`: `places-*.json` and `words/`.

**Nothing outside the folders can be played.** What is asked for is never used as a path; it only chooses among the files found there. Hidden files and links that lead out are left out, and a playlist
that calls itself an MP3 is refused. A folder of files is one item (a book in chapters, an album); files beside folders with sound of their own are single ones.

## How it gets there

| | |
|---|---|
| `backend/playing/` | library, decoder, places, words, player; `pages.py`: pages of the console |
| `backend/reading/reader.py` | a page's sentences, headings and place, for the button and for a conversation |
| `calls/audio.py` | mixes it into her sound: on calls, and for a client that says nothing of files |
| `conversation/sound.py` | for a client with `"player": true` in its hello: it gets [an address](conversation.md#files-books-music) and plays the file itself |
| `alice_speaking/tools/conversation_audio.py` | her tool |

Mixed in, it is mono at 24 kHz (a call: what Signal leaves of it). Fine for a book; for music a client should play the file itself. A device that can't cancel its echo gets no books or music, because nobody could be heard over them.

Tests: `tests/test_conversation_audio.py`, `tests/test_conversation_audio_tool.py`; pages: `tests/test_read_page_on_call.py`, and with the
real voice, for the times: `apps/alice-console/scripts/time_page_on_call.py`. What stops a book, with recorded noises: `apps/alice-console/scripts/interrupt_eval.py`.
