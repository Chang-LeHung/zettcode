# TUI Framework

`packages/zettcode-tui/src/zettcode/tui` is a terminal UI toolkit that knows nothing about
the coding agent. ZettCode is its first consumer, not its definition. This
document is the contract and the roadmap for that framework.

## Boundary

Three rules define the framework:

1. No module under `tui` may import `zett_agent`.
2. The application imports only the public surface; the framework never imports
   the application.
3. The framework ships primitives, the application owns semantics. A `Dialog`,
   a `List`, or a `DiffView` is a framework widget; the decision to approve one
   shell command is application policy.

The test is simple: if a capability stops making sense once the coding agent is
removed, it does not belong here.

## Reading order

The change looks enormous because the previous implementation was deleted
outright (+305 lines in tracked files, -2814). Treat this as a new codebase
rather than a diff, and read it bottom-up in three passes.

**Pass 1 — the closed loop (five files, ~800 lines).** `core/geometry.py` (the
data), `core/events.py` (the input model), `core/widget.py` (the contract),
`core/app.py` (routing, focus, screens, painting), `runner.py` (the terminal
loop). Everything else is built on these.

**Pass 2 — the application (~880 lines).** `app/agent/conversation/transcript/` owns the
conversation model and the render cache behind each entry,
`app/agent/conversation/projection.py` maps agent events onto it, and `app/ui/app.py` owns
the keymap, the slash commands, and the approval panel. `app/ui/widgets/transcript.py`
is the scrollable, virtualized view over the model.

**Pass 3 — by need.** `render/` for text and colour, `input/` and `terminal.py`
for the TTY, `layout/` for boxes and scrolling, `widgets/` for the component
library. Read only the widget you care about; `textarea.py` is the largest at
434 lines because it implements Readline editing.

The tests are the executable specification. Reach for `packages/zettcode-tui/tests/test_app.py` for
routing precedence, `test_layout.py` for the solver and selection,
`test_zettcode_app.py` for end-to-end application behaviour, `test_performance.py`
for the caching claims, and `test_golden.py` for what a frame should look like.

## Layers

Dependencies point downward only. `render` is a leaf utility: it depends on
nothing but `wcwidth`, so `terminal` and `core` both build on it.

```
testing      headless driver and snapshot assertions (shared with consumers)
widgets      List / Dialog / TextArea / Table / Diff / Markdown / Toast ...
core         TuiApp loop, screen stack, focus tree, event routing, keymap, scheduler, theme
layout       Rect, constraints (fixed/flex/min/max), Box/Overlay, scrolling
render       Style/Span/Canvas, differential renderer, width and wrapping
input        byte-stream decoding, key tables, paste/mouse/resize/focus events
terminal     raw mode, alternate screen, size, capability detection
```

The repository is a uv workspace of one distribution per subsystem under `packages/`, all sharing the `zettcode`
namespace (PEP 420, no `zettcode/__init__.py` anywhere): `zettcode-engine` is the runtime and the leaves it is written
on, `zettcode-tui` the framework, `zettcode-broker` the broker, `zettcode-sdk` the documented surface with the daemon
inside it, `zettcode-server` and `zettcode-gateway` its faces, `zettcode-app` the terminal, `zettcode-plugin-api` what
a plugin imports, and `zettcode` the program. Tool configuration is the root `pyproject.toml`;
`docs/internal/namespace-split.md` has the ownership of every module.

Layout (paths under `packages/<distribution>/src/zettcode/`):

```
  cli.py, plugin_cli.py  the outermost layer, shipped by `zettcode`: entry point and the plugin command
  config.py          validated settings, shipped by `zettcode-engine`
  app/               the ZettCode application (in `zettcode-app`), built on the framework
    agent/           transcript.py (the conversation model and its render
                     cache), projection.py (agent events into that model),
                     core.py (AgentClient and composition, now in engine/), title.py (the
                     one-shot session naming call), storage/ (the workspace
                     layout, the JSONL conversation tree, each session's metadata.json (and
                     the old workspace metadata.jsonl it is carried over from), and
                     the persistence plugin)
    commandline/     history.py (the shells' history files, one class per
                     shell), completion.py and arguments.py (Tab: programs,
                     paths, git, the words typed before), runner.py (the
                     process behind /bash, and how each shell is launched)
    ui/              app.py (shell, keymap, commands), inbox.py
                     (OperatorInboxMixin & NeedsYouRightPanelProvider),
                     transcript.py (the virtualized view over the model),
                     clipboard.py (reading a desktop image), widgets/
                     (shell-specific widgets such as the Composer,
                     WorkspaceSidebar, and NeedsYouWidget in needs_you_panel.py)
  tui/               the reusable, agent-agnostic framework (in `zettcode-tui`)
```

The arrows only point one way: `ui` reads `agent`, `agent` builds on `tui`, and
nothing under `tui` knows the application exists. `app/__init__.py` is the
facade over both halves, so callers keep writing `from zettcode.app import
ZettCodeApp`.

The facades are lazy: each `__init__.py` maps its public names to the module
they live in and imports one on first use (`__getattr__`, PEP 562), so asking
for a single widget does not load the Markdown parser, the diff viewer, and the
syntax scanners with it. `zettcode --help` imports nothing beyond the standard
library for the same reason — the flag that explains the program should not
build the runtime.

The application runtime is lazy in the same way, one level up:
`ZettCodeEngine.preview` assembles the settings, the session store, and the
extensions ZettCode owns, and `ZettCodeEngine.start` imports the provider SDK,
the MCP client, and the compaction tokenizer to build the agent client. The
shell paints from the preview and the first turn awaits the start, which is
what keeps a few hundred milliseconds of imports out of time-to-first-frame.

Inside the framework:

```
tui/
  capabilities.py   environment-derived terminal capabilities
  glyphs.py         the non-ASCII vocabulary every widget draws with
  terminal.py       raw mode, alternate screen, size
  runner.py         terminal-backed async loop over a TuiApp
  input/            events.py, keys.py, decoder.py, reader.py, bridge.py
  render/           style.py, text.py, color.py, canvas.py, renderer.py, ansi.py
  core/             geometry.py, events.py, host.py, widget.py, theme.py,
                    focus.py, screen.py, keymap.py, scheduler.py, app.py
  layout/           solver.py, box.py, spacing.py, overlay.py, scroll.py
  widgets/          list.py, textarea.py, dialog.py, table.py, completion.py,
                    console.py,
                    status.py, progress.py, toast.py, collapsible.py,
                    diff.py, markdown.py, text.py, tasks.py
  testing/          harness.py
```

The framework is complete for the shipping application and holds no reference to
the agent or to `zettcode.app`. The old `components.py`, `application.py`, and
`tui.py` are gone: `packages/zettcode-app/src/zettcode/app/` is the only implementation of the
application now.

## Core contracts

`core/geometry.py` owns `Point`, `Size`, `Rect`, `EdgeInsets`, and
`Constraints`. These are the only geometry types in the framework; the legacy
`components.Rect` is a re-export of `core.geometry.Rect`.

