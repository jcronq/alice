"""Fetch one book's .torrent from MyAnonamouse and drop it in the seedbox watch folder.

Written to be read top to bottom by a human before it is ever run.

Usage:
    python -m alice_mam.mam_fetch "<title>" "<author>" [--allow-non-freeleech]

What it does, in order:
    1. Reads mam_id from the cookie state file if present, else from
       ~/.alice-secrets/mam.yaml. If MAM rotates mam_id (Set-Cookie on any
       response), the new value is saved to the state file, mode 0600.
    2. One POST to MAM's JSON search endpoint, with "<title> <author>" as given.
    3. Picks the most-seeded English ebook that is freeleech (any, with the flag).
    4. One GET to download that .torrent.
    5. Hands it to the seedbox watch folder via the media server (ssh + rclone),
       the same destination acquire.py uses.

Limits, kept in a ledger file so they hold across runs:
    - at most 1 search and 1 download per run;
    - a random 40-80 s gap since the previous MAM request (any run);
    - at most DAILY_CAP MAM requests in any 24 hours.
Any non-200 (401/403 included) stops the run. No retries, no session refresh.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import requests
import yaml

SECRETS_PATH = Path("~/.alice-secrets/mam.yaml").expanduser()
# ~/.alice-secrets is read-only in the container, so rotated cookies live here.
COOKIE_STATE_PATH = Path("~/alice-mind/inner/state/mam-cookie.json").expanduser()
LEDGER_PATH = Path("~/alice-mind/inner/state/mam-ledger.json").expanduser()
SEARCH_URL = "https://www.myanonamouse.net/tor/js/loadSearchJSONbasic.php"
DOWNLOAD_URL = "https://www.myanonamouse.net/tor/download.php"
USER_AGENT = "alice-mam-fetch/1.0 (personal script)"

GAP_SECONDS = (40, 80)
DAILY_CAP = 10
TIMEOUT_SECONDS = 30

EBOOKS_CATEGORY = 14
EBOOK_FILETYPES = {"epub", "pdf", "mobi"}

# Same destination as acquire.send_to_seedbox_via_rclone (the live path).
BRIDGE_HOST = "cronqj@10.20.30.52"
RCLONE_CONFIG = "/home/cronqj/.config/rclone/rclone.conf"
SEEDBOX_WATCH = "seedbox:/home/prometheansun/watch/qbittorrent/"


class MamError(RuntimeError):
    """MAM gave an unexpected answer, or a limit would be exceeded. Stop the run."""


class MamAuthError(MamError):
    """MAM rejected the session (HTTP 401/403). The mam_id needs replacing by hand."""


class MamClient:
    """A requests session that enforces the ledger limits before every call.

    Error messages never include URLs (the download URL holds a per-user hash)
    or any part of the cookie.
    """

    def __init__(self, mam_id: str, session=None, ledger_path: Path = LEDGER_PATH,
                 cookie_state_path: Path = COOKIE_STATE_PATH,
                 sleep=time.sleep, clock=time.time, uniform=random.uniform):
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.mam_id = mam_id
        self.ledger_path = ledger_path
        self.cookie_state_path = cookie_state_path
        self.sleep, self.clock, self.uniform = sleep, clock, uniform
        self.kinds_used: set[str] = set()

    def _recent_requests(self) -> list[float]:
        if not self.ledger_path.exists():
            return []
        stamps = json.loads(self.ledger_path.read_text()).get("requests", [])
        return [t for t in stamps if self.clock() - t < 24 * 3600]

    def _record(self, stamps: list[float]) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        self.ledger_path.write_text(json.dumps({"requests": stamps}))

    def request(self, kind: str, method: str, url: str, **kwargs):
        if kind in self.kinds_used:
            raise MamError(f"refusing a second {kind} request in one run")
        stamps = self._recent_requests()
        if len(stamps) >= DAILY_CAP:
            raise MamError(f"daily cap reached ({DAILY_CAP} MAM requests in 24h)")
        if stamps:
            wait = self.uniform(*GAP_SECONDS) - (self.clock() - max(stamps))
            if wait > 0:
                self.sleep(wait)
        # Recorded before sending, so a failed request still counts.
        self.kinds_used.add(kind)
        self._record(stamps + [self.clock()])
        try:
            # An explicit Cookie header means requests ignores its cookie jar,
            # so exactly one mam_id (ours) is ever sent. Redirects are not
            # followed: a 3xx would be a second, unledgered request.
            resp = self.session.request(method, url, timeout=TIMEOUT_SECONDS, allow_redirects=False,
                                        headers={"Cookie": f"mam_id={self.mam_id}"}, **kwargs)
        except requests.RequestException as exc:
            # requests' own message would include the URL, so it is dropped.
            raise MamError(f"{kind} request failed: {type(exc).__name__}") from None
        # MAM rotates mam_id via Set-Cookie. Use the new value for the next
        # request and save it so it survives to the next run.
        rotated = resp.cookies.get("mam_id")
        if rotated and rotated != self.mam_id:
            self.mam_id = rotated
            save_mam_id(rotated, self.cookie_state_path, self.clock())
        if resp.status_code in (401, 403):
            raise MamAuthError(f"{kind}: MAM returned HTTP {resp.status_code}, mam_id rejected")
        if resp.status_code != 200:
            raise MamError(f"{kind}: MAM returned HTTP {resp.status_code}")
        return resp


def load_mam_id(state_path: Path = COOKIE_STATE_PATH, seed_path: Path = SECRETS_PATH) -> str:
    """The latest rotated value if one was saved, else the seed in mam.yaml."""
    if state_path.exists():
        data, path = json.loads(state_path.read_text()), state_path
    else:
        data, path = yaml.safe_load(seed_path.read_text()), seed_path
    mam_id = data.get("mam_id") if isinstance(data, dict) else None
    if not isinstance(mam_id, str) or not mam_id.strip():
        raise ValueError(f"no mam_id in {path}")
    return mam_id.strip()


def save_mam_id(mam_id: str, state_path: Path, now: float) -> None:
    """Write atomically with mode 0600: temp file, then rename over the old one."""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump({"mam_id": mam_id, "saved_at": now}, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, state_path)


def search(client: MamClient, query: str) -> list[dict]:
    body = {
        "tor": {
            "text": query,
            "srchIn": ["title", "author"],
            "searchType": "all",
            "searchIn": "torrents",
            "cat": ["0"],
            "main_cat": [EBOOKS_CATEGORY],
            "sortType": "seedersDesc",
            "startNumber": "0",
        },
        "thumbnail": "false",
    }
    payload = client.request("search", "POST", SEARCH_URL, json=body).json()
    if "data" in payload:
        return payload["data"]
    # MAM reports "no hits" as {"error": "Nothing returned, out of 0"}.
    if "Nothing returned" in str(payload.get("error", "")):
        return []
    raise MamError(f"unexpected search response with keys {sorted(payload)}")


def is_freeleech(row: dict) -> bool:
    return any(str(row.get(k)).lower() in ("1", "true") for k in ("free", "fl_vip", "personal_freeleech"))


def is_english_ebook(row: dict) -> bool:
    filetypes = set(str(row.get("filetype", "")).lower().split())
    # Rows without a language code are kept; older uploads often lack one.
    lang = str(row.get("lang_code") or "eng").strip().lower()  # MAM sends "ENG"
    return lang == "eng" and bool(filetypes & EBOOK_FILETYPES)


def pick(rows: list[dict], allow_non_freeleech: bool = False) -> dict | None:
    usable = [r for r in rows if is_english_ebook(r)]
    usable.sort(key=lambda r: int(r.get("seeders") or 0), reverse=True)
    for row in usable:
        if allow_non_freeleech or is_freeleech(row):
            return row
    return None


def download_torrent(client: MamClient, row: dict) -> bytes:
    url = f"{DOWNLOAD_URL}/{row['dl']}" if row.get("dl") else DOWNLOAD_URL
    data = client.request("download", "GET", url, params={"tid": row["id"]}).content
    # A real .torrent is a bencoded dict, so it starts with b"d". Anything
    # else (e.g. an HTML login page served with 200) is not a torrent.
    if not data.startswith(b"d"):
        raise MamError(f"download for torrent id {row['id']} did not return a .torrent file")
    return data


def send_to_seedbox(torrent: bytes, name: str, run=subprocess.run) -> str:
    stem = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48] or "alice-mam"
    staged = f"/tmp/{stem}.torrent"
    remote = f"{SEEDBOX_WATCH}{stem}.torrent"
    remote_cmd = (
        f"cat > {shlex.quote(staged)} && "
        f"rclone --config {RCLONE_CONFIG} copyto {shlex.quote(staged)} {shlex.quote(remote)} --no-traverse; "
        f"rc=$?; rm -f {shlex.quote(staged)}; exit $rc"
    )
    result = run(["ssh", "-o", "BatchMode=yes", BRIDGE_HOST, remote_cmd],
                 input=torrent, capture_output=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"seedbox handoff failed rc={result.returncode}: {result.stderr[:300]!r}")
    return remote


def summarize(row: dict) -> dict:
    fields = ("id", "title", "seeders", "size", "filetype")
    return {key: row.get(key) for key in fields} | {"freeleech": is_freeleech(row)}


def fetch(title: str, author: str, allow_non_freeleech: bool = False,
          client: MamClient | None = None, run=subprocess.run) -> dict:
    client = client or MamClient(load_mam_id())
    rows = search(client, f"{title} {author}".strip())
    chosen = pick(rows, allow_non_freeleech)
    if chosen is None:
        usable = [summarize(r) for r in rows if is_english_ebook(r)]
        return {"sent": False, "reason": "no_freeleech" if usable else "no_candidates",
                "raw_rows": len(rows), "top3": usable[:3]}
    torrent = download_torrent(client, chosen)
    dest = send_to_seedbox(torrent, f"{title}-{chosen['id']}", run=run)
    return {"sent": True, "chosen": summarize(chosen), "dest": dest}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m alice_mam.mam_fetch")
    parser.add_argument("title")
    parser.add_argument("author")
    parser.add_argument("--allow-non-freeleech", action="store_true",
                        help="allow a pick that is not freeleech")
    args = parser.parse_args(argv)
    try:
        result = fetch(args.title, args.author, args.allow_non_freeleech)
    except MamAuthError as exc:
        print(f"AUTH ERROR: {exc}", file=sys.stderr)
        return 3
    except MamError as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 4
    print(json.dumps(result, indent=2))
    if result["sent"]:
        return 0
    return 1 if result["reason"] == "no_freeleech" else 2


if __name__ == "__main__":
    raise SystemExit(main())
