"""Without a sign-in for the AI model she can't start. Wait for one, instead of starting and failing again.

Meanwhile the container counts as healthy (nothing in it is broken, and an update goes through), and a
file beside the logs says what she waits for: the app shows it. What people write to her waits too.
"""
from __future__ import annotations

import asyncio
import logging
import pathlib

from core.config.auth import AuthConfigError, find_auth_env
from core.config.model import load as load_model_config

from ..internal.surfaces import SPEAKING_LIVENESS_PATH, _touch_liveness

log = logging.getLogger(__name__)

WAITING_FILE = "waiting-for-sign-in"
LOOK_EVERY_S = 5.0


def missing(mind_dir: pathlib.Path) -> bool:
    """Looks into model.yml and alice.env anew each time."""
    spec = load_model_config(mind_dir).speaking
    try:
        find_auth_env(mode_hint=spec.backend, aws_region=spec.region, aws_profile=spec.profile)
    except AuthConfigError:
        return True
    return False


async def wait_for_sign_in(mind_dir: pathlib.Path, state_dir: pathlib.Path,
                           alive: pathlib.Path = SPEAKING_LIVENESS_PATH) -> bool:
    """True if she had to wait: then the settings have changed since they were read."""
    note = state_dir / WAITING_FILE
    waited = False
    while missing(mind_dir):
        if not waited:
            log.warning("no sign-in for the AI model yet; waiting for one in alice.env (./install.sh asks for it)")
            waited = True
        _touch_liveness(alive)
        try:
            note.touch()
        except OSError as exc:
            log.debug("couldn't write %s: %s", note, exc)
        await asyncio.sleep(LOOK_EVERY_S)
    try:
        note.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("couldn't remove %s: %s", note, exc)
    if waited:
        log.info("there is a sign-in now; starting")
    return waited
