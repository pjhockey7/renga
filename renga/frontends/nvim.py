"""nvim front-end, driven over its RPC socket with no Python dependency.

Adds the two things the plain files front-end cannot do:

  * refuse to append while the buffer holds unsaved changes
  * force a reload after appending, so the reply appears under the cursor

Start nvim with `--listen <socket>` (or read `v:servername` from a running one)
and point RENGA_NVIM_SOCKET / the project config at it.
"""

from __future__ import annotations

import os
import shutil
import subprocess

from .base import NotebookView
from .files import FilesFrontend

TIMEOUT = 5


class NvimFrontend(FilesFrontend):
    name = "nvim"

    def __init__(self, socket: str | None = None) -> None:
        self.socket = socket or os.environ.get("RENGA_NVIM_SOCKET", "")
        self._nvim = shutil.which("nvim")

    # -- plumbing ---------------------------------------------------------

    @property
    def connected(self) -> bool:
        return bool(self.socket and self._nvim)

    def _expr(self, expr: str) -> str | None:
        """Evaluate a vim expression in the running nvim. None if unreachable.

        --remote-expr, never --remote-send: send would type ':checktime<CR>'
        into the buffer if the user happens to be in insert mode.
        """
        if not self.connected:
            return None
        try:
            out = subprocess.run(
                [self._nvim, "--server", self.socket, "--remote-expr", expr],
                capture_output=True,
                text=True,
                timeout=TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if out.returncode != 0:
            return None
        return out.stdout.strip()

    # -- Frontend ---------------------------------------------------------

    def safe_to_append(self, view: NotebookView) -> bool:
        """Hold the reply while the buffer is dirty.

        Measured behaviour: with unsaved changes, `checktime` does not reload and
        the buffer silently diverges from disk. The human's next :w then
        overwrites our append. Queueing is the only safe answer.
        """
        modified = self._expr(
            f'getbufvar(bufnr({_vimstr(str(view.path))}), "&modified")'
        )
        if modified is None:
            # Socket unreachable: fall back to the files front-end's assumption
            # rather than blocking every reply forever.
            return True
        return modified.strip() not in {"1", "v:true", "true"}

    def on_appended(self, view: NotebookView) -> None:
        self._expr('execute("checktime")')

    def announce(self, message: str) -> None:
        self._expr(f'execute("echomsg " . {_vimstr("renga: " + message)})')


def _vimstr(value: str) -> str:
    """Quote a Python string as a vimscript string literal."""
    return "'" + value.replace("'", "''") + "'"
