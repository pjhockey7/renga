"""Answer threads by running Claude Code (`claude -p`) in the project directory.

Selected with `model = "claude-code"` (the CLI's default model) or
`"claude-code/<model>"`, e.g. "claude-code/opus". Unlike the API providers this
is a whole agent, not one model turn: Claude Code runs its own tool loop, so
renga hands it the question and takes back the finished answer.

  * Billing: ANTHROPIC_API_KEY is removed from the child's environment, so the
    CLI uses its claude.ai login and the work counts against the subscription
    rather than API credits.
  * Read-only: only the Read, Grep and Glob tools are made available (none when
    the project's `tools` setting is off). Nothing can edit, run commands or
    reach the web.
  * Follow-ups: each thread maps to one Claude Code session, remembered in
    .renga/sessions/<slug>.claude.json, and a follow-up resumes it with only the
    new text. If the session is gone, a fresh one is started from the whole
    thread.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

NAME = "claude-code"
READ_TOOLS = ["Read", "Grep", "Glob"]
TIMEOUT = 30 * 60

TOOLS_NOTE = """\
You can read this project's files with the Read, Grep and Glob tools; the
working directory is the project root. Look before you answer: read the code
the question touches rather than guessing, and cite what you found as
path:line. You cannot change files. When a change is warranted, show it as a
fenced diff or a before/after snippet with its path, so the human can apply it.
"""


class ClaudeCodeError(RuntimeError):
    pass


@dataclass
class Result:
    text: str
    session_id: str
    turns: int
    seconds: float
    api_cost_usd: float  # what the API would charge; not billed on a subscription


def is_spec(spec: str) -> bool:
    return spec.partition("/")[0].strip() == NAME


def model_of(spec: str) -> str:
    return spec.partition("/")[2].strip()


def run(
    prompt: str,
    *,
    cwd: Path,
    model: str = "",
    tools: list[str] | None = None,
    append_system: str = "",
    system: str = "",
    session_id: str = "",
    resume: bool = False,
) -> Result:
    """One `claude -p` call. With no session_id the session is not persisted."""
    exe = shutil.which("claude")
    if exe is None:
        raise ClaudeCodeError("`claude` (Claude Code CLI) not found on PATH")

    cmd = [exe, "-p", "--output-format", "json", "--tools", ",".join(tools or [])]
    if model:
        cmd += ["--model", model]
    if system:
        cmd += ["--system-prompt", system]
    if append_system:
        cmd += ["--append-system-prompt", append_system]
    if not session_id:
        cmd += ["--no-session-persistence"]
    elif resume:
        cmd += ["--resume", session_id]
    else:
        cmd += ["--session-id", session_id]

    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    try:
        out = subprocess.run(
            cmd,
            input=prompt,  # stdin, not argv: a whole thread can be long
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise ClaudeCodeError(f"claude -p timed out after {TIMEOUT // 60} min") from exc

    try:
        data = json.loads(out.stdout)
    except ValueError:
        detail = (out.stderr or out.stdout).strip().splitlines()
        raise ClaudeCodeError(
            f"claude -p exited {out.returncode}: {detail[-1] if detail else 'no output'}"
        ) from None
    if data.get("is_error") or data.get("subtype") != "success":
        raise ClaudeCodeError(f"claude -p failed: {data.get('result') or data.get('subtype')}")

    return Result(
        text=(data.get("result") or "").strip(),
        session_id=data.get("session_id") or session_id,
        turns=int(data.get("num_turns") or 0),
        seconds=(data.get("duration_ms") or 0) / 1000,
        api_cost_usd=float(data.get("total_cost_usd") or 0.0),
    )


def answer_thread(
    *,
    root: Path,
    sessions_dir: Path,
    slug: str,
    transcript: list[tuple[str, str]],
    spec: str,
    system_note: str,
    read_tools: bool,
) -> Result:
    """Answer the newest human text in a thread, resuming its session if any."""
    store = sessions_dir / f"{slug}.claude.json"
    known = _load_session(store)
    common = dict(
        cwd=root,
        model=model_of(spec),
        tools=READ_TOOLS if read_tools else [],
        append_system=system_note + ("\n" + TOOLS_NOTE if read_tools else ""),
    )

    result = None
    if known:
        try:
            result = run(_new_human_text(transcript), session_id=known, resume=True, **common)
        except ClaudeCodeError:
            result = None  # session expired or deleted: rebuild from the thread
    if result is None:
        result = run(_whole_thread(transcript), session_id=str(uuid.uuid4()), **common)

    sessions_dir.mkdir(parents=True, exist_ok=True)
    store.write_text(json.dumps({"session_id": result.session_id}) + "\n", encoding="utf-8")
    return result


def _load_session(store: Path) -> str:
    try:
        return json.loads(store.read_text(encoding="utf-8")).get("session_id", "")
    except (OSError, ValueError):
        return ""


def _new_human_text(transcript: list[tuple[str, str]]) -> str:
    """The human blocks after the last reply: what a resumed session hasn't seen."""
    tail: list[str] = []
    for author, text in reversed(transcript):
        if author != "human":
            break
        tail.append(text)
    return "\n\n".join(reversed(tail))


def _whole_thread(transcript: list[tuple[str, str]]) -> str:
    """A thread with earlier replies, flattened for a fresh session."""
    new = _new_human_text(transcript)
    earlier = transcript[: len(transcript) - sum(1 for _ in _trailing_human(transcript))]
    if not earlier:
        return new
    parts = ["Earlier in this thread:\n"]
    for author, text in earlier:
        tag = "me" if author == "human" else "you"
        parts.append(f"<{tag}>\n{text}\n</{tag}>")
    parts.append("\nMy new message:\n\n" + new)
    return "\n".join(parts)


def _trailing_human(transcript: list[tuple[str, str]]):
    for author, _ in reversed(transcript):
        if author != "human":
            return
        yield author
