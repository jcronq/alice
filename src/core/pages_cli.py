"""``page``: Alice's hand in the pages she writes together with the owner (:mod:`core.pages`).

Started by ``bin/page``. The mind is ``$ALICE_MIND``, else ``~/alice-mind``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

from core.pages import ALICE, OWNER, PageError, Pages, as_text, branch, enabled, fenced, one_line, quoted

USAGE = """page: documents you and the owner write together, in the app under Pages.

  page create "Title" < text.md        a new page; prints its id and address
  page list
  page read PAGE [--version N]         the text with its block ids, open comments, what was suggested
  page change PAGE --base N --block b3 < new-text     a block gets a new text
  page change PAGE --base N --after b3 < new-text     new text below a block (--after top: first)
  page change PAGE --base N --delete b3
  page change PAGE --base N --title "New title"
  page change PAGE --base N --ops FILE     several at once, as one version (FILE - : from stdin):
        [{"do": "set", "block": "b3", "md": "…"}, {"do": "add", "after": "b3", "md": "…"}, {"do": "delete", "block": "b5"}]
  page reply PAGE MESSAGE "text"       answers a comment (c4) or a reply in its thread (c4.2), and stands under it;
                                     the thread is then done. Text also on stdin
  page picture PAGE FILE               keeps a picture with the page; prints what to write to show it

  --base N       the version you read. What the owner changed since is never overwritten.
  --comment c4   with change: the comment it is for
  --note "…"     with change: why, in a few words, for the history
  --offer        with change: only suggest it
  --working      with reply: more is coming, the comment stays open. Without the answer by the end of your turn it counts as not answered

