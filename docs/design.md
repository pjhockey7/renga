# renga — design

*Linked verse: several poets taking turns composing stanzas in response to one another.
Japan, 14th–19th c.*

A notebook you edit in nvim that an agent also writes into. You pose several
questions at once, each in its own thread; the agent answers each one as it gets
to it; you keep editing while it works. The file is the interface, so nothing
blocks on you watching it.

## Status

Skeleton implemented: provider and front-end abstractions, notebook parsing and
atomic append, project/config registry, the daemon loop, and the CLI. Not yet run
against a real model. Every mechanism marked **verified** below was measured on this
machine (NixOS, nvim 0.12.5, git 2.55.0) rather than assumed.

## Module map

```
renga/
├── providers/          model semantics, provider-neutral
│   ├── base.py         Message / Request / Reply / Usage / Provider ABC
│   ├── __init__.py     registry; resolve("anthropic/claude-opus-5-5")
│   ├── anthropic_provider.py
│   └── google_provider.py
├── frontends/          editor semantics, editor-neutral
│   ├── base.py         NotebookView; new_user_input / safe_to_append / on_appended
│   ├── files.py        digest polling + poke file; appends whenever
│   └── nvim.py         adds &modified refusal and checktime reload
├── notebook.py         threads.md format: parse, pending, atomic append
├── project.py          one .renga/ directory
├── config.py           ~/.config/renga/config.toml and the project registry
├── daemon.py           cycle every registered project
└── cli.py              init / watch / notify / status / forget / providers
```

Both registries are lazy: a provider's SDK is imported on first use, so a missing
optional dependency breaks exactly one backend instead of the daemon. Adding a
provider is one file plus one `register()` call; adding an editor is the same.

## Two workflows

**1. Ephemeral.** Launch anywhere, ask generic questions, optionally let it read the
current folder on a best-effort basis. Creates no files. Closing it ends it.

**2. Project.** An explicit `.renga/` directory holds shared context, the working
notebook, and per-thread transcripts. Threads persist; the notebook is a file nvim
and the agent edit concurrently.

Workflow 1 is almost exactly what `aichat` already does (nothing written to cwd,
sessions only with `--save-session`, folder context opt-in via `-f`). Treat it as
possibly-not-worth-building; workflow 2 is the reason this repo exists.

## Why not an existing tool

Not NIH. The specific gaps:

- **Transcript tools are synchronous by construction.** In a TUI the terminal *is*
  the output device, so something must be watching when output arrives. A file is
  not, which is why file-as-interface solves the waiting problem and a JSON wrapper
  around a TUI does not.
- **One conversation at a time.** Fan-out to isolated subagents exists in several
  tools; fan-out with a *file* as the surface, driven from nvim, does not.
- **opencode** is project-scoped around a git root (launched outside a repo it
  recorded `"worktree": "/"`), ships a TUI we don't want, and bootstraps
  `node_modules/` into `~/.config/opencode`.

The interaction model we want is a notebook, not a chat. That lineage never crossed
into LLM tooling — chat tools descended from chat.

## Architecture

Three ideas, in order of importance.

### Shared prefix, isolated threads

Context splits in two, and conflating them is the mistake:

- **Static project context** — goals, decisions, conventions. A *prefix*. Every
  thread gets a byte-identical copy, cached, so N threads cost ~1 read of it.
- **Sibling conversation** — what another thread rambled through en route to an
  answer. Deliberately *not* shared. Cross-pollinating transcripts is the mush
  we're escaping, and transcript-as-context is what makes long sessions degrade.

So: one agent invocation per thread, identical cached prefix, isolated transcripts.

### Promotion

What *should* flow between threads is conclusions, not chatter. When a thread
concludes something durable it gets written into `.renga/context.md`, and every thread
started afterward inherits it.

**Only the human promotes.** An agent writes `context.md` only when the human tags a
thread `@learn`: the daemon asks the model for what the thread settled, appends it
under *Decisions* labelled with the thread and date, and echoes it in the thread.
The tag is the approval, there is one writer (the daemon, one action at a time),
and nothing is promoted on the agent's own initiative.

### Append-only, single-writer-per-region

