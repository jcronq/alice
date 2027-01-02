# Optional features

`install.sh` gives you Alice in her app and in the terminal. Everything below is
extra, and you set it up by hand. So is Signal: [Add Signal](../QUICKSTART.md#add-signal).

After changing `alice.env`, restart her: `alice-down --rm && alice-up`.

| Feature | What it takes |
|---|---|
| **Email (Gmail)** | An app password. Set `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD` in `alice.env`, then add your address in the mind's `config/principals.yaml` |
| **Discord** | A bot of your own. Set `DISCORD_BOT_TOKEN`; the steps are in the comments of `alice.env` |
| **GitHub issues to draft pull requests** | Log in with `gh auth login` on the host or set `GH_TOKEN`; set `ALICE_FORGE_REPOS` and `ALICE_TRUSTED_AUTHORS`. Read [alice_forge](../components/alice_forge.md) first: she will write code in those repositories |
| **ChatGPT subscription instead of Claude** | Sign in first, on the computer she runs on: install OpenAI's [Codex](https://github.com/openai/codex), then `codex login --device-auth`. Then choose option 3 in `install.sh`; without that sign-in it stops before the build and says so |
| **Models on your own hardware** | `install.sh` asks for one and sets it up: [A model of your own](local-model.md), also for an install you already have |
| **Your own app talking to her** | Set a long random `ALICE_WS_GATEWAY_TOKEN`; she then listens on port 8765 |
| **Messages with a friend's Alice** | A switch in the app, and a forwarded port in one of the two homes: [Connect with another Alice](another-alice.md) |
| **Another agent of your own talking to her** | `ALICE_A2A_ENABLED=true` and `config/a2a-peers.yaml` |
| **Thinking by herself** | One switch. See below |
| **Soul pages: how she is with whom** | See below |
| **The app, on an install from before 0.44.0** | `alice-app on`; see below |
| **Voice in the app** | A switch in the app; see below |
| **Phone calls with her on Signal** | See below |

## Thinking and memory

Two parts of Alice work in the background.

| | Thinking | Memory |
|---|---|---|
| What it does | She thinks by herself: goes over what she knows, follows up ideas, and tells you what she found | Files what she notes down, so that she finds it again, and keeps the notes tidy |
| In a new install | **Off** | **On** |
| What it costs | Your subscription, **also when you aren't talking to her**. About 230 runs a day; at list prices that was some 185 dollars a day with Sonnet on the author's install in April 2026 | Nothing from your subscription: it uses no AI model. A moment of computing every half hour |
| Without it | She answers, works and remembers as before | New notes aren't filed until you switch it on again. They wait in `inner/notes`, and nothing is lost, but she doesn't find them when she looks something up |

Switch them in the app under **Config → Background**, if you have it, or on
the computer she runs on:

```bash
alice-parts                 # how they are
alice-parts thinking on
alice-parts thinking off
alice-parts memory off
```

It takes effect within a minute, without a restart. Alice can tell you where the
switch is, but is told not to use it herself. An install from before 0.44.0 keeps what it had.

Memory can also ask a model of your own (`LITELLM_NARRATOR_MODEL`) what two distant
notes have in common, at most 48 times a day. In a new install that is off:
`stage_d.enabled` under `memory_worker` in `config/alice.config.json`. The other
settings: [the memory worker](../components/memory_worker.md).

## The app

Chat, tasks, activity and settings in the browser. New installs have it. An
install from before 0.44.0 gets it with one command, after which Alice restarts
once:

```bash
alice-app on
```

It prints the address and a one-time code for the first sign-in. More:
[Your first ten minutes](first-ten-minutes.md).

| Command | |
|---|---|
| `alice-app` | is it running, and where |
| `alice-app code` | a new code for the first sign-in |
| `alice-app code --reset` | a new password; signs out every device |
| `alice-app address https://…` | its secure address, if it has one |
| `alice-app off` | take it away; sign-in and settings are kept |

It answers on port 8089, on your home network only, and nothing in it opens
without a sign-in. Another port: `ALICE_APP_PORT` in `alice.env`. Only on this
computer: `ALICE_APP_BIND=127.0.0.1`. After changing either, `alice-app refresh`.
`alice-update` updates it with Alice and takes it back with her. Your sign-in is in
`~/.config/alice-app`; Alice herself can't read it.

If you know your way around and have a domain, any https front on the same computer
can stand before it (Caddy, a tunnel). Point it at `http://127.0.0.1:8088`, let it set
`X-Forwarded-Proto` and `X-Forwarded-For` itself, and tell the app the address. With a
tunnel the app is on the internet with only its sign-in in front.

**Voice** is under Config → Talking: a download of about a gigabyte. It says
beforehand whether your computer is fast enough. What you say is turned into text on
your computer.

**Ports without a sign-in.** Viewer (7777), Signal (8080), status page (8095) and models
(4000) ask nobody who they are. On new installs they answer only on the computer
itself. On an older install, add `ALICE_PORTS=local` to `alice.env`, then
`alice-down --rm && alice-up`. Don't do it if another device of yours uses them.

## Phone calls on Signal

You can call Alice on Signal and talk with her, and she can call you. Only
people you list may call; everyone else is turned away. Nothing is recorded.

**This is new, and signal-cli calls its part of it experimental.** It needs the
web console with voice as the author runs it, outside the containers
([README](../../apps/alice-console/README.md)); the app from the section above can't do
it yet. And it needs a program that you build on
your own computer, because its licence (AGPL) doesn't let us simply include it.
The steps, what she does and doesn't do on the phone, and how to switch it off
again are in [Signal voice calls](../components/signal_calls.md).

## Pages

Under **Pages** in the app are texts you and Alice write together: a plan, a list, a draft. Ask her to write something down
with you, or begin one with "New page". Tap a paragraph to change it or to say something about it; on a computer you can also
select a few words. What she changes is marked until you have seen it, your own words she only suggests to change, and the
history has every version.

It is on in every install. To do without it, put `"pages": false` under `speaking` in `config/alice.config.json`. The pages are
files in `~/alice/data/alice-mind/inner/pages/`. Like everything she reads, their text goes to the AI model she uses.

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
