"""status-reply / status-chat / status-review / waiting-ask — status-site CLIs.

``status-reply THREAD_ID "text"`` appends to a per-item thread at
``$STATUS_DIR/threads/<id>.jsonl`` (default ``~/alice-mind/inner/status``) and
renders under the matching item on the status site. THREAD_ID is the item's
slug (the lowercased bold title), the same id the status-reply surface names.

``status-chat --react 👍`` puts a reaction on Jason's latest message instead.
``status-chat "text" [--attach PATH]...`` appends to the general chat log at
``$STATUS_DIR/.chat.jsonl`` and renders on the status site's Chat tab, which
has no item or thread context. Attached files are copied under
``status-uploads/alice/<date>/`` and render inline / with a download button.

``status-review add|update|close|list|show`` puts something in front of Jason on
a review page of its own, with the files to look at. See :data:`REVIEW_USAGE`.

``waiting-ask "text"`` / ``waiting-ask --resolve ID`` / ``waiting-ask --list``
manages structured asks on the Waiting-on-you section, writing to
``$STATUS_DIR/asks.jsonl``. See
``cortex-memory/designs/2026-11-05-issue638-overview-auto-render.md``.

``status-archive`` runs the done-today -> done-archive.md roll once, on demand.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from pathlib import Path

from core.env_setting import env_setting
from status_site import public_links as _public_links
from status_site import review_items as _review_items
from status_site.server import Config, archive_done, now_iso, thread_id
from status_site.sources.common import (
    DEFAULT_LINK_LABEL,
    asks_path as _asks_path,
    new_ask_id,
    read_asks,
    status_dir_from_env,
)


def status_dir() -> Path:
    env = os.environ.get("STATUS_DIR")
    if env:
        return Path(env)
    mind = os.environ.get("ALICE_MIND") or os.path.expanduser("~/alice-mind")
    return Path(mind) / "inner" / "status"


def main(argv: list[str] | None = None) -> int:
    """status-reply THREAD_ID "text" — post Alice's reply into an item thread."""
    args = sys.argv[1:] if argv is None else argv
    if _only_informs("status-reply"):
        return 3
    if len(args) != 2 or not args[1].strip():
        print(main.__doc__, file=sys.stderr)
        return 2
    tid = thread_id(args[0], "")
    if tid == "general" and not args[0].strip():
        print("status-reply: empty thread id", file=sys.stderr)
        return 2
    d = status_dir() / "threads"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f"{tid}.jsonl", "a") as f:
        f.write(
            json.dumps({"from": "alice", "at": now_iso(), "text": args[1].strip()})
            + "\n"
        )
    print(f"posted to thread {tid}")
    return 0


CHAT_USAGE = """status-chat "text" [--attach PATH]... — post a reply into the Chat tab.

  --attach PATH / -a PATH   attach a file (repeatable, up to 5): images and
                            videos render inline in the bubble, every file
                            gets a download button. Text may be omitted
                            when at least one file is attached.
  --status                  always tag the post ``status`` (shown, never
                            read aloud). Without it a post is the open chat
                            turn's ``reply`` only when it comes from
                            Speaking's own turn ($ALICE_SPEAKING_TURN=1).
  --thread NAME             post into NAME's own console chat thread (e.g.
                            ``--thread katie``) instead of Jason's. Use the
                            name the chat surface's footer gives you.
                            ``--thread jason`` = the default thread.
  --react EMOJI [--at TIME] put a reaction on his latest message that you
                            have read, or on the one sent at TIME (the
                            surface's ``message_at``), instead of posting.
                            Enough when a message needs no words back.

A link must open away from home. A message with a private network address
(10.x, 192.168.x, a .local name, …) is posted, with a warning.
"""

# Speaking's turn runner sets this in its own kernel env (never a
# background worker's). Keep in sync with
# ``alice_speaking.turn_runner.SPEAKING_TURN_ENV``.
SPEAKING_TURN_ENV = "ALICE_SPEAKING_TURN"
# Set in a copy of her session that deals with a finished job, and in what it
# starts: only the main session talks to people. Keep in sync with
# ``alice_speaking.only_informs.FORK_ENV``.
FORK_ENV = "ALICE_FORK"


