"""The loop: cycle every registered project, answer pending threads.

One pass per project per tick. Threads within a project are answered in file
order; a reply that cannot be written yet (editor holding unsaved changes) is
queued and retried on a later tick rather than dropped.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from . import claude_code, frontends, providers, tags
from .config import Config
from .frontends.base import Frontend, NotebookView
from .notebook import (
    ACTIONS,
    CLOSE,
    HOLD,
    LEARN,
    LEARNED,
    OPEN,
    SAVE,
    SAVED,
    WORKING,
    Notebook,
    Thread,
)
from .project import Project
from .tools import TOOLS_PREAMBLE, Workspace

SYSTEM_PREAMBLE = """\
You are answering one thread in a shared notebook. The human keeps several
threads open at once and reads replies later, so each reply must stand on its
own: no "as discussed above", no reference to other threads.

Answer the thread directly and stop. Do not restate the question, do not open
with pleasantries, do not offer to continue. Markdown is fine; keep headings
shallow since your reply is nested inside a document.

Project context follows.
"""


@dataclass
class Held:
    slug: str
    text: str
    model: str
    # Once written, a heading still tagged `replaces` is retagged `then`. A
    # human retag in the meantime wins.
    replaces: str = WORKING
    then: str = OPEN


@dataclass
class ProjectState:
    project: Project
    frontend: Frontend
    last_digest: str | None = None
    held: list[Held] = field(default_factory=list)
    errors: int = 0


class Daemon:
    def __init__(self, config: Config | None = None) -> None:
        self.config = config or Config.load()
        self.states: dict[Path, ProjectState] = {}

    # -- setup ------------------------------------------------------------

    def state_for(self, project: Project) -> ProjectState:
        key = project.root.resolve()
        state = self.states.get(key)
        if state is None:
            settings = project.settings(self.config)
            frontend = frontends.build(
                settings["frontend"], socket=settings.get("nvim_socket")
            )
            state = ProjectState(project=project, frontend=frontend)
            self.states[key] = state
            self.recover(state)
        return state

    def recover(self, state: ProjectState) -> None:
        """Reopen threads a previous daemon left @working.

        Runs once per project per daemon. Nothing is in flight yet, so any
        @working heading belongs to a run that died mid-request; reopening it
        makes the thread pending again and it gets answered this time.
        """
        notebook = Notebook.load(state.project.threads_path)
        stuck = [t.slug for t in notebook.threads if t.state == WORKING]
        if not stuck or not state.frontend.safe_to_append(self.view(state)):
            return
        for slug in stuck:
            notebook.set_state(slug, OPEN)
        state.frontend.on_appended(self.view(state))
        self.log(state, f"reopened {', '.join(stuck)} (left @working by an earlier run)")

    def log(self, state: ProjectState, message: str) -> None:
        """One status line to the terminal running the daemon, and the editor."""
        print(f"renga: {state.project.name}: {message}", flush=True)
        state.frontend.announce(message)

    def mark_working(self, state: ProjectState, threads: list[Thread]) -> None:
        """Flip pending headings to @working so the human sees the request start.

        Skipped while the editor holds unsaved changes -- writing then would be
        clobbered by the human's next save, the same hazard replies queue for.
        """
        before = self.view(state)
        if not state.frontend.safe_to_append(before):
            return
        notebook = Notebook.load(state.project.threads_path)
        for thread in threads:
            current = notebook.find(thread.slug)
            if current is not None and current.state == OPEN:
                notebook.set_state(thread.slug, WORKING)
        self._record_own_write(state, before=before)
        state.frontend.on_appended(self.view(state))

    def view(self, state: ProjectState) -> NotebookView:
        path = state.project.threads_path
        return NotebookView(
            path=path,
            poke_path=state.project.poke_path,
            digest=frontends.digest(path),
            last_digest=state.last_digest,
        )

    # -- work -------------------------------------------------------------

    def answer(self, state: ProjectState, thread: Thread) -> Held | None:
        """Run one thread against its provider. Returns the reply to write."""
        settings = state.project.settings(self.config)
        spec = settings["model"]
        workspace = Workspace(state.project.root) if settings.get("tools") == "read" else None
        system = SYSTEM_PREAMBLE
        if workspace is not None:
            system += "\n" + TOOLS_PREAMBLE
        system += "\n" + state.project.context()

        messages = [
            providers.Message(
                role="user" if author == "human" else "assistant", text=text
            )
            for author, text in thread.transcript()
        ]
        if not messages:
            return None

        if claude_code.is_spec(spec):
            return self._answer_with_claude_code(state, thread, spec, settings)

        try:
            provider, req = providers.request(
                spec,
                system,
                messages,
                tools=workspace.specs if workspace is not None else [],
                max_tokens=settings["max_tokens"],
                effort=settings.get("effort"),
                cache_ttl=settings.get("cache_ttl") or "",
            )
            reply = provider.complete(req)
            usage = reply.usage
            rounds = 0
            limit = max(1, int(settings.get("max_tool_rounds") or 1))
            # The last round's results carry the stop instruction, and whatever
            # the model says to that is final even if it asks for more tools.
            while reply.wants_tools and workspace is not None and rounds < limit:
                rounds += 1
                for call in reply.tool_calls:
                    self.log(state, f"{thread.slug}: {Workspace.describe(call)}")
                results = [workspace.run(call) for call in reply.tool_calls]
                req = req.followup(reply, results)
                if rounds >= limit:
                    # Out of rounds: hand back the results with an instruction
                    # to stop exploring and answer from what it has.
                    req.messages[-1].text = (
                        f"[renga] Tool limit reached ({limit} rounds). Do not call "
                        "more tools; answer now from what you have found."
                    )
                    # Tools stay declared: Anthropic rejects a request whose
                    # history holds tool_use blocks but defines no tools.
                reply = provider.complete(req)
                usage = usage + reply.usage
        except providers.ProviderError as exc:
            state.errors += 1
            return Held(slug=thread.slug, text=f"**renga error:** {exc}", model=spec)

        if not reply.text:
            reply.text = "**renga:** the model ended without a written answer."
        if reply.truncated:
            reply.text += "\n\n**renga:** reply cut off at max_tokens."
        self.log(
            state,
            f"{thread.slug}: {usage.input_tokens} in, {usage.cache_read_tokens} cached, "
            f"{usage.output_tokens} out"
            + (f", {rounds} tool round{'s' if rounds != 1 else ''}" if workspace else ""),
        )
        state.project.record(thread.slug, messages[-1].text, reply.text, reply.model)
        return Held(slug=thread.slug, text=reply.text, model=f"{spec}")

    def _answer_with_claude_code(
        self, state: ProjectState, thread: Thread, spec: str, settings: dict
    ) -> Held:
        """Hand the thread to `claude -p`; it runs its own (read-only) tool loop."""
        project = state.project
        try:
            result = claude_code.answer_thread(
                root=project.root,
                sessions_dir=project.sessions_dir,
                slug=thread.slug,
                transcript=thread.transcript(),
                spec=spec,
                system_note=SYSTEM_PREAMBLE + "\n" + project.context(),
                read_tools=settings.get("tools") == "read",
            )
        except claude_code.ClaudeCodeError as exc:
            state.errors += 1
            return Held(slug=thread.slug, text=f"**renga error:** {exc}", model=spec)
        self.log(
            state,
            f"{thread.slug}: {result.turns} turns in {result.seconds:.0f}s on the "
            f"subscription (~${result.api_cost_usd:.2f} at API prices)",
        )
        text = result.text or "**renga:** Claude Code ended without a written answer."
        project.record(thread.slug, thread.prompt(), text, spec)
        return Held(slug=thread.slug, text=text, model=spec)

    def flush(self, state: ProjectState) -> int:
        """Write whatever is queued, if the front-end says it is safe."""
        if not state.held:
            return 0
        view = self.view(state)
        if not state.frontend.safe_to_append(view):
            return 0

        written = 0
        for item in list(state.held):
            notebook = Notebook.load(state.project.threads_path)
            if notebook.append_reply(item.slug, item.text, model=item.model):
                written += 1
                thread = notebook.find(item.slug)
                # Only undo our own marker; if the human retagged the thread
                # (@done, @hold) while it was in flight, theirs wins.
                if thread is not None and thread.state == item.replaces:
                    notebook.set_state(item.slug, item.then)
                self.log(state, f"{item.slug}: replied")
            else:
                self.log(state, f"{item.slug}: thread heading gone; reply dropped")
            state.held.remove(item)

        if written:
            self._record_own_write(state, before=view)
            state.frontend.on_appended(self.view(state))
        return written

    def _record_own_write(self, state: ProjectState, before: NotebookView) -> None:
        """Mark the notebook as seen after renga wrote to it.

        `before` is the view taken just ahead of the write. If the file had
        already changed since we last looked -- the human saved while a request
        was in flight -- recording the new digest would hide that save, and a
        follow-up typed then would never be answered. Leave it unseen instead,
        so the next tick re-scans.
        """
        if before.digest != state.last_digest:
            state.last_digest = None
        else:
            state.last_digest = frontends.digest(state.project.threads_path)

    def tick_project(self, project: Project) -> int:
        state = self.state_for(project)
        written = self.flush(state)

        view = self.view(state)
        if not state.frontend.new_user_input(view):
            return written
        state.last_digest = view.digest

        # A thread with a queued reply was handled already and is only waiting
        # for a safe moment to write (unsaved editor buffer); don't redo it.
        queued = {held.slug for held in state.held}
        self.run_tags(state, queued)
        written += self.flush(state)  # @learn replies, written this pass

        notebook = Notebook.load(state.project.threads_path)
        pending = [t for t in notebook.pending() if t.slug not in queued]
        if pending:
            self.mark_working(state, pending)
        for thread in pending:
            self.log(state, f"{thread.slug}: asking {state.project.settings(self.config)['model']}")
            try:
                held = self.answer(state, thread)
            except Exception as exc:
                # Anything escaping here would leave the heading @working until
                # a restart; turn it into a visible error reply instead.
                held = Held(slug=thread.slug, text=f"**renga error:** {exc}", model="renga")
            if held is not None:
                state.held.append(held)
            # Write each reply as it lands rather than after the whole pass, so
            # one slow thread does not hold back the others' answers.
            written += self.flush(state)

        return written

    # -- action tags ------------------------------------------------------

    def run_tags(self, state: ProjectState, queued: set[str]) -> None:
        """Act on @save / @close / @learn headings, each exactly once."""
        notebook = Notebook.load(state.project.threads_path)
        for thread in notebook.threads:
            if thread.state not in ACTIONS or thread.slug in queued:
                continue
            try:
                if thread.state == LEARN:
                    self._learn(state, thread.slug)
                else:
                    self._save_or_close(state, thread.slug, thread.state)
            except Exception as exc:
                self.log(state, f"{thread.slug}: @{thread.state} failed: {exc}")

    def _save_or_close(self, state: ProjectState, slug: str, tag: str) -> None:
        before = self.view(state)
        if not state.frontend.safe_to_append(before):
            return  # unsaved edits; the save that clears them retriggers this
        notebook = Notebook.load(state.project.threads_path)
        if tag == SAVE:
            copy = tags.save_copy(state.project, notebook, slug, "saved")
            notebook.set_state(slug, SAVED)
            self.log(state, f"{slug}: saved to {copy.relative_to(state.project.root)}")
        elif tag == CLOSE:
            copy = tags.save_copy(state.project, notebook, slug, "trash")
            notebook.remove_thread(slug)
            self.log(state, f"{slug}: closed (copy in {copy.relative_to(state.project.root)})")
        self._record_own_write(state, before=before)
        state.frontend.on_appended(self.view(state))

    def _learn(self, state: ProjectState, slug: str) -> None:
        project = state.project
        context = NotebookView(
            path=project.context_path, poke_path=project.poke_path, digest="", last_digest=None
        )
        if not state.frontend.safe_to_append(context):
            self.log(state, f"{slug}: @learn waits; context.md has unsaved changes")
            return
        settings = project.settings(self.config)
        self.log(state, f"{slug}: learning")
        notebook = Notebook.load(project.threads_path)
        try:
            bullets = tags.learn(project, notebook, slug, settings)
        except providers.ProviderError as exc:
            # Park it rather than leave @learn to re-run on every save.
            state.held.append(Held(slug, f"**renga error during @learn:** {exc}",
                                   settings["model"], replaces=LEARN, then=HOLD))
            return

        if not bullets:
            text = "Nothing durable to add to context.md."
        elif state.frontend.safe_to_append(context):
            tags.add_to_context(project, slug, bullets)
            state.frontend.on_appended(context)
            text = f"Added to context.md under {tags.DECISIONS_HEADING[3:]}:\n\n{bullets}"
            self.log(state, f"{slug}: added {bullets.count(chr(10)) + 1} line(s) to context.md")
        else:
            text = ("context.md gained unsaved changes while this ran, so nothing was "
                    f"written there. Add these yourself:\n\n{bullets}")
        state.held.append(Held(slug, text, settings["model"], replaces=LEARN, then=LEARNED))

    def tick(self) -> int:
        written = 0
        for root in self.config.live_projects():
            try:
                written += self.tick_project(Project(root=root))
            except Exception as exc:  # one bad project must not kill the loop
                print(f"renga: {root}: {exc}")
        return written

    def run(self) -> None:
        interval = float(self.config.get("poll_interval", 2.0))
        projects = self.config.live_projects()
        print(f"renga: watching {len(projects)} project(s), every {interval}s")
        for root in projects:
            print(f"  {root}")
        try:
            while True:
                self.tick()
                time.sleep(interval)
        except KeyboardInterrupt:
            pass
        finally:
            for state in self.states.values():
                state.frontend.close()
