"""File references (``@path``) in prompts: the owner's work, everyone else's
are only text.

Claude Code loads the file behind an ``@path`` it finds in a prompt. So every
prompt goes through :func:`settle_mentions` on its way to a harness (each
kernel's ``run`` calls it), and all of it is treated as other people's text,
except what was marked with :func:`own_mentions`. A new channel that marks
nothing is therefore safe as it is.

Stdlib-only: ``core`` depends on nothing, and alice-console loads this file by
path.
"""

from __future__ import annotations

import os
import re
import secrets
from typing import Optional, Union

# What JavaScript's ``\s`` matches, which is how Claude Code splits. Python's
# ``\s`` differs (it has \x1c-\x1f and \x85, and lacks ﻿).
_SPACE = "\t\n\x0b\x0c\r    -     　﻿"
_AT = re.compile(rf"(?<![A-Za-z0-9_.+-])@(?=([^{_SPACE}]+))")
_PLAIN_NAME = re.compile(r"\w+[^\w\s/\\]*")

# Stands for an "@" the owner wrote. Made up anew by each process, so nobody
# else's text can contain it.
_OWN_AT = f"{secrets.token_hex(16)}"


def _names_nothing(token: str, cwd: Union[str, os.PathLike]) -> bool:
    """True when ``@token`` can't refer to anything seen from ``cwd``, like
    ``@types/node`` or ``@app.route("/")`` in some code."""
    # Claude Code drops trailing punctuation: up to the last ASCII \b.
    m = re.match(r".+\b", token, re.ASCII | re.DOTALL)
    name = m[0] if m else token
    if not name.isascii() or not name.isprintable() or re.search(r'^["/~]|^agent-|[:\\$%]', name):
        return False
    first = name.split("/")[0]
    if ".." in name.split("/"):
        return False
    return not any(os.path.lexists(os.path.join(cwd, n)) for n in (first, first.split("#")[0]))


def plain_mentions(text: str, cwd: Optional[Union[str, os.PathLike]] = None) -> str:
    """``text`` with a space after each ``@`` that Claude Code would treat as
    a file mention. ``@Name`` and e-mail addresses stay as they are.

    ``cwd``: where the harness will run, when known. Then ``@Name`` gets the
    space too if something there has that name, and a relative reference to
    nothing there (``@types/node``) stays as it is."""

    def fix(m: re.Match) -> str:
        plain = _PLAIN_NAME.fullmatch(m[1]) if cwd is None else _names_nothing(m[1], cwd)
        return "@" if plain else "@ "

    return _AT.sub(fix, text or "")


def own_mentions(text: str) -> str:
    """Mark the file references in ``text`` as the owner's own, so they keep
    working. Only for words the owner wrote, and only when building a prompt:
    the mark means nothing anywhere else."""
    return re.sub(r'@(?="[^"]+"|[^"\s])', _OWN_AT, text or "")


def settle_mentions(prompt: str, cwd: Optional[Union[str, os.PathLike]] = None) -> str:
    """The prompt as it goes to the harness: marked references work, all
    others are plain text."""
    return plain_mentions(prompt, cwd or os.getcwd()).replace(_OWN_AT, "@")
