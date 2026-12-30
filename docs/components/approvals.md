# Asking for a yes

Code: `src/core/approvals.py` (requests, taking a yes), `src/alice_speaking/approvals.py` (the daemon: brings the answer to who asked, Signal),
`apps/alice-console/backend/approvals.py` and `frontend/approvals.js` (shown and answered), `bin/alice-approval` · the phone app: `Alerts` in jcronq/alice-ios ·
Tests: `tests/test_approvals.py`, `tests/test_approvals_held_messages.py`, `tests/test_alice_console_approvals*.py`

One place for everything Alice needs somebody's yes for. **Off by default.**

## What happens

Code asks: a title, one plain sentence on what happens after a yes, the words and files themselves. The person sees it as a bar on every view of the
console, under Tasks, on the app's first screen and as a notification. The page has everything and two buttons. No answer in time is a no.

- **On the notification**: in the phone app Approve and Decline, Approve only with the phone unlocked. With `look_first` only Decline, and nothing but the
  title on a locked screen. In a browser "Decline" and "Look and approve". Web push on iOS shows no buttons; a tap opens the page.
- **Signal**: only if no phone was told within 90 seconds, or it is urgent. 👍 or "yes", 👎 or "no". The message "approvals" in his own chat gets what is
  open, each with its text. Answered elsewhere, the Signal text is taken back.
- **At night** (23:00 to 8:00) nobody is told unless it is `urgent` or `night`, and the time to answer begins in the morning.

## For code that asks

```python
req = self.approvals.box.ask(kind="file-lock", title="Send a file to Kim?", does="Kim gets “Plan.pdf” on Signal, once.",
                             text="Here it is.", files=[path], payload={"address": "…"})

self.approvals.when("file-lock", handler, words=words)      # once, at start

def words(payload, text, files):                            # title and sentence, made from the payload alone
    return "Send a file to Kim?", f"{name_of(payload['address'])} gets “{files[0]}” on Signal, once."

async def handler(req, outcome, yes):                       # "approved", "declined", "expired"
    if yes is not None:
        await send(yes.payload["address"], yes.text, yes.files)
```

- Send what `yes` holds, never the file at the old path. The copies are deleted when `handler` returns.
- `words` is called again before the yes counts. If it gives other words than he was shown, the request was written by something else, or the
  receiver is called differently now, and it is no yes. If it needs something looked up first (a group's name): `before=`.
- Outside the daemon: `core.approvals.at().take(id, kind=…, words=…)`. It knows answers from the app, not those from Signal.
- The daemon writes on Signal only for kinds it has a handler for. Another program that asks (the file lock in the Signal proxy) does that itself, or not:
  `box.told(id)` says whether a phone has the notification already.
- `ask` raises `Bad` when it is off, too long, or a file can't be read. Then nothing was asked: do what you do without a yes.
- `once="key"`: an open request with the same kind and key is given back. `replaces=id`: that one is withdrawn.
- A job or script: `bin/alice-approval ask … --does …`. The answer comes to Alice as a surface.

## Why a yes is his

- The console signs id, digest and answer. Its key, `approvals-key.json`, is next to the auth file, which Alice's container doesn't see. The public
  key is `~/.config/alice/approvals.pub`, which is read-only there; where it could be written, nothing is ever a yes.
- An answer by Signal counts only in the daemon that heard it from his own chat, and only on a text that same process has sent. After a restart it shows
  the request again when he asks for it. None of her tools reaches `heard`.
- The digest is the sha256 of the whole request, the files' hashes in it. A changed request or file isn't approved, and not carried out if it changed later.
- Once, within an hour of the answer. Everybody sees and answers only what is addressed to them. Every answer in the app is a line in `approvals-log.jsonl`
  next to the auth file.

**What it doesn't stop:** a program that can sign in on the host as the owner (ssh) can read the console's key; and Alice's own code can be changed by whoever can write
to the repository. It keeps a tool, a text or a file from giving a yes, not somebody who has the machine.

## Switching it on

1. The console first: `ALICE_CONSOLE_APPROVALS_DIR=<home>/.local/state/alice/approvals` in `console.env`, restart it. It makes the folder, its key and the public key.
2. Then the daemon: `"speaking": {"approvals": true}` in `alice.config.json`. In the container `test -w ~/.config/alice/approvals.pub` must say no.

Off again: the second line away. Open requests then run out, and the privacy check writes its notices on Signal as before.
