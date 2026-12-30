"""What somebody has said to Alice and she to them, kept for good: lossless, on their own storage.

Off by default. In voice.json, next to auth.json::

    "keep_audio": {"for": ["<console person>"], "folder": "/mnt/<private folder on the NAS>",
                   "buffer_gb": 2, "calls_with_notice": []}

Who and what, all of it decided here (docs/components/kept_audio.md):

* :func:`may` is the one question. The page's own engine, the app's, and :class:`calls.keep.Keep` for every
  line into the conversation on the server and for calls ask it, and nobody decides anything else;
* only for the people in ``for``: what they say on the page, in the app and on their own calls, and what
  she says to them there (``by``: "alice" in the record);
* never Fireside or table mode (:data:`MODES`), whatever the settings say;
* never a sentence that voice ID takes for somebody else it knows (:func:`somebody_else`);
* calls with anybody but the owner only for ``calls_with_notice``, and then only what is said
  after the notice was heard to the end (calls/keep.py).

Every clip is written to a buffer on this machine first. A thread of its own moves it to the
folder ten minutes later; nothing else ever touches the folder, so a conversation neither waits
for a NAS that is away nor fails because of it. When the buffer is full, new clips are NOT kept
until there is room again: nothing that was kept is ever deleted to make room. They are counted,
and the settings page says so.

    <buffer or folder>/<person>/<YYYY-MM-DD>/<id>.flac    16-bit, exactly the samples the server heard
    <buffer or folder>/<person>/<YYYY-MM-DD>/<id>.json    words, speaker, time, client (web / app / call); of a
                                                          call or conversation also which one, whose, and
                                                          whether it was private just then. ``conversation``
                                                          is the same for both sides of one

``<person>`` is who was signed in, or whose call it was, as they sign in to the console. Only they can
list, hear or delete what is in it (clips.py), and every function here that reads or deletes takes that
name. The owner is told how many clips the others have, nothing else.

Whoever deletes a private call in the console deletes its clips with it (:func:`delete_calls`).

The folder must hold a file :data:`MARKER`. Without it (the NAS isn't mounted, say) nothing is
written there: the empty folder behind a mount is on this machine's own disk.
"""
from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

log = logging.getLogger("alice-console.kept")

BUFFER = Path(os.environ.get(
    "ALICE_CONSOLE_KEPT_AUDIO_DIR",
    str(Path.home() / ".local/share/alice-console/kept-audio"))).expanduser()
#: Clip modes that may be kept for good: two of <alice-chat>, and the phone app's one. Fireside and table mode are not among
#: them and must not be: others are in the room who haven't agreed. A clip that doesn't say its
#: mode, or says one nobody here knows, may be from there.
MODES = ("ptt", "conv", "conversation")
#: What calls/keep.py calls its own. Only their list has such a clip: no voiceprint is made of it (clips.record).
SPOKEN = ("call", "conversation")
MARKER = ".alice-kept-audio"
BUFFER_GB = 2.0
MIN_FREE = 5 * 1024 ** 3     # the buffer never takes the last of this machine's disk
SETTLE_S = 600.0             # so long a clip stays here: what became of it is noted in the first minutes
EVERY_S = 30.0
DELETE_WAIT_S = 3.0          # "Delete all" waits this long for the NAS, then it is done later
FETCH_S = 4.0
_DAY = re.compile(r"\d{4}-\d\d-\d\d")
_FILE = re.compile(r"\d{8}T\d{6}-[0-9a-f]{8}\.[a-z0-9]{1,8}(?:\.part)?")


# ── the settings, and the rules ──

@dataclass(frozen=True)
class Settings:
    people: tuple[str, ...]
    folder: Path
    limit: int                         # of the buffer, bytes
    with_notice: tuple[str, ...] = ()


_warned = ""


