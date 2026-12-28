"""What the shadow may never open, by name, and what a key looks like, for the
output of its shell. Standard library only: :mod:`.shell_box` loads it by path."""

from __future__ import annotations

import re

_ID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_PRIVATE = re.compile(
    r"/(?:\.alice-secrets|\.ssh|\.gnupg|\.codex|\.pi|\.aws|\.kube|\.docker|\.config/gh|private[^/]*|\.?secrets|\.?credentials)(?:/|$)"
    # Claude Code's own sessions: the real answer to this turn is in there. They
    # also lie elsewhere, as copies and as what it wrote for a worker.
    r"|/host-(?:claude|codex)(?:/|$)"
    r"|/[^/]*claude[^/]*/(?:projects|sessions|todos|tasks|file-history|shell-snapshots|paste-cache|backups|history\.jsonl)(?:/|$)"
    r"|/projects/-[^/]+(?:/|$)|/sm-dispatcher-spawns(?:/|$)|/context-rewind-backup[^/]*(?:/|$)"
    rf"|/(?:{_ID}|agent-[0-9a-f]+|spawn-[0-9-]+)\.jsonl[^/]*$"
    r"|/[^/]*(?:credential|secret|token|password)[^/]*(?<!\.md)(?<!\.py)$"
    r"|/[^/]*(?:\.env|\.envrc|\.pem|\.p12|\.pfx|\.p8|\.jks|\.keystore|\.kdbx|[._-]key)(?:\.[^/.]*)?$"
    r"|/(?:id_(?:rsa|dsa|ecdsa|ed25519)[^/]*|\.netrc|\.npmrc|\.pypirc|\.pgpass|cookies\.(?:txt|sqlite)|docker-compose\.override\.[^/]*)$",
    re.I,
)
_NOT_FILES = ("/proc", "/sys", "/dev", "/run")

HIDDEN = "[key withheld]"
# A file's name doesn't always tell. Known kinds of keys, and a long value with
# letters and digits behind a word for one. Bounded, or a long line would take minutes.
_KEYS = re.compile(
    r"(?:(?<![A-Za-z0-9])|(?<=\\[nrt]))(?:"  # also after a line's end as JSON writes it
    r"sk-[\w-]{20,}|(?:gh[pousr]_|github_pat_|hf_|xox[abeprs]-|glpat-)[\w-]{16,}|AKIA[0-9A-Z]{16}\b"
    r"|AIza[\w-]{35}|GOCSPX-[\w-]{20,}|ya29\.[\w-]{20,}|eyJ[\w-]{10,3000}\.eyJ[\w-]{10,3000}\.[\w-]{10,3000})"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----(?:(?!-----END)[\s\S])*(?:-----END [A-Z ]*-----)?"
    r"|(?<=://)[^\s/:@\"']{1,60}:[^\s/@\"'${}<>]{6,300}(?=@)"
    r"|(?i:(?<=bearer )|(?<=basic ))(?=[^\s\"']{0,200}\d)[\w+/=.~-]{16,}"
)
_NAMED = re.compile(
    r"((?i:password|passwd|secret|token|api[_-]?key|credential)[\w-]{0,40}[\"']?\s{0,9}[:=]\s{0,9}[\"']?)"
    r"(?=[\w+/=~-]{0,200}\d)(?=[\w+/=~-]{0,200}[A-Za-z])[\w+/=~-]{16,}(?![\w(.\[])"
)


def within(full: str, places: "tuple[str, ...] | list[str]") -> bool:
    return any(full == p or full.startswith(f"{p.rstrip('/')}/") for p in places)


def withheld(full: str) -> bool:
    """``full`` is absolute, and its links have been followed."""
    return within(full, _NOT_FILES) or bool(_PRIVATE.search(full))


def without_keys(text: str) -> str:
    return _NAMED.sub(rf"\1{HIDDEN}", _KEYS.sub(HIDDEN, text))