def _only_informs(command: str) -> bool:
    """Says so if this may not reach anybody from here."""
    if not os.environ.get(FORK_ENV):
        return False
    print(f"{command}: not posted. Only the main session talks to people. Put what they should hear at the end "
          "of your last text: TELL <name> [now|soon|later]: <the text>", file=sys.stderr)
    return True


def _nobody_was_told() -> None:
    if os.environ.get(FORK_ENV):
        print("It is on the list, and nobody has been told. If they should hear of it, say so at the end of your "
              "last text: TELL <name> [now|soon|later]: <the text, with the address>")


def upload_dir() -> Path:
    """Where Alice's chat attachments are stored: ``$STATUS_UPLOAD_DIR``,
    else ``status-uploads`` next to the status dir (the dir status-site
    mounts as ``UPLOAD_DIR``)."""
    env = os.environ.get("STATUS_UPLOAD_DIR")
    if env:
        return Path(env)
    return status_dir().parent / "status-uploads"


def _parse_chat_args(args: list[str]) -> tuple[str, list[str], bool, str | None] | None:
    """``[text] [--attach P]... [--status] [--thread NAME]`` in any order;
    ``--`` ends options. Hand-rolled (not argparse) so a reply that starts
    with ``-`` (a markdown bullet) still posts as text. ``None`` = usage
    error. The 4th item is the validated thread (``None`` = default)."""
    from status_site.server import ReplyError, chat_thread

    texts: list[str] = []
    attach: list[str] = []
    force_status = False
    thread_raw: str | None = None
    i = 0
    opts = True
    while i < len(args):
        a = args[i]
        if opts and a == "--":
            opts = False
        elif opts and a in ("--attach", "-a"):
            if i + 1 >= len(args):
                return None
            attach.append(args[i + 1])
            i += 1
        elif opts and a.startswith("--attach="):
            attach.append(a.split("=", 1)[1])
        elif opts and a == "--status":
            force_status = True
        elif opts and a == "--thread":
            if i + 1 >= len(args) or thread_raw is not None:
                return None
            thread_raw = args[i + 1]
            i += 1
        elif opts and a.startswith("--thread="):
            if thread_raw is not None:
                return None
            thread_raw = a.split("=", 1)[1]
        elif opts and (a == "-h" or (a.startswith("--") and len(a) > 2)):
            # --help / -h, or any unknown --flag: usage, never post it as
            # text (``status-chat --help`` once landed in Jason's chat).
            # A literal leading ``--word`` can still be sent after ``--``.
            return None
        else:
            texts.append(a)
        i += 1
    if len(texts) > 1:
        return None
    text = texts[0].strip() if texts else ""
    if not text and not attach:  # never post an empty bubble
        return None
    thread: str | None = None
    if thread_raw is not None:
        if not thread_raw:
            return None
        try:
            thread = chat_thread(thread_raw)
        except ReplyError:
            return None
    return text, attach, force_status, thread


def store_chat_attachments(paths: list[str], root: Path) -> list[dict]:
    """Copy Alice's files to ``<root>/alice/<YYYY-MM-DD>/<stamp>-<i>-<name>``.

    A separate ``alice/`` tree because ``chat/`` is created by the
    status-site container (root on aimax1) and isn't writable from
    ``alice``. Dirs 0755 / files 0644 so status-site can serve them
    whichever uid it runs as (the PR #948 lesson). Returns the same
    ``[{name, path, bytes, content_type}]`` shape as Jason's uploads;
    ``read_chat`` turns ``path`` into a ``/chat-upload/alice/...`` url.
    Raises ``ValueError`` on bad input — nothing is written then.
    """
    import shutil
    import time

    from status_site.server import MAX_FILES, MAX_PER_FILE, guess_mime, safe_filename

    if len(paths) > MAX_FILES:
        raise ValueError(f"at most {MAX_FILES} attachments")
    srcs = []
    for raw in paths:
        src = Path(raw).expanduser()
        if not src.is_file():
            raise ValueError(f"not a file: {raw}")
        size = src.stat().st_size
        if size > MAX_PER_FILE:
            raise ValueError(f"{raw}: over {MAX_PER_FILE // (1024 * 1024)} MB")
        srcs.append(src)
    ddir = root / "alice" / time.strftime("%Y-%m-%d")
    for d in (root / "alice", ddir):
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o755)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = []
    for i, src in enumerate(srcs):
        name = safe_filename(src.name)
        dest = ddir / f"{stamp}-{i}-{name}"
        n = 1
        while dest.exists():
            n += 1
            dest = ddir / f"{stamp}-{i}{n}-{name}"
        shutil.copyfile(src, dest)
        os.chmod(dest, 0o644)
        out.append(
            {
                "name": name,
                "path": str(dest),
                "bytes": dest.stat().st_size,
                "content_type": guess_mime(name) or "application/octet-stream",
            }
        )
    return out


