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
# Reply markers, and how they drive vim folding.
#
# FOLD_MODELINE makes every "<!-- renga" a fold start and every "<!-- /renga" a
# fold end, counting each occurrence on a line, and opens with foldlevel=1.
# So the depth of a reply's fold is the number of markers on its lines:
#
#   newest reply in a thread   <!-- renga:latest model=X -->            depth 1: a fold, starts open
#                              <!-- /renga:latest -->
#   every earlier reply        <!-- renga:reply model=X --> <!-- renga:fold -->     depth 2: starts closed
#                              <!-- /renga:reply --> <!-- /renga:fold -->
#
# normalize_markers() rewrites renga's own marker lines into that shape on every
# append. All spellings, including the older bare renga:reply, parse the same.
REPLY_OPEN = re.compile(
    r"^<!--\s*renga:(?:reply|latest)\b(?P<attrs>[^>]*)-->"
    r"(?:\s*<!--\s*renga:fold\s*-->)?\s*$"
)
REPLY_CLOSE = re.compile(
    r"^<!--\s*/renga:(?:reply|latest)\s*-->(?:\s*<!--\s*/renga:fold\s*-->)?\s*$"
)

# Must sit within the first or last 5 lines of the file ('modelines').
FOLD_MODELINE = (
    r"<!-- vim: set foldmethod=marker"
    r" foldmarker=<!--\ renga,<!--\ /renga foldlevel=1 : -->"
)
# An earlier FOLD_MODELINE, recognised so it can be replaced.
_MODELINE_PREFIX = "<!-- vim: set foldmethod=marker foldmarker=<!--\\ renga"

OPEN = "open"
DONE = "done"
HOLD = "hold"
# Set by the daemon, never by the human: a request for this thread is in flight
# or its reply is queued. Not OPEN, so it can never be picked up twice.
WORKING = "working"

# Action tags: the human sets one, the daemon acts on it once and replaces it
# with the matching inert result (renga.tags). CLOSE has no result -- the
# thread is gone.
SAVE, SAVED = "save", "saved"
LEARN, LEARNED = "learn", "learned"
CLOSE = "close"
ACTIONS = (SAVE, LEARN, CLOSE)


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
            f"<!-- renga:latest model={model} -->",
            *(_defuse(line) for line in text.strip().split("\n")),
            "<!-- /renga:latest -->",
        ]

        at = thread.end
        # Keep exactly one blank line between the human's text and the reply.
        while at > thread.start + 1 and not self.lines[at - 1].strip():
            at -= 1
        updated = normalize_markers(self.lines[:at] + [""] + block + self.lines[at:])
        _write_atomic(self.path, "\n".join(updated))
        self.lines = updated
        self.threads = _parse(updated)
        return True

    def thread_lines(self, slug: str) -> list[str]:
        """The thread's lines, heading included, minus trailing blank lines."""
        thread = self.find(slug)
        if thread is None:
            return []
        lines = self.lines[thread.start : thread.end]
        while lines and not lines[-1].strip():
            lines.pop()
        return lines

    def remove_thread(self, slug: str) -> bool:
        """Delete the thread's whole region, heading through its last line. Atomic."""
        thread = self.find(slug)
        if thread is None:
            return False
        updated = self.lines[: thread.start] + self.lines[thread.end :]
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


def normalize_markers(lines: list[str]) -> list[str]:
    """Rewrite renga's marker lines into the fold shape described at the top.

    Per thread: the last reply gets the open (depth 1) form, every earlier one
    the closed (depth 2) form. Also replaces an outdated fold modeline. Only
    lines that parse as renga markers are touched -- never the human's text --
    and the result is the same however many times it runs.
    """
    out = list(lines)
    for i, line in enumerate(out[:5]):
        if line.startswith(_MODELINE_PREFIX) and line != FOLD_MODELINE:
            out[i] = FOLD_MODELINE

    def rewrite(pairs: list[tuple[int, int, str]]) -> None:
        for n, (start, end, attrs) in enumerate(pairs):
            head = f"renga:latest {attrs}" if n == len(pairs) - 1 else f"renga:reply {attrs}"
            head = "<!-- " + head.strip() + " -->"
            if n == len(pairs) - 1:
                out[start], out[end] = head, "<!-- /renga:latest -->"
            else:
                out[start] = head + " <!-- renga:fold -->"
                out[end] = "<!-- /renga:reply --> <!-- /renga:fold -->"

    pairs: list[tuple[int, int, str]] = []
    opened: tuple[int, str] | None = None
    for i, line in enumerate(out):
        if HEADING.match(line):
            rewrite(pairs)
            pairs, opened = [], None
        elif opened is None:
            match = REPLY_OPEN.match(line)
            if match:
                opened = (i, match.group("attrs").strip())
        elif REPLY_CLOSE.match(line):
            pairs.append((opened[0], i, opened[1]))
            opened = None
    rewrite(pairs)
    return out


def _defuse(line: str) -> str:
    """Indent a reply line that would parse as a heading or reply marker.

    Replies are model text, and a thread about the notebook format will quote
    these lines. Written verbatim, one would close the reply early or start a
    new thread, and the rest would read as human text: pending forever. All
    three patterns are anchored at column 0, so one space disarms them.
    """
    if HEADING.match(line) or REPLY_OPEN.match(line) or REPLY_CLOSE.match(line):
        return " " + line
    return line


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
