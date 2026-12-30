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

## Tests

`tests/test_alice_secret.py`, `tests/test_alice_console_secrets.py`, and in a browser
`python3 apps/alice-console/scripts/verify_secrets_page.py --out /tmp/secrets-shots`, which also
looks for the values in all the console wrote and in the browser's own files.
