# Secrets

A key or password for Alice's server goes in through the console: your picture → **Secrets**.
Never by chat, Signal or mail: those are written down in several places and read by models.

The page has one entry for each service. He taps it, pastes the key and taps Save. The server tests it with
the service and says what came of it. A key the service refuses isn't saved unless he insists. Every tap on
Save ends in a box right at the button; if he leaves before it is saved, a bar on the next view says so.
"Something else" takes a name and a value. "Managed by Alice" lists the keys that programs made for each other.

## The colours

| | |
|---|---|
| **green, Safe** | Looked at, and it stands only where it belongs. Also a new key, saved here and tested. |
| **yellow, Consider swapping** | It stood where it doesn't belong, but inside our own systems: Alice's transcript or logs, a file on the home network, a private repository. Or it is a year old (GitHub, Cloudflare), or runs out within 14 days. |
| **red, Change now** | It got out, or somebody who shouldn't have it has read it, also somebody inside. A key that was logged is not red unless that log has leaked or somebody else has accessed it. |
| **grey, Not checked yet** | Nobody has looked where it stands. A key that works isn't safe for that reason. |

**Alice: when you print a key or find one where it doesn't belong, mark it in the same turn.** Your own slips are yellow.

```
alice-secret mark github yellow --why "It stood in my transcript of 3 May."
alice-secret mark github red --why "It stood in a public repository." --who "anybody on the internet"
```

The sentence is shown to him: plain words, never the key or a part of it (that is refused). Red sends him one
message. When he saves a new key after that, it turns green once it is tested, and the page asks him to delete
the old one at the service too. The matter is closed when the service refuses the old key, or, where that
can't be asked, when he says he deleted it. Until then it is kept in `.previous/`.

Colours, tests and the last twelve events are in the mind, `inner/state/secret-services.json`, because
Alice's container can't write to `~/.alice-secrets`. There is no value in it.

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
   A YAML file gets the one field replaced; every other byte stays. One that is laid out differently is left alone.
5. **The service**, if it has a test: one request that changes nothing (`secret_checks.py`), to the address in
   the catalogue or the one he typed, never on to another one. GitHub, Cloudflare, Sonarr and Radarr have one.
6. **Alice** gets a surface: the name, the time, the size, new or replaced or deleted, and what the test said.

There is no way back: no route gives a value out. The list opens the files to see which fields are filled and
says only that.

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
alice-secret apply github --dry-run   # on the host: where it has to be put; without --dry-run it is
alice-secret scan github ~/logs       # which files have the key, or the one before it, in them
alice-secret fields sonarr            # the names in its file, without the values
```

`apply` puts a new key where a program keeps its own copy, prints paths only, says what must be restarted
and restarts nothing. For GitHub: the gh login (`~/.config/gh`, which the container sees too), `alice.env`
where it has one, and the compose override. There the key is taken out and goes to `~/.config/alice/github.env`
(0600), which the service then reads by `env_file`. It ends with 1 and says so where it could not do
something or an old key is left.

`scan` looks for the key as it is, and in base64, hex and URL form, also in `.gz`. It doesn't look inside git's
history. It ends with 1 if it found something.

`use` gives it to one command, on standard input or in one environment variable, and puts
`[secret]` where the command prints it, also in base64, hex or URL form. So nobody has a reason to
`cat` one. It is a guard against mistakes: whatever runs as this user can still open the files, and a
command that is made to write the value elsewhere will.

Nothing in this repository backs the folder up. Keep the originals where you have them.

## Adding a service

One entry in `apps/alice-console/backend/secret_services.json`. It is shown only where its file is, or under
"Add another service"; `"always": true` shows it as not set.

- `id`, `name`, `for` (one sentence), `file` in `~/.alice-secrets`; `get` and `manage`: where to make and delete a key
- `fields`: `id`, `label`, `kind` (`token`, `password`, `text`, `url`, `block`, `google-json`), `optional`. In a YAML
  file `path` lists the names it may have, the first one for a new file. A field can have a `file` of its own.
- `rights`: what the key has to be allowed. With an `id`, GitHub's answer is compared with it.
- `test`: a `kind` from `secret_checks.py`, or `none` with a `why`. Only a request that changes nothing, and none
  where wrong attempts lock an account.
- `places`: `reads` (the program reads the file itself), `yaml`, `env` or `compose`, for `apply`; `restart`

`managed` are the keys that programs made for each other.

## Tests

`tests/test_alice_secret.py`, `tests/test_alice_secret_services.py`, `tests/test_alice_console_secrets.py`, and in a browser
`python3 apps/alice-console/scripts/verify_secrets_page.py --out /tmp/secrets-shots`, which also
looks for the values in all the console wrote and in the browser's own files.
