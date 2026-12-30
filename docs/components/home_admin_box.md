# The closed room for a home admin who isn't the owner

Why: the end of [`../designs/public-alice.md`](../designs/public-alice.md). Code: `src/alice_speaking/home_box/`, `src/alice_subject/box_launch.py`.
Tests: `tests/test_home_box.py` (every day, and attempts to get out), `tests/test_home_box_harness.py` (the real Claude Code and Pi).

By the record of people ([`people.md`](people.md)) commands on the server are the owner's alone. Without this nothing enforces it in the turns of another home admin.
With it, Alice keeps her shell and her files in such turns, in a room of their own.

**Off by default.** `speaking.home_admin_box` in `alice.config.json`: `off`, `compare`, `on`; counts from the next turn, without a restart. Anything else there counts as `on`.
`on` needs the record of people switched `on`; without it only the owner is known, and everybody else's turns can do nothing but talk.

| | The owner, and turns of nobody (her thoughts, the house) | Everybody else in the home admins' session |
|---|---|---|
| `off` | as ever | as ever |
| `compare` | as ever | as ever; what the room would have refused is written down, by name |
| `on` | as ever: nothing here is even called | in the room |

## What the room has

- **Commands and files:** a work folder of that person (`$WORK`), the files that came with their messages (`$SENT`), the notes they may see (`$NOTES`), her published code
  (`$CODE`), her skills, the system's programs. The kernel holds it (Landlock and seccomp), whatever a command starts. When a command is over, everything it has left running is ended.
- **The public web,** ports 80 and 443, through a proxy of the daemon that lets nobody in at home.
- **Her own tools,** each with a permission (`rights.py`), looked up anew at each call. One that nobody has judged doesn't work.
- **The hatch:** the command `hatch`. Each step has one permission (`steps.py`) and is written down by name.

Not in it: keys, sign-ins, other machines at home, docker, her settings, transcripts, the vault itself, the daemon's state, sockets on this machine, UDP.

| Step | Permission |
|---|---|
| `lights`, `heating` / `light`, `heat` | `home.look` / `home.change` |
| `calendar` / `calendar-add` | `calendar.look` / `calendar.change` |
| `list` / `list-add`, `list-remove` | `lists.look` / `lists.change` |
| `reminder`, `reminders`, `reminder-drop` | `reminders.change` |
| `meal`, `workout` (a note, as `append_note` writes it) | `health.add` |
| `film`, `film-add`, `book`, `book-send` (only with the desk for films and books) | `library.look`, `library.add`, `books.ask` |
| `answer` (their console chat, with files) | `chat.talk` |
| `stop-job` | `jobs.start` |
| `ask-owner` | `server.ask` |

**`ask-owner`:** the owner gets the exact words on Signal. His 👍 on that message, or a "yes" that quotes it, starts a turn of his with them. A bare "yes" doesn't. It counts for a day.

The house is asked at the address of `COZYHEM_EVENTS_URL`. Calendar and lists are this household's own programs:

```json
{"speaking": {"home_admin_hatch": {
  "calendar": ["/path/to/program"],
  "lists": {"groceries": {"add": ["/path/to/add"], "remove": ["/path/to/remove"], "look": ["/path/to/look"]}}}}}
```

They run as the daemon. The calendar's is called with `upcoming N` or `add 2030-05-17T18:30 1h30m TITLE`, a list's with the thing as its last argument, never with one that begins with `-`.

## Whose turn it is

`whose.py`, from the way they came in, never from a text. It goes along with jobs, reminders and copies of the session, also over a restart. One turn is of one person: words of somebody else
never join it, on any way. What a restart or a time limit cut off comes back as a turn of theirs. In the console the account counts; at the owner's own console a voice that is recognised as
somebody else's makes it theirs, and one nobody knows counts as his, as everywhere. A voice alone isn't enough for what is marked `big`.

## The notes

Copies, brought up to date while the harness starts; the first command waits for it. **Only notes that say who may know them are there.** Older ones don't, so at first the folder is nearly empty.
`search_notes` and `read_memory` work as before.

