"""Read-only tools over a project directory, for a thread to explore the code.

Three tools, all confined to the project root:

    list_files  which files exist (git-aware: ignored files are skipped)
    read_file   a file's text with line numbers, optionally a line range
    grep        regex search across files

Nothing here writes. Paths that resolve outside the root (`..`, symlinks out) are
refused, as are files that commonly hold secrets -- whatever a tool returns is
sent to the model provider.
"""

from __future__ import annotations

import fnmatch
import re
import subprocess
from pathlib import Path, PurePosixPath

from .providers import ToolCall, ToolResult, ToolSpec

MAX_LIST = 500
MAX_READ_LINES = 2000
MAX_READ_CHARS = 120_000
MAX_MATCHES = 200
MAX_LINE = 400

SKIP_DIRS = {".git", ".renga", "node_modules", "__pycache__", ".venv", "venv", "result"}
SECRET_NAMES = [".env", ".env.*", "*.pem", "*.key", "*.p12", "id_rsa*", "id_ed25519*", ".netrc"]

TOOLS_PREAMBLE = """\
You can explore this project's source with read-only tools (list_files,
read_file, grep), rooted at the project directory. Look before you answer:
read the code the question touches rather than guessing, and cite what you
found as path:line. You cannot change files. When a change is warranted, show
it as a fenced diff or a before/after snippet with its path, so the human can
apply it.
"""


