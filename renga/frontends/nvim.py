"""nvim front-end, driven over its RPC socket with no Python dependency.

Adds the two things the plain files front-end cannot do:

  * refuse to append while the buffer holds unsaved changes
  * force a reload after appending, so the reply appears under the cursor

No setup needed: every nvim listens on a socket by default ($XDG_RUNTIME_DIR/
nvim.<pid>.0 on Linux, under $TMPDIR/nvim.$USER/ on macOS), so with no socket
configured the front-end asks each running nvim whether it has the notebook
open and talks to the one that does. Set `nvim_socket` / RENGA_NVIM_SOCKET only
to pin one. With no nvim holding the file it behaves like the files front-end.
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess

from .base import NotebookView
from .files import FilesFrontend

TIMEOUT = 5


class NvimFrontend(FilesFrontend):
    name = "nvim"

    def __init__(self, socket: str | None = None) -> None:
        self.pinned = socket or os.environ.get("RENGA_NVIM_SOCKET", "")
        self._nvim = shutil.which("nvim")
        self._found = ""  # last discovered socket holding the notebook

    # -- plumbing ---------------------------------------------------------

    def _socket_for(self, path: str) -> str:
        """The socket of an nvim that has `path` loaded, or "" if none does."""
        if not self._nvim:
            return ""
        if self.pinned:
            return self.pinned
        has = f"bufnr({_vimstr(path)})"
        if self._found and _loaded(self._expr(has, self._found)):
            return self._found
        self._found = ""
        for socket in _candidate_sockets():
            if _loaded(self._expr(has, socket)):
                self._found = socket
                break
        return self._found

    def _expr(self, expr: str, socket: str) -> str | None:
        """Evaluate a vim expression in the nvim at `socket`. None if unreachable.

        --remote-expr, never --remote-send: send would type ':checktime<CR>'
        into the buffer if the user happens to be in insert mode.
        """
        if not (socket and self._nvim):
            return None
        try:
            out = subprocess.run(
                [self._nvim, "--server", socket, "--remote-expr", expr],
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
        path = str(view.path)
        modified = self._expr(
            f'getbufvar(bufnr({_vimstr(path)}), "&modified")', self._socket_for(path)
        )
        if modified is None:
            # Socket unreachable: fall back to the files front-end's assumption
            # rather than blocking every reply forever.
            return True
        return modified.strip() not in {"1", "v:true", "true"}

    def on_appended(self, view: NotebookView) -> None:
        # autoread alone does not poll the disk; nvim only rechecks on events
        # like focus or :checktime. Without this the write stays invisible
        # until the human happens to leave and come back.
        path = str(view.path)
        self._expr(
            f'execute("checktime " . bufnr({_vimstr(path)}))', self._socket_for(path)
        )

    def announce(self, message: str) -> None:
        socket = self.pinned or self._found
        self._expr(f'execute("echomsg " . {_vimstr("renga: " + message)})', socket)


def _candidate_sockets() -> list[str]:
    """Default nvim server sockets for this user, newest first."""
    patterns = []
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        patterns.append(os.path.join(runtime, "nvim.*"))
    user = os.environ.get("USER", "")
    for tmp in {os.environ.get("TMPDIR", "/tmp"), "/tmp"}:
        patterns.append(os.path.join(tmp, f"nvim.{user}", "*", "nvim.*"))
    found = {path for pattern in patterns for path in glob.glob(pattern)}
    return sorted(found, key=_mtime, reverse=True)


def _mtime(path: str) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def _loaded(bufnr: str | None) -> bool:
    try:
        return bufnr is not None and int(bufnr) > 0
    except ValueError:
        return False


def _vimstr(value: str) -> str:
    """Quote a Python string as a vimscript string literal."""
    return "'" + value.replace("'", "''") + "'"
