"""Action tags: things a thread's heading asks the daemon to do once.

    @save   copy the thread to .renga/saved/<slug>.md         -> @saved
    @learn  summarise its decisions/conclusions into context.md -> @learned
    @close  remove it from threads.md (a copy goes to .renga/trash/)

Each is triggered by the human flipping the tag and saving, and replaced by an
inert result tag (or the thread's removal), so it never runs twice. @learn is the
one sanctioned way anything but the human writes context.md: the tag is the
human's approval, and the entry is shown back in the thread.
"""

from __future__ import annotations

import datetime as _dt
from pathlib import Path

from . import claude_code, providers
from .notebook import HOLD, Notebook, _write_atomic
from .project import Project

LEARN_SYSTEM = """\
You maintain the shared context file of a software project. Every future
conversation about the project starts by reading it, so it holds only what is
durable: decisions made, conclusions reached, constraints discovered, and
conventions agreed. Not questions, not exploration, not chatter.

You are given one finished conversation thread and the current context file.
Extract what the thread settled that a future reader needs and the context file
does not already say. Write each item as one terse markdown bullet ("- ...")
that stands alone without the thread. Include the reason when the thread gave
one. Output only the bullets, nothing before or after them.

If the thread settled nothing durable, or the context file already covers it,
output exactly: NONE
"""

DECISIONS_HEADING = "## Decisions"


def save_copy(project: Project, notebook: Notebook, slug: str, folder: str) -> Path:
    """Write the thread to .renga/<folder>/<slug>.md, never overwriting a copy.

    The heading is re-tagged @hold so pasting it back into threads.md brings the
    thread back parked rather than immediately answered.
    """
    lines = notebook.thread_lines(slug)
    if lines:
        lines[0] = f"## thread: {slug} @{HOLD}"
    target_dir = project.dir / folder
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{slug}.md"
    n = 2
    while target.exists():
        target = target_dir / f"{slug}-{n}.md"
        n += 1
    _write_atomic(target, "\n".join(lines) + "\n")
    return target


def learn(project: Project, notebook: Notebook, slug: str, settings: dict) -> str:
    """Ask the model for the thread's durable conclusions. "" if there are none."""
    thread_text = "\n".join(notebook.thread_lines(slug))
    message = providers.Message(
        role="user",
        text=(
            "<context_file>\n" + project.context() + "\n</context_file>\n\n"
            "<thread>\n" + thread_text + "\n</thread>"
        ),
    )
    spec = settings["model"]
    if claude_code.is_spec(spec):
        # One tool-less, unsaved turn; on the subscription like the rest.
        try:
            text = claude_code.run(
                message.text, cwd=project.root, model=claude_code.model_of(spec),
                system=LEARN_SYSTEM,
            ).text.strip()
        except claude_code.ClaudeCodeError as exc:
            raise providers.ProviderError(str(exc)) from exc
        return "" if not text or text == "NONE" else text

    reply = providers.complete(
        spec,
        LEARN_SYSTEM,
        [message],
        max_tokens=8000,
        effort=settings.get("effort"),
        cache_ttl=settings.get("cache_ttl") or "",
    )
    text = reply.text.strip()
    if not text or text == "NONE" or reply.truncated:
        return ""
    return text


def add_to_context(project: Project, slug: str, bullets: str) -> None:
    """File the bullets at the end of context.md's Decisions section.

    Appended rather than merged: the human curates context.md, and an entry
    labelled with its thread and date is easy to edit or move later.
    """
    entry = [f"### From thread {slug} ({_dt.date.today().isoformat()})", "", bullets]
    lines = project.context().rstrip("\n").split("\n")
    try:
        start = lines.index(DECISIONS_HEADING)
    except ValueError:
        lines += ["", DECISIONS_HEADING, ""]
        start = len(lines) - 2
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")),
        len(lines),
    )
    # Exactly one blank line on each side of the entry, whatever was there.
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1
    after = [""] if end < len(lines) and lines[end].strip() else []
    lines[end:end] = ["", *entry, *after]
    _write_atomic(project.context_path, "\n".join(lines) + "\n")