`core/events.py` owns the input model: `EventKind`, `MouseAction`, the `Event`
base with modifier flags, and the concrete `KeyEvent`, `TextEvent`,
`PasteEvent`, `MouseEvent`, `ResizeEvent`, and `FocusEvent`. `AnyEvent` is the
union every widget receives.

`core/host.py` defines `Host`, the services a running tree exposes to its
widgets: `focus`, `focused_widget`, `invalidate`, `request_layout`, `copy`,
`refresh`, and `exit`. Widgets never touch the terminal directly, which is what
makes the tree drivable without a TTY.

`render/text.py` is the single source of truth for text measurement:
`cell_glyph`, `character_width`, `display_width`, `slice_columns`, `truncate`,
`wrap_columns`, `expand_tabs`, and `expand_span_tabs`. `render/color.py` owns
`ColorDepth` and encodes one `Style` as SGR for truecolor, 256-color, 16-color,
or monochrome output.

`render/renderer.py` writes only the ranges that changed, and it does so with a
closed vocabulary: Erase in Display (`ED`), Cursor Position (`CUP`), Select
Graphic Rendition (`SGR`), and the cursor show/hide pair (`DECTCEM`). Every
sequence in the codebase is commented where it is written, and the terminal
layer's mode switches (`terminal.py`) and the input decoder's key tables are
documented the same way, because a bare `ESC[?...h` is unreadable on its own.

`capabilities.py` derives a `TerminalCapabilities` record from the environment.
Detection consults `NO_COLOR`, `COLORTERM`, `TERM`, modern terminal identity
variables (`TERM_PROGRAM`, `LC_TERMINAL`, `WT_SESSION`, `KITTY_WINDOW_ID`,
`GHOSTTY_RESOURCES_DIR`, `WEZTERM_*`, `VTE_VERSION`, etc., skipped inside
`tmux`/`screen` multiplexers so inherited parent variables do not over-claim
24-bit support), and the locale, while still erring toward the weaker terminal
when nothing identifies it. On startup, `TerminalRunner` also sends a non-blocking
`XTVERSION` query (`CSI > 0 q`) beside `OSC 11`; when a modern terminal answers
with `DCS > | <version> ST` across an SSH session that stripped environment
variables, `identify_terminal_version()` hot-upgrades colour depth, native inline
image protocol, and sextant support and triggers a fresh repaint. The mouse and
bracketed-paste flags decide which modes `terminal.py` enables and restores, so
a caller can describe a plainer terminal and have the layer speak only what it
understands; `unicode` is advisory until widgets grow ASCII glyph fallbacks.

`core/widget.py` defines `Widget`:

| Member | Role |
|---|---|
| `children` | Paint order for the subtree |
| `mount` / `unmount` | Attach and detach, running lifecycle hooks once |
| `measure(constraints)` | Preferred size within a range |
| `layout(rect)` | Assign the final rectangle, firing `on_resize` on change |
| `render(canvas)` | Paint into the shared cell canvas |
| `handle(event, host)` | Consume input, returning whether it was handled |
| `cursor()` | Requested terminal cursor position |
| `on_mount` / `on_unmount` / `on_resize` / `on_focus` / `on_blur` | Lifecycle hooks |
| `invalidate` / `request_layout` / `clear_dirty` | Dirty tracking |
| `focusable` | Whether Tab traversal may land here |
| `capture_event` / `bubble_event` | Optional hooks in the routing phases |
| `app` / `theme` | Back-reference to the running app and its theme |

## Runtime

`core/app.py` owns one tree: screens, focus, keymap, scheduler, theme, title, layout,
and painting. `TuiApp` is the only `Host`, so widgets reach the outside world
only through it. It never touches a terminal, which is what lets the same tree
run under a TTY or headlessly.

`core/host.py` is the narrow waist between the two. `handle(event, host)` hands
every widget the same seven capabilities — focus, focused_widget, invalidate,
request_layout, copy, refresh, exit — so a widget never imports `TuiApp`, and the
keymap's commands go through the same door. `Host` is an abstract base class
rather than a protocol, so an implementation subclasses it and answers every
method; a class that merely looks compatible does not count.

The interface covers input-time capabilities only. A widget that needs the clock
or the screen stack during a lifecycle hook reads `self.app` instead, which is
typed as the concrete `TuiApp`. That is a deliberate trade: keeping `Host` at seven
methods is worth more than routing `scheduler` and `screens` through it, but it
does mean there are two channels rather than one. See Open work.

Dispatch precedence for one event is fixed:

1. capture hooks, root to target
2. capture-priority key bindings
3. the target widget's `handle`
4. bubble-priority key bindings
5. bubble hooks, target to root

The split exists so an application can reserve keys such as `ctrl_c` in the
capture phase while a composer keeps `tab` for completion by declining it in
the target phase. `Harness.dispatch` and `TuiApp.dispatch` are the same code path.

`core/screen.py` stacks layers: painting runs bottom to top, and the topmost
modal layer both traps input and becomes the focus scope. `core/focus.py`
handles Tab traversal and remembers the focus a pushed screen covered.
`core/scheduler.py` separates explicit repaint requests from animation ticks so
a busy widget can never drive the loop faster than `max_fps`. `core/keymap.py`
pairs a command registry with contextual bindings.

`runner.py` owns the real terminal. `TerminalRunner` enters raw mode, bridges
decoded input through `input/bridge.py`, paints on the scheduler's schedule,
and mirrors copied text to the system clipboard with an OSC 52 fallback;
`run_app` is the one-shot convenience wrapper around it. The class exists
because the loop has state worth naming and inspecting: the renderer, the input
queue, the wake-up event, and the long-lived reader task. Its module docstring
carries a sequence diagram of startup, the frame loop, the idle wait, and
shutdown.

## Layout

`layout/solver.py` is the only place that turns a constraint budget into
extents. `Track` describes one row or column as fixed, minimum, or flexible,
and `resolve_tracks` hands the leftover to flex tracks and scales everything
down proportionally when the fixed sizes alone overflow.

`layout/box.py` builds `VBox` and `HBox` on that solver. `layout/spacing.py`
adds `Padding` and `Border`, `layout/overlay.py` adds `Anchor` and `Overlay`
for anchored placement, and `layout/scroll.py` adds `ScrollView`. An `Anchor`
either aligns the child's measured size (`start`, `center`, `end`) or fills the
parent (`stretch`), and an explicit `width`/`height` overrides both.

Containers do not forward input: `core` routing already targets the deepest
widget, so a box that also handled events would deliver each one twice.

`ScrollView` is virtualized. It asks its `LineSource` for `count(width)`, which
must be cheap, and then calls `line(index, width)` only for rows that are
actually on screen. Because the source returns already-wrapped lines, the view
never has to measure the whole document.

Scroll position is an absolute line index rather than a distance from the
bottom, which is what makes anchoring work: appending content leaves the view
untouched while the reader is scrolled up, and `adjust_for_insertion` shifts
the window when lines are inserted above it so the same content stays visible.

