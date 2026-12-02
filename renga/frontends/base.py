"""Front-end abstraction.

The daemon never knows what is displaying the notebook. It asks two questions and
fires one hook:

    new_user_input(view)  -> is there new human content to work on?
    safe_to_append(view)  -> can I write right now without losing human work?
    on_appended(view)     -> I just wrote; do whatever your editor needs.

Any editor that can run a shell command on save can drive this (`renga notify`),
and an editor that can do nothing at all still works via digest polling.
"""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path


def digest(path: Path) -> str:
    """Content hash of the notebook. Cheap enough to take on every poll."""
    try:
        return hashlib.blake2b(path.read_bytes(), digest_size=16).hexdigest()
    except FileNotFoundError:
        return ""


@dataclass
class NotebookView:
    """What a front-end is told about one notebook on one poll.

    `last_digest` is the hash as of the last time the daemon looked *including*
    its own appends -- which is how self-writes are kept from registering as new
    user input. Without it, any file-watching front-end loops forever.
    """

    path: Path
    poke_path: Path
    digest: str
    last_digest: str | None

    @property
    def changed(self) -> bool:
        return bool(self.digest) and self.digest != self.last_digest

    def consume_poke(self) -> bool:
        """True if an editor explicitly told us to look. Clears the flag."""
        try:
            self.poke_path.unlink()
            return True
        except FileNotFoundError:
            return False


class Frontend(ABC):
    name: str

    @abstractmethod
    def new_user_input(self, view: NotebookView) -> bool:
        """Should the daemon parse this notebook and answer pending threads?"""

    @abstractmethod
    def safe_to_append(self, view: NotebookView) -> bool:
        """False means hold the reply and try again later.

        The hazard this exists for: an editor holding unsaved changes will not
        reload, and the human's next save overwrites whatever we appended. The
        reply is lost silently, with no error and no prompt.
        """

    def on_appended(self, view: NotebookView) -> None:
        """We just wrote to the notebook. Optional."""

    def announce(self, message: str) -> None:
        """Surface a short status line, if the front-end has somewhere to put it."""

    def close(self) -> None:
        """Release anything held open."""
