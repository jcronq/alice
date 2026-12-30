# household-ha

What an Alice may do in the Home Assistant of a house she helps in, when that house isn't her owner's. One root
command, given to one user by `sudo`; she comes in over SSH as that user. It needs Home Assistant in Docker
(tested with 2026.12.2), Python 3.10 or newer and `python3-yaml` on the host.

| | |
|---|---|
| `status`, `check`, `put`, `remove`, `restart`, `rollback`, `states` | her own files in `config/packages/alice/`: sensors, and with `--controls` automations |
| `overview` | show, add, change, move, remove a card or view; `take-control`; `undo` |
| `integrations` | list, add, change options or address, `reload`, `undo` |
| `repairs` | list, explain, start those that have a repair |

`household-ha` and `household-ha overview` alone print everything with its options.

## Rules that the code keeps

- **Shown first.** Without `--apply CODE` nothing changes. The code is printed with the plain words of what would
  change, and fits only that change to what was there at that moment.
- **Only what somebody asked for:** `--asked "Kim, Jan 3: 'their words'"`, beginning with one of the `people` in
  `/etc/household-ha.json`. Whether they really said it, no program can know; it is written down.
- **Locks, alarm, garage, cameras' recording** need `--security-ok` as well. They are recognised by kind, device class
  and name, so a switch called "Relay 3" that opens a garage is not.
- **No passwords, keys or codes.** Refused as arguments, not printed, not logged. One that Home Assistant already has
  goes back unchanged with the form, as a browser does it. If one is needed, she says which, and a person types it.
- **Logged** in `ha-alice/log`: when, who asked, what; of answers only the names of the fields.
- **Checked afterwards:** the page is read back, the integration has to be in the list, the problem has to be gone.
- **Undo.** Pages: exactly as before, unless somebody changed them since. Options and addresses: the old values through
  the same screens, then compared with a copy from before. A new integration is switched off, never removed.
  Repairs can't be taken back; a copy of the settings is kept.

`.storage` is never written. It is read for the copies in `ha-alice/setups`, which contain Home Assistant's
passwords, as its own file does: root only, the last ten.

## The Overview page

The Overview of a newer Home Assistant is a built-in page that can't be edited by anybody. `overview take-control
--stop-automatic-updates` therefore makes a page of the house's own (`our-overview`), with a section for each room, and
lets it open first. The automatic one stays in the menu. A page made by a "strategy" is replaced where it is.
Somebody who chose a start page in their own profile keeps that; she can't see it.

## Installing

As root on the machine Home Assistant runs on, with this folder:

```
sudo bash install.sh USER Kim Robin     # the user she comes in as; who may ask
sudo household-ha login                 # asks for the token, doesn't show it
```

The token is a long-lived access token of an administrator in Home Assistant: best of a user of its own (Settings >
People > Users), so that Home Assistant's own history shows who did it. Nothing is restarted. Give her
`assistant-note.md` for her notes.

Way back: `sudo bash install.sh --back` (the version from before), or `sudo bash uninstall.sh`. Then delete the token in
Home Assistant. `/etc/household-ha.json` can also name another `base` (`/opt/household`), `container` and `url`.

## Trying it

`tests/test_household_ha.py` uses a stand-in. `test/real-ha.sh` starts a real Home Assistant with made-up devices on an
internal Docker network: `up`, `copy`, `check`, `down`.
