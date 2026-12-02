"""The loop: cycle every registered project, answer pending threads.

One pass per project per tick. Threads within a project are answered in file
order; a reply that cannot be written yet (editor holding unsaved changes) is
queued and retried on a later tick rather than dropped.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from . import frontends, providers
from .config import Config
from .frontends.base import Frontend, NotebookView
from .notebook import Notebook, Thread
from .project import Project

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
        return state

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
        system = SYSTEM_PREAMBLE + "\n" + state.project.context()

        messages = [
            providers.Message(
                role="user" if author == "human" else "assistant", text=text
            )
            for author, text in thread.transcript()
        ]
        if not messages:
            return None

        try:
            reply = providers.complete(
                spec,
                system,
                messages,
                max_tokens=settings["max_tokens"],
                effort=settings.get("effort"),
                cache_ttl=settings.get("cache_ttl") or "",
            )
        except providers.ProviderError as exc:
            state.errors += 1
            return Held(slug=thread.slug, text=f"**renga error:** {exc}", model=spec)

        usage = reply.usage
        state.frontend.announce(
            f"{thread.slug}: {usage.output_tokens} out, "
            f"{usage.cache_read_tokens} cached in"
            + ("" if usage.cached else " (cache MISS)")
        )
        state.project.record(thread.slug, messages[-1].text, reply.text, reply.model)
        return Held(slug=thread.slug, text=reply.text, model=f"{spec}")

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
            state.held.remove(item)

        if written:
            # Record our own bytes as "seen" so the append does not come back
            # around as new user input on the next tick.
            state.last_digest = frontends.digest(state.project.threads_path)
            state.frontend.on_appended(self.view(state))
        return written

    def tick_project(self, project: Project) -> int:
        state = self.state_for(project)
        written = self.flush(state)

        view = self.view(state)
        if not state.frontend.new_user_input(view):
            return written
        state.last_digest = view.digest

        notebook = Notebook.load(state.project.threads_path)
        for thread in notebook.pending():
            held = self.answer(state, thread)
            if held is not None:
                state.held.append(held)

        return written + self.flush(state)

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