def settings() -> Settings | None:
    """``None``: it isn't set up, or something about it is unclear."""
    global _warned
    from . import voice

    try:
        doc = json.loads(voice.SETTINGS_FILE.read_text())
        if not isinstance(doc, dict) or doc.get("keep_audio") is None:
            return None
        want = doc["keep_audio"]
        folder = Path(want["folder"])
        people, notice = want.get("for", []), want.get("calls_with_notice", [])
        if not folder.is_absolute() or not isinstance(people, list) or not isinstance(notice, list):
            raise ValueError
        return Settings(tuple(str(p) for p in people if p), folder,
                        int(max(0.0, float(want.get("buffer_gb", BUFFER_GB))) * 1024 ** 3),
                        tuple(str(p) for p in notice if p))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as e:
        if _warned != (why := type(e).__name__):
            _warned = why
            log.warning("kept audio: keep_audio in voice.json can't be used (%s), so nothing is kept for good", why)
        return None


def on_for(person: str) -> bool:
    s = settings()
    return bool(person) and s is not None and person in s.people


def signed_in(of: str) -> str:
    """The console person that clips.py calls ``of`` ("" there is the primary owner)."""
    from . import principals, voice

    return of or principals.primary(principals.REGISTRY.load(voice.SETTINGS_FILE.with_name("auth.json"))).id


def may(person: str, mode: Any, who: "dict[str, Any] | None" = None, me: "str | None" = None, *,
        among: tuple[str, ...] = MODES, with_notice: bool = False) -> bool:
    """May this be kept for good, as said by ``person``, or to them? ``mode``: as what, one of ``among``: what a
    page or an app may say of itself (:data:`MODES`), or what the engine knows (:data:`SPOKEN`). ``who``: what
    voice ID says, if it has said anything; ``me``: under which name they are enrolled. ``with_notice``: it is
    a call with somebody else, who has to have heard the notice."""
    on = on_with_notice if with_notice else on_for
    return mode in among and on(person) and not (who and somebody_else(who, enrolled_as(person) if me is None else me))


def owner(called: str) -> str:
    """Under which name the owner's own calls are kept: as they sign in to the console, if it is on for
    that. On calls they may go by another one (``called``)."""
    return me if on_for(me := signed_in("")) else called


def on_with_notice(person: str) -> bool:
    s = settings()
    return bool(person) and s is not None and person in s.with_notice


def somebody_else(verdict: dict[str, Any] | None, me: str) -> bool:
    """Does voice ID take this for a person it knows who isn't ``me`` (as enrolled; "": not
    enrolled)? In a sentence of several voices one is enough. A stranger or a television is
    nobody it knows, and it takes people for strangers too often to go by that."""
    from . import speaker

    v = verdict or {}
    names = [v.get("speaker"), *(t.get("speaker") for t in v.get("turns") or [])]
    known = set(speaker.enrolled()) - {me}
    return any(str(n or "").rpartition(":")[2] in known for n in names)


def enrolled_as(person: str) -> str:
    """Under which name this console person's voice is enrolled."""
    from . import speaker

    want = person.lower()
    return next((k for k, p in speaker.enrolled().items()
                 if want and want in (k, str(p.get("display") or "").lower())), "")


# ── which of her sentences belong to a conversation that is kept ──

PAUSE_S = 600.0              # so long nobody says anything: what comes then is another conversation
#: (person, client) → the conversation, when something was last said in it, and whether what they said last may be kept.
_talks: dict[tuple[str, str], dict[str, Any]] = {}


def they_spoke(person: str, client: str, may: bool) -> str:
    """They have said something on the page or in the app. ``may``: it is kept. Not in Fireside, say, or
    if it was somebody else: then what she answers isn't either. Returns which conversation it is."""
    t, now = _talks.get((person, client)), time.time()
    if t is None or now - t["at"] > PAUSE_S:
        t = _talks[person, client] = {"id": secrets.token_hex(8)}
    t |= {"at": now, "may": may}
    return t["id"]


def she_speaks(person: str, client: str, mode: str) -> str:
    """In which conversation she says this, on the page or in the app. "": it isn't kept. Only an answer
    to something that is kept is, so nothing she reads out before they have spoken, or after Fireside."""
    t, now = _talks.get((person, client)), time.time()
    if not may(person, mode) or t is None or not t["may"] or now - t["at"] > PAUSE_S:
        return ""
    t["at"] = now
    return t["id"]


