# Read aloud, on any page

Every page of the console that holds text has a **Read aloud** button: published pages, review pages, PDF and text files of a review page,
"What Alice knows about you" and Model notes. It reads in the voice chosen under Config → Voice. No model is involved.

## What it does

- **It starts at the tap.** When a page is opened, its first two sentences are made. The rest is made at the tap, sentence by sentence, about four times
  as fast as it is heard. The next time it is there at once.
- **Pause, Go on reading, back 15 s, speed 1 / 1.25 / 1.5, a line to go anywhere.** One can't go further than it is made yet.
- **The place** is kept per person and page, on the server. If the page has changed meanwhile, it goes on at the same sentence; if that sentence is gone, at the beginning of its section; if
  that is gone too, at the beginning.
- **On a call and in a conversation** Alice can play the same pages: "read it to me", "go to the decisions". The place is the same one. See
  [conversation_audio.md](conversation_audio.md#pages-of-the-console).
- **One sound at a time** in the whole console: a clip on the page or Alice's voice in the chat stops it, and the other way round. Leaving the page stops it.
- **In conversation mode** it stops when somebody speaks and goes on only at a tap. When it is Alice who speaks, it goes on half a second after her.
- **A sound made by hand** wins: if a review item has a file `read-aloud.mp3`, the button plays that.

## What is said

`backend/reading/text.py`, rules only. A row of a table becomes sentences with the column's name (with two columns: "Home: all of us"); at most 40 rows
of a table. Headings get a pause before and after. Addresses, commands and code are named, not read; of a path the file's name is said. `- [x]` is "Done".
A page longer than 150,000 characters is cut, and says so. For PDFs the host needs `pdftotext` (poppler-utils). If a PDF's text doesn't come out cleanly (a scan, a form), there is no button.

## No button, and why

Tasks, Activity and the settings are lists one acts on. The threads of tasks have no page in the console; they are messages in the chat, which have their own Read aloud.
Review pages of versions or many files (`talks.txt`, `each.txt`) are read only as far as the title, the summary and the question. Household accounts can't open any of these pages.

## How it works

| | |
|---|---|
| `backend/reading/text.py` | a page → sentences, with the silence before each |
| `backend/reading/pages.py` | which pages there are; their text comes from the page's own route, for the same session |
| `backend/reading/voice.py` | the voice, in a process of its own: priority 19, 4 threads, ends after 10 minutes of rest |
| `backend/reading/sounds.py` | makes, keeps, clears away and sends the sounds |
| `backend/reading/reader.py` | text, voice, sound and place of one page together; also for `backend/playing/pages.py` |
| `backend/reading/routes.py` | `/api/read` |
| `frontend/read_aloud.js` | the button |

**One address that grows.** A player can only seek if it knows the size, and nobody knows that before the sound is made. So the address carries a size that is a good
10 % too big (`?n=`). It is MP3 at a constant 64 kbit/s, every frame on its own, so a time is a place in the file. Byte ranges work from the first second:
what is there is sent, what isn't yet is waited for. When the sound turns out shorter, the rest is silence, and the page stops at the real end. Later it is an ordinary file.
A phone sees one ordinary MP3 file and doesn't need the page's script to go on.

**Alice comes first.** Measured with both on the same four cores: a sentence of hers takes 0.95 s instead of 0.81 while a page is made. The live host has 32.

**Privacy.** Every request, also for a piece of the sound, asks the page's own route first. The sounds are in `audio/pages/` beside `voice.json` (folder 0700, files 0600), named by the
hash of the words, the voice and the words she was taught to say. The words themselves aren't kept there. Gone after 30 days without being heard, and the oldest first above 600 MB.

`deploy.sh` doesn't wait for the voice's process. While somebody listens, `idle_s` stays low, so a deploy waits for that.

Tests: `tests/test_console_read_aloud.py`, `tests/test_console_read_aloud_playwright.py`. With the real voice, and the time from tap to sound:
`apps/alice-console/scripts/verify_read_pages.py --out /tmp/shots --voice-dir ~/.cache/alice-console/voice`.
