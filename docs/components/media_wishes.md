# Films, series and books for people who only talk with her

Code: `src/alice_speaking/media/` (`settings.py`, `remote.py`, `desk.py`), the tools in `src/alice_speaking/tools/media.py` · Tests:
`tests/test_media_wishes.py`, with a media host of its own in `tests/media_host.py`

With the [lock for direct messages](other_people.md) on, somebody else's turn can run no command. This is the one way through it: five tools
that look up, add one thing, send one book and say how it stands. **Off by default**: the tools exist only with the lock on and
`speaking.media` filled in, and work only for whom `allow` names.

```json
{"speaking": {
  "other_people": {"lock": true, "allow": {"friend": ["library.look", "library.add", "books.ask"]}},
  "media": {
    "host": "user@media-host",
    "films":  {"container": "radarr", "port": 7878, "folder": "/data/Movies", "profile": 6},
    "series": {"container": "sonarr", "port": 8989, "folder": "/data/TV", "profile": 4},
    "books":  {"container": "calibre-web", "library": "/books", "inbox": "/srv/books-in", "inbox_there": "/books-in",
               "landing": "/srv/downloads", "readers": {"friend": "their-library-user"}}}}}
```

- `host` is reached with `ssh`, by key, and has Docker, `python3` and the containers. `profile` is the number of the quality profile there.
- `inbox` is the folder on the host where books wait for the library, `inbox_there` the same folder inside the container.
- `readers`: person → their user in Calibre-Web, whose e-book address stands there. The address never leaves that container. `"chat"` instead
  sends the book into their Signal chat as a file. Somebody who isn't there gets no books, and the owner is told.
- A part that is missing or has an odd form (spaces, quotes) is off, and the log says so; `media_watch` in the event log names those that are on. `speaking.media` is read when the daemon starts, `allow` at the next turn.

## The tools

| Tool | Needs | Takes |
|---|---|---|
| `find_film_or_series` | `library.look` | kind, title, year |
| `add_film_or_series` | `library.add` | id from the lookup, season |
| `find_book` | `books.ask` | title, author |
| `send_book` | `books.ask` | id from the lookup |
| `my_wishes` | any of them | nothing |

**Who asks comes from the turn**, never from a text or a parameter, and not in groups. Once a second person has written into a turn nobody can ask in
it. An id counts for 24 hours, only for whom it was found. Permissions are asked again before each step, also of a wish under way.

## Limits, in code

- Three wishes in 24 hours per person, films, series and books together (`A_DAY`). For one more she says no and the owner gets one message a day.
- One series at a time. Nothing that is there already, or on its way. A further season of a series that is there can only be added by the owner: that would be a change.
- Folder, quality, server and recipient are the settings'. How big a file may be is set in Radarr and Sonarr.
- There is no call that deletes or changes anything.

What somebody wrote reaches the media host as data on stdin: the commands themselves never differ. The keys of Radarr and Sonarr and the mail password are
read inside their containers.

## New books

Library and download folder first. What isn't there is fetched by `alice_mam/mam_fetch.py` and nothing else. That site allows only scripts a person has
read in full, so the desk runs the file only if it is byte for byte the version the owner has read (`READ_BY_OWNER`; a test fails when the file changes).
**Change that number only after the owner has read the new version.** One run per book, for good, noted before it starts; a title that differs only in spelling counts as the same book.
A found file is taken only if the book inside it says it is that title and author.

If the site no longer takes the sign-in, the owner is told, and `books-stopped` in the folder below keeps any new book from being fetched. Remove that file once there is a new key.

## What is under way

`<state_dir>/media/wishes.json`, written before each step. After a restart it goes on, and what must not happen twice doesn't: a fetch isn't
started again, and a mail that was cut off is reported to them as "if it isn't there in an hour, tell me". If the file can't be read, no wish is taken on.

They hear by themselves when something is there or didn't work. The owner gets one line a day after 19:00, if there is anything new: who, what, and what became of it.

## For another session

`tools.media.build(desk, asks)` needs a `Desk` and a function that says who is asking, or `""`. The desk needs a `Port`: may they, what are they called, say this to them. It has
no other rights and asks for none.

The permissions are called as in the record of people (`core/people/roles.yaml`: roles `plex viewer`, `plex adder`, `book reader`). Once that is live,
`_MediaPort.may` asks the record instead of `allow`.