def client_of(conn: Any) -> str:
    """A browser says from which page it comes, an app doesn't."""
    return "web" if conn.headers.get("origin") or conn.headers.get("referer") else "app"


# ── lossless ──

def pack(sound: bytes, suffix: str) -> tuple[bytes, str]:
    """→ FLAC, if it is 16-bit mono WAV and comes out of it the same to the last bit. Anything
    else stays exactly as it came."""
    import wave

    suffix = suffix.lower() if re.fullmatch(r"\.[a-z0-9]{1,8}", suffix.lower()) else ".bin"
    try:
        with wave.open(io.BytesIO(sound), "rb") as w:
            if w.getsampwidth() != 2 or w.getnchannels() != 1 or not w.getnframes():
                return sound, suffix
            rate, pcm = w.getframerate(), w.readframes(w.getnframes())
        flac = _flac(pcm, rate)
        if _unflac(flac) == (pcm, rate):
            return flac, ".flac"
        log.warning("kept audio: FLAC didn't give the same sound back; keeping it as it came")
    except ImportError:
        pass
    except Exception as e:  # noqa: BLE001 — not a WAV, or the encoder won't
        log.info("kept audio: kept as it came (%s)", type(e).__name__)
    return sound, suffix


def wav(pcm: bytes, rate: int) -> bytes:
    """16-bit mono samples, as they are."""
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def _flac(pcm: bytes, rate: int) -> bytes:
    import av
    import numpy as np

    x, buf = np.frombuffer(pcm, "<i2").reshape(1, -1), io.BytesIO()
    with av.open(buf, "w", format="flac", options={"metadata_header_padding": "0"}) as out:
        st = out.add_stream("flac", rate=rate, layout="mono", format="s16", options={"compression_level": "8"})
        for at in range(0, x.shape[1], 4096):
            frame = av.AudioFrame.from_ndarray(np.ascontiguousarray(x[:, at:at + 4096]), format="s16", layout="mono")
            frame.sample_rate, frame.pts = rate, at
            out.mux(st.encode(frame))
        out.mux(st.encode(None))
    return buf.getvalue()


def _unflac(data: bytes) -> tuple[bytes, int]:
    import av

    with av.open(io.BytesIO(data)) as f:
        rate = f.streams.audio[0].rate
        return b"".join(fr.to_ndarray().astype("<i2").tobytes() for fr in f.decode(audio=0)), rate


# ── the buffer, on this machine ──

_lock = threading.Lock()               # of the buffer. Never held while the folder is touched
_wake, _deleted = threading.Event(), threading.Event()
_state: dict[str, Any] = {"away": None, "full": False}      # away: None until the folder was looked for


def _of(person: str) -> Path:
    from .principals import ID_RE

    if not ID_RE.fullmatch(person):
        raise ValueError("no person's id")
    return BUFFER / person


def _people(names: Iterable[str]) -> list[str]:
    from .principals import ID_RE

    return sorted(n for n in names if ID_RE.fullmatch(n))


def _people_here() -> list[str]:
    return _people(p.name for p in BUFFER.iterdir() if p.is_dir()) if BUFFER.is_dir() else []


def _files(root: Path) -> Iterator[Path]:
    """Of one person: ``root`` is their folder."""
    for day in sorted(root.iterdir()) if root.is_dir() else ():
        if _DAY.fullmatch(day.name) and day.is_dir():
            yield from sorted(p for p in day.iterdir() if _FILE.fullmatch(p.name))