#: What she posts in a turn whose answer she speaks: addresses, links, files. Only a
#: ``reply`` is ever read aloud.
WRITTEN = {"kind": "status", "written": True}


def _chat_post_kind(d: Path, speaking: bool | None = None) -> dict:
    """``kind: "reply"`` (+ ``in_reply_to`` = the Jason message's ``at``) when
    Speaking's own turn posts while a chat turn is open, else ``kind:
    "status"`` (worker milestones, surface posts, anything unprompted).
    ``also_in_reply_to``: messages that joined that turn later (Send now).
    <alice-chat>'s voice modes read only replies aloud.

    "Speaking's own" = ``$ALICE_SPEAKING_TURN`` is set: the turn runner puts
    it in Speaking's kernel env only. Background workers run in their own
    kernels (separate agent processes) without it, so a worker's milestone
    during an open chat turn is a status post, not the reply.
    ``speaking``: the caller knows (it is her own process)."""
    if not (os.environ.get(SPEAKING_TURN_ENV) == "1" if speaking is None else speaking):
        return {"kind": "status"}
    try:
        from status_site import chat_status as cs

        rows = cs.read_status_rows(d)
        for g in reversed(cs.build_groups(rows)):
            if g.get("active"):
                tid = str(g.get("turn_id") or "")
                msg_at = next((r.get("msg_at") or r.get("message_at") for r in reversed(rows)
                               if r.get("kind") == "read" and str(r.get("turn_id")) == tid), None)
                joined = [a for a in cs.joined_messages(rows, tid) if a != msg_at]
                by_voice = any(r.get("kind") == "by_voice" and str(r.get("turn_id")) == tid for r in rows)
                return {**(WRITTEN if by_voice else {"kind": "reply"}), **({"in_reply_to": msg_at} if msg_at else {}),
                        **({"also_in_reply_to": joined} if joined else {})}
    except Exception:  # noqa: BLE001 — tagging must never block a post
        pass
    return {"kind": "status"}


def _react(args: list[str]) -> int:
    """``--react EMOJI [--at TIME]``: Alice's reaction on one of his messages."""
    from status_site import chat_reactions
    from status_site.server import read_chat

    ap = argparse.ArgumentParser(prog="status-chat", usage=CHAT_USAGE, add_help=False)
    ap.add_argument("--react", required=True)
    ap.add_argument("--at")
    opts = ap.parse_args(args)
    # Real emoji only: `--react "sounds good"` or `--react ok` is a message.
    if not chat_reactions.valid_emoji(opts.react) or opts.react.isascii() or opts.react.isalnum():
        print("status-chat: --react takes one emoji", file=sys.stderr)
        return 2
    d = status_dir()
    cfg = Config(status_dir=d, surface_dir=d, upload_dir=d, key="")
    his = [m for m in read_chat(cfg, limit=0) if m.get("from") == "jason" and m.get("at")]
    if opts.at:
        his = [m for m in his if m["at"] == opts.at]
    else:  # a queued message hasn't reached her yet
        his = [m for m in his if not m.get("queued")]
    if not his:
        print("status-chat: no such message from him" if opts.at else "status-chat: no message to react to",
              file=sys.stderr)
        return 1
    chat_reactions.record(cfg.chat_reactions_log, at=his[-1]["at"], emoji=opts.react,
                          who="alice", action="add", now=now_iso())
    print(f"reacted {opts.react} to {chat_reactions.quote(his[-1].get('text')).replace('your', 'his', 1)}")
    return 0