The human and the agent both write `threads.md`. They never write the same region:

- The agent only ever **appends** — inside a thread, or at EOF. It never rewrites a
  human-authored line.
- Insertion points are found by **searching for a sentinel**, never by remembered
  line number. Human edits shift line numbers continuously; an offset captured 30s
  ago is already wrong.
- Writes are **atomic** (temp file + `rename(2)`), so nvim never sees a partial file.

## On-disk layout

Per project, created by `renga init`:

```
.renga/
├── context.md      # shared prefix. Human-curated; @learn appends on request.
├── threads.md      # the working surface. Both write; append-only for agents.
├── config.toml     # optional per-project overrides (model, frontend)
├── sessions/       # per-thread transcripts, append-only, safe to delete
└── .poke           # transient: an editor asking for a look now
```

Global, holding the registry the daemon cycles through:

```
~/.config/renga/config.toml

    model = "anthropic/claude-opus-5-5"
    frontend = "nvim"   # finds a running nvim holding threads.md; else acts like "files"
    poll_interval = 2.0

    [[projects]]
    path = "/home/pj/repos/pjhockey7/rutter/master"
```

`renga init [path]` creates `.renga/` and appends to `[[projects]]`. Registered
paths whose `.renga/` has since vanished are skipped, not errors.

## threads.md format

Every anchor is searchable text, so the format survives concurrent editing.

```markdown
## thread: chart-downloads @open
Can I stream MBTiles tiles on demand instead of bundling them?

<!-- renga:reply model=anthropic/claude-opus-5-5 -->
...agent wrote this...
<!-- /renga:reply -->

## thread: gps-loading @open
```

- Threads are `## thread: <slug> @<state>` headings.
- State is a tag you flip in your editor: `@open`, `@done`, `@hold`.
- `@working` is the daemon's own tag: it flips `@open` to `@working` when it sends
  a thread to the model and back to `@open` when the reply is written, so you can
  see a request is in flight. A daemon that starts and finds `@working` left behind
  by a dead run reopens it.
- Action tags run once on the next pass, then become an inert result:
  `@save` → copy to `.renga/saved/<slug>.md`, tagged `@saved`; `@learn` → conclusions
  appended to `context.md`, tagged `@learned`; `@close` → thread removed from
  `threads.md`, with a copy in `.renga/trash/`. Copies are re-tagged `@hold` so
  pasting one back parks it rather than re-asking. Logic in `renga/tags.py`.
- The agent writes **both** reply markers itself. You never type a placeholder.
- Every reply is a vim fold, via a modeline near the top of `threads.md` that makes
  each `<!-- renga` a fold start and each `<!-- /renga` an end, with `foldlevel=1`.
  The newest reply in a thread (`renga:latest`) is a depth-1 fold, so it starts
  open and `zc` closes it. Earlier replies (`renga:reply` plus a `<!-- renga:fold -->`
  comment on each marker line) are depth 2, so they start closed. The daemon
  rewrites its own marker lines into this shape on every append; all spellings
  parse the same.
- Start a new thread by typing a new heading. No command, no mode.

A thread is **pending** when it is `@open` and the last authored block in it is
yours. That one rule gives follow-ups for free: type under an existing reply, save,
and the thread is pending again.

The only line the daemon ever rewrites is a heading, via `set_state` — and you are
not editing a heading while waiting on a reply.

## The daemon loop

**Do not use inotify on `threads.md`.** It fires on the agent's own appends, which
re-triggers processing — a feedback loop you then have to filter. Trigger on the
human's save instead, so agent writes never trigger work.

1. `:w` in nvim → `BufWritePost` → poke the daemon
2. Daemon parses threads, spawns one request per unanswered thread
3. **Before writing, query `&modified` over nvim's RPC socket.** If the buffer is
   dirty, queue the reply and retry after the next save
4. Write atomically, then `--remote-expr 'execute("checktime")'` → buffer reloads
   under the cursor
5. A 2s `checktime` timer in nvim is a pure backstop for when the socket is absent

### nvim side