def _size(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return 0


def _note(person: str, **change: Any) -> dict[str, Any]:
    """Counts of theirs that outlive a restart: clips and bytes in the folder, clips that weren't kept,
    and what there is still to be deleted: everything (``delete``), or calls and clips (``gone``)."""
    from . import clips

    path = _of(person) / "state.json"
    try:
        d = json.loads(path.read_text())
    except (OSError, ValueError):
        d = {}
    d = {"count": 0, "bytes": 0, "missed": 0, "delete": False, "gone": [], **d}
    if change:
        d |= change
        clips._mkdir(BUFFER)
        clips._mkdir(path.parent)
        clips._write_600(path, json.dumps(d).encode())
    return d


def save(sound: bytes, suffix: str, meta: dict[str, Any], clip_id: str) -> bool:
    """Into the buffer, for ``meta["whose"]`` or else ``meta["person"]``. ``False``: there is no room, or it
    can't be written, or nobody knows whose it is. Never raises."""
    from . import clips

    try:
        s = settings()
        if s is None:
            return False
        mine = _of(who := str(meta.get("whose") or meta.get("person") or ""))
        data, suffix = pack(sound, suffix)
        doc = {"id": clip_id, "ts": time.time(), "bytes": len(data), **meta, "suffix": suffix}
        rec = json.dumps(doc).encode()
        with _lock:
            if any(_is_of(doc, g) for g in _gone):      # deleted while this was on its way here
                return False
            clips._mkdir(BUFFER)
            clips._mkdir(mine)
            used = sum(_size(p) for one in _people_here() for p in _files(BUFFER / one))
            full = (used + len(data) + len(rec) > s.limit
                    or shutil.disk_usage(BUFFER).free < MIN_FREE + len(data))
            if full:
                if not _state["full"]:
                    log.warning("kept audio: the buffer is full, so what is said now isn't kept until there is room")
                _state["full"] = True
                _note(who, missed=_note(who)["missed"] + 1)
                return False
            _state["full"] = False
            base = path_of(clip_id, who)
            clips._mkdir(base.parent)
            clips._write_600(base.with_suffix(suffix), data)
            clips._write_600(base.with_suffix(".json"), rec)
        return True
    except Exception as e:  # noqa: BLE001 — a conversation never fails because of this
        log.warning("kept audio: a clip couldn't be kept: %s", type(e).__name__)
        return False


def path_of(clip_id: str, person: str) -> Path:
    return _of(person) / f"{clip_id[:4]}-{clip_id[4:6]}-{clip_id[6:8]}" / clip_id


# ── a clip, or a private call, is deleted ──

#: The last ones, for clips that are still being made ready.
_gone: deque[dict[str, Any]] = deque(maxlen=50)


def _is_of(rec: Any, gone: dict[str, Any]) -> bool:
    """Is this clip one of those that ``gone`` is about? Not if it was said later."""
    try:
        return (bool(rec["call"]) and rec["whose"] == gone["whose"] and float(rec["ts"]) <= gone["at"]
                and (rec["call"] in gone["calls"] or gone["private"] and rec["private"] is True))
    except (KeyError, TypeError, ValueError):
        return False


def delete_calls(whose: str, calls: Iterable[str], *, private: bool = False) -> bool:
    """The sound and the words of these calls of that person; ``private``: and all else that they said in
    private. Here at once, on the NAS at once if it answers, else as soon as it does, also after a
    restart. Returns whether that is still to come. Raises ``OSError`` if it can't be done."""
    return _forget({"whose": whose, "calls": list(calls), "private": private, "at": time.time(), "ids": []})


def delete_clip(whose: str, clip_id: str) -> bool:
    """One clip of theirs, in the same way."""
    return _forget({"whose": whose, "calls": [], "private": False, "at": time.time(), "ids": [clip_id]})


def _forget(gone: dict[str, Any]) -> bool:
    who = gone["whose"]
    with _lock:
        d, here = _note(who), list(_files(_of(who)))
        for p in here:
            if p.suffix == ".json":
                try:
                    rec = json.loads(p.read_text())
                except ValueError:
                    continue
                if _is_of(rec, gone):
                    gone["ids"].append(p.stem)
        _gone.append(gone)
        there = settings() is not None or d["count"] > 0
        _deleted.clear()
        if there:                              # noted first: one of them may be on its way there just now
            _note(who, gone=[*d["gone"], gone])
        for p in here:
            if p.name.partition(".")[0] in gone["ids"]:
                p.unlink(missing_ok=True)
        _tidy(here)
    if there:
        _wake.set()
        _deleted.wait(DELETE_WAIT_S)
    return gone in _note(who)["gone"]


def _tidy(files: list[Path]) -> None:
    for day in {p.parent for p in files}:
        try:
            day.rmdir()
        except OSError:
            pass


def _is_gone(d: dict[str, Any], clip_id: str, rec: Any = None) -> bool:
    """Deleted, though the NAS may still have it. ``d``: their :func:`_note`."""
    return d["delete"] or any(clip_id in g["ids"] or _is_of(rec, g) for g in d["gone"])


# ── the folder. Only ``sweep``, ``fetch`` and ``newest`` touch it, each in a thread of its own ──

class Away(Exception):
    """The folder isn't there, or isn't the right one."""


def _open_folder(folder: Path) -> int:
    """Everything goes through this handle: if the NAS is unmounted meanwhile, nothing lands
    in the empty folder behind it."""
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as e:
        raise Away(type(e).__name__) from None
    try:
        os.stat(MARKER, dir_fd=fd)
    except OSError:
        os.close(fd)
        raise Away(f"no {MARKER} in it") from None
    return fd


@contextlib.contextmanager
def _theirs(root: int, person: str, *, make: bool = False) -> Iterator[int | None]:
    """That person's folder on the NAS. ``None``: they have none."""
    if make:
        try:
            os.mkdir(person, 0o700, dir_fd=root)
        except FileExistsError:
            pass
    try:
        fd = os.open(person, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
    except FileNotFoundError:
        yield None
        return
    try:
        yield fd
    finally:
        os.close(fd)


def _days(root: int, *, back: bool = False) -> Iterator[tuple[str, int]]:
    for name in sorted(os.listdir(root), reverse=back):
        if _DAY.fullmatch(name):
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
            try:
                yield name, fd
            finally:
                os.close(fd)


def _count(root: int | None) -> dict[str, int]:
    n = size = 0
    for _name, day in _days(root) if root is not None else ():
        for f in os.listdir(day):
            if _FILE.fullmatch(f) and not f.endswith(".part"):
                size += os.stat(f, dir_fd=day).st_size
                n += not f.endswith(".json")
    return {"count": n, "bytes": size}


def _write(data: bytes, name: str, day: int) -> None:
    """All of it or nothing under this name, and read back before the copy here goes."""
    part = f"{name}.part"
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600, dir_fd=day)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    finally:
        os.close(fd)
    with open(os.open(part, os.O_RDONLY, dir_fd=day), "rb") as fh:
        if fh.read() != data:
            raise OSError("it reads differently from what was written")
    os.replace(part, name, src_dir_fd=day, dst_dir_fd=day)


def _delete_all_there(root: int) -> None:
    """Only what was put there by this: the folder, its marker and anything else in it stay."""
    for name, day in _days(root):
        for f in os.listdir(day):
            if _FILE.fullmatch(f):
                os.unlink(f, dir_fd=day)
        try:
            os.rmdir(name, dir_fd=root)
        except OSError:                        # something else is in it
            pass


def _delete_calls_there(root: int, gone: list[dict[str, Any]]) -> None:
    """By their records. A clip that lost the NAS before its record was written goes by its name."""
    ids = {i for g in gone for i in g["ids"]}
    by_record = any(g["calls"] or g["private"] for g in gone)
    for name, day in _days(root):
        clips: dict[str, list[str]] = {}
        for f in os.listdir(day):
            if _FILE.fullmatch(f):
                clips.setdefault(f.partition(".")[0], []).append(f)
        for clip, files in clips.items():
            if clip not in ids:
                if not by_record:
                    continue
                try:
                    with open(os.open(f"{clip}.json", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=day), "rb") as fh:
                        rec = json.loads(fh.read())
                except (FileNotFoundError, ValueError):
                    continue
                if not any(_is_of(rec, g) for g in gone):
                    continue
            for f in sorted(files, key=lambda f: f.endswith(".json")):      # the record last, to find the rest by
                os.unlink(f, dir_fd=day)
        try:
            os.rmdir(name, dir_fd=root)
        except OSError:                        # there is more in it
            pass


def _move(root: int, files: list[Path]) -> int:
    """One clip, its sound and its record. Returns the bytes it takes there."""
    name, size = files[0].parent.name, 0
    try:
        os.mkdir(name, 0o700, dir_fd=root)
    except FileExistsError:
        pass
    day = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
    try:
        sent = {p: p.read_bytes() for p in files}
        for p, data in sent.items():
            _write(data, p.name, day)
            size += len(data)
        os.fsync(day)
    finally:
        os.close(day)
    with _lock:
        for p, data in sent.items():
            if p.exists() and p.read_bytes() != data:      # noted something just now: once more, later
                return -1
        for p in files:
            p.unlink(missing_ok=True)
        try:
            files[0].parent.rmdir()
        except OSError:
            pass
    return size


def sweep(now: float | None = None) -> int:
    """Delete there what is to be deleted, then move what is old enough. Returns how many clips
    were moved. Raises :class:`Away` or ``OSError`` when the folder can't be used."""
    s = settings()
    if s is None:
        return 0
    now = time.time() if now is None else now
    root = _open_folder(s.folder)
    try:
        # The first look, or it is back: there may be somebody of whom nothing is known here any more.
        look = _state["away"] is not False
        people = _people({*_people_here(), *(os.listdir(root) if look else ())})
        return sum(_sweep_one(root, person, now, look) for person in people)
    finally:
        os.close(root)


def _sweep_one(root: int, who: str, now: float, look: bool) -> int:
    d, moved = _note(who), 0
    with _theirs(root, who) as there:
        if d["delete"]:
            if there is not None:
                _delete_all_there(there)
            with _lock:
                _note(who, delete=False, count=0, bytes=0, gone=[])
            _deleted.set()
        elif gone := d["gone"]:
            if there is not None:
                _delete_calls_there(there, gone)
            found = _count(there)
            with _lock:                        # one may have been added meanwhile
                _note(who, gone=[g for g in _note(who)["gone"] if g not in gone], **found)
            _deleted.set()
        elif look and (found := _count(there)) != {k: d[k] for k in ("count", "bytes")}:
            with _lock:
                _note(who, **found)
    if d["delete"] or d["gone"]:
        try:
            os.rmdir(who, dir_fd=root)
        except OSError:                        # there is more in it, or there was none
            pass
    with _lock:
        clips: dict[str, list[Path]] = {}
        for p in _files(_of(who)):
            clips.setdefault(p.name.partition(".")[0], []).append(p)
    for files in clips.values():
        try:
            if now - max(p.stat().st_mtime for p in files) < SETTLE_S:
                continue
            if (d := _note(who))["delete"] or d["gone"]:       # just asked for; it may be this one
                _wake.set()
                break
            with _theirs(root, who, make=True) as there:
                size = _move(there, files)
        except FileNotFoundError:              # deleted here meanwhile
            continue
        if size >= 0:
            moved += 1
            with _lock:
                d = _note(who)
                _note(who, count=d["count"] + 1, bytes=d["bytes"] + size)
    return moved


def look_after() -> None:
    """One round. The buffer keeps everything until this works."""
    try:
        if n := sweep():
            log.info("kept audio: moved %d clip(s)", n)
        away = ""
    except (Away, OSError) as e:
        away = str(e) if isinstance(e, Away) else type(e).__name__
    if away and not _state["away"]:
        log.warning("kept audio: the folder can't be used (%s); clips wait on this machine", away)
    elif not away and _state["away"]:
        log.info("kept audio: the folder is back")
    _state["away"] = bool(away)


def start() -> None:
    def run() -> None:
        while True:
            try:
                look_after()
            except Exception as e:  # noqa: BLE001 — next time, then
                log.warning("kept audio: %s", type(e).__name__)
            _wake.wait(EVERY_S)
            _wake.clear()

    threading.Thread(target=run, name="kept-audio", daemon=True).start()


_fetching = threading.Semaphore(1)


def fetch(clip_id: str, suffix: str, person: str) -> bytes | None:
    """A file of a clip of theirs that has been moved. Raises :class:`Away` if it takes too long."""
    s = settings()
    if s is None or _is_gone(_note(person), clip_id):
        return None

    def read() -> bytes | None:
        root = _open_folder(s.folder)
        try:
            with _theirs(root, person) as there:
                return None if there is None else _read(there, f"{path_of(clip_id, person).parent.name}/{clip_id}{suffix}")
        finally:
            os.close(root)

    return _in_time(read)


def _read(folder: int, name: str) -> bytes | None:
    try:
        with open(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=folder), "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def newest(person: str, n: int) -> list[dict[str, Any]]:
    """The records of their last ``n`` clips, from here and from there, the newest first. Raises
    :class:`Away` if the NAS has some and doesn't answer."""
    out = here(person)
    s, d = settings(), _note(person)
    if s is not None and d["count"] and not d["delete"]:
        def read() -> list[bytes]:
            root, got = _open_folder(s.folder), []
            try:
                with _theirs(root, person) as there:
                    for _name, day in _days(there, back=True) if there is not None else ():
                        for f in sorted((f for f in os.listdir(day) if _FILE.fullmatch(f) and f.endswith(".json")), reverse=True):
                            got.append(_read(day, f) or b"")
                            if len(got) >= n:
                                return got
            finally:
                os.close(root)
            return got

        out += [r for r in map(_record, _in_time(read)) if r and not _is_gone(d, r["id"], r)]
    return sorted({r["id"]: r for r in out}.values(), key=lambda r: r["id"], reverse=True)[:n]


def here(person: str) -> list[dict[str, Any]]:
    with _lock:
        return [r for p in _files(_of(person)) if p.suffix == ".json" and (r := _record(p.read_bytes()))]


def _record(data: bytes) -> dict[str, Any] | None:
    try:
        rec = json.loads(data)
    except ValueError:
        return None
    return rec if isinstance(rec, dict) and isinstance(rec.get("id"), str) else None


def _in_time(job: Callable[[], Any]) -> Any:
    """A read from a NAS that has gone can hang for minutes. One may; the others don't wait."""
    if not _fetching.acquire(timeout=FETCH_S):
        raise Away("busy")
    got: list[Any] = []

    def run() -> None:
        try:
            got.append((True, job()))
        except Exception as e:  # noqa: BLE001 — for whoever asked
            got.append((False, e))
        finally:
            _fetching.release()

    t = threading.Thread(target=run, name="kept-audio-read", daemon=True)
    t.start()
    t.join(FETCH_S)
    if not got:
        raise Away("no answer")
    ok, x = got[0]
    if ok:
        return x
    raise x if isinstance(x, Away) else Away(type(x).__name__)


# ── for the settings page ──

def stats(person: str, *, others: bool = False) -> dict[str, Any]:
    """Counts only, and never from the folder itself: it may be away. ``others``: also how many clips
    everybody else has, together."""
    s, d = settings(), _note(person)
    mine = list(_files(_of(person)))
    out = {"on": on_for(person), "count": _clips(mine), "bytes": sum(map(_size, mine)),
           "limit_bytes": s.limit if s else 0, "there": d["count"], "there_bytes": d["bytes"],
           "with_notice": bool(s and s.with_notice), "away": s is None or _state["away"] is not False,
           "missed": d["missed"], "deleting": d["delete"]}
    if others:
        out["others"] = sum(_clips(_files(_of(p))) + _note(p)["count"] for p in _people_here() if p != person)
    return out


def _clips(files: Iterable[Path]) -> int:
    return sum(p.suffix != ".json" for p in files)


def delete_all(person: str) -> dict[str, Any]:
    """Everything of theirs. Here at once; there at once if it answers, else as soon as it does. Nothing new
    of theirs is moved before that."""
    with _lock:
        d, mine = _note(person), list(_files(_of(person)))
        n = _clips(mine)
        there = settings() is not None or d["count"] > 0
        _deleted.clear()
        if there or mine:
            _note(person, delete=there, missed=0)
        for p in mine:
            p.unlink(missing_ok=True)
        _tidy(mine)
        _state["full"] = False
    if there:
        _wake.set()
        _deleted.wait(DELETE_WAIT_S)
    return {"deleted": n + d["count"], "later": _note(person)["delete"]}
