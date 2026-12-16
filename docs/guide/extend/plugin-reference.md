# Plugin API reference

Exact classes, hook groups, context methods, and runtime contracts exported by `zettcode.plugin_api`. For narrative examples, see [Plugin quickstart](/guide/extend/plugin-quickstart) and [Plugin guides](/guide/extend/plugin-guides).

## `Plugin` and `TuiPlugin`

| Member | Kind | Meaning |
| --- | --- | --- |
| `name` | `str` | Identity used by `deps`, `[plugins.<name>]`, diagnostics, and `/plugins`. Defaults to the entry-point name. |
| `origin` | `str` | Entry-point name (or file stem for single-file plugins), set by the loader. Matched by `[plugins] disable`/`enable`. |
| `description` | `str` | One-line summary shown in `/plugins`, SDK, and server (unloaded packages fall back to package metadata). |
| `deps` | `tuple[str, ...]` | Plugin **names** that must activate before this plugin. |
| `priority` | `int` | Ordering among plugins inside the host extension (lower runs first; default `100`). |
| `setting` | `str \| None` | Config key that switches this plugin instead of `[plugins] disable` (program-internal). |
| `rank` | `int` | Tie-break order among unrelated plugins (lowest first; default `0`). Always use `deps` for service dependencies. |
| `tips` | `tuple[str, ...]` | Waiting-row hint strings snapshotted after `activate` (default `()`). |
| `default_enabled()` | `@classmethod -> bool` | Return `False` to require `[plugins] enable = ["<origin>"]`. Default `True`. |
| `cli_arguments()` | `@classmethod -> tuple[CliOption, ...]` | Startup CLI flags for `zettcode` and `zettcode daemon spawn`. |
| `activate(ctx)` | sync method | Register all contributions synchronously. |
| `aclose()` | async method | Release long-lived resources once on shutdown, in reverse activation order. |
| `export_child(child)` | sync method | Return JSON-safe non-secret `dict` (<= 16 KiB) for daemon handoff, or `None`. |
| `restore_child(state)` | sync method | Restore exported daemon state before `activate()`. |
| `child_extensions(child)` | sync method | Return fresh extensions for a child session (`daemon` or `subagent`). |

`TuiPlugin` extends `Plugin` with four optional row methods: `render_header_left`, `render_header_right`, `render_status_left`, and `render_status_right`. Each receives `ShellContext` and returns a `str`, `TextLine`, `Row`, `None`, or `(segment, True)` to take over that entire side.

## Agent hook groups

Override only the hooks you need. All hooks are `async` except `accept` and default to no-ops:

| Group | Methods |
| --- | --- |
| setup | `on_tool`, `on_state`, `on_message` |
| run | `before_run`, `after_run`, `on_success`, `on_error` |
| turn | `before_turn`, `after_turn` |
| model | `before_model`, `after_model` |
| tool | `before_tool`, `after_tool` |
| maintenance | `on_compact` |
| events | `accept(config, event) -> bool`, `on_event` |
| middleware | `on_model_request`, `on_tool_call` |

Hook signatures and mutable contexts come from `zett-agent`. Register a complete `AgentExtension` with `ctx.agent.register_extension()` or defer creation with `ctx.agent.register_extension_factory(name, build)`.

## Context methods

| Method | Contract |
| --- | --- |
| `ctx.service(name, kind)` | Required service lookup; raises `LookupError` if absent, `TypeError` on type mismatch. |
| `ctx.find(name, kind)` | Optional service lookup; returns `None` if absent, raises `TypeError` on type mismatch. |
| `ctx.provide(name, value)` / `ctx.inject(name, value)` | Publish a service for downstream plugins; name must be unique, non-empty, and not one of the six `PLUGIN_*` names. |
| `ctx.agent.register_provider(Provider)` | Add a model host to `/model`. |
| `ctx.agent.register_model(provider, ProvidedModel)` / `register_models(...)` | Add models to an already-registered provider. |
| `ctx.agent.register_extension(AgentExtension)` | Register a full `zett-agent` extension. |
| `ctx.agent.register_extension_factory(name, build)` | Defer extension creation until agent build; `build` may return `None`. |
| `ctx.agent.register_mention(MentionProvider)` | Register an `@` resource provider. |
| `ctx.agent.register_trigger(Trigger, handler)` | Register a session-scoped or machine-scoped background trigger. |

### Built-in services {#built-in-services}

