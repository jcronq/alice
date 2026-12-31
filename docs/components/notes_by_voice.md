# A note left in the phone app

Hold the circle, speak, let go. The app (jcronq/alice-ios, `Memo`, `Memos`) keeps the recording on the phone until it has arrived here, so it can come
hours later. Nobody waits for an answer.

It comes the way a push-to-talk message does; the app needs nothing new from the console:

1. `POST /api/voice/transcribe`, mode `ptt`, once for each piece of 75 to 90 s. Ten minutes at the most, so at most eight pieces.
2. `POST /api/chat` with `input: "voice"`, the pieces' `voice_token`(s), so the voice is recognised as always, `client_id` `memo-<id>-1of1`, and
   `note: true`. The text begins with `Note: `, or `Note (said Tue Dec 30, 14:05): ` when it is more than ten minutes old, or
   `Note (part 1 of 2): ` when it would be too long for one message.

Before the app sends something a second time it looks in `GET /api/chat` whether that `client_id` is there.

What `note: true` changes, when the console and the status site know it:

- "Note: " is taken off, and the row gets `note` (`true`, or what stood in the brackets). The bubble says "note · Jason (voice)". It is off, too, when the
  voices of a recording with several people are looked up, so their names stay.
- Speaking is told that it is a voice note (`CHAT_NOTE_NOTE`) and not that her answer will be read aloud: start on what there is to do, write only
  if there is something to say. `reply_expected` is false: a note she only acts on isn't brought up again.

The two sides can be updated in any order. If only the console knows notes, or neither does, the message reads "Note: …" and is an ordinary voice message.
The console's own page has no circle to hold; there, holding the microphone in the chat is the ordinary voice message.