def post_in_thread(d: Path, thread: str, text: str, *, reply: bool, record: dict | None = None) -> None:
    """Alice's words in a console principal's own thread; ``""`` is the owner's. Speaking's chat-status
    sidecar tracks Jason's thread only, so it isn't consulted."""
    record = {"id": uuid.uuid4().hex, "from": "alice", "at": now_iso(), "text": text, **(record or {}),
              "kind": "reply" if reply else "status"}
    if reply:
        from status_site import chat_status as cs

        if msg_at := cs.thread_turn(d, thread):
            record["in_reply_to"] = msg_at
        if cs.thread_by_voice(d, thread):
            record |= WRITTEN
    d.mkdir(parents=True, exist_ok=True)
    with open(d / (f".chat-{thread}.jsonl" if thread else ".chat.jsonl"), "a") as f:
        f.write(json.dumps(record) + "\n")


def post_reply(d: Path, thread: str, text: str, attachments: list[str] | None = None) -> None:
    """Alice's answer in the chat a running turn of hers came from, out of her own process:
    what ``status-chat "text" [--attach PATH]`` writes there. ``thread`` empty: the main chat.
    Raises ``ValueError`` / ``OSError``, and nothing is posted then."""
    record: dict = {"id": uuid.uuid4().hex, "from": "alice", "at": now_iso(), "text": text}
    if attachments:
        root = Path(os.environ.get("STATUS_UPLOAD_DIR") or d.parent / "status-uploads")
        files = store_chat_attachments(attachments, root)
        record |= {"files": [f["name"] for f in files], "attachments": files}
    if thread:
        post_in_thread(d, thread, text, reply=True, record=record)
        return
    record |= _chat_post_kind(d, speaking=True)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / ".chat.jsonl", "a") as f:
        f.write(json.dumps(record) + "\n")


def main_chat(argv: list[str] | None = None) -> int:
    """status-chat "text" [--attach PATH]... — post Alice's reply into the Chat tab."""
    argv = sys.argv[1:] if argv is None else argv
    if _only_informs("status-chat"):
        return 3
    if argv and argv[0].split("=", 1)[0] == "--react":
        return _react(argv)
    parsed = _parse_chat_args(argv)
    if parsed is None:
        print(CHAT_USAGE, file=sys.stderr)
        return 2
    text, attach, force_status, thread = parsed
    record: dict = {
        "id": uuid.uuid4().hex,
        "from": "alice",
        "at": now_iso(),
        "text": text,
    }
    if attach:
        try:
            files = store_chat_attachments(attach, upload_dir())
        except (ValueError, OSError) as exc:
            print(f"status-chat: {exc}", file=sys.stderr)
            return 2
        record["files"] = [f["name"] for f in files]
        record["attachments"] = files
    d = status_dir()
    d.mkdir(parents=True, exist_ok=True)
    if thread is not None:
        # Speaking's own turn posts the reply; anything else is a status post.
        speaking = os.environ.get(SPEAKING_TURN_ENV) == "1"
        post_in_thread(d, thread, text, reply=speaking and not force_status, record=record)
    else:
        record.update({"kind": "status"} if force_status else _chat_post_kind(d))
        with open(d / ".chat.jsonl", "a") as f:
            f.write(json.dumps(record) + "\n")
    n = len(record.get("attachments") or [])
    print(("posted to chat" + (f" ({thread}'s thread)" if thread else "")) + (f" (+{n} attachment{'s' if n != 1 else ''})" if n else ""))
    _warn_home_only("status-chat", text)
    return 0


# ─── status-review ───────────────────────────────────────────────────

