#!/usr/bin/env python3
"""On a console host, called by say-as.sh: this machine's words for the voice (backend/say_as.py).

One argument, base64 of a JSON list: [], [word, how] or ["-", word]. What was done goes to
stderr; to stdout goes a WAV of the word in a sentence, if there is something to hear.
"""
import base64
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import say_as, voice  # noqa: E402

FILE = voice.SETTINGS_FILE.with_name("say-as.json")


def tell(*what: object) -> None:
    print(*what, file=sys.stderr)


def main() -> int:
    args = json.loads(base64.b64decode(sys.argv[1]))
    own = json.loads(FILE.read_text()) if FILE.exists() else {}
    if not args:
        for word, how in own.items():
            tell(f"{word}: {how}")
        tell(f"{len(own)} of this machine's own, {len(json.loads(say_as.SHIPPED.read_text()))} that come with the repo")
        return 0
    drop = args[0] == "-"
    word, how = (args[1], "") if drop else args
    word = word.strip().lower()
    if drop:
        if own.pop(word, None) is None:
            tell(f"{word}: not one of this machine's own")
            return 1
    else:
        own[word] = how.strip()
        try:
            say_as.Words({word: how.strip()})
            sounds = say_as.Words({word: how.strip()}).phonemes(word, lambda t: t)[0]
        except (ValueError, IndexError):
            sounds = ""
        if not sounds.strip():
            tell(f"{how!r} is nothing that can be said")
            return 1
    before = after = None
    local = voice.VOICE_BACKEND == "local"
    if local:
        k = voice.KokoroTTS()
        phonemize = lambda t: k._load().tokenizer.phonemize(t, "en-us")  # noqa: E731
        before = say_as.words(FILE).phonemes(word, phonemize)[0]
        if how.startswith("/"):
            odd = {c for c in how if c not in k._load().tokenizer.vocab and c not in "/[]{} 0123456789"}
            if odd:
                tell("Kokoro has no sound for", " ".join(sorted(odd)))
                return 1
    fresh = FILE.with_name(FILE.name + ".tmp")
    FILE.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(own, f, indent=1, ensure_ascii=False)
    os.replace(fresh, FILE)
    if local:
        after = say_as.words(FILE).phonemes(word, phonemize)[0].replace(say_as.MARK, "")
        sys.stdout.buffer.write(k.synth(f"{word.capitalize()}. That is how I say {word} now."))
        before = before.replace(say_as.MARK, "")
    tell(f"{word}: {'as it comes' if drop else how}" + (f"   {before} → {after}" if local else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
