# Books, music and sounds in a conversation

While somebody talks with Alice by voice, on the page, in an app or on a call, she can play them any audio file: an audiobook,
music, a recording, or short sounds one after the other. Why it is built this way: [the design](../designs/conversation-engine.md).

## What it does

- **Somebody speaks, to her or to anybody else: it stops.** About 0.2 s after the voice begins, before there is a word. It never just gets quieter for him.
- **It goes on only when they say so**, where it stopped. Not after a pause, not when her answer is over, not when a phone call that took the sound has ended,
  not when a broken line is back. If a voice was only a television or a cough, it stays paused too.
- **"Go on", "pause", "go back thirty seconds", "skip ahead a minute", "next chapter", "start the chapter over"** work at once, by rules and without a model
  (`playing/words.py`, English). Up to 15 minutes after it stopped "go on" is enough; later, in another conversation, or while she is answering, it takes
  "go on with the book"; but within half a minute after it stopped, "go on" is enough whatever she is saying. A voice she knows as somebody else's doesn't count. While she waits for her name: "Alice, go on". Everything else, in any words, goes through Alice and her tool `conversation_audio`.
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

Conversations or calls have to be on for that person. Then, in `alice.config.json`, with folders as the *console's* machine sees them:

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
| `backend/playing/` | library, decoder, places, words, player |
| `calls/audio.py` | mixes it into her sound: on calls, and for a client that says nothing of files |
| `conversation/sound.py` | for a client with `"player": true` in its hello: it gets [an address](conversation.md#files-books-music) and plays the file itself |
| `alice_speaking/tools/conversation_audio.py` | her tool |

Mixed in, it is mono at 24 kHz (a call: what Signal leaves of it). Fine for a book; for music a client should play the file itself. A device that can't cancel its echo gets no books or music, because nobody could be heard over them.

Tests: `tests/test_conversation_audio.py`, `tests/test_conversation_audio_tool.py`.