```lua
vim.o.autoread = true

vim.api.nvim_create_autocmd("BufWritePost", {
  pattern = "*/.renga/threads.md",
  callback = function() vim.system({ "renga", "notify", vim.fn.expand("%:p") }) end,
})

local t = vim.uv.new_timer()
t:start(2000, 2000, vim.schedule_wrap(function() vim.cmd("silent! checktime") end))
```

No `--listen` needed: every nvim already serves `v:servername` (`$XDG_RUNTIME_DIR/nvim.<pid>.0`), and the nvim front-end asks each one whether it holds `threads.md`. Pin one with `nvim_socket` only if several nvims have it open.

### Daemon side

```bash
nvim --server /tmp/nvim-renga.sock --remote-expr '&modified'              # 1 = dirty, hold
nvim --server /tmp/nvim-renga.sock --remote-expr 'execute("checktime")'   # reload
```

Use `--remote-expr`, **not** `--remote-send`. `--remote-send ':checktime<CR>'` types
into the buffer if the user is in insert mode; `--remote-expr` evaluates without
touching modes. Since it is a general expression channel, the daemon can also jump
the cursor to a new reply or echo `thread 3 answered`.

## Providers

Anthropic and Google, behind one function:

```
ask(model, system, messages, tools?) -> { text, tool_calls, usage }
```

Roughly 50–80 lines per adapter. At one turn of depth this is two JSON shapes, not
the full cross-provider normalization problem.

Notes that cost a day if rediscovered the hard way:

- Model ids: `claude-opus-5-5` (default), `claude-sonnet-5-5`, `claude-haiku-5-5`. No date suffixes.
- Use `thinking: {type: "adaptive"}`. The older `budget_tokens` form returns **400**
  on Opus 5.
- `max_tokens` ~16000 for non-streaming. Lowball it and output truncates mid-sentence.
- Check `ant auth status` before writing key handling — a zero-arg SDK client picks
  up an existing profile.

### Tool calling

Represented once, neutrally, in `providers/base.py`:

```
ToolSpec    what the model may call      (name, description, JSON Schema, strict)
ToolCall    what the model asked for     (id, name, parsed arguments)
ToolResult  what happened when you ran it (id, name, content, is_error)
```

Calls pair to results by `id`. The one-round exchange is a single `if`, and
`Request.followup` builds the second request:

```python
reply = provider.complete(req)
if reply.wants_tools:
    results = [run(call) for call in reply.tool_calls]
    reply = provider.complete(req.followup(reply, results))
```

A `while` here is what turns this into an agent. That stays opt-in.

The one loop that exists is read-only exploration (`renga/tools.py`): `list_files`,
`read_file`, `grep`, confined to the project root, refusing `.git` and common secret
files. It is on per project via `tools = "read"` in `.renga/config.toml`, which
`renga init` writes, and capped at `max_tool_rounds`. Each round's assistant turn
is replayed in the provider's native form (`Message.native`) so thinking blocks
and thought signatures survive, and the newest message carries a cache breakpoint
so a round re-reads earlier rounds from cache.

`model = "claude-code"` (or `"claude-code/<model>"`) bypasses the providers and the
loop above: `renga/claude_code.py` runs `claude -p` in the project root with only
Read/Grep/Glob, one Claude Code session per thread (follow-ups `--resume` it), and
`ANTHROPIC_API_KEY` stripped from its environment so it bills the claude.ai
subscription instead of API credits.

Rules the adapters enforce so callers never have to think about them:

- **Arguments are always a parsed dict.** Never string-match serialized arguments;
  escaping varies between models and providers.
- **All results for one assistant turn ride in a single user message.** Splitting
  them teaches models to stop issuing parallel calls.
- **A failed tool still returns a result**, with `is_error=True`. Dropping it
  leaves the model holding a call it cannot resolve.
- **The assistant turn is replayed verbatim** via `Reply.to_message()` — keeping
  only the text and dropping the calls breaks the pairing.

Where the two providers actually differ, and where that is absorbed:

| | Anthropic | Google |
|---|---|---|
| Declaration | `tools` with `input_schema` | `FunctionDeclaration.parameters_json_schema` (raw JSON Schema, no conversion) |
| The call | `tool_use` block, id always present | part with `function_call`; `id` exists but may be unset |
| The result | `tool_result` with `tool_use_id` | part with `function_response`, matched by **name** |
| `strict` | enforced on the tool definition | no equivalent; advisory |

