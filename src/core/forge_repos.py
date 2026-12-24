"""Which GitHub repos Alice's forge/status/poller services target.

Historically the repo slugs (``jcronq/alice`` and friends) were hardcoded
in a dozen modules. This module is the single, stdlib-only resolver.

Resolution order (first hit wins), per value:

1. Environment variable (see below), falling back to the same key in
   ``alice.env`` (``$ALICE_CONFIG``, default ``~/.config/alice/alice.env``).
   The file fallback matters because the daemons parse ``alice.env`` into
   a private dict rather than exporting it, and compose does not forward
   these keys, so the env var alone is often absent inside the container.
2. ``<mind>/config/alice.config.json`` -> ``"forge"`` block.
3. Nothing: raise :class:`ForgeNotConfigured`. There is deliberately no
   built-in default, so a fork never silently targets someone else's repos.

======================  ===========================  ==================
Value                   Env var                      ``forge`` key
======================  ===========================  ==================
all watched repos       ``ALICE_FORGE_REPOS`` (csv)  ``repos`` (list)
primary repo            ``ALICE_FORGE_REPO``         ``primary`` (str)
bug-fix / mud repo      ``ALICE_BUG_FIX_REPO``       ``bug_fix_repo``
trusted GitHub logins   ``ALICE_TRUSTED_AUTHORS``    ``trusted_authors``
bug-fix reporters       ``ALICE_BUG_FIX_TRUSTED_     ``bug_fix_trusted_
                        REPORTERS`` (optional)       reporters`` (optional)
======================  ===========================  ==================

``trusted_authors`` is the set of GitHub logins whose issues/comments the
state machine will act on; there is no default. ``bug_fix_trusted_reporters``
is optional and falls back to ``trusted_authors``.

If only the repo list is set, the primary is its first entry.
Example (``alice.config.json``)::

    {"forge": {"repos": ["me/alice", "me/other"], "primary": "me/alice"}}
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Callable, Optional, TypeVar

class ForgeNotConfigured(RuntimeError):
    """Raised when a forge repo setting has no env var or config value."""


_T = TypeVar("_T")


def unless_unset(resolve: Callable[[], _T], empty: _T) -> _T:
    """``resolve()``, or ``empty`` when the owner has not configured GitHub.

    For module-level defaults in code that also runs on installs without
    GitHub: chatting must not crash at import because no repositories are
    named. Empty still means "no repository" and "trust nobody", never
    someone else's.
    """
    try:
        return resolve()
    except ForgeNotConfigured:
        return empty


_SLUG_RE = re.compile(r"^[\w.-]+/[\w.-]+$")


def _missing(what: str, env: str, key: str) -> ForgeNotConfigured:
    return ForgeNotConfigured(
        f"{what} is not configured. Set {env} in alice.env, or add "
        f'"forge": {{"{key}": ...}} to <mind>/config/alice.config.json '
        "(see core/forge_repos.py)."
    )


def _valid(slugs: Any) -> tuple[str, ...]:
    if isinstance(slugs, str):
        slugs = slugs.split(",")
    if not isinstance(slugs, (list, tuple)):
        return ()
    out: list[str] = []
    for s in slugs:
        s = str(s).strip()
        if not _SLUG_RE.match(s):
            continue
        owner, _, name = s.partition("/")
        if owner in (".", "..") or name in (".", ".."):
            continue
        if s in out:
            continue
        out.append(s)
    return tuple(out)


_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\[bot\])?$")


def _valid_logins(logins: Any) -> frozenset[str]:
    if isinstance(logins, str):
        logins = logins.split(",")
    if not isinstance(logins, (list, tuple)):
        return frozenset()
    out = set()
    for raw in logins:
        login = str(raw).strip().lstrip("@")
        if _LOGIN_RE.match(login):
            out.add(login)
    return frozenset(out)


def _env(name: str) -> str:
    """``os.environ[name]``, else ``name`` from ``alice.env``, else ``""``.

    When reading from the file, honors shell-style inline ``#`` comments
    (``FOO=bar  # note`` -> ``bar``) but preserves ``#`` inside quoted
    values. Also uses the opening quote to locate the matching close
    quote, so trailing junk after a quoted value is discarded.
    """
    val = os.environ.get(name, "")
    if val:
        return val
    path = Path(
        os.environ.get("ALICE_CONFIG")
        or os.path.expanduser("~/.config/alice/alice.env")
    )
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return ""
    for raw in lines:
        line = raw.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep or key.strip() != name:
            continue
        value = value.lstrip()
        if value.startswith(('"', "'")):
            quote = value[0]
            close = value.find(quote, 1)
            if close != -1:
                return value[1:close]
            return value[1:]
        return value.split("#", 1)[0].rstrip()
    return ""


def _forge_block(mind: Optional[os.PathLike] = None) -> dict:
    base = Path(mind) if mind else Path(
        os.environ.get("ALICE_MIND", os.path.expanduser("~/alice-mind"))
    )
    try:
        data = json.loads((base / "config" / "alice.config.json").read_text())
    except (OSError, ValueError):
        return {}
    block = data.get("forge") if isinstance(data, dict) else None
    return block if isinstance(block, dict) else {}


def forge_repos(mind: Optional[os.PathLike] = None) -> tuple[str, ...]:
    env = _valid(_env("ALICE_FORGE_REPOS"))
    if env:
        return env
    cfg = _valid(_forge_block(mind).get("repos"))
    if cfg:
        return cfg
    raise _missing("Forge repo list", "ALICE_FORGE_REPOS", "repos")


def primary_repo(mind: Optional[os.PathLike] = None) -> str:
    env = _valid(_env("ALICE_FORGE_REPO"))
    if env:
        return env[0]
    block = _forge_block(mind)
    cfg = _valid(block.get("primary"))
    if cfg:
        return cfg[0]
    env_list = _valid(_env("ALICE_FORGE_REPOS"))
    if env_list:
        return env_list[0]
    cfg_list = _valid(block.get("repos"))
    if cfg_list:
        return cfg_list[0]
    raise _missing("Primary forge repo", "ALICE_FORGE_REPO", "primary")


def bug_fix_repo(mind: Optional[os.PathLike] = None) -> str:
    env = _valid(_env("ALICE_BUG_FIX_REPO"))
    if env:
        return env[0]
    cfg = _valid(_forge_block(mind).get("bug_fix_repo"))
    if cfg:
        return cfg[0]
    raise _missing("Bug-fix repo", "ALICE_BUG_FIX_REPO", "bug_fix_repo")


def trusted_authors(mind: Optional[os.PathLike] = None) -> frozenset[str]:
    """GitHub logins whose issues/comments Alice's state machine acts on."""
    env = _valid_logins(_env("ALICE_TRUSTED_AUTHORS"))
    if env:
        return env
    cfg = _valid_logins(_forge_block(mind).get("trusted_authors"))
    if cfg:
        return cfg
    raise _missing("Trusted authors", "ALICE_TRUSTED_AUTHORS", "trusted_authors")


def bug_fix_trusted_reporters(mind: Optional[os.PathLike] = None) -> tuple[str, ...]:
    """Bug-fix dispatcher reporters; falls back to :func:`trusted_authors`."""
    env = _valid_logins(_env("ALICE_BUG_FIX_TRUSTED_REPORTERS"))
    if env:
        return tuple(sorted(env))
    cfg = _valid_logins(_forge_block(mind).get("bug_fix_trusted_reporters"))
    if cfg:
        return tuple(sorted(cfg))
    return tuple(sorted(trusted_authors(mind)))