REVIEW_USAGE = """Put something in front of Jason: it gets a page on the status site with a
plain summary, the thing itself, and buttons to approve it or ask for changes.
Only what really needs him. A pull request does not: say what it changes and
show that.

  status-review add NAME --title T --summary S --ask Q --approve-does A
                         [--changes-does C] [--link [LABEL=]ADDRESS]
                         [--file PATH]... [--technical [LABEL=]ADDRESS]...
  status-review add NAME --from item.json
  status-review update NAME ...    change what you give, keep the rest; puts it
                                   back on his list (new --file replace the old)
  status-review close NAME [--note WHY]    take it off his list
  status-review list [--all]
  status-review show NAME

NAME is short, a-z 0-9 and dashes, and is in the page's address.

Every item needs a title, a plain summary, what he is asked, what approving
does, and something to look at: a file (audio, picture, video, PDF, text) or a
--link to the live page or game. GitHub goes in --technical only, which is
small print at the bottom.

--file PATH may carry a caption: --file "The new map=/tmp/map.png". For more,
use --from with a JSON file (options on the command line win over it):

  {"title": "...", "summary": "...", "ask": "...", "approve_does": "...",
   "changes_does": "...", "link": "Play it=https://...",
   "technical": ["https://github.com/..."],
   "files": [{"path": "clips/1.mp3", "group": "Mika", "caption": "Impatient",
              "text": "The words of the line."}]}

Paths in the JSON file are relative to it. Use mp3 for sound: it plays on every
phone.

A longer text: add it as a file called page.txt (Markdown). It then stands on the
page itself instead of behind a link. The console reads every page out by itself;
a file called read-aloud.mp3 beside it is played instead.

Many files that each need a verdict of their own: add a file called each.txt
with this JSON. The page then shows them one at a time, and his verdicts come
as the notes of one approving answer, a line for each file; what he did not
get to says "not judged".

  {"question": "Does this sound like me?", "verdicts": ["Keep", "Robotic"],
   "together": "Keep",
   "items": [{"id": "n1", "name": "Sound 1", "group": "Hums", "file": "1.wav"}]}

"together" names the verdict whose sounds he can play one after another. Every
"file" has to be among the files of the item as well.

The page's address is printed; it opens away from home when this host
has a public console (status-server/console-url), and so must --link. His
answer arrives as a status-review-approve or status-review-modify
surface."""


def _file_arg(raw: str) -> dict:
    """``PATH`` or ``CAPTION=PATH`` (a path that exists wins)."""
    if "=" in raw and not Path(raw).expanduser().is_file():
        caption, path = raw.split("=", 1)
        return {"path": path.strip(), "caption": caption.strip()}
    return {"path": raw}


def _review_url(slug: str) -> str:
    site = os.environ.get("PUBLIC_URL") or env_setting("ALICE_STATUS_PUBLIC_URL") or Config.public_url
    console = _public_links.console_url(_public_links.config_dir(status_dir()))
    return _public_links.page_url(console, site, f"review-{slug}")


def _warn_home_only(cmd: str, text: str) -> None:
    warning = _public_links.home_only_warning(text)
    if warning:
        print(f"{cmd}: {warning}", file=sys.stderr)


