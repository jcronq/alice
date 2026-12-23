"""Recognise "your ChatGPT plan is the problem" among pi's errors.

pi reports these as provider text, in several wordings. Two of them have a
plain fix the owner can carry out, so Alice says so instead of going quiet:
the sign-in stopped working, or the plan's allowance is used up.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Literal, Optional


__all__ = ["LOGIN_COMMAND", "PlanProblem", "classify"]

LOGIN_COMMAND = "codex login --device-auth"
# The sign-in is handed to pi when the container starts.
RESTART_COMMAND = "docker restart alice"
USAGE_PAGE = "ChatGPT > Settings > Usage"

_LIMIT = re.compile(
    r"chatgpt usage limit|usage_limit_reached|usage_not_included|"
    r"subscription_sharing_\w*usage_limit_exceeded|workspace's usage limit",
    re.I,
)
_WORKSPACE = re.compile(r"workplace_individual_usage_limit|workspace's usage limit", re.I)
_LOGIN = re.compile(
    r"no api key (found )?for (provider: ?)?openai|"
    r"invalid_grant|refresh_token_(expired|reused|invalidated)|token_(expired|revoked|invalidated)|"
    r"oauth (token )?re(fresh|quest) failed.*\b(400|401|403)\b|token request failed \((400|401|403)\)|"
    r"reconnect chatgpt|openai.*\b401\b|\b401\b.*(unauthorized|openai)",
    re.I | re.S,
)
_RESET = re.compile(r"try again in ~?(\d+) min", re.I)


@dataclass(frozen=True)
class PlanProblem:
    kind: Literal["login", "limit"]
    #: Minutes until the allowance is back, when the provider said.
    reset_minutes: Optional[int] = None
    workspace: bool = False

    def message(self, now: Optional[dt.datetime] = None) -> str:
        if self.kind == "login":
            return (
                "I can't reach ChatGPT because my sign-in has stopped working, so I "
                "can't answer until it's renewed. On the computer I run on, open a "
                f"terminal and run: {LOGIN_COMMAND}\nThen restart me with: {RESTART_COMMAND}"
            )
        if self.workspace:
            return (
                "I've used up what your ChatGPT workspace allows me, so I can't answer "
                "for now. Whoever runs the workspace can raise the limit."
            )
        text = "Your ChatGPT plan's allowance is used up, so I can't answer for now. "
        if self.reset_minutes is None:
            return text + f"{USAGE_PAGE} shows when it comes back."
        now = now or dt.datetime.now()
        at = now + dt.timedelta(minutes=self.reset_minutes)
        clock = at.strftime("%I:%M %p").lstrip("0")
        days = (at.date() - now.date()).days
        if days == 0:
            when = f"at about {clock}"
        elif days == 1:
            when = f"tomorrow at about {clock}"
        else:
            when = f"on {at.strftime('%A, %B')} {at.day} at about {clock}"
        return text + f"It comes back {when}."


def classify(error: Optional[str]) -> Optional[PlanProblem]:
    """The plan problem behind a pi error, or None for any other failure."""
    text = str(error or "")
    if _LIMIT.search(text):
        reset = _RESET.search(text)
        return PlanProblem(
            "limit",
            reset_minutes=int(reset[1]) if reset else None,
            workspace=bool(_WORKSPACE.search(text)),
        )
    if _LOGIN.search(text):
        return PlanProblem("login")
    return None
