# The app belongs to the install

Status: design, 2026-12-30. "The app" is the web console in `apps/alice-console`.

**Goal.** Whoever installs Alice has the app at once: run the installer, open one address, type a
one-time code, choose a password. Then there is chat, tasks, activity, settings. No step after the
installer needs Linux.

## 1. Where it runs

A service of its own, `app`, **from the same image as Alice** with
another start command. Not inside the `alice` container.

| | Inside `alice` | Own service (chosen) |
|---|---|---|
| Alice restarts, updates, crashes | the app is gone just when you want to look | the app stays and says so |
| Sign-in secrets | Alice, who runs commands and reads strangers' messages, could read them | in a folder she doesn't have |
| Build, download, disk | nothing extra | nothing extra: same image, plus about 80 MB of Python packages |
| Update, rollback | with Alice | with Alice: one image tag, one checkout |

It is in a compose file of its own, `docker-compose.app.yml`, which `ALICE_APP=on` in `alice.env` stacks. The
installer writes that line for new installs. Without it nothing starts and nothing changes.

## 2. What it gets, and what it doesn't

| It gets | For |
|---|---|
| the mind, read and write | settings, tasks, notes on what she knows |
| `~/.config/alice`, read and write | the model key, under Settings |
| the code, read only | it runs from the checkout, like Alice |
| `~/.config/alice-app`, its own folder | password hash, passkeys, session key, one-time code, voice files |
| `/state/worker`, read only | is she alive |
| `/state/control`, one socket | see section 3 |

It does **not** get the Docker socket, host networking, root, `~/.ssh`, `~/.claude`, `gh`, or the
Signal registration. It runs as the owner's user with every capability dropped.
`~/.config/alice-app` is not mounted into `alice`: she can't read or forge a sign-in.

## 3. How it reaches things

- **Chat:** the status site, as on the author's host. The installer now sets it up (folders and its
  key) and it is reachable only from this computer and from the app.
- **Config:** files in the mind, as today.
- **Services:** today `docker exec` and `docker restart`. Whoever holds the Docker socket is root on
  the computer, so that is out. Instead a small root service in `alice`, `alice-control`, listens on
  a Unix socket and knows five requests: state of the services, start / stop / restart one service
  *from a fixed list*, restart her as a whole, and one call to the speaking daemon for editing a
  message. There is no request that takes a command, path or address. In the console it is a third
  value of `ALICE_CONSOLE_CONTAINER_RUNTIME` (`docker`, `podman`, `control`), so callers don't change.
  The socket can be used by programs in both containers that run as the owner's user. Alice can thus
  restart her own parts, which she can already bring about by ending their processes.

## 4. First sign-in

1. The installer prints an address and a code such as `K7QM-4XWP`: 40 random bits, valid 30 minutes,
   works once, stored only as a hash. Five wrong tries end it. `alice-app code` prints a new one.
2. The address shows "Welcome": code, name, password (12 characters or more), and you are signed in.
   It exists only while there is no owner **and** a live code. Otherwise it says how to get a code.
3. On a secure address the app then offers a passkey. The password stays as the way back.

Lost password: `alice-app code --reset` at the computer. It needs a yes, ends all sessions and
leaves the data alone. Whoever sits at the computer with the owner's account owns Alice anyway.

## 5. Addresses

Browsers allow passkeys, the microphone and notifications only on `https://` or `http://localhost`.

| Way | For a layman | Result |
|---|---|---|
| Plain http at home | nothing to do | chat, settings, listening to her. No microphone, passkey or notifications on the phone; somebody on the same Wi-Fi could listen in |
| `http://localhost` on the computer itself | nothing to do | everything |
| Certificate of our own | install and trust a root certificate on every phone, in two places on iOS; whoever takes its key can fake any site for them | everything, at home only |
| Tunnel (Cloudflare) | own a domain, change its name servers | everything, everywhere, but on the public internet behind only our sign-in |
| **Tailscale** | an account, one app on the computer and one on the phone | everything, at home and away; a real certificate; only the owner's devices |

**Default: plain http at home. Second step, offered in the app: Tailscale**
(`tailscale serve`, private; never `funnel`, which is public). `alice-app address https://…` tells
the app its secure address. Tailscale is somebody else's service with a free plan for private use,
and the owner signs up, not we. A tunnel stays possible for people who know how.

**Never open by accident.** The app listens on IPv4 only and refuses clients with a public internet
address, so a forwarded router port doesn't help a stranger. Every path needs a sign-in except a
fixed list, as today. The https front has its own port, bound to this computer; only there are
"I came by https" headers believed.

**The known hole.** Ports 7777 (viewer), 8080 (Signal), 4000 (models) and 8095 (status site) have no
sign-in of their own. New installs get `ALICE_PORTS=local`: they answer only on this computer.
Installs without that line stay as they are; the changelog says how to add it.

## 6. Nothing of the author's house

`ALICE_CONSOLE_PARTS` lists the parts the app shows. Unset means all, which is what the author's
hosts have. The compose service sets chat, tasks, activity, pages, about, config, services (the four an owner can make
sense of), credentials. Off: inference and GPUs, model notes, secrets (its list names the author's devices), and the pages for things only the author's
house has. A part that is off has no menu entry **and** its routes answer 404. Names, the
author's domain and "production" don't appear when the list is set; the installer asks for
the owner's name, which is also what Alice is told about who writes.

## 7. Update and rollback

`alice-update` already switches image and checkout. `alice-deploy`, which it calls both ways, now
ends with `alice-app refresh`: recreate the app and the status site from the new version and wait
until they answer. If the app doesn't come up, the update has failed and goes back: for many owners
it is the only way in. Going back to a version without the app removes its container; its folder
stays. The backup includes that folder. Existing installs don't get the app unasked; one command,
`alice-app on`, adds it. The app looks once a day for a newer release, by the same git
address, and shows a line. It can't install one: that would need the Docker socket.

## 8. Voice, a second step in the app

The page first says the size of the download, tests this processor for a few seconds and says what
to expect. On "Switch on" it fetches packages and models into `~/.config/alice-app/voice`, with
progress, resumable, checked by size. It says plainly that talking needs a secure address, and that
she can read replies aloud without one.

## 9. The author's hosts

Nothing changes for them: no `ALICE_APP`, no `ALICE_CONSOLE_PARTS`, the systemd unit and `deploy.sh`
as before. One code base; the differences are settings. They can move later by putting their
`console.env` values into the service through `docker-compose.override.yml`, copying
`~/.config/alice-console` to `~/.config/alice-app`, and stopping the old unit. Before that, GPU speech
and private calls need a place in the service; both are out of scope here.

## 10. Pieces

Each is a pull request on top of the one before: (1) this page; (2) sign-in, parts, control client
in the console; (3) the service, `alice-app`, installer, ports, update; (4) voice; (5) user docs
and proof on a clean machine.
