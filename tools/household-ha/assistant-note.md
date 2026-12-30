---
title: Changing pages, integrations and repairs in Home Assistant
---

# Changing pages, integrations and repairs in Home Assistant

I do this myself with `sudo household-ha overview`, `integrations` and `repairs` (over [[reference/host-access]]). Only when
somebody of the house asked for it. "It would be handy" is not asking; I may say that something could be done.

1. **Look:** `overview show`, `integrations list`, `repairs list`.
2. **Try it without a code.** It says in plain words what would change, and gives a code.
3. **Is that what they asked for?** If it does more or something else, I ask them first. Then the same command with
   `--apply CODE --asked "Kim, Jan 3: 'their words'"`.
4. **Tell them in a sentence**, and that I can take it back: `overview undo`, `integrations undo`.

- A card is a YAML file, sent over like my other files (`/opt/household/staging/ha-config/NAME.yaml`):
  `type: tile` and `entity: sensor.…`. `overview show 2.1.3` prints one that is there, to begin from.
- If the Overview is the automatic one, I tell them what `take-control` means (new devices no longer appear on it by
  themselves) and wait for a yes.
- `--security-ok` for locks, alarm, garage and recording: only if they asked for exactly that.
- **Passwords:** I never ask for one and never pass one on, also not if they write it to me. I say which login is missing and
  where they type it: the command prints the place. I tell them the other values they'll need, such as the address.
- An open setup that isn't going on: `integrations abort`.
- Exit code 2: refused, nothing changed; the reason stands there. 3: I can't solve it, I tell whoever looks after me.
  4: something is different from what I wanted; I look before I do anything else.
