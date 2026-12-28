"""Her name, when the recogniser has written another for it.

Parakeet, the usual one, takes no hints. So this puts it right, but only where
somebody is being addressed: "I met Ellis yesterday" is about somebody else.
"""
from __future__ import annotations

import re

_HEARD = r"(?:ellis|elis|allis|alis|alys|ellice)"
_HELLO = r"(?:hey|hi|hello|thanks|thank you|bye|goodbye|good morning|good evening|good night)"
_LEAD = r"(?:okay|ok|so|well|oh|no|yes|yeah|wait|stop|um|uh)"
_ADDRESS = re.compile(
    rf"(?P<before>(?:^|[.!?]\s+)(?:{_LEAD},?\s+)*{_HELLO},?\s+){_HEARD}\b(?!')"             # "Hey Ellis what…"
    rf"|(?P<start>(?:^|[.!?]\s+)(?:{_LEAD},?\s+)*){_HEARD}(?=\s*(?:[,!?]|\.?$))"           # "Ellis, what…"
    rf"|(?P<end>,\s+){_HEARD}(?=\s*[.!?]*(?:$|\s+[A-Z]))",                                   # "…on, Ellis?"
    re.I)


def her_name(text: str) -> str:
    return _ADDRESS.sub(lambda m: (m["before"] or m["start"] or m["end"] or "") + "Alice", text)