`ScrollView` also owns text selection, because a selection is a range in the
same line-and-column space the window already works in. A drag records two
corners, rendering flips reverse video on the covered cells through
`Canvas.restyle`, and the copied text is sliced from the line sources with
`slice_columns`. Double-click selects a whole line; it normally matches by source
row, but an action that reflows the source can anchor the next click to the same
screen cell. Shift-click extends, and dragging past an edge scrolls because the
press owns the drag: `TuiApp` routes
every later movement and the release to the widget that took it, so leaving the
rectangle mid-drag neither stops the selection nor loses the copy. Any widget
over a `LineSource` gets this by passing `selectable=True`.

Everything else is selectable too, from the frame rather than from a widget: a
panel, a list, the header, or the status line paints text nobody models, so a
drag that starts on a widget whose `selects_text` is false records two cells,
flips reverse video on the painted cells, and copies the characters the frame
holds between them — including the padding a terminal selection would take.
A widget that does select its own text, such as the transcript's `ScrollView`,
keeps the drag and the frame selection stays out of the way.

## Widgets

| Widget | Role |
|---|---|
| `ListView` | Selectable rows with a scrolling window, aligned description column, and disabled-row skipping |
| `TextArea` | Multi-line editor: Readline editing, undo, kill/yank, history, completion |
| `Dialog` | Bordered body plus selectable actions, meant for a modal screen |
| `Table` | Columns with alignment and truncation that fit the rectangle |
| `CompletionPopup` | Borderless candidate list the editor drives without taking focus |
| `StatusBar` | Left and right segments on one row |
| `Spinner` / `ProgressBar` | Indeterminate and determinate activity |
| `Toast` | Timed notice that dismisses its own screen when it expires |
| `Collapsible` | Header that reveals one child |
| `DiffView` | Unified diff with a line-number gutter and word-level emphasis |
| `Markdown` / `MarkdownView` | Streamed Markdown with incremental parsing |
| `Text` / `Rule` | Label and horizontal separator |
| `TaskPanel` | Framed plan with one task in progress, completed rows struck out; empty panels take no rows |

Two conventions make these cooperate with the runtime. A widget that changes
its own layout calls `host.request_layout()`, because the app only re-runs
layout when asked. A widget that needs the clock implements `on_tick`, which
`TuiApp.tick` calls for every mounted widget before painting and which the runner
and the harness both invoke.

Every widget above also has a gallery sample. `make demo` opens a browser: an
index on the left lists the components and a pane on the right renders the
highlighted one, Enter hands the keyboard to a focusable preview, Escape gives
it back, and `q` quits. `make demo-<name>` prints one component's frame instead
and `make demo-all` prints every one, so a quick look needs no terminal.

The samples live in `tui/gallery.py`, where an entry is a name, a
size, and a factory. The browser mounts that factory as a screen layer, and
`render_entry` paints the same entry headlessly, so the interactive look and
the golden tests share one definition.

`TextArea` and `CompletionPopup` are deliberately split: the popup never takes
focus, so Tab and Enter keep belonging to the text being typed while the popup
only renders the candidates the editor reports.

`TextArea` also exposes a few overridable seams, each with a default that keeps
plain editing literal: `show(value)` replaces the whole draft (so subclasses
see history rollback and `set_text` alike), `value` is what `_submit` reads,
`paste(text)` receives a decoded paste, `spans_for(line, start, body)` decides
how one wrapped row is painted, and `backspace()` removes what the cursor sits
after. The shell's `Composer` uses them to stand a large paste or a clipboard
image in for a single amber chip that one `Backspace` deletes; its `value`
restores the pasted text on submit, and its `parts()` hands the shell the draft
as ordered text and image pieces — a picture sits where its chip sits — dropping
any chip that was deleted before the turn was sent. A paste that carries an
image as text — VS Code's terminal sends a clipboard image as base64 — is
decoded back into a picture chip instead of being filed as a huge text paste.

## Rich content

`render/rich_text.py` lays out `Span` and `TextLine` values by terminal
columns: it wraps, aligns, clips, and keeps a list item's hanging indent under
its text. `RichText` is the retained widget for short styled blocks, while
`Text` uses that widget with a single style and `Markdown` uses the same layout
function for parsed lines. The transcript keeps its `LineSource` so a long
conversation still materializes only its visible rows; its gutter is drawn per
row — a row that opens with a marker puts that marker in the gutter's first
column and its content in the second, and a row without one is inset past it —
rather than mounting one widget per message. Try `make demo-rich_text` for a
preview.

`widgets/diff.py` parses unified diffs into typed rows and pairs each run of
removals with the additions that follow it. Paired lines go through a token
level `SequenceMatcher`, so only the tokens that actually changed are marked;
unpaired lines are marked whole. `build_unified` produces the diff text and
feeds the same parser, which keeps one code path for both entry points.

`widgets/markdown.py` parses incrementally. Text is split at blank lines that
are not inside an open code or math fence. Each closed block is rendered once
and appended to a cached prefix. Only the trailing open block is re-rendered as
more text arrives; a block with no blank line or with an unclosed fence stays
in that tail. Repeated frames with unchanged text do no parsing at all.

Inline text decodes the HTML entity and numeric character references CommonMark
recognises — ``&nbsp;`` and its hexadecimal spelling alike — because that is how
a model writes a character the Markdown rules would otherwise eat or mangle, an
indent in front of a heading being the common one. The table ships with the
interpreter (``html.entities.html5``) and is built on the first render that meets
an ``&``; the forms the spec does not recognise are left as written. Code spans
and fenced blocks are not decoded, so an escape in code stays part of the
program, and a control character spelled as an entity is stopped by the canvas
like any other.

Adjacent circled numbers from `①`–`⑳` and `⓪` within a prose run use ASCII
`(1)(2)…` before layout to avoid glyphs that can overprint in some terminal
fonts. A copied terminal selection uses the displayed spelling; the stored
Markdown, literal code, and isolated circled numbers are unchanged.

Terminal Markdown recognizes `$…$` and `\(…\)` inline and display formulas
with `$$…$$` or `\[…\]`, either on a single standalone line or with separate
opening and closing lines. A compact display does not open a streaming fence.
`widgets/_math.py` handles a bounded LaTeX subset: symbols, scripts, roots,
fractions, text labels, matrices, `cases`, and `aligned`. Font commands generally
keep their argument without changing the font; `\mathbb` maps common set symbols.
Explicit sizes such as `\big` use ordinary glyphs; `\left…\right` grows
around multiline content when matching terminal glyphs exist. Inline math stays on the text
baseline. Display fractions stack numerator and denominator, with neighboring
operators on the bar's baseline; a block too wide for the terminal uses the
same parenthesized linear notation as inline math. Simple scripts use Unicode
where possible; a display moves complex scripts to rows above or below the
base. An outer script clears its base's existing rows, and display limits on
sums, products, and large unions/intersections are centered on the operator.
Binomial coefficients stack inside parentheses and use `(n choose k)` inline.
`\underbrace` and `\overbrace` place the brace and optional label outside the
body's rows. Either script marker can introduce the single label; the brace
command determines which side it appears on. A wide label reserves terminal
columns; linear notation keeps it as `(expression) [label]`.
Inline and narrow displays use `^{…}` or `_{…}` when Unicode cannot
represent a script. A fraction under a square root, in a script, carrying a
script, or enclosed in a separate brace group uses linear notation.
Quoted formulas are parsed before wrapping, so they can wrap at rendered
spaces. Unsupported and unfinished formulas keep their source. Code spans and
fenced code are always literal.