## If the room can't be built

It is tried before the first such turn (`home_box_failed` in the log if it doesn't hold). Then such turns have no shell and no files, and the hatch is a tool. It needs Landlock ABI 6 and x86-64.
On a harness other than Claude Code and Pi such a turn doesn't start.

## Where things are

`<state_dir>/home-admin/`: `people/<id>/box/` is the room, `people/<id>/kept/` what belongs to it outside; `later/` reminders and what was cut off; `asked/` proposals, sealed; `code/`.

Events: `home_box_room` (whose, how long it took to make, whether there is a shell), `home_box_step`, `home_box_refused` and `home_box_compare` (`place`: `tool`, `command`, `file`, `web`, `hatch`, `no box`),
`home_box_yes`, `home_box_failed`. Names only.

## What stops, or gets worse, for such a turn

**Read this before `on`.** Nothing here is decided; each line says what would avoid it.

Measured against what such a turn can do without the room.

**A. Stops, unless the owner says yes each time (`ask-owner`) or somebody builds a step**

| | What works today | How it could be kept |
|---|---|---|
| A1 | Commands on every other machine (`ssh`, `scp`, `rsync`): the media server, the house's server, game and AI machines | a step for each thing it is used for; or a list of machines and fixed commands per person |
| A2 | In the house, everything but lights and heating: scenes, theater and projector, TVs, music, cameras, vacuum, locks, printers, swing and fan of a mini-split, the robot arm's camera, why something switched, automations | a step each; the house has an address for nearly all of them |
| A3 | Changing the house's configuration, or devices directly (bridges, the older hub) | `ask-owner` |
| A4 | Calendar: changing and deleting, a day or a span of days, one calendar of several | more steps on the same program |
| A5 | Mail, spreadsheets, drive with the household's accounts | a step for "draft a mail", one for a row in a sheet |
| A6 | A meal in the food spreadsheet at once; a workout with the next weights worked out and written | `meal` and `workout` leave a note, as the rule for the daemon says. A step that calls the household's own program for the sheet |
| A7 | Lists that have no program set, and seeing what is on one | set a program for it |
| A8 | Writing code, commit, push, pull requests, deploying, restarting something | `ask-owner`; for one project a subject agent, which has its own rights |
| A9 | Jobs that build or render something on another machine: pictures, video, music, voices, presentations | a step "make a picture" and the like, with the job queue behind it |
| A10 | Putting a page on the web or on the status site, tasks, review lists, the "waiting for you" list | a step each |
| A11 | Films, series and books, until the desk for them is there; then with its limits: three a day, no deleting, no other quality, no choice of release | the desk could have other limits for home admins |
| A12 | Editing the vault, dailies, the event list, and the page on how she likes to be talked to (`soul/`) | the page of the person whose turn it is could be a step: "note how I like it" |
| A13 | What Alice writes down for herself in the harness's own memory folder during such a turn | `append_note` works; a step "remember for myself" |
| A14 | Reading Alice's logs, settings, thoughts and unsorted notes ("why didn't you answer me?") | a step that says how the last turns of that person went |
| A15 | Seeing or steering a job the owner has started ("how far is it?") | a step that shows names and age only |
| A16 | Files the owner has sent, and any file on the machine that isn't in the room ("the picture he sent yesterday") | a ring for files that are sent; the owner's Alice puts it in the room |
| A17 | Reading the notes as files, for every note that doesn't say who may know it, and that is nearly all the old ones. `search_notes` and `read_memory` still find the old ones, `read_memory` shows at most 4,000 characters | give the old notes a ring, or decide that home admins may see notes without one |
| A18 | A browser: screenshots, filling in a page, sites with a sign-in | a step that opens a page outside of the room and gives back a picture and the text |
| A19 | Programs that listen or talk over a local socket: a test server, a preview, `tmux`, Python's process pools | the room could be given a network of its own; that needs more rights for the container |
| A20 | Making a script a program (`chmod +x` says it worked and does nothing), changing owners and dates of files | run it with `bash x.sh`. The guard outside could do it for files in the work folder |
| A21 | `ps`, `kill`, `top`; a program left running for later; a folder changed with `cd` that is still the same in the next command | background commands work; `hatch stop-job`. Nothing for the rest |
| A22 | Pages by `http://` or by number in `WebFetch` (with `curl` they work), ports other than 80 and 443, `git` by ssh | more ports in the proxy |
| A23 | Claude Code's `Monitor`, `CronCreate`, `ScheduleWakeup`, `NotebookEdit`, `Workflow`, worktrees, its own to-do list by task, connectors | reminders and background commands instead of the first three; the others could be judged one by one |
| A24 | By voice alone: writing to somebody who isn't a home admin | the tap that is planned anyway |
| A25 | Progress in the console chat from a job; pictures there from a voice turn of hers at the owner's console | a step for jobs that says one line to whoever began it |

**B. Gets slower**

| | | Measured, with played models, on a busy machine |
|---|---|---|
| B1 | Until the model gets the message | 0.05 to 0.15 s more (0.76 to 0.92 s without). The first such turn after a start of the daemon 0.2 to 0.6 s more |
| B2 | Each command | about 0.1 s more; each file tool 0.1 to 0.2 s |
| B3 | An ordinary request with two commands and an answer | 1.1 s without the room, 1.5 s with it, beside the model's own time |
| B4 | The first command after thousands of notes have changed, or in a person's first turn | up to 2.5 s with 7,700 notes |
| B5 | Whatever needs the owner's yes | as long as he takes |
| B6 | Two people writing at once in one conversation (a call, a shared program): each gets a turn of their own, one after the other | nothing; it is the rule that nobody's words join another's turn |

**C. Gets worse**

| | | How it could be kept |
|---|---|---|
| C1 | What `Write`, `Edit`, `Grep` and `Glob` did comes back marked as an error, with a line that it is none, and stands in the context twice until the turn is over | tools of our own under other names; that changes the prompt and costs the cache at each change of person |
| C2 | After a turn in which such a call was answered, the next one reads the rest of that turn anew (some thousand tokens, once) | the same |
| C3 | If a `CLAUDE.md` is made in `~/.claude`, the whole conversation is read anew at each change of person. There is none now | put it into the project's |
| C4 | About 250 tokens more at the beginning of each such turn, to say what there is | nothing |
| C5 | Alice's skills that lead to other machines or programs of hers begin and then can't go on | rewrite them for the hatch |
| C6 | Jobs of such turns aren't put on the task board by themselves | a line in the code, once it is decided whose board that is |
| C7 | Without the kernel's box (another kernel, another machine) such a turn has no commands at all | an open shell would be the other way |
| C8 | A voice of theirs, recognised at the owner's console, gets a room and can't write in his chat; one recognised wrongly gets it too | go by the account there; then whoever sits at his console has his rights |
| C9 | When a conversation in which both home admins have spoken goes quiet, or one with somebody unknown in it, Alice notes nothing from it by herself; from one of a single person she does | a room for each of them in turn |
| C10 | An answer of a subject agent for them, and what a restart cut off, come one after the other in the main conversation, not beside it in a copy | keep whose it is with the copy's record |

## What it doesn't stop

- The home admins share one conversation, as decided. What she reads or writes in her turn stands in it when the owner's next turn begins. A text in it can try to talk Alice into something there; it stands
  there as hers or as a tool's, never as his.
- Notes she leaves (`append_note`, `meal`) are read by the other parts of Alice, which aren't in the room.
- Landlock knows ports, not places: a device at home that listens on the very port the hatch or the proxy has at the moment (a random high one) could be reached there.
- What there is by name can be found out (whether a path exists), not what is in it.
- Somebody who is removed in the middle of a turn: the next tool call is refused, a command that is running goes on to its end.
- Whoever may change this code, or is root on the host, can change the room.
