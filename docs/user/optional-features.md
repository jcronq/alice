# Optional features

`install.sh` gives you Alice in the terminal, her web viewer, and Signal if you
want it. Everything below is extra, and you set it up by hand.

After changing `alice.env`, restart her: `alice-down --rm && alice-up`.

| Feature | What it takes |
|---|---|
| **Email (Gmail)** | An app password. Set `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD` in `alice.env`, then add your address in the mind's `config/principals.yaml` |
| **Discord** | A bot of your own. Set `DISCORD_BOT_TOKEN`; the steps are in the comments of `alice.env` |
| **GitHub issues to draft pull requests** | Log in with `gh auth login` on the host or set `GH_TOKEN`; set `ALICE_FORGE_REPOS` and `ALICE_TRUSTED_AUTHORS`. Read [alice_forge](../components/alice_forge.md) first: she will write code in those repositories |
| **ChatGPT subscription instead of Claude** | Choose option 3 in `install.sh`, after `codex login --device-auth` on the host |
| **Models on your own hardware** | List them in `sandbox/litellm/config.yaml`; the ones in there now are examples from the author's network. Then point `config/model.yml` at them |
| **Your own app talking to her** | Set a long random `ALICE_WS_GATEWAY_TOKEN`; she then listens on port 8765 |
| **Another Alice or agent talking to her** | `ALICE_A2A_ENABLED=true` and `config/a2a-peers.yaml` |
| **Thinking by herself** | One switch. See below |
| **Soul pages: how she is with whom** | See below |
| **Status page** | See below |
| **Web console with chat and voice** | See below |
| **Phone calls with her on Signal** | See below |

## Thinking and memory

Two parts of Alice work in the background.

| | Thinking | Memory |
|---|---|---|
| What it does | She thinks by herself: goes over what she knows, follows up ideas, and tells you what she found | Files what she notes down, so that she finds it again, and keeps the notes tidy |
| In a new install | **Off** | **On** |
| What it costs | Your subscription, **also when you aren't talking to her**. About 230 runs a day; at list prices that was some 185 dollars a day with Sonnet on the author's install in April 2026 | Nothing from your subscription: it uses no AI model. A moment of computing every half hour |
| Without it | She answers, works and remembers as before | New notes aren't filed until you switch it on again. They wait in `inner/notes`, and nothing is lost, but she doesn't find them when she looks something up |

Switch them in the web console under **Config → Background**, if you have it, or on
the computer she runs on:

```bash
alice-parts                 # how they are
alice-parts thinking on
alice-parts thinking off
alice-parts memory off
```

It takes effect within a minute, without a restart. Alice can tell you where the
switch is, but is told not to use it herself. An install from before 0.43.1 keeps what it had.

Memory does what keeping and finding notes needs. With `"tidying": "full"` under
`memory_worker` in `config/alice.config.json` it also merges notes with nearly
the same title, and asks a model of your own (`LITELLM_NARRATOR_MODEL`) what two
distant notes have in common, at most 48 times a day.

## Status page

A page with her tasks, a chat, and what is waiting for you.

```bash
cd ~/alice
mkdir -p data/alice-mind/inner/{status,surface,status-uploads,status-server,state,tasks}
python3 -c 'import secrets; print(secrets.token_urlsafe(24))' > data/alice-mind/inner/status-server/key
chmod 600 data/alice-mind/inner/status-server/key
ALICE_ROOT=$PWD bash -c '. bin/_alice-env.sh; cd sandbox; docker compose up -d --no-deps status-site'
```

Open `http://<this computer>:8095/?k=<the key>`. Without the key you can read
but not write; anyone on your network can read it. Set
`ALICE_STATUS_PUBLIC_URL` in `alice.env` to the address you use.

The links she sends you go to that address, so they only open at home. If you
also run the web console and can reach it from anywhere, put its address in one
line of `data/alice-mind/inner/status-server/console-url`, for example
`https://console.example.com`. Her links then open there, behind the console's
sign-in. No restart is needed. Don't put the status page itself on the internet:
anyone who finds it can read it.

`alice-update` does not restart this page. After an update, run the last
command again with `--force-recreate` added.

## Web console, chat and voice