Constants exported by `zettcode.plugin_api`:

| Service | Type | Availability | Use |
| --- | --- | --- | --- |
| `PLUGIN_AGENT` | `AgentGroups` | Always | Extension, provider, mention, and trigger registration |
| `PLUGIN_COMMANDS` | `CommandGroups` | Always | Plain `/commands` |
| `PLUGIN_TUI` | `TuiGroup` | Terminal only | Screen commands, rows, themes, pets, presenters |
| `PLUGIN_CONFIG` | `ZettCodeConfig` | Always | Resolved configuration |
| `PLUGIN_WORKSPACE` | `Path` | Always | Session workspace |
| `PLUGIN_SETTINGS` | `PluginSettings` | Always | Plugin settings table |
| `LLM` | `ModelAccess` | Engine | `.models` and `.ask(...)` side questions |
| `PLUGIN_CLI` | `dict[str, dict[str, object]]` | Engine | Parsed plugin CLI flags keyed by origin |
| `HOST_LINK` | `HostLink` | Terminal | Late-bound `CommandHost` for TUI commands |
| `HELP` | `HelpService` | Terminal, after `help` activates | Add `/help` usage notes during activation |
| `INBOX` | `Inbox` | Messaging plugin loaded | Deliver events into the session queue |
| `SESSION_STORE` | `SessionStoreService` | Engine | List stored sessions |
| `USAGE_LEDGER` | `UsageLedgerService` | Engine | Read token usage |
| `CONTEXT_REPORT` | `ContextReportService` | Engine | Context report for a session |
| `CONTEXT_PAGE` | `ContextPageService` | Engine | `/context` page data and writer |
| `MODELS` | Provider adapters keyed by `ModelConfig` | Engine | Constructed models |
| `CAPABILITIES` | `ModelCapabilities` | Built-in capabilities plugin | Model-specific tool filtering |
| `POLICY` | `ShellPolicy` | Engine | Active shell permission policy |
| `PERSISTENCE` | `SessionStore` | Engine | Storage backend |
| `COMPACTION_COUNTER` | `CompactionCounter` | Engine | Token accounting |
| `SELECTED_MODEL` | `ModelConfig` | Engine, when configured | Model used by the next run |
| `APPROVAL`, `USAGE`, `CONTEXT`, `SIDES`, `COMPACTION`, `TODOS` | Engine contracts | Built-in feature plugins | Feature services |

`HARNESS` and `DELIVERY` are internal engine services and not part of the plugin contract.

## Commands

### Plain commands (`ctx.commands.register`)

Signature: `ctx.commands.register(name, summary, handler, *, when_busy="refuse", subcommands=())`

- `name` must start with `/`.
- `subcommands`: sequence of `Subcommand(name, description, needs_more)` (or strings). Words marked `needs_more` fill the composer and wait for arguments; `GET /commands` exposes both names and `needs_more`.
- Handler receives `PlainCommandContext`:

| Field | Type / Meaning |
| --- | --- |
| `argument` | Trimmed text after the command name |
| `level` | `"deny"`, `"ask"`, `"safe"`, or `"full"` |
| `host` | `PlainCommandHost \| None` (`compact`, `title`, `export`, `locked`, `session_id`, `workspace`, `hub`) |

- Return types:
  - `TextCommandResult(message="", notification="", markdown="")`
  - `TurnCommandResult(prompt, shown="", notification="", cache="")` (`cache`: `"read"`, `"read_write"`, or `"off"`)

### Terminal commands (`ctx.tui.register_command`)

Signature: `ctx.tui.register_command(name, description, handler, *, when_busy="refuse", subcommands=(), background=False)`

- Handler is `async` and receives `CommandContext` (`argument`, `ui`, `host`, `require_host()`, and `draft`, the original submitted line when available).
- Set `background=True` for a command that does not take the foreground slot even when idle.
- Returns `CommandResult(message="", notification="", widget=None, relayout=False, intro="", run=None)`.

### `when_busy` policies

Pass one of the values below (or, for terminal commands, a pure synchronous function `(trimmed_arg) -> policy`):

| Value | Behavior while a request is running |
| --- | --- |
| `"refuse"` (default) | Turned away as busy |
| `"queue"` | Held until the active request ends |
| `"now"` | Runs concurrently without the busy slot (read-only or lazy settings only) |
| `"prompt"` | Plain commands only (sync, side-effect-free, returning `TurnCommandResult`): Follow up / Steer picker in terminal; `"queue"` on server |

