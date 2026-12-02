# renga

A notebook you edit in nvim that an agent also writes into.

Pose several questions at once, each in its own thread. The agent answers each as it
gets to it. You keep editing while it works — the file is the interface, so nothing
blocks on you watching a terminal.

> *renga* — "linked verse." Several poets taking turns composing stanzas in response
> to one another. Japan, 14th–19th c.

```markdown
## thread: chart-downloads @open
Can I stream MBTiles tiles on demand instead of bundling them?
<!-- reply -->
...agent appends here...

## thread: gps-loading @open
```

Status: **skeleton.** Abstractions, notebook parsing, the daemon loop and the CLI
work; not yet run against a real model. See [docs/design.md](docs/design.md) for the
architecture, the `threads.md` format, the nvim reload discipline, and the open
questions.

## Use

```bash
renga init [path]     # create .renga/ here and register it
renga watch           # cycle every registered project
renga watch --once    # single pass, for testing
renga notify [path]   # tell the daemon to look now (call from your editor)
renga status          # registered projects and pending threads
renga providers       # available model backends and front-ends
```

## Shape

```
.renga/
├── context.md      # shared prefix, human-curated
├── config.toml     # optional per-project overrides
├── threads.md      # the working surface
└── sessions/       # per-thread transcripts
```

Anthropic and Google models. No TUI, no npm, no bun.

## Development

```bash
nix-shell
```