The console in `apps/alice-console` has the newest chat, voice messages, spoken
replies and hands-free conversation. **It is not ready for general use.** It
runs outside the container as a systemd service, its defaults are the author's
own paths and computers, and nothing installs or updates it for you. If you
know Linux well and want to try, start with its
[README](../../apps/alice-console/README.md) and `config/console.env.example`.
You need:

- a Python environment with `requirements.txt` installed, and a password made
  with `scripts/init_auth.py`;
- your own paths in `~/.config/alice-console/console.env`;
- the status page above, because the console's chat goes through it;
- HTTPS on your network, because phones only allow the microphone on secure
  pages (`tls/` has the author's setup);
- for voice, several hundred megabytes of speech models, which it downloads on
  first use, and a reasonably fast processor.

After `alice-update`, install its requirements again and restart its service.

## Phone calls on Signal

You can call Alice on Signal and talk with her, and she can call you. Only
people you list may call; everyone else is turned away. Nothing is recorded.

**This is new, and signal-cli calls its part of it experimental.** It needs the
web console with voice from the section above, and a program that you build on
your own computer, because its licence (AGPL) doesn't let us simply include it.
The steps, what she does and doesn't do on the phone, and how to switch it off
again are in [Signal voice calls](../components/signal_calls.md).

## Soul pages

Short texts about who Alice is and how she is with whoever she is talking to.
They are files in her mind, all optional:

- `soul/core.md`: the same everywhere;
- `soul/people/<id>.md`: when she is alone with that person. The id is theirs
  in `config/principals.yaml`, so a new person needs only a file;
- `soul/public.md`: in every group, whoever is writing, and with anyone who has
  no page and isn't in `speaking.cue_runner.private_principals`. People in that
  list who have no page get only the core.

**She keeps them up herself.** She changes a line when she notices how something
landed, and starts a page for a person once she knows something about how to be
with them. She doesn't ask you or them first and doesn't announce it, but tells
you if you ask. You can edit the files too.

New installs have this on, with a short `core.md` and `public.md` to start from.
On an older install, put `"soul_pages": true` under `speaking` in
`config/alice.config.json`; the other way round, `false` turns it off. If you
have a `SOUL.md`, move what you want to keep into `soul/core.md` and delete it,
so that there is one place for this. All of that counts from her next turn,
without a restart. A page is about 2,500 bytes at most; a longer one is cut at a
paragraph, with a warning in the log.

**Where they are.** In `~/alice/data/alice-mind/soul/`, on the computer she runs
on. Like everything she reads, their text goes to the AI model she uses. They
are not in the git backup of her mind, so if you push that to GitHub, they don't
go along. A copy of her mind made with `git clone`
doesn't have them either: copy the folder yourself if you move her or want a
backup. `alice-update` does include them in the backups it keeps on the same
computer.

To undo a change, use the folder's own history. It is saved every 15 minutes and
never sent anywhere:

```bash
cd ~/alice/data/alice-mind/soul
git log -p                            # what changed, and when
git checkout <commit> -- core.md      # back to how it was then
```

If you turned soul pages on before 0.43.0 came out, they may be in the mind's
repository already. `git ls-files soul` in `~/alice/data/alice-mind` lists what
is; Alice tells you too. New changes are no longer added. To take the pages out
and keep the files, run this there, on the computer she runs on:

```bash
git rm -r -q --cached soul && git commit -q -m "Soul pages stay local" && git push
```

Older versions stay in the history, also on GitHub. Removing those means
rewriting the history, for example with `git filter-repo`. Nothing does that
for you.

**Privacy.** She is told to put what she learns alone with someone on that
person's page only, and no private facts on any page. In a group, or alone with
anyone but you, her file tools refuse to change any other page. Whether a line
came from a private chat with you is something only she can judge, so look at
`public.md` now and then if that matters to you. Pages set her manner, never
what she may do or whom she trusts.

She is told to stop following a page when the company changes, but an earlier
one is still in her conversation, so don't write secrets in them. Changing
`core.md` makes her next turn slower and dearer, because it comes before
everything else she has in mind; the other pages don't.

## Tied to the author's home

These are in the code but do nothing useful elsewhere: smart-home control
(CozyHem and cozylobe), the robot arm, the status display,
book delivery, and the Modern MUD game link.