def _review_spec(args: argparse.Namespace) -> dict:
    spec: dict = {}
    if args.from_file:
        src = Path(args.from_file).expanduser()
        try:
            spec = json.loads(src.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise _review_items.ItemError(f"{args.from_file}: {exc}") from None
        if not isinstance(spec, dict):
            raise _review_items.ItemError(f"{args.from_file}: not a JSON object")
        for f in spec.get("files") or []:
            if isinstance(f, dict) and f.get("path"):
                f["path"] = str(src.parent / Path(str(f["path"])).expanduser())
    for k in ("title", "summary", "ask", "approve_does", "changes_does", "link", "technical"):
        if getattr(args, k) is not None:
            spec[k] = getattr(args, k)
    if args.file is not None:
        spec["files"] = [_file_arg(f) for f in args.file]
    return spec


def main_review(argv: list[str] | None = None) -> int:
    """status-review add|update|close|list|show — Jason's review list."""
    parser = argparse.ArgumentParser(
        prog="status-review", usage="status-review add|update|close|list|show ...",
        description=REVIEW_USAGE, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="cmd", required=True, metavar="")
    for cmd in ("add", "update"):
        sp = sub.add_parser(cmd)
        sp.add_argument("name")
        sp.add_argument("--from", dest="from_file", metavar="FILE.json")
        for opt in ("title", "summary", "ask", "approve-does", "changes-does", "link"):
            sp.add_argument(f"--{opt}")
        sp.add_argument("--technical", action="append")
        sp.add_argument("--file", action="append")
    sp = sub.add_parser("close")
    sp.add_argument("name")
    sp.add_argument("--note", default="")
    sub.add_parser("list").add_argument("--all", action="store_true")
    sub.add_parser("show").add_argument("name")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    d = status_dir()
    try:
        if args.cmd in ("add", "update"):
            item = _review_items.save(d, args.name, _review_spec(args), new=args.cmd == "add")
            print(f"on his review list: {_review_url(item['slug'])}")
            _warn_home_only("status-review", " ".join(
                [item["title"], item["summary"], item["ask"], (item["link"] or {}).get("url", "")]))
            _nobody_was_told()
        elif args.cmd == "close":
            _review_items.close(d, args.name, args.note)
            print(f"closed {args.name}")
        elif args.cmd == "show":
            item = _review_items.load(d, args.name)
            if item is None:
                raise _review_items.ItemError(f"no review item called {args.name}")
            print(json.dumps(item, ensure_ascii=False, indent=1))
        else:
            items = _review_items.all_items(d) if args.all else _review_items.open_items(d)
            for i in items:
                print(f"{i['slug']}: {i['title']} ({i['status']}, {len(i['files'])} files)")
            if not items:
                print("(nothing on his review list)")
    except (_review_items.ItemError, OSError) as exc:
        print(f"status-review: {exc}", file=sys.stderr)
        return 2
    return 0


# ─── waiting-ask ─────────────────────────────────────────────────────


_PERSON_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")


def _write_asks(path: Path, records: list[dict]) -> None:
    """Rewrite ``asks.jsonl`` atomically. Used for ``--resolve`` only;
    plain appends keep using an ``a`` open."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w") as f:
        for r in records:
            f.write(json.dumps(r, sort_keys=True) + "\n")
    tmp.replace(path)


def _parse_link_arg(raw: str) -> dict | None:
    """``URL`` or ``LABEL=URL`` → ``{"label", "url"}`` (``None`` if the
    URL isn't http(s)). A bare URL may itself contain ``=`` (query
    strings), so only split on ``=`` when the arg doesn't start with a
    scheme."""
    raw = raw.strip()
    label = ""
    url = raw
    if not raw.lower().startswith(("http://", "https://")) and "=" in raw:
        label, url = (p.strip() for p in raw.split("=", 1))
    if not url.lower().startswith(("http://", "https://")) or any(c.isspace() for c in url):
        return None
    return {"label": label or DEFAULT_LINK_LABEL, "url": url}


def main_waiting_ask(argv: list[str] | None = None) -> int:
    """Append / resolve / list waiting-on-you asks.

    Usage:
      waiting-ask "<text>"           append a new pending ask (prints id)
      waiting-ask "<text>" --step "do X" --step "do Y" --link "Open=https://…"
      waiting-ask "<text>" --for katie      on that person's list too, not only the owner's
      waiting-ask "<text>" --replace <id>   post a new version of ask <id>
      waiting-ask --resolve <id>     mark an ask resolved
      waiting-ask --list             print unresolved asks, oldest first

    ``<text>`` may contain real newlines: line 1 is the bullet
    (``**Verb object**: short context``), further lines nest under it
    (``1. step`` → numbered sub-list, ``- detail`` → sub-bullets, plain
    lines → indented paragraph). JSON-encoding keeps them as ``\n``.
    """
    parser = argparse.ArgumentParser(
        prog="waiting-ask",
        description=(
            "Manage structured asks on the status-site "
            "Waiting-on-you section. Writes to $STATUS_DIR/asks.jsonl."
        ),
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--resolve",
        metavar="ID",
        help="Mark the ask with this id resolved.",
    )
    group.add_argument(
        "--list",
        action="store_true",
        dest="list_pending",
        help="Print unresolved asks, oldest first, then exit.",
    )
    parser.add_argument(
        "text",
        nargs="?",
        help=(
            "Ask text. Required unless --resolve or --list is used. Line 1 "
            "is the bullet; further lines (real newlines) render nested "
            "under it: '1. step' -> numbered list, '- x' -> sub-bullet."
        ),
    )
    parser.add_argument(
        "--step",
        action="append",
        default=[],
        metavar="TEXT",
        help="Append a numbered step (repeatable): rendered as '1. TEXT', '2. …'.",
    )
    parser.add_argument(
        "--link",
        metavar="[LABEL=]URL",
        help=(
            "Attach a tappable link, shown after the ask as 'Open →' "
            "(or LABEL). http(s) URLs only."
        ),
    )
    parser.add_argument(
        "--for",
        dest="person",
        metavar="PERSON",
        help=(
            "Whom this ask is for (an id in the console's principals.yaml): it is "
            "on their list too, and on nobody else's."
        ),
    )
    parser.add_argument(
        "--replace",
        metavar="ID",
        help=(
            "Post TEXT as the new version of ask ID: the old one is resolved "
            "as superseded, so Done today shows only the final version."
        ),
    )
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    sdir = status_dir_from_env()
    path = _asks_path(sdir)

    if args.list_pending:
        records = read_asks(path)
        pending = [r for r in records if not r.get("resolved")]
        pending.sort(key=lambda r: str(r.get("created") or ""))
        if not pending:
            print("(no pending asks)")
            return 0
        for r in pending:
            first, *rest = (str(r.get("text") or "").strip() or "?").splitlines()
            print(f"{r.get('id', '?')}: {first}")
            for ln in rest:
                print(f"    {ln}")
            link = r.get("link") if isinstance(r.get("link"), dict) else None
            if link and link.get("url"):
                print(f"    [{link.get('label') or 'link'}] {link['url']}")
        return 0

    if args.resolve:
        ask_id = str(args.resolve).strip()
        if not ask_id:
            print("waiting-ask: --resolve requires an id", file=sys.stderr)
            return 2
        records = read_asks(path)
        if not records:
            # Missing file: nothing to resolve, but the idempotent
            # error is the same as "id not found".
            print(f"waiting-ask: no pending ask with id {ask_id}", file=sys.stderr)
            return 1
        changed = False
        for r in records:
            if r.get("id") == ask_id and not r.get("resolved"):
                r["resolved"] = True
                r["resolved_at"] = now_iso()
                changed = True
        if not changed:
            # Idempotent: resolving an already-resolved ask is a no-op
            # that exits 0; a missing id exits 1 so callers can tell.
            for r in records:
                if r.get("id") == ask_id and r.get("resolved"):
                    print(f"{ask_id} already resolved")
                    return 0
            print(f"waiting-ask: no pending ask with id {ask_id}", file=sys.stderr)
            return 1
        _write_asks(path, records)
        print(f"resolved {ask_id}")
        return 0

    text = (args.text or "").strip()
    if not text:
        parser.print_help(sys.stderr)
        return 2
    steps = [st.strip() for st in args.step if st and st.strip()]
    if steps:
        text += "\n" + "\n".join(
            f"{i}. {' '.join(st.split())}" for i, st in enumerate(steps, 1)
        )
    link = None
    if args.link:
        link = _parse_link_arg(args.link)
        if link is None:
            print(
                f"waiting-ask: --link needs an http(s) URL, got {args.link!r}",
                file=sys.stderr,
            )
            return 2
    person = (args.person or "").strip().lower()
    if args.person is not None and not _PERSON_RE.fullmatch(person):
        print(f"waiting-ask: --for needs a person's id, got {args.person!r}", file=sys.stderr)
        return 2
    _warn_home_only("waiting-ask", f"{text} {link['url'] if link else ''}")
    record = {
        "id": new_ask_id(),
        "text": text,
        "created": now_iso(),
        "resolved": False,
    }
    if link:
        record["link"] = link
    if person:
        record["for"] = person
    old_id = str(args.replace or "").strip()
    if old_id:
        records = read_asks(path)
        if not any(r.get("id") == old_id for r in records):
            print(f"waiting-ask: no ask with id {old_id} to replace", file=sys.stderr)
            return 1
        for r in records:
            if r.get("id") == old_id and r.get("for"):
                record.setdefault("for", r["for"])   # a new version stays theirs
            if r.get("id") == old_id and not r.get("resolved"):
                r.update(resolved=True, resolved_at=record["created"], resolution="superseded")
        record["supersedes"] = old_id
        _write_asks(path, records + [record])
        print(record["id"])
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(record, sort_keys=True) + "\n")
    print(record["id"])
    return 0


def main_archive(argv: list[str] | None = None) -> int:
    """status-archive — move stale checked "Done today" items into done-archive.md."""
    args = sys.argv[1:] if argv is None else argv
    if args:
        print(main_archive.__doc__, file=sys.stderr)
        return 2
    d = status_dir()
    # archive_done only needs status_dir; the other Config fields are unused here.
    archived = archive_done(Config(status_dir=d, surface_dir=d, upload_dir=d, key=""))
    for item in archived:
        print(f"archived {item['slug']} -> {item['date']}")
    print(f"archived {len(archived)} item(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