## Screen contributions (`ctx.tui`)

`ctx.tui` is `None` when no terminal is attached.

| Method | Contribution |
| --- | --- |
| `register_command(...)` | Terminal `/command` with `CommandUi` and `CommandHost` |
| `register_header_left/right`, `register_status_left/right` | Segment (`str`, `TextLine`, `Row`); blank `name` appends (`segment-N`), `render_*` override replaces built-in; `override=True` clears the side |
| `register_turn_segment(name, summary, builder)` | Turn-summary item (`name` must start with `turn-`; receives `TurnContext(label, seconds, clock, usage, tools, failed_tools)`; toggled via `[statusline]`) |
| `register_help(command, text)` | Stage a `/help` note during activation (prefer [`add_help`](/guide/extend/plugin-guides#adding-usage-notes-to-help)) |
| `register_theme(name, theme, *, description="")` | Palette, TOML path, or builder callable |
| `register_pet(name, pet, *, description="")` | `Pet` instance or builder callable |
| `register_presenter(presenter)` | Transcript `Presenter`; higher `priority` wins, later registration wins ties |
| `register_focus_handler(handler)` | Window focus gained/lost callback `(focused: bool) -> None` |
| `register_turn_start_handler(handler)` | Turn start callback `() -> None` |
| `register_turn_end_handler(handler)` | Turn end callback `(completed: bool) -> None` |

### `ShellContext`

Passed to header and status row renderers:

| Field | Type | Attributes |
| --- | --- | --- |
| `config` | `ZettCodeConfig` | Resolved configuration |
| `session` | `SessionState` | `id`, `title`, `name`, `workspace`, `handle` |
| `model` | `ModelState` | `config`, `name`, `effort`, `efforts` |
| `activity` | `ActivityState` | `busy`, `status`, `note`, `auto_shell`, `usage`, `tasks`, `frame`, `permission`, `self_compact` |
| `display` | `DisplayState` | `theme`, `width`, `height`, `screen`, `scrolled_up` |

### `Presenter`

Implement `handle(entry, next)` (return `self` or `next(entry)`) and `lines(entry, width, theme, frame)`. Optional members: `priority` (tie-breaker), `gutter` (marker column), `look` (cache key fields), `block` (line cache), `text_lines` (wrap/indent helper), `tool_rendering_alias(name)` (returns `ToolRenderingAlias | None`). Entries expose `id`, `kind` (`EntryKind`), and kind-specific fields (`text`, `tool`, `title`, `diff`, `status` with `EntryStatus`: `running`/`completed`/`failed`/`skipped`).

## Settings and CLI flags

| API | Contract |
| --- | --- |
| `ctx.settings.declare(**defaults)` | Declares `[plugins.<name>]` keys and defaults (`bool`, `int`, `float`, `str` only). May be called multiple times. Type mismatch fails activation. |
| `ctx.settings.get(key)` | Read one declared key (error if undeclared). |
| `ctx.settings.values()` | Return all declared settings. |
| `CliOption(flags, dest, help="", default=None, action="store", choices=None, metavar=None)` | Returned by `cli_arguments()`. Parsed values live at `ctx.service(PLUGIN_CLI, dict).get(origin, {}).get(dest)`. Invalid options are skipped with a message. |

## Loading, ordering, and failure {#loading-ordering-and-failure}

- `deps` references `Plugin.name` (not distribution names); missing, disabled, failed, or cyclic dependencies reject the dependent plugin with the reason.
- A plugin with `default_enabled() == False` loads only when listed in `[plugins] enable`, required by the program, or required by another loaded plugin.
- Duplicate identities, plugin-owned command names, service names, extension names, theme names, pet names, provider names, mention kinds, and trigger names reject the later plugin without stopping ZettCode.
- In headless processes `ctx.tui` is `None`; guard all screen registrations.
- `Plugins.failures` maps `origin: why`; `Plugins.taken` records names lost to earlier plugins. Failed plugins provide no services.
- `aclose()` runs in reverse activation order; failures are logged and do not block remaining plugins.

## Next steps

- [Plugin quickstart](/guide/extend/plugin-quickstart): step-by-step tutorial and troubleshooting table.
- [Plugin guides](/guide/extend/plugin-guides): complete examples for every feature.
- [Plugins](/guide/extend/plugins): user-facing installation and configuration.
