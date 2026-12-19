"""Secret redaction + truncation for the console's thinking/tool trace.

The owner's alice-console can show Alice's thinking text and each tool
call (name, inputs, short result) — see :class:`pipeline.drafts.
DraftStreamer` ``trace`` mode. Tool inputs and results routinely carry
credentials (``curl -H 'Authorization: Bearer …'``, ``sshpass -p``,
``.env`` reads), so everything goes through :func:`redact_text` /
:func:`preview` here before it leaves the daemon.

Best-effort by nature (a regex can't know every secret format), so the
rules lean towards over-masking: any value under a secret-looking key,
any known token shape, any ``Bearer``/``Basic`` credential, URL
userinfo, PEM private-key blocks, and long opaque high-entropy strings.

Stdlib only; never raises.
"""

from __future__ import annotations

import json
import re
from typing import Any

__all__ = [
    "MASK",
    "preview",
    "redact_text",
    "redact_value",
    "truncate",
]

MASK = "[REDACTED]"

# Keys whose *value* is a secret, wherever they appear (JSON, env, CLI
# flags, HTTP headers). Word parts must be separator-delimited
# (``db_password``, ``X-Api-Key``, ``GITHUB_TOKEN``) or a known camelCase
# compound (``accessToken``) so prose like "authors" isn't a key.
_SECRET_WORD = (
    r"(?:api[_-]?key|apikey|access[_-]?key|secret|token|passw(?:or)?d|passwd|pwd|"
    r"credentials?|private[_-]?key|session[_-]?id|cookie|auth|authorization|"
    r"signature|bearer|"
    r"(?:access|refresh|auth|id|api|bot|app|client|user|admin|secret)"
    r"(?:token|secret|key|password))"
)
_SECRET_KEY = rf"(?:[A-Za-z0-9]+[_.-])*{_SECRET_WORD}(?:[_.-][A-Za-z0-9]+)*"
_SECRET_KEY_RE = re.compile(rf"^{_SECRET_KEY}$", re.IGNORECASE)
_VALUE = r"""(?:"[^"\n]*"|'[^'\n]*'|[^\s,;&|'"}\])]+)"""

_PATTERNS: list[tuple[re.Pattern[str], Any]] = [
    # PEM private keys (whole block, or a truncated head).
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
            re.DOTALL,
        ),
        MASK,
    ),
    # Bearer / Basic credentials (the value must look like a token, not
    # an English word: digits or base64/url punctuation, or long).
    (
        re.compile(
            r"\b([Bb]earer|Basic)(\s+)"
            r"(?=[A-Za-z0-9._~+/=-]*[0-9._~+/=-]|[A-Za-z0-9._~+/=-]{20,})"
            r"[A-Za-z0-9._~+/=-]{8,}"
        ),
        rf"\1\2{MASK}",
    ),
    # key=value, key: value, "key": "value" with a secret-looking key.
    (
        re.compile(rf"""(?i)(\b["']?{_SECRET_KEY}["']?)(\s*[:=]\s*)(?!["']?\[REDACTED\]){_VALUE}"""),
        rf"\1\2{MASK}",
    ),
    # --password value / -token value style CLI flags.
    (
        re.compile(rf"""(?i)(\s--?{_SECRET_KEY})(\s+)(?!-)(?!["']?\[REDACTED\]){_VALUE}"""),
        rf"\1\2{MASK}",
    ),
    # CLI password flags: sshpass -p X, curl -u user:pass.
    (re.compile(r"(\bsshpass\s+-p\s*)(\S+)"), rf"\1{MASK}"),
    (re.compile(r"(\s-u\s+['\"]?)([^\s:'\"]+):([^\s'\"]+)"), rf"\1\2:{MASK}"),
    # URL userinfo: scheme://user:pass@host
    (re.compile(r"([a-z][a-z0-9+.-]*://[^/\s:@]+):([^/\s@]+)@", re.IGNORECASE), rf"\1:{MASK}@"),
    # Known token shapes.
    (re.compile(r"\bsk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{16,}"), MASK),  # OpenAI / Anthropic / Stripe
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"), MASK),  # GitHub
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), MASK),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"), MASK),  # Slack
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), MASK),  # AWS access key id
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), MASK),  # Google API key
    (re.compile(r"\bhf_[A-Za-z0-9]{20,}"), MASK),  # Hugging Face
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}"), MASK),  # GitLab
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), MASK),  # JWT
    # Long opaque mixed-case alphanumerics (unknown vendors' API keys).
    # Lowercase hex (git SHAs, sha256 sums) is deliberately left alone.
    (
        re.compile(
            r"(?<![A-Za-z0-9/_.-])(?=[A-Za-z0-9+_-]*\d)(?=[A-Za-z0-9+_-]*[a-z])"
            r"(?=[A-Za-z0-9+_-]*[A-Z])[A-Za-z0-9+_-]{32,}={0,2}(?![A-Za-z0-9/_.-])"
        ),
        MASK,
    ),
]


def redact_text(text: Any) -> str:
    """Return ``text`` with every recognised secret replaced by :data:`MASK`."""
    try:
        s = text if isinstance(text, str) else str(text)
        for pat, repl in _PATTERNS:
            s = pat.sub(repl, s)
        return s
    except Exception:  # noqa: BLE001 — never break the trace
        return MASK


def redact_value(value: Any, _depth: int = 0) -> Any:
    """Recursively redact a JSON-ish value: secret-keyed entries are
    masked outright, strings are scrubbed with :func:`redact_text`."""
    if _depth > 12:
        return "…"
    if isinstance(value, dict):
        out: dict = {}
        for k, v in value.items():
            if isinstance(k, str) and _SECRET_KEY_RE.match(k) and v not in (None, "", False):
                out[k] = MASK
            else:
                out[k] = redact_value(v, _depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_value(v, _depth + 1) for v in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def truncate(s: str, cap: int) -> str:
    """Cap ``s`` at ``cap`` characters with an explicit marker."""
    if cap <= 0 or len(s) <= cap:
        return s
    return s[:cap] + f"\n… [truncated {len(s) - cap:,} more chars]"


def _content_text(value: Any) -> Any:
    """Flatten tool-result content blocks (Anthropic ``[{type:text}]``,
    pi ``{content:[…], details}``) to plain text; leave others alone."""
    if isinstance(value, dict) and isinstance(value.get("content"), list):
        value = value["content"]
    if isinstance(value, list) and value and all(isinstance(b, dict) and "type" in b for b in value):
        parts = []
        for b in value:
            if b.get("type") == "text":
                parts.append(str(b.get("text") or ""))
            elif b.get("type") == "image":
                parts.append("[image]")
            else:
                parts.append(f"[{b.get('type')}]")
        return "\n".join(parts)
    return value


def preview(value: Any, cap: int) -> str:
    """Redacted, truncated, human-readable rendering of a tool input or
    result. Dicts become indented JSON; strings stay as-is."""
    try:
        value = redact_value(_content_text(value))
        if isinstance(value, str):
            s = value
        else:
            s = json.dumps(value, ensure_ascii=False, indent=1, default=str)
        # Re-scrub the serialised form: catches secrets split across
        # nested keys that only line up as ``key": "value`` in JSON.
        return truncate(redact_text(s), cap)
    except Exception:  # noqa: BLE001
        return MASK