class Workspace:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    # -- declarations -----------------------------------------------------

    @property
    def specs(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="list_files",
                description=(
                    "List files in the project, relative to its root. Files ignored "
                    "by git are skipped. `pattern` is a glob matched against the whole "
                    "relative path, where * also crosses directories: '*.py' finds "
                    "Python files anywhere, 'src/*' everything under src/."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string", "description": "Glob; default '*'"}
                    },
                    "required": [],
                    "additionalProperties": False,
                },
            ),
            ToolSpec(
                name="read_file",
                description=(
                    "Read a text file, returned with 1-based line numbers. For long "
                    f"files pass start_line/end_line; at most {MAX_READ_LINES} lines "
                    "come back per call."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Relative to the project root"},
                        "start_line": {"type": "integer", "description": "First line, default 1"},
                        "end_line": {"type": "integer", "description": "Last line, inclusive"},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
            ),
            ToolSpec(
                name="grep",
                description=(
                    "Search file contents with a Python regular expression. Returns "
                    "path:line: text for each match. Narrow with `pattern_glob` "
                    "(same glob rules as list_files)."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "regex": {"type": "string"},
                        "pattern_glob": {"type": "string", "description": "Glob; default '*'"},
                        "ignore_case": {"type": "boolean"},
                    },
                    "required": ["regex"],
                    "additionalProperties": False,
                },
            ),
        ]

    # -- dispatch ---------------------------------------------------------

    def run(self, call: ToolCall) -> ToolResult:
        """Execute one call. A failure is a result with is_error, never a raise."""
        handler = {
            "list_files": self.list_files,
            "read_file": self.read_file,
            "grep": self.grep,
        }.get(call.name)
        if handler is None:
            return call.result(f"unknown tool {call.name!r}", is_error=True)
        try:
            return call.result(handler(**call.arguments))
        except ToolError as exc:
            return call.result(str(exc), is_error=True)
        except TypeError as exc:  # bad or missing arguments
            return call.result(f"bad arguments: {exc}", is_error=True)

    @staticmethod
    def describe(call: ToolCall) -> str:
        """One short line for the daemon's log."""
        args = call.arguments
        target = args.get("path") or args.get("regex") or args.get("pattern") or ""
        return f"{call.name} {target}".strip()

    # -- tools ------------------------------------------------------------

    def list_files(self, pattern: str = "*") -> str:
        matches = [p for p in self._files() if fnmatch.fnmatchcase(p, pattern or "*")]
        if not matches:
            return f"no files match {pattern!r}"
        shown = matches[:MAX_LIST]
        out = "\n".join(shown)
        if len(matches) > MAX_LIST:
            out += f"\n... {len(matches) - MAX_LIST} more; use a narrower pattern"
        return out

    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> str:
        target = self._resolve(path)
        if not target.is_file():
            raise ToolError(f"not a file: {path}")
        text = self._text(target)
        if text is None:
            raise ToolError(f"binary or unreadable file: {path}")
        lines = text.split("\n")
        start = max(1, start_line)
        end = min(len(lines), end_line or len(lines), start + MAX_READ_LINES - 1)
        if start > len(lines):
            raise ToolError(f"{path} has only {len(lines)} lines")

        width = len(str(end))
        out, size = [], 0
        for n in range(start, end + 1):
            row = f"{n:>{width}}  {lines[n - 1]}"
            size += len(row) + 1
            if size > MAX_READ_CHARS:
                out.append(f"... truncated at line {n - 1}; read on with start_line={n}")
                break
            out.append(row)
        else:
            if end < len(lines):
                out.append(f"... {len(lines) - end} more lines; read on with start_line={end + 1}")
        return "\n".join(out)

    def grep(self, regex: str, pattern_glob: str = "*", ignore_case: bool = False) -> str:
        try:
            rx = re.compile(regex, re.IGNORECASE if ignore_case else 0)
        except re.error as exc:
            raise ToolError(f"bad regex: {exc}") from exc
        hits: list[str] = []
        for rel in self._files():
            if not fnmatch.fnmatchcase(rel, pattern_glob or "*"):
                continue
            text = self._text(self.root / rel)
            if text is None:
                continue
            for n, line in enumerate(text.split("\n"), 1):
                if rx.search(line):
                    hits.append(f"{rel}:{n}: {line.strip()[:MAX_LINE]}")
                    if len(hits) >= MAX_MATCHES:
                        hits.append(f"... stopped at {MAX_MATCHES} matches; narrow the search")
                        return "\n".join(hits)
        return "\n".join(hits) if hits else "no matches"

    # -- plumbing ---------------------------------------------------------

    def _files(self) -> list[str]:
        """Relative posix paths of readable files, minus skipped and secret ones."""
        listed = self._git_files()
        if listed is None:
            listed = []
            for path in self.root.rglob("*"):
                rel = path.relative_to(self.root)
                if any(part in SKIP_DIRS for part in rel.parts[:-1]):
                    continue
                if path.is_file():
                    listed.append(rel.as_posix())
        return sorted(
            p
            for p in listed
            if not self._secret(p) and not set(PurePosixPath(p).parts) & SKIP_DIRS
        )

    def _git_files(self) -> list[str] | None:
        """Tracked plus untracked-but-not-ignored files; None outside a git repo."""
        try:
            out = subprocess.run(
                ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                cwd=self.root,
                capture_output=True,
                timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if out.returncode != 0:
            return None
        names = [n for n in out.stdout.decode("utf-8", "replace").split("\0") if n]
        # ls-files also lists deleted-but-tracked paths; keep what exists.
        return [n for n in dict.fromkeys(names) if (self.root / n).is_file()]

    def _resolve(self, path: str) -> Path:
        target = (self.root / path).resolve()
        if not target.is_relative_to(self.root):
            raise ToolError(f"outside the project: {path}")
        rel = target.relative_to(self.root).as_posix()
        if self._secret(rel) or set(PurePosixPath(rel).parts) & {".git"}:
            raise ToolError(f"not readable by policy: {path}")
        return target

    @staticmethod
    def _secret(rel: str) -> bool:
        name = PurePosixPath(rel).name
        return any(fnmatch.fnmatchcase(name, pat) for pat in SECRET_NAMES)

    @staticmethod
    def _text(path: Path) -> str | None:
        try:
            data = path.read_bytes()
        except OSError:
            return None
        if b"\0" in data[:8192]:
            return None
        return data.decode("utf-8", "replace")


class ToolError(Exception):
    """A tool failed in a way the model should hear about."""
