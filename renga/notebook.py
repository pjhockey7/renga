"""threads.md: parsing, pending detection, and atomic append.

Format rules that make concurrent editing survivable:

  * Every anchor is searchable text. Nothing is ever located by a line number
    remembered across a poll -- human edits shift them continuously.
  * The agent only appends, inside a thread or at EOF, and never rewrites a
    human-authored line.
  * Writes go through a temp file plus os.replace, so a reader never sees a
    partially written notebook.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

HEADING = re.compile(
    r"^##\s+thread:\s*(?P<slug>[^\s@]+)\s*(?:@(?P<state>[A-Za-z]+))?\s*$"
)
REPLY_OPEN = re.compile(r"^<!--\s*renga:reply\b(?P<attrs>[^>]*)-->\s*$")
REPLY_CLOSE = re.compile(r"^<!--\s*/renga:reply\s*-->\s*$")

OPEN = "open"
DONE = "done"
HOLD = "hold"


@dataclass
class Block:
    """A run of lines in a thread, authored by one side."""

    author: str  # "human" | "agent"
    lines: list[str] = field(default_factory=list)
    attrs: str = ""

    @property
    def text(self) -> str:
        return "\n".join(self.lines).strip()


@dataclass
class Thread:
    slug: str
    state: str
    start: int  # heading line index, for diagnostics only
    end: int  # exclusive; EOF or the next heading
    blocks: list[Block] = field(default_factory=list)

    @property
    def human_blocks(self) -> list[Block]:
        return [b for b in self.blocks if b.author == "human"]

    @property
    def pending(self) -> bool:
        """Open, and the last thing written was the human's.

        A thread the human has edited *below* an existing reply counts as
        pending again -- that is how follow-ups work with no command to type.
        """
        if self.state != OPEN:
            return False
        tail = [b for b in self.blocks if b.text]
        if not tail:
            return False
        return tail[-1].author == "human"

    def prompt(self) -> str:
        """Everything the human has written in this thread, in order."""
        return "\n\n".join(b.text for b in self.human_blocks if b.text)

    def transcript(self) -> list[tuple[str, str]]:
        """(author, text) pairs, for building a multi-turn message list."""
        return [(b.author, b.text) for b in self.blocks if b.text]


@dataclass
class Notebook:
    path: Path
    lines: list[str]
    threads: list[Thread]

    @classmethod
    def load(cls, path: Path) -> "Notebook":
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raw = ""
        lines = raw.split("\n")
        return cls(path=path, lines=lines, threads=_parse(lines))

    def pending(self) -> list[Thread]:
        return [t for t in self.threads if t.pending]

    def find(self, slug: str) -> Thread | None:
        for t in self.threads:
            if t.slug == slug:
                return t
        return None

    def append_reply(self, slug: str, text: str, *, model: str) -> bool:
        """Insert a reply block at the end of `slug`'s region. Atomic.

        Re-reads nothing: callers must load the notebook immediately before
        calling, because the insertion point is derived from this parse.
        """
        thread = self.find(slug)
        if thread is None:
            return False

        block = [
            f"<!-- renga:reply model={model} -->",
            *text.strip().split("\n"),
            "<!-- /renga:reply -->",
        ]

        at = thread.end
        # Keep exactly one blank line between the human's text and the reply.
        while at > thread.start + 1 and not self.lines[at - 1].strip():
            at -= 1
        updated = self.lines[:at] + [""] + block + self.lines[at:]
        _write_atomic(self.path, "\n".join(updated))
        self.lines = updated
        self.threads = _parse(updated)
        return True

    def set_state(self, slug: str, state: str) -> bool:
        """Flip a thread's @state tag. The one case where we rewrite a line.

        Only ever touches the heading, which the human does not edit while
        waiting on a reply.
        """
        thread = self.find(slug)
        if thread is None:
            return False
        self.lines[thread.start] = f"## thread: {slug} @{state}"
        _write_atomic(self.path, "\n".join(self.lines))
        self.threads = _parse(self.lines)
        return True


def _parse(lines: list[str]) -> list[Thread]:
    threads: list[Thread] = []
    current: Thread | None = None
    block: Block | None = None
    in_reply = False

    def flush() -> None:
        nonlocal block
        if current is not None and block is not None and block.lines:
            current.blocks.append(block)
        block = None

    for i, line in enumerate(lines):
        heading = HEADING.match(line)
        if heading:
            flush()
            if current is not None:
                current.end = i
            current = Thread(
                slug=heading.group("slug"),
                state=(heading.group("state") or OPEN).lower(),
                start=i,
                end=len(lines),
            )
            threads.append(current)
            in_reply = False
            continue

        if current is None:
            continue  # preamble above the first thread

        if not in_reply:
            opened = REPLY_OPEN.match(line)
            if opened:
                flush()
                in_reply = True
                block = Block(author="agent", attrs=opened.group("attrs").strip())
                continue
        elif REPLY_CLOSE.match(line):
            flush()
            in_reply = False
            continue

        if block is None:
            block = Block(author="agent" if in_reply else "human")
        block.lines.append(line)

    flush()
    return threads


def _write_atomic(path: Path, content: str) -> None:
    """Write via temp + rename so no reader ever sees a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.renga-tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)