`Markdown` doubles as a `LineSource` through `MarkdownSource`, so a document can
live inside the virtualized `ScrollView`: `count` and `line` come from the
cached prefix plus the open tail, and only the visible rows are ever built.
`MarkdownView` wires the two together and follows the tail while streaming.

## The application

`packages/zettcode-app/src/zettcode/app/` is the only consumer of the framework, and the only place
that knows about agents, sessions, and tools.

### How `app/agent/` and `engine/` are laid out

Everything below except `agent/` and `conversation/` now lives in `engine/` (`runtime.py` became `engine/core.py`; the rest of
the names are the same); `agent/` and `conversation/` stay in `app/agent/`.

Twenty-three flat modules used to sit side by side, which made the one that mattered
indistinguishable from the ones that did not. They are grouped by what they are *for*;
the two files at the top are the composition and the thing it composes.

| Where | What is in it |
| --- | --- |
| `agent/` | `TerminalAgent`, the shell's one entry point: the engine's `ZettCodeAgent` (`engine/agent/`: `base`, `settings`, `context`, `sessions`, `turns`, `interaction`, `exports`, `prompt`) plus what only a terminal has: `commands` (slash commands, plugin contributions) and `settings` (`AppearanceMixin`: theme, pet, status line) |
| `core.py` | `ZettCodeEngine`: owns the session state (policy, store, model table, counter) and the provider, and builds the client from the extensions the plugins hand it; it carries the messenger the caller built without importing the broker |
| `extensions/` | What the plugins plug into zett-agent that is ours: `capabilities`, `compaction`, `context`, `files` (`FileTools` and `CodingBundle`, which register the tools), `guidance` (the per-tool description every agent is built with), `mcp_notice` (the event MCP reports through), `subagents`, `usage`. `tool_output.py` and `truncation.py` moved to the `zettcode-tool-output` and `zettcode-truncation` parts; the plugins that register the rest are `zettcode/sdk/builtins.py` |
| `tools/` (now `zettcode-tools`) | The coding tools are the distribution below the engine, in `zettcode/tools/`: `files` (`read`, `read_file`, `glob`, `grep`, `write_file`, `edit`; the main agent is given `read`, `write_file` and `edit` and searches with its shell, a subagent and a side question keep `glob` and `grep`), `shell` (`bash` and the command runner), `workspace` (paths, ranged reads, atomic writes, edits), `output` (bounded previews), `images` (what an image file starts with), `boundary` (the abstract classes the shell tool asks the permission level and a sandbox through) |
| `permission/` | How much of the shell may run unasked: the levels and what enforces them (`__init__`), the fail-closed read-only classifier (`readonly`), what an approval may remember (`approval`) |
| `conversation/` | The conversation as the screen shows it: `entries`, `transcript/`, `presenters`, `rendering`, `text` (the words and bounds of a row), `pulse` (how the waiting row and status icon move), `effort_gauge` and `shimmer` (the header's two effort animations), `projection` (agent events fill it), `replay` (a stored branch rebuilds it) |
| `dialogue/` | What is said besides the turns: `mentions` (`@`, including the names of other sessions), `ask`, `side`, `title`, `relay` (a message from another session: what the model reads, what is stored) |
| `storage/` | The session file format and the store that reads and writes it |
| `export/` | A stored session as a self-contained HTML page, with the page's assets under `export/trace/` |

The dependency order inside it runs one way, and invariant L1 holds it
(`packages/zettcode/tests/test_structure.py` carries the table): `dialogue`, `errors`, and `permission`
stand alone; `storage` builds on the dialogue's side questions; `extensions` and
`conversation` build on those; `runtime` composes the extensions; and `agent`
composes everything. A module that sits in none of them fails the same test, which is
what keeps the flat directory from growing back.

The conversation is four things, each in one place:

| Concept | What it is | Where |
| --- | --- | --- |
| **Entry** | One item of the conversation: plain data, with an `EntryKind` that says which kind of row it is | `plugin_api/entries.py` |
| **Transcript** | The ordered list of entries, what changed since the view last looked, how many are kept, and the verbs the agent's events map onto (start a tool, stream an answer, settle the wait) | `app/agent/conversation/transcript/` |
| **Presenter** | Turns rows into styled lines; the chain holds one presenter per `EntryKind` and one per tool name, with a generic tool presenter as the fallback. The base class and the registry are the plugin contract (`plugin_api/presenters.py`); the built-in presenters are `zettcode-presenters` | `plugin_api/presenters.py`, `presenters/presenters.py` |
| **TranscriptSource** | Stacks every entry's cached *block* (an entry presented as rows) into the single `LineSource` the scrolling view reads | `app/ui/widgets/transcript.py` |

`Transcript` is split by responsibility the way the shell is: a state class and a
mixin for each kind of thing done to it, each mixin inheriting the state class only
to be type-checked against what it shares.

| Part | Responsible for |
| --- | --- |
| `EntryLog` (`log.py`) | The list: where an entry goes (above the pinned wait row), how many are kept, what changed since the view last looked |
| `TurnMixin` (`turn.py`) | A request's life: the reader's message, the wait row, the animation clock, closing what a request left open |
| `StreamMixin` (`stream.py`) | What the model produces as it arrives: reasoning, a compaction, the answer, tool calls |
| `OneOffMixin` (`oneoff.py`) | Rows written once and left alone: banner, notice, error, announcement, Markdown |
| `FoldMixin` (`fold.py`) | Opening and closing reasoning and tool rows |

`Transcript` itself is only the composition and the three things no part owns: the
clock, the renderers that phrase tool rows, and the presenters the view draws with.
Every verb that edits a row ends in `_changed`, so the dirty mark and the version
cannot be moved one without the other, and a timed row ends with `finish`, so its
status and its duration are stamped together.

Adding a kind of row is three things: a member of `EntryKind`, an entry class
that declares it, and a presenter whose `handle` claims it. `test_every_kind_of_entry_has_exactly_one_presenter`
checks the enum against the chain, so a kind that has no presenter fails there
rather than on a user's screen.

### Messages between sessions

A second process, the broker, lets one session message another, and lets anything that holds its token do
the same; invariants B1-B17 hold it. It is one package, `packages/zettcode-broker/src/zettcode/broker/`: a Starlette application served
by uvicorn on a loopback port, and the client a session reaches it with. A session is a WebSocket
(`/inbox`: registered while it is open), sending is `POST /messages`, and who a message is from is the
session its key belongs to or an external source that names itself. A message says what a busy recipient should do
with it: `steer` (the default) hands it to the request that is running, and `followup` waits until that request ends.
The names are in `zettcode/modes.py`, a leaf every layer may import. A session that cannot steer — a command or a side
question is running, the steering limit is reached, the sender asked for a follow-up,
or the message answers a one-to-one window — holds it in its inbox, and a steered message the run never reads goes
back there rather than being lost. `packages/zettcode-engine/src/zettcode/filelock.py` is the
operating-system file lock the broker is made a singleton with, shared with the session store's own lock.

- Server side, one job each: `protocol` is what is said and the limits on it (the routes and the WebSocket
  ops are described at its top; `Refused` with its reasons); `roster` is who is registered and what each is
  called, with no sockets in it; `hub` is what the broker decides (the sessions, who a message is from,
  the rate limit, the hand-over and its ack, who is told when) and knows nothing of HTTP; `web` is the
  Starlette application over the hub (routes, the token, reading a body, the WebSocket read and write loops);
  `server` is the `Broker` (bind, uvicorn, goodbye, the exit when idle); `runner` is the process around it
  (`python -m zettcode.broker`: the lock, the note, signals, the watch over its own files); `cli` is
  `zettcode broker start|stop|restart`, which asks the lock whether one is running, starts one the way a session does,
  and ends one through `process` (recognised by its command line, asked to stop before it is forced).
- Client side: `client` is `BrokerClient` (stay connected, what a session says about itself, the roster it
  keeps, sending with httpx and receiving on the WebSocket); `finder` finds the broker, starts it when the
  lock is free and replaces an older one (with `process`, which ends it); `models` is the words the rest of
  the application uses (`SessionInfo`, `Incoming`, `Receipt`, `SendError`). `files` is where the broker's files
  are and the note a session finds it by; `text` cleans what comes from another process; `process` ends one that is in
  the way, and the command-line reader it shares with the gateway is `zettcode/processes.py`, a leaf of its own. The
  package imports
  nothing of the shell, the agent or the terminal (`packages/zettcode/tests/test_structure.py` holds it).
- `messaging/messenger.py` is the line the rest of the application holds, built and owned by the `messaging` plugin
  from the configuration (the engine does not import the broker): it describes
  this session to the broker, lists the others from memory, sends, and remembers which received
  message the running turn answers (so an agent's answer carries the hop count on).
  `messaging/extension.py` is the two tools over it, imported when the runtime builds its client.
- `messaging/relayed.py` is the one type (`Relayed`) the transcript, the shell and the SDK share: what the model
  reads, and how it is stored beside the message (`attributes["relay"]`). The engine keeps only that attribute's name
  and a reader for an export (`zettcode.relay`).
- `app/ui/messaging.py` is the shell's part: a received message starting a turn, steering the request that is running,
  or waiting in `_inbox`.
  A message the reader names with `@` is resolved by `mentions` like any other reference and sent by the
  model's tool, never by the shell. A received message runs through `_run_prompt` like any other, with a
  `relayed` argument; nothing after that point knows it came from elsewhere.
- Rows are `RelayEntry` / `RelayPresenter`, a kind of their own, because the reader's message and a
  message from somebody else must never look alike.

The shell never awaits the broker on a keystroke: completion reads `Messenger.peers()`, a tuple
the client keeps up to date, and a send runs on a task of its own.

Entries are data. `Entry` carries an id, a kind, and two slots a presenter caches
its rows in; `TimedEntry` adds a status, a start, and a duration for the rows that
take time — `WaitEntry`, `ThinkingEntry`, `ToolEntry` — so the transcript asks one
question (`running`) where it used to list those classes in several places. A
`TextEntry` serves the welcome banner, user messages, notices, and announcements;
a `MarkdownEntry` serves the streamed answer and Markdown command output.

A tool row is a family, not one class. `ToolEntry` holds what every tool has (the call, the title,
the output, whether it is open) and a tool whose row shows more has an entry that adds exactly that:
`ReadEntry` the language its body is in, and `WriteEntry` and `EditEntry` (both a `FileChangeEntry`) the
lines they changed and the change itself, a write's being every line of the file as an addition. They are all `tool` rows, so folding, timing and animation, which
ask about `kind` or `ToolEntry`, do not know the difference. Two things pick the class and the
drawing, and neither is the transcript: the render handler for a tool builds the entry
(`open_tool`, which a plugin's handler may leave alone and get a plain `ToolEntry` from its
`describe`), and each presenter's `handle` answers whether it draws the row, handing it to the next
presenter when it does not. Kind presenters claim by `entry.kind`; tool presenters claim by
`entry.tool`, and `ToolPresenter` is the fallback that draws any tool none of them named. A
family's presenter extends the tool presenter in the two places a
row can differ, what follows the title (`after_title`) and what is under it (`body_lines`), so the
symbol, the timer and the preview limits are written once.

A presenter says three things about the rows it presents: the rows (`lines`), what
those rows depend on (`look`), and whether it draws its own marker in the gutter
(`gutter`); the fourth, `handle`, is how it takes part in the chain. They are in one class because
they are facts about the same code that reads the entry. `look` defaults to **every field of the entry**, so a field
nobody told the cache about costs one extra render rather than showing a stale
row; the wait presenter adds the animation step, which is the whole of what makes
it the one row that moves. `block_for` keeps an entry's rows on the entry, keyed by
width, theme, registry, and look, so an unchanged transcript costs nothing to
repaint. Markdown presenters override that and hand back the entry's own
streaming source, which is what keeps a streamed answer linear rather than
quadratic.

`Presenter.block` lays every row out inside the transcript's breathing room: a non-gutter row is indented by
`CONTENT_INDENT` and every row (the gutter ones included) keeps `CONTENT_RIGHT_MARGIN`, the same two columns,
clear on the right. `content_width(width, left=...)` returns the columns left after both margins, `ReservedRight`
narrows a width-sensitive source such as streamed Markdown by the same reserve, and the full-width user and relay
surfaces end before it; both margins shrink on a narrow row so at least one column of content remains. A
presenter's `lines` receives that inner width, so a built-in or plugin presenter never reserves the right margin a
second time. The boot frame's welcome banner uses the same box so the placeholder and the shell paint the same row.

These components share `render/rich_text.py` with the `RichText` widget, so
wrapping, indentation, alignment, and clipping live in the framework instead of
being duplicated in `transcript.py`. `Span` and `TextLine` keep their data
definitions and small width/layout entry points together in `render/style.py`,
while the reusable width-aware algorithms stay in `render/text.py` and
`render/rich_text.py`.

`engine/extensions/context.py` measures one assembled request: an extension remembers the
messages and tool schemas `before_model` saw, and `/context` tokenizes them by
source (instructions, tool schemas, user turns, model turns, tool output,
compaction summaries) against the compaction budget. Counting prefers `tiktoken`
and falls back to a characters-per-token estimate when its vocabulary cannot be
opened offline; the page names the counter it used rather than passing an
estimate off as exact.

Plugins are the extension point, independent of `zett-agent`, and there are two layers of them: a distribution
publishes a plugin class under the `zettcode.plugin` entry-point group. `engine/plugins/` is what the agent
uses: `state.py` (`AgentBuild`, `Contribution`), `mixins.py` (the hook groups), `groups.py` (what activation
receives and registers extensions, services, `@` providers and model providers through), `plugin.py` (`Plugin`,
`PluginSetting` and the loaded `Plugins` bundle), `loader.py` (entry-point discovery in `zettcode.plugin`, and in
`zettcode.tui` when the loader has a screen, and the `Loader` that merges what the plugins register), `switches.py`
(which plugins a reader can turn off: `catalog()` lists every plugin a panel shows, and `set_enabled()` writes the
switch where that plugin's belongs — the configuration key the plugin declares as its `setting`, otherwise `[plugins]
disable` in the configuration file; the older switch file is read and merged, and a name written here is removed from
it) and `extension.py` (the host `AgentExtension` that fans
every hook out in plugin-priority order). The program's own agent plugins, the `@` providers for skills and files
included, are `zettcode/sdk/builtins.py`: the engine does not carry them.
`app/plugins/` adds what only a terminal has: `state.py` (the `ShellContext` snapshot, `UiRow`, and the segment
types), `mixins.py` (the row hooks), `groups.py` (`TuiGroups`, behind `ctx.tui`: commands, palettes, pets, presenters and
the named-slot registry), `plugin.py` (`TuiPlugin`, `TuiPlugins`), `loader.py` (`TerminalLoader`, which
also keeps command, theme and pet names unique), `host.py` (`HostLink`), `builtins.py` (the shell's own rows, written
as an ordinary plugin). The engine is handed its loader (`ZettCodeEngine.preview(config,
load)`); `TerminalAgent` hands it the terminal's, so the SDK and the server load the engine's plugins and none of the
terminal's (`test_structure.py::test_importing_the_engine_loads_nothing_of_the_application`). The agent sees a
single extension, and plugin-wide behaviour — ordering, shared state, loading later — has one place to live.
Plugins register slash commands through the `ctx.tui` group they are activated with; the shell lists those
first but drops any name it or the agent already has (`ui/app.py`), so a plugin cannot shadow one.

Two routes lead from a plugin to the agent. The hook methods run inside the one host
extension. `register_extension` and `register_extension_factory` hand the agent a whole
`zett-agent` extension instead; `Plugins.contributed` holds them as `Contribution`s and
`Plugins.agent_extensions(AgentBuild)` turns them into the extensions `ZettCodeEngine._build`
gives `create_agent`, built-ins first, then any third-party plugin's, then the one host. The
runtime lists no extension itself.

`sdk/builtins.py` is where the program's own are, in `AGENT_PLUGINS` in the order the agent
receives them (extensions that share a priority keep it, so the order is the one `_build` used to
write out). The agent's list names classes and the loader instantiates one per load; the terminal's rows are
entry points of `zettcode-presenters` (`shell`, `turn-line`) and are not built-in instances. The agent's parts build
on state only a runtime has, so the runtime loads both, and a test that wants the shell's rows alone does not need a
store. Each
reads its switch in `activate`. One that imports something costly (the coding bundle) or needs
the provider (the subagents) registers a *factory*, called with an `AgentBuild` when the agent is
built; the coding bundle is also in `WARM_MODULES` so its import happens on the pipeline's thread.

State goes both ways by name (`engine/plugins/services.py` lists the names). The runtime hands over the
session's `policy`, `persistence`, the `models` table, the `compaction-counter`, the
`selected-model` and, when messaging is on, the `messenger`, through `load_plugins(shared=...)`;
a plugin reads them, and what an earlier plugin provided, with `container.service` or
`container.find`, so a plugin's place in the order is a dependency. `selected-model` is left out on a
machine with no model configured — nothing to name — which is why the plugins that size something for a
model ask for it with `find` and build their defaults when it is absent. What the application needs
back (`approval`, `usage`, `context`, `sides`, `compaction`, `todos`) a plugin offers with
`provide`, and `ZettCodeEngine` exposes each as a property over `Plugins.service`, not as a
field. The things the runtime keeps for itself are the ones it uses with no extension in sight:
the policy, the store, the model table, the counter and the messenger.

The shell's rows are a plugin too. `PluginUiMixin` names the four slots — the
header's and the status line's left and right sides — and `ShellRows` fills
them with the defaults; `app/ui/bars.py::_side` is the one renderer, joining the
segments the merged bundle put on a side and letting `StatusBar` settle the row.
On the right of the status line, the shell updates the reserved `keys` part of
structured rows with one context-appropriate shortcut. Hiding `keys` or replacing
the built-in segment still works; while focus is in the main pane, the sidebar is shown with its footer on screen,
and no interactive page covers it, that lower-left footer carries the fixed and sliding shortcuts and the `keys`
part is left out (any other segment on that side stays).
A segment registers under a name: reusing a name already in the row replaces it
in place, which is how overriding a builder takes a builtin slot over, a new
name appends after the segments already in its side, and ``override=True``
clears the side so the segment stands alone there; a declared builder takes the
same shortcut by returning ``(line, True)``, which drops what the earlier
segments painted. A builder reads one
`ShellContext`, a snapshot grouped into `session`, `model`, `activity`, and
`display` so the parts of the shell's state stay labelled. The plugin hooks are
declared as mixin groups — `PluginAgentMixin` for the agent flow, mirroring
`zett-agent`'s setup/run/turn/model/tool/maintenance/event/middleware groups,
and `PluginUiMixin` for the rows — so the base class stays scannable and the
two surfaces can be documented and imported separately.

`projection.py` maps `zett-agent` callbacks onto transcript blocks. It is the
runtime's dispatcher, so it is handed every run the session makes, and a side
question the shell did not begin is the one kind it leaves out: a plugin's own
ask (the recap's) would otherwise land as an answer nobody asked for, under the
last turn's line, and the plugin writes its own quote. The runs that are drawn
without a turn being begun — `/continue` picking a turn back up, `/compact`'s
pass — are not side questions, which is why the projector asks the engine for
that fact instead of treating "not begun" as "not drawn". A resumed session is
held to the same rule from the other side: the store tags each side exchange with
whether it was watched, and `replay.py` restores the ones that were, so the
recap's question does not come back as a `btw` row of the reader's. Every
callback returns immediately, including the approval one: the agent is already
suspended waiting for the response the UI emits later, so a callback that
awaited the user would deadlock the stream. The approval callback opens a
bottom panel that asks the question in the transcript's own voice: the exact
command, shell-highlighted under a ``$`` prompt, above numbered choices that
name their keys — run once (``y``), always allow this command (``p``, only when
the runtime can remember one), stop asking for read-only commands (``s``, only
while the level is ``ask``), stop asking for any command (``a``), or abort
(``esc``). Arrows, Enter, the number keys, and clicks all pick a row, and Escape
aborts. When the sentences do not fit, every row swaps to the brief form it
carries — ``Sandbox; no more asks``, ``Full access; no more asks`` — and with
less room again to the mode alone, ``Run sandboxed`` / ``Full access``. The set
abbreviates together, the words that tell ``s`` from ``a`` stay, and the keys
stay last, because a row's key is how it is answered.

The ``s`` and ``a`` rows are the ``/permission`` ladder seen from one command, and
they are the same change: both go through ``change_permission``, so the level,
the announcement in the transcript, and the status line are identical whichever
door was used. The level is one ``ShellPolicy`` shared by the shell, the approval
memory (whose ``is_allowed`` is what lets ``safe`` and ``auto`` skip the prompt),
and ``ShellDenyExtension`` (which runs before the approval extension and refuses
for ``deny``, since the approval extension can ask but cannot refuse on the
reader's behalf). It is deliberately not persisted, so the next launch asks
again. What ``safe`` may skip is decided by ``engine/permission/readonly.py``, which is
fail-closed: a command is read-only only when every part of it is recognised.

`rendering.py` shapes every kind of agent output, as a chain of handlers: each
link claims a kind — a tool family (reading, editing, deleting, shell, search,
the plan), the reasoning channel, the answer — and the first one that claims a
piece of output shapes it, with a tool link at the end that claims whatever is
left so nothing ever reaches the transcript as JSON. A link may shape the result
as well as the words: the read handler drops the vendor's continuation hint and
names the scanner for the file, which is what makes the row's body highlight as
the language it is. The text links work on streamed fragments, which is why they
are told whether a fragment opens its message — the only place a chat preamble
can appear.

`engine/dialogue/title.py` names a session after its first exchange: one provider
request with no tools, whose reply is reduced to a single line and written into
the session's own `metadata.json`, so renaming rewrites that one small file and
never enters the conversation log. The shell schedules that call in the
background once a turn ends, which keeps the composer responsive. `/title <name>`
writes the same metadata by hand, creating the session first when it has no
conversation yet, and the background call leaves a session that already has a
title alone. `/resume` presents the result as another bottom panel — one row per session, with the title padded into
a column, the age of the last change, and the short id so an untitled session is
still identifiable. A search box above the rows narrows them as the reader types,
matching the title or the id, case folded; an empty box is the store's order again.
The box and the rows are one ring for the arrow keys — Up on the first row puts the
caret in the box, Up in the box wraps to the bottom — and Escape clears the box
before it gives the panel up. The box is `widgets/search_field.py`'s, which
`/plugins` draws too; there typing is the search and Up and Down stay on the rows,
so a plugin's switch is moved with Left, Right or a click and Escape clears the
query before it closes the page.

The runner asks the terminal for its background once, before the input reader
starts, and hands the answer to `core/theme.py`'s `scheme_named`: a light profile
gets the light palette, a dark one the dark palette, and a terminal that does not
answer leaves whatever the app was built with. A configured theme file sets
`auto_theme=False`, because a palette someone wrote is not a guess to replace.

Commands never paint: a handler returns a `CommandResult` carrying a widget, and
the shell pushes it as a screen. The handler composes the presentation itself —
the pickers wrap their page in `app/ui/widgets/bottom_panel`, which anchors it
to the bottom edge — so panel-versus-full-screen is a decision made in the
command, not a hint the presenting code has to interpret. Panels carry no
frame: each page fills its own rectangle with the raised surface, which keeps
the two rows a border would cost and keeps the conversation above visible.

Every frame starts as a canvas filled with `Theme.background` when the palette
names one, so a palette switch repaints the page itself rather than only the
widgets that draw their own surface: a light palette on a dark terminal would
otherwise leave the unpainted cells behind. Neither built-in palette names one,
which hands the page back to the terminal and keeps the shell blending into the
profile it was started in.

`app/ui/app.py` assembles the header, transcript, composer, and status line,
and owns the keymap, the slash commands, the approval panel, and the toasts. A
toast is a paint-only layer: it keeps the frame loop alive for its countdown and
lets keys fall through, so a panel's keys keep arriving while its frame sits over
them. `notify` therefore stands the toast on the top edge of an open approval
panel rather than over the rows a decision is taken on — resolved on every
layout, since a resize moves that edge — the panel credits no scope row while
anything paints over it and takes no positive answer until the cover is gone,
and `Ctrl-C` finds the top *interactive* screen rather than the top layer, which
is what keeps it denying through the foreground panel and lets an Inbox review
back out of the same layer without sending anything. Esc in the Inbox takes that
same path; only an answer still requires the review to be the physical top.
`TranscriptView` lets `ScrollView` select and copy both headers and bodies. An
unmodified stationary primary click on any nonblank row of a foldable entry toggles
it on release. It retains the original entry identity through streaming and automatic
tail movement; explicit scrolling, resize, movement and clearing selection cancel the
press. After a fold, the second click at the same cell selects the line now under the
pointer, even if the first click moved the rows.
Model and reasoning-effort switches produce a centered transcript row — one
`AnnouncementProcessor` draws both; switching sessions rebuilds
the visible conversation from the JSONL active branch, including tool results,
and clears the old view. The row before command completions is empty space,
not a rule. Scrolling away from the newest line floats a `↓ back to bottom`
badge over the transcript's last row; clicking it, or pressing `Esc`, follows
the tail again, and the binding is captured precisely because the composer
would otherwise swallow `Esc`. The status line's left segment ends with the
active session's title, cached when a turn names it or a session is resumed so
the metadata file is not read on every frame, followed by `engine/extensions/usage.py`'s
cumulative token counters: tokens in and out, the cache share of the input, and
generated tokens per second. That module is an `AgentExtension` observing
`before_model`/`after_model`; it emits one `session_usage` custom event per
completed model call, which the projector routes to the shell, so nothing polls
the store to keep the numbers current. Two
bindings show why the framework distinguishes capture from bubble priority:
`ctrl_c` and `ctrl_d` are captured, so the application can interrupt or exit
before the composer sees the key, while `page_up` and `page_down` are bubble
bindings that only run because the composer declines them.

The status line, the transcript's frame, and every widget read colors from
`Theme` tokens — the UI roles, the per-tool hues, and the code palette — which is
why `/theme` (a picker) and `/theme dark|light` are data
changes rather than a repaint of hardcoded constants. The same holds for the
reasoning effort: `/effort` lists zett-agent's own levels and passes the chosen
one to every later request, so the app never keeps a second copy of the scale.

Code is highlighted but never filled: fenced blocks and inline code use a
foreground colour only, because a background block reads as a solid rectangle in
a terminal and fights the text. Inline code takes the palette's highlight green,
so `` `file.py` `` reads the same colour as the accent frame around it.
`render/code.py` owns a small line tokenizer whose languages are data.
`_scanner` compiles one scanner from a description — comment markers, block
comments, quotes — and the language table pairs it with a keyword list, so
JavaScript, Rust, Go, SQL, and the rest of the brace and config families are a
table entry rather than another regex. Python, shell and LaTeX keep dedicated
scanners. HTML and component formats (Vue, Svelte, Astro, JSX and TSX) use a
line-local markup scanner: tags and attributes have their own colours, balanced
brace expressions use JS/TS colours, and text nodes remain plain. Code strings,
comments and type arguments are not tags. There is no cross-line parser
state, because previews may begin anywhere: an indented quoted or balanced-brace
assignment without a semicolon is indistinguishable from a wrapped attribute, and a text-only line
inside a component may be scanned as source. An unknown fence label falls back
to the generic scanner. A `CodeTheme`
supplies every colour. The tokenizer picks no colours itself, so a palette stays
data: `theme_file.py` loads `base`, `[ui]`, and `[code]` tables from TOML,
validates every key, and rejects anything it does not understand rather than
quietly falling back.

The plan panel above the composer is a `TaskPanel` with no framework knowledge
of tasks: the application polls `TodoWriteExtension.todos(session)` after every
streamed event and hands the panel a list of `(state, label)` pairs. An empty
panel measures zero rows, so it costs nothing until the agent publishes a plan.
A visible panel draws its own frame with the heading in the top edge, strikes
out the rows it finished, and keeps one blank row above the frame so the plan
never sits flush against the transcript.

`begin_turn` also opens the wait row, which is pinned to the bottom of the
transcript for the whole request. A model can take seconds to emit its first
token, and an empty transcript reads as a hung application, so the row animates
and counts up from the moment Enter is pressed. Every entry the reply produces —
reasoning, tool calls, notices, the answer — is inserted above it, and nothing
promotes or removes it: the shell settles it with the outcome line the request ended on
(`Processed for 12s · 09:41`, `Stopped for 12s · 09:41`, `Failed for 12s · 09:41`, or
`Continued for 12s · 09:41`) together with the turn's usage and tool stats. Only rows whose status is `running` include the animation
frame in their cache key, and one step walks the current request's rows alone —
`Transcript._turn_from` is where the wait row was opened, so a note landing
between two running rows cannot freeze their timers and a step's cost does not
follow the length of the session.

## Hardening

`testing/snapshot.py` serializes a frame into trimmed text plus the styled runs
that are not default, so a color change is caught alongside a layout change.
Golden tests keep their expected block inline in the test module: a golden that
wrote its own reference file would need write access to the checkout, which
tests here must not have.

The first golden run found a real defect: `difflib` appends its own terminator
to diff headers, so joining with a newline inserted blank rows that parsed as
context lines and shifted every following line number.

`packages/zettcode-tui/tests/test_input_fuzz.py` feeds randomized fragmentations of the same byte
stream and requires an identical event sequence. It found a second defect:
decoding byte by byte resolved `ESC [` as Alt-`[` before the rest of
`ESC [ < ... M` arrived. The decoder now waits on an `ESC [` or `ESC O` prefix
and lets the timeout resolve it, so an unknown control sequence is never
mistaken for a key press.

Performance is asserted with counters rather than timings wherever possible:
`packages/zettcode-app/tests/test_performance.py` records which transcript entries were rendered and
requires zero re-renders for an unchanged frame and for entries that only
streamed answer text. Two generous wall-clock ceilings cover the first paint of
a large transcript and repeated paints of an unchanged one.

Reduced motion is a first-class setting: `TuiApp.reduced_motion` stops decorative
animation, `Spinner` renders a static frame and never registers an animation
token, and the transcript stops advancing its activity counter. It is wired to
`--reduced-motion` and the `ZETTCODE_REDUCED_MOTION` environment variable.

`testing/` holds the headless harness. `Harness` mounts a widget tree at a
synthetic size, feeds `KeyEvent`/`TextEvent`/`PasteEvent`/`MouseEvent`/
`ResizeEvent`, and paints through the real `Canvas` and `DifferentialRenderer`.
`Snapshot` exposes fixed-width `lines`, styled `styled` runs, the `cursor`, and
trailing-trimmed `text` for readable assertions.

## Capability target

The framework must be able to support the interaction set a terminal coding
agent of Codex's class needs. That means the framework supplies the primitives,
not the policy:

| Area | Required capability |
|---|---|
| Rendering | Damage tracking, per-widget caches, virtualized viewports |
| Overlays | Screen/Layer stack, modal focus trapping, z-order |
| Focus | Focus tree, Tab traversal, scopes, restore on pop |
| Keys | Contextual keymap, command registry, user overrides |
| Events | Capture, target, bubble, with cancellable delivery |
| Layout | Constraint solving, padding and borders, anchored overlays |
| Widgets | List, Dialog, TextArea, Table, Diff, Markdown, Completion, StatusBar, Toast, Collapsible |
| Theme | Semantic tokens with multiple themes |
| Terminals | Truecolor/256 fallback, Unicode width, keyboard protocol, mouse, focus reporting |
| Testing | Headless driver, golden snapshots, decoder fuzzing |

Scenarios the framework must carry: approval dialogs, plan/todo panels, file
diff review, command palette and `@`-mention completion, a multi-line composer,
and a status line. Each is application policy expressed with framework
primitives.

One transitional inversion is worth naming: the legacy `input/events.py`
imports `MouseAction` from `core/events.py`, even though input sits below core.
It disappears in M2 when the legacy `InputEvent` model is deleted and the
decoder emits `core.events` directly.

## Testing strategy

The framework is only maintainable if it is verifiable without a real terminal.

- The headless harness drives a tree with deterministic events and a
  controllable clock, then snapshots the painted canvas.
- Golden snapshots freeze each widget's key states so rendering changes show up
  as reviewable diffs.
- Property tests assert width invariants for wrapping and truncation across CJK,
  emoji, and combining marks.
- Decoder fuzz tests assert that randomly split byte streams produce the same
  event sequence as unsplit input.

## Roadmap

Each milestone leaves the framework compiling, tested, and green under
`make check-all`. The existing application keeps working throughout via thin
compatibility shims at the old import paths.

**M0 - Contracts and skeleton.** Public API, `Widget` protocol, event model,
geometry, package layout, and the headless harness. *(done)*

**M1 - Substrate consolidation.** Move `terminal`, `input`, and `render` into
their final subpackages, add capability detection and truecolor fallback, and
add one Unicode text module for width, wrapping, and truncation. *(done)*

**M2 - Core runtime.** `TuiApp` loop, screen and layer stack, focus tree,
capture/bubble event routing, keymap and command registry, a frame scheduler
with an animation budget, and theme tokens. *(done)*

**M3 - Layout system.** Constraint solving, padding and borders, anchored
overlays, and a `ScrollView` with virtualization and stable scroll anchoring.
*(done)*

**M4 - Widget library v1.** List and menu, modal dialog, readline-grade
`TextArea`, table, completion popup, status bar, spinner, toast, and
collapsible. *(done)*

**M5 - Rich content.** `DiffView` with word-level highlighting and a
streaming-safe `Markdown` view that parses incrementally instead of re-parsing
the whole block every frame. *(done)*

**M6 - Interaction parity.** Approval dialogs, plan/todo panel, status line,
notifications, configurable keybindings, and theme switching. *(partly done:
approvals, plan panel, status line, notifications, and theme switching shipped;
user-editable keybindings are still open)*

**M7 - Hardening.** Golden snapshots, decoder fuzzing, frame-time benchmarks,
and reduced-motion support. *(done)*

## Open work

- User-editable keybindings. The keymap and command registry support it; nothing
  loads bindings from a configuration file yet.
- Pointer-leave collapse of thinking blocks. A stationary primary click on the heading or content toggles it; there is
  no hover behavior now that entries are virtualized.
- One channel instead of two. `Host` carries input-time capabilities while
  lifecycle hooks use the concrete `widget.app` for the scheduler, screens, and
  `reduced_motion`. Unifying them means widening `Host` to roughly a dozen
  methods and typing `widget.app` as the interface.

## Decisions

1. The package stays `tui`, split into internal subpackages.
2. It stays in this repository but is organized so it could be extracted; it
   never imports `zettcode.*`.
3. The current application keeps running during M0-M3 through compatibility
   shims rather than a freeze-and-migrate rewrite.
4. `Markdown` and `Diff` live in the framework as generic rich-content widgets.
5. "Codex level" means the framework supports the interaction set above; the
   framework itself never implements the policy behind it.
