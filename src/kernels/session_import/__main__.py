"""Bring a session of another harness into pi (``bin/pi-import-session``).

Prints the pi session id and what was left out, never any of the conversation.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from typing import Optional

from . import ImportResult, SessionImportError, import_path, import_session


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="pi-import-session", description=__doc__)
    parser.add_argument(
        "session",
        help="a session id, or the path of a session file (for a Hermes database: <path>#<id>)",
    )
    parser.add_argument(
        "--cwd",
        help="the directory the session belongs to; an id is only looked up there "
        "(default: the current one, or for a file the one it records)",
    )
    parser.add_argument("--session-dir", help="where pi keeps its sessions (default: where the pi kernel does)")
    parser.add_argument(
        "--model", default="", help="provider/model it will go on with; decides how much history fits"
    )
    args = parser.parse_args(argv)
    from kernels.pi.kernel import _resolve_session_dir

    session_dir = args.session_dir or _resolve_session_dir()
    path, _, session_id = args.session.partition("#")
    result: Optional[ImportResult]
    try:
        if os.path.isfile(path):
            result = import_path(
                path, session_id=session_id, cwd=args.cwd, session_dir=session_dir, model=args.model
            )
        else:
            result = import_session(args.session, cwd=args.cwd, session_dir=session_dir, model=args.model)
    except SessionImportError as exc:
        print(f"[pi-import-session] {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 — its text could quote the session
        print(f"[pi-import-session] failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    if result is None:
        print(
            "[pi-import-session] no harness has this session for this directory (see --cwd)",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(dataclasses.asdict(result), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
