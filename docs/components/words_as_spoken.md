# Her words appear as she says them

In a conversation Alice's words come onto the screen with her voice, like a live transcript, not before it. The page and the phone app
do the same with the same times.

- **The clock is the sound that is playing** on the device, not when text or sound arrived. A word comes with the frame in which it begins.
- **She is interrupted, or he taps stop:** the words stand still where her voice stopped. When the conversation is over, the chat shows
  all of the answer. What is stored was always all of it.
- **She isn't speaking** (typed chat, muted, a message that isn't read out): the text is there at once, as before.
- **A sound that can't be made, never comes or gets stuck:** its text comes all the same: 4 s after it should have been there, 1.5 s after it got stuck, then at her pace.
- **Links, tables, code, files** come when the words around them are said, a link with its first word, the rest at the end.
- **Written, not spoken:** "$5" stays "$5" while she says "five dollars".
- **Reduced motion:** sentence by sentence. **Screen readers** get each sentence when she begins it, never single words.
- **The conversation is over:** the app's conversation screen is empty again; the chat keeps everything. A broken line isn't an end. The page has no
  conversation screen of its own, only the chat, so nothing is cleared there.
- **The chat open in the app during a conversation** isn't ahead of her either: the app tells the page how far she is (`consoleApp.saying`, `frontend/in_app.js`).

A call and a device without a screen notice nothing of this.

## When is a word said?

`backend/word_times.py`. Two ways, and `by` says which it was:

| `by` | From | How exact |
|---|---|---|
| `voice` | Kokoro's own lengths: it says how many 25 ms frames each phoneme gets (`say_as.Session` has the model file changed for that anyway). The phonemes are put together to words | the model's own plan of the sound, in steps of 25 ms. A word said together with its neighbour ("of the") is divided by letters |
| `length` | the length of the sound, shared out by letters, with pauses at full stops and commas | for another voice, or a model file nobody knows. The same sums were measured for the game: 0.12 s off on average, over 160 recorded lines |

No additional run of the voice: the lengths come out of the one that makes the sound, so the first sound isn't later.

## What a client gets

One number for each word of the **written** text, split at white space: ms from the beginning of the sound.

- `POST /api/voice/speak` `{"text", "shown"}`: `shown` is what stands on the screen for it (default: `text`). The answer has `X-Voice-Words: 0,180,420` and `X-Voice-Words-By`.
- `POST /api/voice/speakable`: each line has `to`, up to where in the text that sentence goes.
- The engine's socket ([protocol](conversation.md#server--client)): a `words` frame before the sound it belongs to.

If the count isn't the number of words, or there is none (an older console), all of the piece comes with its first sound.

## Where

| | |
|---|---|
| `web_components/alice_chat/src/as-said.js` | the page: what can be seen at which moment |
| `HerVoice.mark`, `HerWords` in `conversation-line.js` | the page on the server's engine: how much of a piece was really played, and the `words` frames put on it |
| `_lineSays`, `_lineHolds` in `alice-chat.js` | …and where they stand: in a message that is there already, or in one of their own until it is stored. A message she might still say is held back until 4 s after she was last heard |
| `AliceCore/AsSaid.swift` in jcronq/alice-ios | the same for the app. **A change to one belongs into the other** |
| `backend/word_times.py`, `calls/answer.py` | the times; which part of the answer goes with which sound |
| `scripts/verify_words_as_spoken.py` | a browser with sound that is really played: the offset between each word and its tone, being stopped, failing, stuck |
| `scripts/verify_words_on_line.py` | the same on the server's engine, and more: he talks over her, she goes on after all, the line breaks, End and Undo |

Measured there on 2026-12-30 (Chromium, 31 words, one tone each): a word comes at most 28 ms before or after its tone, as a phone-sized page and as a large one.
On the server's engine: 18 ms, both sizes.
How exact Kokoro's lengths are against its own sound wasn't measured, and neither was a phone: with AirPods the app takes off what iOS says about the way to the ear.