Give every block its text as Markdown without HTML. A change that touches the owner's own words isn't made:
it waits beside them as a suggestion, and the command says so.
"""

#: Set in a copy of her session and its workers; only the main one talks to people (alice_speaking.only_informs).
FORK_ENV = "ALICE_FORK"


def mind() -> Path:
    return Path(os.environ.get("ALICE_MIND") or "~/alice-mind").expanduser()


def address(where: Path, page: str) -> str:
    """The page in the app; where the app's address isn't known, what comes behind it."""
    try:
        base = (where / "inner/status-server/console-url").read_text(encoding="utf-8").strip().rstrip("/")
    except (OSError, UnicodeDecodeError):
        base = ""
    return f"{base}/#page/{page}" if base.startswith(("https://", "http://")) else f"/#page/{page}"


def _stdin() -> str:
    return "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()


def _in_order(c: dict[str, Any], of: str = "") -> list[dict[str, Any]]:
    """The replies as a tree: each followed by the ones to it."""
    return [x for r in c["replies"] if r["to"] == (of or c["id"]) for x in (r, *_in_order(c, r["id"]))]


def _read(pages: Pages, page: str, n: Optional[int]) -> str:
    if n is not None:
        v = pages.version(page, n)
        text = "\n\n".join(f"[{b['id']} {b['kind']}]\n{b['md']}" for b in v["blocks"])
        return fenced(text, f"Page {page} as it was in version {n}, by {'you' if v['by'] == ALICE else 'the owner'}.")
    p = pages.read(page)
    out = [f"Page {p['id']}, version {p['version']} (change it with --base {p['version']}).",
           fenced(f"# {p['title']}\n\n{as_text(p)}", "The text.")]
    for o in p["offers"]:
        whose = "You suggested" if o["by"] == ALICE else "The owner wrote on another device"
        out.append(f"Waiting for the owner, {o['id']}: {whose}, {o['do']} at {o['block'] or 'the top'}" + (f":\n{fenced(o['md'], 'The suggestion.')}" if o["md"] else "."))
    for c in p["comments"]:
        if c["state"] == "done":
            continue
        out.append(f"Comment {c['id']} ({c['state']}), on version {c['version']}: {c['text']}"
                   + "".join(f"\n{'  ' * (len(branch(c, r['id'])) - 1)}{r['id']} {'the owner' if r['by'] == OWNER else 'you'}: {r['text']}" for r in _in_order(c))
                   + (f"\n{fenced(q, 'It is about this passage.')}" if (q := quoted(c)) else ""))
    return "\n\n".join(out)


def _ops(a: argparse.Namespace) -> list[dict[str, Any]]:
    chosen = [x for x in (a.block, a.after, a.delete, a.title, a.ops) if x is not None]
    if len(chosen) != 1:
        raise PageError("say one of --block, --after, --delete, --title or --ops")
    if a.ops is not None:
        try:
            ops = json.loads(_stdin() if a.ops == "-" else Path(a.ops).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PageError(f"--ops: {exc}") from exc
        if not isinstance(ops, list) or not all(isinstance(o, dict) for o in ops):
            raise PageError("--ops: a list of changes is needed")
        return ops
    if a.delete is not None:
        return [{"do": "delete", "block": a.delete}]
    if a.title is not None:
        return [{"do": "title", "title": a.title}]
    if a.block is not None:
        return [{"do": "set", "block": a.block, "md": _stdin()}]
    return [{"do": "add", "after": "" if a.after == "top" else a.after, "md": _stdin()}]


def _became(row: dict[str, Any]) -> str:
    where = f"{row['block']}: " if row.get("block") else ""
    if row["now"] == "offered":
        why = f", because {row['because']}" if row.get("because") else ""
        return f"{where}suggested to the owner as {row['offer']}, not changed{why}"
    new = [b for b in row.get("blocks", []) if b != row.get("block")]
    return f"{where}{row['now']}" + (f" ({'new: ' if row.get('block') else ''}{', '.join(new)})" if new else "")


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="page", add_help=False, usage=USAGE)
    sub = ap.add_subparsers(dest="do", required=True)

    def command(name: str, *args: str) -> argparse.ArgumentParser:
        one = sub.add_parser(name, add_help=False, usage=USAGE)
        for arg in args:
            one.add_argument(arg)
        return one

    command("list")
    command("create", "title")
    command("read", "page").add_argument("--version", type=int)
    change = command("change", "page")
    change.add_argument("--base", type=int, required=True)
    for name in ("--block", "--after", "--delete", "--title", "--ops"):
        change.add_argument(name)
    change.add_argument("--comment", default="")
    change.add_argument("--note", default="")
    change.add_argument("--offer", action="store_true")
    reply = command("reply", "page", "comment")
    reply.add_argument("text", nargs="?")
    reply.add_argument("--working", action="store_true")
    command("picture", "page", "file")
    return ap


def main(argv: Optional[list[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0 if args else 2
    a = _parser().parse_args(args)
    where = mind()
    if not enabled(where):
        print("page: pages are switched off (speaking.pages in config/alice.config.json)", file=sys.stderr)
        return 3
    if a.do == "reply" and os.environ.get(FORK_ENV):
        print("page reply: not posted. Only the main session talks to people. Put what they should hear at the end "
              "of your last text: TELL <name> [now|soon|later]: <the text>", file=sys.stderr)
        return 3
    pages = Pages(where)
    try:
        if a.do == "list":
            for x in pages.list():
                print(f"{x['id']}  version {x['version']}  {x['title']}" + (f"  ({x['waiting']} comments for you)" if x["waiting"] else "")
                      + ("  (put away)" if x["away"] else ""))
        elif a.do == "create":
            p = pages.create(a.title, _stdin())
            print(f"made page {p['id']}, version 1, {len(p['blocks'])} blocks: {address(where, p['id'])}")
        elif a.do == "read":
            print(_read(pages, a.page, a.version))
        elif a.do == "change":
            rows = pages.write(a.page, _ops(a), base=a.base, comment=a.comment, note=a.note, offer=a.offer)
            print("\n".join(_became(r) for r in rows))
            print(f"page {a.page} is at version {pages.load(a.page)['version']}")
        elif a.do == "reply":
            pages.reply(a.page, a.comment, a.text if a.text is not None else _stdin(), working=a.working)
            print(f"answered {one_line(a.comment, 20)} on {a.page}" + (", which stays open" if a.working else ""))
        elif a.do == "picture":
            kept = pages.picture(a.page, a.file, Path(a.file).expanduser().read_bytes())
            print(f"![what it shows]({kept})")
    except (PageError, OSError) as exc:
        print(f"page: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
