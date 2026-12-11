"""renga command line.

    renga init [path]      create .renga/ and register the project
    renga watch            cycle every registered project
    renga notify [path]     tell the daemon to look now (call from your editor)
    renga status           registered projects and pending threads
    renga forget [path]    unregister without deleting anything
    renga providers        what model backends and front-ends are available
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import frontends, providers
from .config import Config
from .daemon import Daemon
from .notebook import Notebook
from .project import Project


def cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.path or Path.cwd()).resolve()
    if not root.is_dir():
        print(f"renga: not a directory: {root}", file=sys.stderr)
        return 1

    project = Project(root=root)
    created = project.create()
    config = Config.load()
    registered = config.add_project(root)

    print(f"{'created' if created else 'exists '} {project.dir}")
    print(f"{'registered' if registered else 'already'} in {config.path}")
    if created:
        print(f"\nedit {project.context_path}")
        print(f"then {project.threads_path}")
    return 0


def cmd_forget(args: argparse.Namespace) -> int:
    root = Path(args.path or Path.cwd()).resolve()
    config = Config.load()
    if config.remove_project(root):
        print(f"unregistered {root}")
        print(f"{root / '.renga'} left in place")
        return 0
    print(f"renga: not registered: {root}", file=sys.stderr)
    return 1


def cmd_notify(args: argparse.Namespace) -> int:
    """Drop a poke file so the next tick looks regardless of digest state."""
    start = Path(args.path) if args.path else Path.cwd()
    if start.is_file():
        start = start.parent
    project = Project.discover(start)
    if project is None:
        print(f"renga: no .renga above {start}", file=sys.stderr)
        return 1
    project.poke_path.parent.mkdir(parents=True, exist_ok=True)
    project.poke_path.touch()
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    config = Config.load()
    if not config.projects:
        print("no projects registered; run `renga init` in one")
        return 0

    for root in config.projects:
        project = Project(root=root)
        if not project.initialised:
            print(f"  !  {root}  (.renga missing)")
            continue
        notebook = Notebook.load(project.threads_path)
        pending = notebook.pending()
        settings = project.settings(config)
        flag = "*" if pending else " "
        print(
            f"  {flag}  {root}\n"
            f"       {len(notebook.threads)} thread(s), {len(pending)} pending"
            f"  [{settings['model']} via {settings['frontend']}]"
        )
        for thread in pending:
            print(f"       -> {thread.slug}")
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    config = Config.load()
    if args.once:
        written = Daemon(config).tick()
        print(f"wrote {written} repl{'y' if written == 1 else 'ies'}")
        return 0
    Daemon(config).run()
    return 0


def cmd_providers(args: argparse.Namespace) -> int:
    print("providers:")
    for name in providers.available():
        provider = providers.get(name)
        cache = "explicit prefix cache" if provider.supports_prefix_cache() else "implicit"
        print(f"  {name}/{provider.default_model()}  ({cache})")
    print("  claude-code[/<model>]  (runs `claude -p`; bills a claude.ai subscription)")
    print("frontends:")
    for name in frontends.available():
        print(f"  {name}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="renga", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="create .renga/ and register the project")
    p.add_argument("path", nargs="?")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("watch", help="cycle every registered project")
    p.add_argument("--once", action="store_true", help="single pass, then exit")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("notify", help="tell the daemon to look now")
    p.add_argument("path", nargs="?")
    p.set_defaults(func=cmd_notify)

    p = sub.add_parser("status", help="registered projects and pending threads")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("forget", help="unregister a project")
    p.add_argument("path", nargs="?")
    p.set_defaults(func=cmd_forget)

    p = sub.add_parser("providers", help="available model backends and front-ends")
    p.set_defaults(func=cmd_providers)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
