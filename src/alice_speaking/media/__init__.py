"""Films, series and books for people who only talk with her.

In their turns every command is refused (:mod:`..other_people`). This is the one narrow way: a few tools that look
something up, add one thing, send one book and say how it stands, and nothing else.

* :mod:`.settings`: servers, folders, quality and reading devices, from the settings. No tool can name one.
* :mod:`.remote`: the fixed programs that run on the media host. What somebody wrote reaches them as data on stdin.
* :mod:`.desk`: ids, limits, what is under way, and telling people. Knows no turn and no session: whoever asks gives the
  person, from code. So another session can use the same desk.

The tools are in :mod:`..tools.media`. See ``docs/components/media_wishes.md``.
"""

from .desk import A_DAY, BOOKS_ADD, BOOKS_LOOK, MEDIA_ADD, MEDIA_LOOK, Desk, No, Port
from .settings import Settings, read

__all__ = ["A_DAY", "BOOKS_ADD", "BOOKS_LOOK", "MEDIA_ADD", "MEDIA_LOOK", "Desk", "No", "Port", "Settings", "read"]
