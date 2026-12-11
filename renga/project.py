"""One project: the .renga directory and its per-project settings."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import DEFAULTS, Config
from .notebook import FOLD_MODELINE

DIRNAME = ".renga"

CONTEXT_TEMPLATE = """\
# Project context

Shared prefix. Every thread in this project is sent this file verbatim, so keep
it stable -- anything volatile in here (timestamps, counters) invalidates the
prompt cache for every thread at once.

renga writes here only when you tag a thread @learn, appending what the thread
settled under Decisions. Edit or move those entries freely.

## What this project is

## Decisions

## Conventions
"""

THREADS_TEMPLATE = f"""\
# Threads
{FOLD_MODELINE}

Start a thread with a heading. Save the file and the daemon picks it up.
Flip @open to @done or @hold when you are finished with one.
renga acts once on @save (copy to .renga/saved/), @learn (add its conclusions
to context.md) and @close (remove it; a copy goes to .renga/trash/).

## thread: example @hold
Delete this one. A thread is pending whenever the last thing written in it is
yours, so you can follow up under a reply without typing any command.
"""


PROJECT_CONFIG_TEMPLATE = """\
# Per-project overrides of ~/.config/renga/config.toml.

# Let threads read this project's files (read-only: list, read, grep).
# Remove the line to give threads only context.md.
tools = "read"
"""


@dataclass
class Project:
    root: Path

    # -- paths ------------------------------------------------------------

    @property
    def dir(self) -> Path:
        return self.root / DIRNAME

    @property
    def threads_path(self) -> Path:
        return self.dir / "threads.md"

    @property
    def context_path(self) -> Path:
        return self.dir / "context.md"

    @property
    def config_path(self) -> Path:
        return self.dir / "config.toml"

    @property
    def sessions_dir(self) -> Path:
        return self.dir / "sessions"

    @property
    def poke_path(self) -> Path:
        return self.dir / ".poke"

    @property
    def name(self) -> str:
        return self.root.name

    @property
    def initialised(self) -> bool:
        return self.dir.is_dir()

    # -- lifecycle --------------------------------------------------------

    @classmethod
    def discover(cls, start: Path | None = None) -> "Project | None":
        """Walk up from `start` looking for a .renga directory.

        Stops at a filesystem boundary rather than a git root: a bare-repo
        worktree has a .git *file*, and keying off that would resolve to the
        wrong place.
        """
        current = (start or Path.cwd()).resolve()
        for candidate in [current, *current.parents]:
            if (candidate / DIRNAME).is_dir():
                return cls(root=candidate)
        return None

    def create(self) -> bool:
        """Lay down the .renga skeleton. False if it already existed."""
        if self.initialised:
            return False
        self.dir.mkdir(parents=True)
        self.sessions_dir.mkdir()
        self.context_path.write_text(CONTEXT_TEMPLATE, encoding="utf-8")
        self.threads_path.write_text(THREADS_TEMPLATE, encoding="utf-8")
        self.config_path.write_text(PROJECT_CONFIG_TEMPLATE, encoding="utf-8")
        return True

    # -- settings ---------------------------------------------------------

    def settings(self, base: Config) -> dict[str, Any]:
        """Global settings with this project's config.toml layered on top."""
        merged = dict(DEFAULTS)
        merged.update(base.settings)
        if self.config_path.exists():
            local = tomllib.loads(self.config_path.read_text(encoding="utf-8"))
            merged.update({k: v for k, v in local.items() if k in DEFAULTS})
        return merged

    def context(self) -> str:
        try:
            return self.context_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    def session_log(self, slug: str) -> Path:
        return self.sessions_dir / f"{slug}.md"

    def record(self, slug: str, prompt: str, reply: str, model: str) -> None:
        """Append one exchange to the thread's transcript."""
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        with self.session_log(slug).open("a", encoding="utf-8") as fh:
            fh.write(f"\n## {model}\n\n### prompt\n\n{prompt}\n\n### reply\n\n{reply}\n")

    def __str__(self) -> str:  # pragma: no cover
        return str(self.root)