Google's adapter therefore always sends the tool *name* back, passes a real id
through when the model supplied one, and otherwise synthesises `renga:<i>:<name>` —
an id that carries the name, so the adapter needs no per-request state and stays
safe to share across concurrent threads.

### Caching

The shared prefix is the whole reason fan-out is affordable.

- `cache_control: {type: "ephemeral"}` on the context block, placed **first**.
- Minimum cacheable prefix ~1024 tokens; shorter silently doesn't cache.
- Use the **1-hour TTL**, not the 5-minute default — threads fire minutes apart.
- Watch `usage.cache_read_input_tokens`. Zero across runs means something volatile
  (a timestamp, unsorted keys) is in the prefix and you're paying N times over.

## Non-goals

- No TUI. Output goes to a file or to stdout.
- No npm, no bun, no `node_modules` anywhere.
- No autonomous loops by default. Loops are a mode you ask for explicitly.
- No auto-promotion to shared context.

Editing code **is** in scope. See "Editing" below.

## Editing

Threads edit code, which has consequences the question-answering design did not:

- **`str_replace`, not diffs.** Models generate patches with wrong line numbers and
  context; `patch` then fails or partially applies. A unique-string replacement
  fails loudly instead, which is the property that matters. Whole-file rewrite
  costs output tokens proportional to file size and destroys concurrent edits.
- **Use the provider's trained editor tool where one exists.** Anthropic ships a
  schema-less `text_editor_20250728` the model is trained on; prefer it over a
  custom schema and hand-implement the same semantics for providers without one.
- **Line numbers in `read_file` are required, not cosmetic** -- structured
  addressing is what makes an edit instruction unambiguous.
- **`safe_to_append(view)` must become `safe_to_write(path)`.** The dirty-buffer
  hazard applies to every file the agent touches, not just the notebook. The nvim
  implementation barely changes; `getbufvar(bufnr(path), "&modified")` is already
  path-keyed.
- **Agent-vs-agent races are new.** Append-only discipline solved human-vs-agent on
  one file. Two threads editing the same source file is a different problem, and
  parallel threads is the whole premise.

### Open: isolation strategy

Leading candidate, because it fits the bare-repo/worktree layout already in use:
each editing thread gets `git worktree add .renga/work/<slug>`. Threads cannot
collide, the working copy is never changed by something unread, review is
`git diff`, and discarding is `git worktree remove`. Costs disk, and makes "where
did it edit" a question with an answer.

Alternatives not yet ruled out: serialise edits to one thread at a time per
project; or edit in place and require clean git state per thread.

## Open questions

1. **Ordering.** With four threads open, which runs first? FIFO is probably right,
   but there needs to be a way to say "this one now."
2. **Cost visibility.** Parallel fan-out hides spend in a way a single transcript
   doesn't. Print per-thread tokens from day one.
3. **Bare-repo worktrees.** A worktree has a `.git` *file*, not a directory. Project
   root detection must resolve to the worktree root, not the bare repo. Verify
   against this repo's own layout.
4. **Is workflow 1 worth building** given `aichat` exists? Deferred until workflow 2
   is real.

## Appendix: verified mechanics

Measured here, not assumed.

**External write + remote checktime reloads the buffer.** Headless nvim holding
`t.md`, external atomic append, then `--remote-expr 'execute("checktime")'`:

```
buffer BEFORE checktime: one
buffer AFTER  checktime: one|two
modified flag: 0
```

**A dirty buffer silently diverges — this is the real hazard.** Local unsaved edit,
then external append, then checktime:

```
buffer AFTER: one|my-unsaved-edit
on disk:      one|agent-reply
```

No reload, no prompt in headless. If the user then `:w`, **the agent's reply is
lost.** This is why step 3 of the daemon loop queries `&modified` before writing.

**nixpkgs has everything needed:** `python3Packages.anthropic` 0.75.0,
`google-genai` 1.54.0, `watchfiles` 1.0.5, `pyyaml` 6.0.3.
