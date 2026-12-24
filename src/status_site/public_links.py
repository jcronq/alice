"""Which address a link handed to the owner carries.

The status site is on the home network only. A host whose console can be
reached from anywhere puts the console's address in one line of
``status-server/console-url``, next to the site's key, for example
``https://console.example.com``. Links to things the console has a page for
then open there. Without the file, links carry the status site's own address.

It is a file, read on every use, because the site and the commands
(``status-review`` and the others) run in different containers, and neither
has to be restarted when it changes.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from urllib.parse import urlsplit

FILE = "console-url"
_CONSOLE_RE = re.compile(r"https?://[A-Za-z0-9.\-\[\]:]+")
_URL_RE = re.compile(r"https?://[^\s<>()\"'`]+", re.I)
_HOME_NAME_RE = re.compile(r"[^.]+|.*\.(?:local|lan|internal|localdomain|home\.arpa)", re.I)


def config_dir(status_dir: Path) -> Path:
    """Where the key and ``console-url`` are when only the status dir is known."""
    return Path(status_dir).parent / "status-server"


def console_url(folder: Path) -> str:
    """The console's address without a trailing slash; ``""`` when not set."""
    try:
        url = (Path(folder) / FILE).read_text(encoding="utf-8").strip().rstrip("/")
    except (OSError, UnicodeDecodeError):
        return ""
    return url if _CONSOLE_RE.fullmatch(url) else ""


def page_url(console: str, site: str, page: str = "") -> str:
    """The address of ``page`` (``review-<slug>``, ``chat``, ``bugs`` …, or
    ``""`` for the overview) on the console, else on the status site."""
    if not console:
        return f"{site.rstrip('/')}/" + (f"?p={page}" if page else "")
    if page.startswith("review-"):
        return f"{console}/review/{page[len('review-'):]}"
    if page in ("", "chat"):
        return f"{console}/#{page or 'tasks'}"
    return f"{console}/#page/{page}"


def home_only(text: str) -> list[str]:
    """The web addresses in ``text`` that only open on the home network."""
    out: list[str] = []
    for m in _URL_RE.finditer(str(text or "")):
        url = m[0].rstrip(".,;:!?*_")
        try:
            host = (urlsplit(url).hostname or "").rstrip(".")
        except ValueError:
            continue
        try:
            home = not ipaddress.ip_address(host).is_global
        except ValueError:
            home = bool(host) and _HOME_NAME_RE.fullmatch(host) is not None
        if home and url not in out:
            out.append(url)
    return out


def home_only_warning(text: str) -> str:
    """What to tell whoever wrote ``text``; ``""`` when every link is fine."""
    urls = home_only(text)
    if not urls:
        return ""
    return (
        f"warning: only opens on the home network: {', '.join(urls)}. A link sent to the owner "
        "must work away from home: give the public address, or attach the thing itself."
    )
