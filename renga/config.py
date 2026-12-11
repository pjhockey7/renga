"""Global config and the project registry.

One file, hand-editable:

    ~/.config/renga/config.toml

        model = "anthropic/claude-opus-5-5"
        frontend = "nvim"
        poll_interval = 2.0

        [[projects]]
        path = "/home/pj/repos/pjhockey7/rutter/master"

`renga init` appends to [[projects]]; the daemon cycles through every entry. A
project's own .renga/config.toml overrides these per-project.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomli_w

DEFAULTS: dict[str, Any] = {
    "model": "anthropic/claude-opus-5-5",
    # nvim: finds a running nvim holding threads.md and reloads it after each
    # write; with none it behaves exactly like "files".
    "frontend": "nvim",
    "poll_interval": 2.0,
    "max_tokens": 16000,
    "effort": None,
    "cache_ttl": "1h",
    "nvim_socket": None,
    # "read": threads may explore the project with read-only tools (renga.tools).
    # Anything else: threads see only context.md. `renga init` writes "read".
    "tools": None,
    # Upper bound on tool rounds per reply, so a wandering exploration stops.
    "max_tool_rounds": 30,
}


def config_dir() -> Path:
    root = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(root) / "renga"


def config_path() -> Path:
    return config_dir() / "config.toml"


@dataclass
class Config:
    settings: dict[str, Any] = field(default_factory=lambda: dict(DEFAULTS))
    projects: list[Path] = field(default_factory=list)
    path: Path = field(default_factory=config_path)

    # -- io ---------------------------------------------------------------

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        path = path or config_path()
        settings = dict(DEFAULTS)
        projects: list[Path] = []
        if path.exists():
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            for entry in data.pop("projects", []) or []:
                if entry.get("path"):
                    projects.append(Path(entry["path"]))
            settings.update({k: v for k, v in data.items() if k in DEFAULTS})
        return cls(settings=settings, projects=projects, path=path)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Only what differs from DEFAULTS: writing every default would pin it,
        # and a later change to a default in code would never reach this user.
        payload = {
            k: v
            for k, v in self.settings.items()
            if v is not None and v != DEFAULTS.get(k)
        }
        payload["projects"] = [{"path": str(p)} for p in self.projects]
        tmp = self.path.with_name(f".{self.path.name}.renga-tmp")
        tmp.write_bytes(tomli_w.dumps(payload).encode("utf-8"))
        os.replace(tmp, self.path)

    # -- registry ---------------------------------------------------------

    def add_project(self, path: Path) -> bool:
        """Register a project. False if it was already there."""
        path = path.resolve()
        if path in {p.resolve() for p in self.projects}:
            return False
        self.projects.append(path)
        self.save()
        return True

    def remove_project(self, path: Path) -> bool:
        path = path.resolve()
        before = len(self.projects)
        self.projects = [p for p in self.projects if p.resolve() != path]
        if len(self.projects) == before:
            return False
        self.save()
        return True

    def live_projects(self) -> list[Path]:
        """Registered paths that still have a .renga directory.

        Deleting a project folder should not stop the daemon, so missing ones
        are skipped rather than treated as an error.
        """
        return [p for p in self.projects if (p / ".renga").is_dir()]

    def get(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, DEFAULTS.get(key, default))
