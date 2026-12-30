# Secrets

A key or password for Alice's server goes in through the console: your picture → **Secrets**.
Never by chat, Signal or mail: those are written down in several places and read by models.

## The way of a value

1. **Browser.** It is in the text field and in one request. Not in the address, the browser's
   storage or an error report. The field is emptied when it is saved, when you leave the view and
   when the page goes. It is masked; password managers and spell checkers are told to stay away.
2. **To the console.** Over https, in the signed-in session. At home that is straight to the server
   (Caddy). **Away from home it passes through Cloudflare's tunnel, and Cloudflare could see it**, as
   everything else in the console: https ends at their end and begins again.
3. **The console** (`apps/alice-console/backend/secrets_page.py`) keeps it in memory and writes it to
   the file. It logs the name and the kind of an error. It runs on the host, not in Alice's container.
4. **The file:** `~/.alice-secrets/<name>` (`ALICE_SECRETS_DIR`), 0600 in a folder that is 0700. The new
   one is written completely before it takes the place of the old one. The one before stays in
   `.previous/`, also after deleting. Space and empty lines around a value are dropped; one of
   several lines ends with a newline.
5. **Alice** gets a surface: the name, the time, the size, new or replaced or deleted.

There is no way back: no route gives a value out, and the list goes by the size of the files.

Owner only. Saving and deleting need a sign-in from the last five minutes; the page asks for the
passkey, or for the password where there is none (`/api/account/fresh/*`). A request has to come
from the console's own page, as JSON.

## Who can read the files

The user the console and Alice run as (the same id on the host and in the container), and root.
The container sees the folder read-only, so Alice can use a secret and can't change one. On a host
where it isn't mounted she can't use them at all: add
`${HOME}/.alice-secrets:/home/alice/.alice-secrets:ro` to the compose override.

The mount is of the folder, so a replaced file is seen at once. A program that mounts one single
file keeps the old one until it is restarted. So does one that read it when it started.

## Using one

```
alice-secret list
alice-secret use github-token --env GH_TOKEN -- gh api user
alice-secret use registry-password -- docker login -u me --password-stdin registry.example
alice-secret remove github-token      # on the host; the console does the same
alice-secret restore github-token     # the previous version back, on the host
```

`use` gives it to one command, on standard input or in one environment variable, and puts
`[secret]` where the command prints it, also in base64, hex or URL form. So nobody has a reason to
`cat` one. It is a guard against mistakes: whatever runs as this user can still open the files, and a
command that is made to write the value elsewhere will.

Nothing in this repository backs the folder up. Keep the originals where you have them.

## When one comes in a message all the same

The net (`src/core/secret_net.py`) cuts it out before the message is written down and before Alice
gets it. `[secret removed]` stands in its place. The value is kept nowhere. Her turn says what
happened, and she tells the person where to enter it: the owner on the Secrets page, anybody else
through the owner, who alone has that page.

| Where | What is cleaned, and when |
|---|---|
| Signal | `alice_speaking/infra/signal_net.py`, in the reader of signal-cli's log: the line in the log (where it stands), quotes, edits, link previews, attached text files, and the file signal-cli may leave for a long text. Then the daemon gets the message |
| Console chat, answers to a to-do | `status_site/server.py`, before the row is written or shown on other open pages: text, quoted reply, text files. On a host without the status site (`podman-exec`) and when a message is edited, the console does it |

signal-cli has written the line before anybody can clean it, so a value is in its log for about
0.2 seconds, or until the daemon runs again. The log is readable for Alice's user only.

**It goes by** the formats of keys (GitHub, Anthropic, OpenAI, AWS, Slack, Google, private key blocks,
JWT) and by plain wording: "password: X", "the password is X", PINs, `DB_PASSWORD=X`,
`scheme://user:X@host`. In files, a plain word after "password" stays. When in doubt it
leaves the text alone, because a wrong cut damages an ordinary message.

**It doesn't catch** a password that doesn't look like one or isn't called one ("it's hunter2"), several
words in the middle of a sentence, wording in other languages, one-time codes, a JWT inside a link,
pictures, PDFs, text files over 512 KB, and what is said aloud: voice clips and calls are
kept as sound, with their transcripts. Discord, mail and other channels don't have the net.

If the net fails, the message arrives as it was and the log has the kind of error, without any text.

**Switch it off:** `echo off > ~/alice-mind/inner/status-server/secret-net`. No restart. Delete the
file to switch it on again.

## Tests

The net: `tests/test_secret_net.py` (with 300 invented messages in `tests/secret_net_messages.py`),
`tests/test_secret_net_signal.py`, `tests/test_secret_net_console.py`. The page:

`tests/test_alice_secret.py`, `tests/test_alice_console_secrets.py`, and in a browser
`python3 apps/alice-console/scripts/verify_secrets_page.py --out /tmp/secrets-shots`, which also
looks for the values in all the console wrote and in the browser's own files.
