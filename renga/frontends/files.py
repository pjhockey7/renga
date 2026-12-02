"""The editor-agnostic front-end: watch the bytes, append whenever.

Works with anything -- vim, emacs, VS Code, `cat >> threads.md`. It cannot tell
whether an editor is holding unsaved changes, so `safe_to_append` is always True
and the human is responsible for saving before expecting a reply.
"""

from __future__ import annotations

from .base import Frontend, NotebookView


class FilesFrontend(Frontend):
    name = "files"

    def new_user_input(self, view: NotebookView) -> bool:
        # consume_poke() runs unconditionally so an explicit notify never leaves
        # a stale flag behind for the next poll.
        poked = view.consume_poke()
        return poked or view.changed

    def safe_to_append(self, view: NotebookView) -> bool:
        return True
