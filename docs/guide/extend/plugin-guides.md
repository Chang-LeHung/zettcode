# Plugin guides

Feature-by-feature guides for building ZettCode plugins. If you have not built a plugin yet, start with [Plugin quickstart](/guide/extend/plugin-quickstart). For concise signatures and contracts, see [Plugin API reference](/guide/extend/plugin-reference).

## Context and services

`PluginContext` is a plugin's sole interface to ZettCode. Its properties are typed shortcuts over named services:

```text
ctx.config is ctx.service(PLUGIN_CONFIG, ZettCodeConfig)
ctx.agent is ctx.service(PLUGIN_AGENT, AgentGroups)
ctx.commands is ctx.service(PLUGIN_COMMANDS, CommandGroups)
ctx.tui is ctx.find(PLUGIN_TUI, TuiGroup)       # None without a screen
```

| Member | Type | Use |
| --- | --- | --- |
| `ctx.config` | `ZettCodeConfig` | Resolved configuration (read-only) |
| `ctx.workspace` | `Path` | Session working directory |
| `ctx.settings` | `PluginSettings` | Declare and read `[plugins.<name>]` keys |
| `ctx.agent` | `AgentGroups` | Extensions, providers, mentions, triggers, services |
| `ctx.commands` | `CommandGroups` | Portable plain `/commands` |
| `ctx.tui` | `TuiGroup \| None` | Terminal-only commands, rows, themes, pets, presenters |
| `ctx.service(name, kind)` | `T` | Required service; raises `LookupError` when absent |
| `ctx.find(name, kind)` | `T \| None` | Optional service; returns `None` when absent |
| `ctx.provide(name, value)` | `object` | Publish a service for downstream plugins |

Both `ctx.service` and `ctx.find` validate `kind` and raise `TypeError` on mismatch. `ctx.provide` rejects blank names, context-owned `PLUGIN_*` names, and duplicates (including names published by earlier plugins).

Use `ctx.find` for optional services (`INBOX`, `HOST_LINK`, `SELECTED_MODEL`, and page services). Use `ctx.service` only when a declared dependency guarantees the service. See [Plugin API reference](/guide/extend/plugin-reference#built-in-services) for the full service table.

### Model access

Use the `LLM` service to ask a side question without starting a conversation turn:

```text
from zettcode.plugin_api import LLM, ModelAccess

access = ctx.service(LLM, ModelAccess)
for model in access.models:
    ...
answer = await access.ask("Summarise the failing test", origin="journal")
```

Side questions do not join the conversation and are omitted when restoring a transcript. Full signature: `ask(question, *, origin="plugin", cache="read", timeout=None)`. `LLM.ask` raises `RuntimeError` before the front end binds a conversation, so never call it inside `activate`. `ModelAccess` uses the active run's model and does not alter the user's selected model.

## Hook groups and UI lifecycle

`Plugin` composes agent lifecycle hooks (setup, run, turn, model, tool, compaction, and external events); `TuiPlugin` adds terminal header/status segments and window/turn notifications. Override only the hooks you need.

### Focus and turn notifications

The terminal requests window focus events (`DECSET 1004`) at startup and exposes focus and turn-boundary handlers:

```python
from zettcode.plugin_api import PluginContext, TuiPlugin


class Away(TuiPlugin):
    name = "away"

    def activate(self, ctx: PluginContext) -> None:
        if ctx.tui is None:
            return
        ctx.tui.register_focus_handler(self.focused)
        ctx.tui.register_turn_start_handler(self.started)
        ctx.tui.register_turn_end_handler(self.ended)

    def focused(self, focused: bool) -> None:
        """The terminal window gained (``True``) or lost (``False``) focus."""

    def started(self) -> None:
        """A turn of the conversation is starting, before its request goes out."""

    def ended(self, completed: bool) -> None:
        """A turn of the conversation ended; ``completed`` is false for a stopped or failed one."""
```

Handlers are observational only and run inside the finishing request before the shell becomes idle. Schedule any work that starts a new turn (such as `host.prompt(...)` or `INBOX.deliver(..., mode="followup")`) rather than invoking it synchronously in the handler.

A **turn** is a user request or an inbound cross-session request. Running a command is not a turn (though a turn started via `host.prompt` is); side questions and resumed requests are not turns. Terminals that do not support `DECSET 1004` simply never invoke the focus handler.

### Header and status segments

Override `render_header_left`, `render_header_right`, `render_status_left`, or `render_status_right` on `TuiPlugin`:

```python
from zettcode.plugin_api import ShellContext, TuiPlugin


class WorkspaceLabel(TuiPlugin):
    """Replace the header's right segment with a model/workspace label."""

    name = "workspace-label"

    def render_header_right(self, context: ShellContext) -> str:
        return f"{context.model.name} · {context.session.workspace.name}"
```

Return a `str`, `TextLine`, `Row`, `None` (draw nothing), or `(value, True)` to replace that entire side without depending on built-in segment names. A `Row` holds named parts (`row.add(name, summary, text)`) toggleable via `/statusline`, with optional fixed `lead`/`trail` text. Unstyled spans inherit the row's muted style. Registering an existing segment name replaces it in place; a new name appends.

Before a model is configured, `context.model.name` and `context.model.efforts` are empty and `context.model.config` is `None`; guard against missing model config.

## Off-by-default plugins, CLI flags, and settings

### Off by default

Return `False` from `default_enabled()` so the plugin stays inactive until explicitly listed in `[plugins] enable`:

```python
class Quiet(TuiPlugin):
    name = "quiet"

    @classmethod
    def default_enabled(cls) -> bool:
        return False
```

```toml
[plugins]
enable = ["quiet"]
```

Off-by-default plugins show as **off** in `/plugins` and `zettcode plugin list` with the note `off by default; [plugins] enable turns it on`. Toggling them in `/plugins` or running `zettcode plugin enable quiet` writes to `[plugins] enable`. If a plugin was pulled in only as a dependency of another plugin, `/plugins` may require two toggles and indicates which line the second toggle writes.

### Command-line flags

Declare startup flags by overriding `cli_arguments()`:

```text
CliOption(flags=("--journal-limit",), dest="limit", help="...", default="3", metavar="N")
```

Parsed values are exposed via `PLUGIN_CLI`, grouped by entry-point origin:

```text
limit = ctx.service(PLUGIN_CLI, dict).get("journal", {}).get("limit", "3")
```

Key rules:

- Flags are global and appear before subcommands: `zettcode --journal-limit 5 resume ID`. `zettcode daemon spawn` accepts the same flags and forwards them privately to the daemon as JSON.
- All values and defaults must be JSON-safe (`str`, number, `bool`, `list`, `dict`, or `None`). Colliding flags or non-JSON defaults are skipped with a message.
- Only **entry-point** plugins support `cli_arguments()` (single `.py` files are excluded). Declarations are cached in `~/.zettcode/plugin-cli.json` and refreshed in a background thread when stale (or synchronously for `prompt`, `doctor`, `--dry-run`, `daemon spawn`, or when `~/.zettcode/.ztrc` references a plugin flag). Keep plugin modules cheap to import.
- `zettcode --help` skips plugin discovery; `zettcode daemon spawn --help` lists plugin flags. `.ztrc` applies to interactive starts only, not `daemon spawn`.

### Plugin settings

Declare `[plugins.<name>]` keys and default values inside `activate` (`<name>` is `Plugin.name`, not the entry-point origin):

```python
def activate(self, ctx: PluginContext) -> None:
    given = ctx.settings.declare(after_seconds=180, quiet=False)
    self.after_seconds = int(given["after_seconds"])
    self.quiet = bool(given["quiet"])
```

```toml
[plugins.recap]
after_seconds = 240
quiet = true
```

User values override defaults; type mismatches fail activation with the table and key name. Reading an undeclared key raises an error. `declare` can be called multiple times. Tables for uninstalled plugins are ignored harmlessly. `/plugins` and `zettcode plugin disable` preserve `[plugins.<name>]` tables, appending `[plugins]` at the end of `config.toml` if needed (non-standard layouts such as inline tables or dotted keys are left untouched with a notice).

## Writing commands {#writing-a-command}

Choose between `ctx.commands` (portable across terminal, server, and editors) and `ctx.tui` (terminal-only with widgets and full `CommandHost` access):

| | `ctx.commands` | `ctx.tui` |
| --- | --- | --- |
| Handler context | `PlainCommandContext` | `CommandContext` |
| Return type | `TextCommandResult` or `TurnCommandResult` | `CommandResult` |
| Headless support | Yes | No |
| Handler | Sync or async | Async |
| Name format | Requires leading `/` | Leading `/` optional |
| Host API | `PlainCommandHost \| None` (`compact`, `title`, `export`, `locked`, `session_id`, `workspace`, `hub`) | Full `CommandHost` |
| Custom widget | No | `CommandResult.widget` |

In plain commands, always check `context.host` for `None` (the terminal adapter passes `None`, whereas the server passes a `PlainCommandHost`).

In terminal commands, `CommandContext` provides `argument`, `draft` (the original submitted line, when available), `ui` (`markdown`, `notice`, `error`, `notify`), and `require_host()` returning `CommandHost` (`client`, `native_session_visible`, `agent`, `transcript`, `commands`, `prompt`, `close_page`, `request_layout`, `wait_for_frame`, `offer`, `quit`, `select_session`, `resume_session`, `fork_session`, `run_operation`, `draft`, `set_draft`, `rename_session`, `run_continue`, `run_side_question`, `change_model`, `select_model`, `change_effort`, `change_permission`). Check `host.native_session_visible` before starting native background work or drawing native results when a foreground external harness may be active. `run_operation(label, operation)` acquires exclusive execution and closes any open panel (or leaves it open if busy without queueing).

### Slow commands and side questions

For foreground commands that wait on a model or network call, return `CommandResult(intro=..., run=...)` so the shell displays a pinned row. Interrupt it with `Ctrl+C`, `Esc`, by sending a line, or with `Enter` on an empty draft. Background commands show a brief status message instead; `Ctrl+C` stops them when no foreground turn or side answer takes priority.

```python
from zettcode.plugin_api import (
    HOST_LINK,
    CommandContext,
    CommandResult,
    HostLink,
    PluginContext,
    TuiPlugin,
)


class Recap(TuiPlugin):
    name = "recap"

    def activate(self, ctx: PluginContext) -> None:
        # The shell does not exist yet; this is how a command reaches it when it runs.
        self.link = ctx.find(HOST_LINK, HostLink)
        if ctx.tui is not None:
            ctx.tui.register_command("recap", "summarise this session", self.recap)

    async def recap(self, context: CommandContext) -> CommandResult:
        return CommandResult(intro="Recap \u2026 writing", run=self.really_recap())

    async def really_recap(self) -> CommandResult:
        if self.link is None or self.link.host is None:
            raise ValueError("The shell is not ready yet")
        host = self.link.host
        answer = await host.client.session.ask("Recap where this session is, briefly.", cache="read", origin="recap")
        return CommandResult(message=f"> {answer}")
```

Pass a non-reader `origin` (such as `"recap"`) to `session.ask(...)` so the exchange stays out of restored transcripts. The default `origin="reader"` makes the stored exchange eligible for transcript replay; it does not display it live. The terminal's `/btw` uses a separate, unsaved side stream. Plugin commands are listed last and cannot shadow built-in [Commands](/guide/terminal/commands).

### Adding usage notes to `/help` {#adding-usage-notes-to-help}

`/help` lists every command's name and summary automatically. To attach extra usage notes or examples in a terminal plugin, declare `deps = ("help",)` and call `add_help` during `activate`:

```python
from zettcode.plugin_api import PluginContext, TuiPlugin, add_help


class RecapHelp(TuiPlugin):
    name = "recap-help"
    deps = ("help",)

    def activate(self, ctx: PluginContext) -> None:
        add_help(ctx, "/recap", "Run `/recap` to get a short summary without adding a turn to the session.")
```

For portable plugins that also run headlessly, avoid a hard dependency: look up `ctx.find(HELP, HelpService)` and call `service.add(ctx, "/recap", text)` only when both `ctx.tui` and `service` are present (note that `find` only sees already-activated plugins). Register notes only during `activate`; notes from rejected plugins or for absent commands are ignored, and notes do not affect completion.

### Answering with a document

Plain commands registered on `ctx.commands` can return a `TextCommandResult` with `markdown` to open a dedicated document view (terminal Markdown page, VS Code preview pane, or `markdown` field in `POST /commands/{name}`):

```python
from zettcode.plugin_api import PlainCommandContext, TextCommandResult


def notes(context: PlainCommandContext) -> TextCommandResult:
    """Answer with a document, which the front end shows in a view of its own."""
    return TextCommandResult(markdown="# Notes\n\n- the build is green\n- two things to read")
```

Register with `ctx.commands.register("/notes", "show the notes", notes)`.

### Reporting progress in a terminal command

Use `context.ui` methods (`notice`, `error`, `markdown`, `notify`) instead of `print()` to stream progress into the transcript:

```python
async def greet(self, context: CommandContext) -> CommandResult:
    if not context.argument:
        context.ui.error("Usage: /greet <name>")
        return CommandResult()
    context.ui.notice("Preparing a greeting…")
    return CommandResult(message=f"## Hello\n\nWelcome, {context.argument}.")
```

UI notices and errors appear in the transcript only and are not sent to the model.

### Starting a conversation turn

Start a full conversation turn from a terminal command with `await context.require_host().prompt(text)` (returns `False` if text is blank, the session is locked, or another request is active):

```python
async def review(self, context: CommandContext) -> CommandResult:
    if not context.argument:
        context.ui.error("Usage: /review <what to look at>")
        return CommandResult()
    await context.require_host().prompt(f"Review this change, then list what you would alter. {context.argument}")
    return CommandResult()
```

- Pass `shown="/review"` to display a short label in the transcript while sending the full prompt to the model (used by `/code-review`).
- Control prompt caching with `cache="read"` (reuse warm prefix without extending it) or `cache="off"`; keep the default `"read_write"` for normal turns. Plain commands express the same via `TurnCommandResult(prompt=..., cache="read")`.
- Plain commands can opt into the terminal's **Follow up / Steer** picker with `when_busy="prompt"` when their handler is synchronous, side-effect-free, and returns `TurnCommandResult` (server clients see `"queue"`).

### Suggesting a first word

Provide `subcommands` when registering a command so completion suggests the first argument after a space:

```text
ctx.tui.register_command("deploy", "ship a build", self.deploy, subcommands=["staging", "prod"])
```

Use `Subcommand("prod", "the live site")` for descriptions, or pass a callable for dynamic per-session suggestions. Suggestions are advisory only; the handler still receives whatever the user typed in `context.argument`.

### While a request is running {#while-a-request-is-running}

Commands typed during an active request are refused by default. Override with `when_busy`:

```text
ctx.tui.register_command("status", "show the build status", self.status, when_busy="now")
```

| `when_busy` | Behavior during an active request |
| --- | --- |
| `"refuse"` (default) | Refused as busy. |
| `"queue"` | Held and executed immediately after the request completes (like `/compact`). |
| `"now"` | Runs concurrently without holding the busy slot. |
| `"prompt"` (plain commands only) | Terminal offers Follow up or Steer; server clients see `"queue"`. |

Terminal commands may also pass a pure synchronous callable `(trimmed_arg) -> policy` evaluated only while busy. Use `"now"` only for read-only operations or settings read lazily; commands that mutate the transcript or session must not run concurrently.

## Adding `@` resources

Register a `MentionProvider` to add custom `@` completions and prompt expansions:

```text
from zettcode.plugin_api import Mention, MentionProvider, Plugin, PluginContext


class Tickets(MentionProvider):
    kind = "ticket"                 # unique across the application

    def candidates(self, query: str) -> list[Mention]:
        return [Mention("@ABC-123", self.kind, "ABC-123", "the open ticket")]

    def expand(self, name: str) -> str | None:
        return f"Ticket {name}" if name.startswith("ABC-") else None


class TicketsPlugin(Plugin[PluginContext]):
    name = "ticket-resources"

    def activate(self, ctx: PluginContext) -> None:
        ctx.agent.register_mention(Tickets())
```

Override `rename(name)` to replace `@name` in the prompt text. Lower `precedence` values run first and own completion, expansion, and renaming on collisions.

## Offering models at a provider {#providers}

Expose models from a custom host directly in `/model` without editing `config.toml`:

```python
from zettcode.plugin_api import Plugin, PluginContext
from zettcode.plugin_api import ProvidedModel, Provider


class Acme(Plugin[PluginContext]):
    name = "acme"

    def activate(self, ctx: PluginContext) -> None:
        ctx.agent.register_provider(
            Provider(
                "acme",  # unique across the application
                "Acme AI",  # what a list shows for the host
                api="chat",  # chat | responses | anthropic
                base_url="https://api.acme.example/v1",
                token_env="ACME_API_KEY",  # the runtime reads the token from it
                models=(
                    ProvidedModel("acme-large", display_model="Acme Large", context_window=200_000),
                    ProvidedModel("acme-small", context_window=64_000),
                ),
                note="model ids scale by the suffix",  # a lower-case phrase, no leading article or full stop
            )
        )
```

`ProvidedModel` can override protocol, base URL, image support, context window, compaction share, reasoning levels, and temperature. Add models to an existing provider with `ctx.agent.register_model(...)` or `register_models(...)`. Omit `token_env` for unauthenticated local servers. Provider models appear in `/model` (not `/config`), and colliding display names fail the plugin.

### Official models from your environment {#official-models}

`zettcode-models` (`zettcode[models]`) uses this API to register static official models for OpenAI (`GPT-6.1 Sol`), Anthropic (`Claude Opus 5.5`), DeepSeek (`DeepSeek V4.1 Flash`), and Z.AI (`GLM-5.3`) whenever `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, or `ZAI_API_KEY` (`ZHIPUAI_API_KEY` / `ZHIPU_API_KEY`) is set. No network call runs at startup; if no models are configured in `config.toml`, ZettCode starts on the first offered model. Disable with `[plugins] disable = ["models"]`. Existing user entries with the same host or display name are skipped rather than failing the plugin.

## Themes {#themes}

Register palettes for `/theme` and `[ui] theme = "..."`:

```text
from pathlib import Path

from zettcode.plugin_api import PluginContext, TuiPlugin


class Palettes(TuiPlugin):
    name = "acme-palettes"

    def activate(self, ctx: PluginContext) -> None:
        # A theme file shipped inside your package: same format as ~/.zettcode/themes/<name>.toml.
        ctx.tui.register_theme("acme", Path(__file__).parent / "acme.toml")
```

Theme names must be a single token (`[A-Za-z0-9._-]+`); `dark` and `light` are reserved. Collisions with built-in or earlier plugin themes fail the plugin, while user files in `~/.zettcode/themes/` override plugin themes of the same name.

## Pets {#pets}

Register pixel pets for `/pet` and `[ui] pet = "..."` (two pixel rows map to one terminal cell row, so frames must have an even row count and identical dimensions; `.` is transparent):

```text
from zettcode.plugin_api import Pet
from zettcode.plugin_api import PluginContext, TuiPlugin

PALETTE = {"G": "#84b795", "D": "#263d34", "H": "#e4b47c"}
ASLEEP = ("..GGGG..", ".GGGGGG.", "GGGGGGGG", "GDDGGDDG", "GGGHHGGG", ".GGGGGG.")
AWAKE = ("..GGGG..", ".GGGGGG.", "GGGGGGGG", "GGDGGDGG", "GGGHHGGG", ".GGGGGG.")


class Blobs(TuiPlugin):
    name = "acme-blobs"

    def activate(self, ctx: PluginContext) -> None:
        # The moods are "idle" (required: it is the pet asleep), "working" (while a request runs) and "glad"
        # (when it is patted); a pet that lacks the others stays as it is. A mood with several frames cycles.
        pet = Pet("blob", PALETTE, {"idle": (ASLEEP,), "working": (AWAKE, ASLEEP), "glad": (AWAKE,)})
        ctx.tui.register_pet("blob", pet, description="a quiet green blob")
```

You may also pass a lazy builder callable. Name rules and collision behavior match themes.

## Presenters {#presenters}

Transcript entries are rendered by a chain of `Presenter` objects. Built-in presenters register first at `priority = 0`, so plugin presenters win ties automatically:

```text
from zettcode.plugin_api import EntryKind
from zettcode.plugin_api import Presenter
from zettcode.plugin_api import PluginContext, TuiPlugin
from zettcode.plugin_api import Span, Style, TextLine


class QuietNotice(Presenter):
    def handle(self, entry, next):
        return self if entry.kind is EntryKind.NOTICE else next(entry)

    def lines(self, entry, width, theme, frame):
        return self.text_lines(entry.text, width, Style(foreground=theme.muted))


class QuietNotices(TuiPlugin):
    name = "quiet-notices"

    def activate(self, ctx: PluginContext) -> None:
        ctx.tui.register_presenter(QuietNotice())
```

- Return `self` from `handle(entry, next)` to claim an entry, or `next(entry)` to delegate. Register catch-all fallbacks with `priority = -1`.
- Built-in tool presenters claim by `entry.tool` (e.g., `read`/`read_file`, `glob`/`grep`), with `ToolPresenter` as the fallback; you can override one tool without affecting others.
- Respect `width` in `lines(entry, width, theme, frame)`. Non-animated presenters must return identical output for every `frame`. For foldable tool/thinking entries, clicking any nonblank row toggles folding while dragging still selects text.

## Tools

Register per-request `zett-agent` tools in the `on_tool` setup hook:

```python
from zett_agent.tools import tool
from zettcode.plugin_api import Plugin, PluginContext


@tool
async def word_count(text: str) -> str:
    """Count words in a string.

    Guidelines:
        - Use it when the reader asks for a word count.
    """
    return str(len(text.split()))


class Counter(Plugin[PluginContext]):
    name = "word-count"

    async def on_tool(self, context) -> None:
        context.register_tool(word_count)
```

Tools added in `on_tool` apply only to that request unless re-registered. Use `before_tool` to observe calls or `on_tool_call` middleware to intercept or replace results.

## Whole extensions {#extensions}

Register an existing `zett_agent` `AgentExtension` directly:

```python
from zettcode.plugin_api import Plugin, PluginContext


class Audit(Plugin[PluginContext]):
    name = "audit"

    def activate(self, ctx: PluginContext) -> None:
        if ctx.config.workspace.name != "scratch":
            ctx.agent.register_extension(AuditExtension())  # a zett_agent AgentExtension
```

Extensions run ordered by their declared `priority` (then plugin load order) and must have unique names (cannot reuse `"plugins"`). For slow imports or extensions that need the selected model, defer creation with `ctx.agent.register_extension_factory(name, build)` (`build` may return `None`).

## Depending on another plugin {#deps}

Declare plugin names in `deps` so ZettCode activates dependencies first, and exchange objects via `ctx.inject` / `ctx.service`:

```python
from dataclasses import dataclass
from zettcode.plugin_api import Plugin, PluginContext


@dataclass
class Stats:
    calls: int = 0


class StatsProvider(Plugin[PluginContext]):
    name = "stats-provider"

    def activate(self, ctx: PluginContext) -> None:
        ctx.inject("stats", Stats())


class Statistics(Plugin[PluginContext]):
    name = "statistics"
    deps = ("stats-provider",)  # the provider's `name`, not its distribution

    def activate(self, ctx: PluginContext) -> None:
        stats = ctx.service("stats", Stats)
        stats.calls += 1
```

Missing, disabled, failed, or cyclic dependencies reject the dependent plugin as well. For built-in page services, prefer the typed readers `ctx.agent.session_store_service()`, `ctx.agent.usage_ledger_service()`, `ctx.agent.context_report_service()`, and `ctx.agent.context_page_service()`.

## Background triggers {#triggers}

Register a `Trigger` to watch timers, files, or sockets while a session is open and deliver events into the session `INBOX`:

```python
import asyncio
from zettcode.plugin_api import INBOX, Inbox, Plugin, PluginContext, Trigger, TriggerEvent, TriggerScope


class EveryMinute(Trigger):
    name = "every-minute"  # a lowercase letter or digit first, then lowercase letters/digits/._-, 1-64; it names the lock file
    scope = TriggerScope.MACHINE  # one on the whole machine

    async def run(self, fire):
        while True:
            await asyncio.sleep(60)
            await fire({"reason": "tick"})


class Heartbeat(Plugin[PluginContext]):
    name = "heartbeat"

    def activate(self, ctx: PluginContext) -> None:
        # Mypy rejects an abstract class as a `type[_T]`; the runtime lookup is a plain isinstance.
        queued = ctx.find(INBOX, Inbox)  # type: ignore[type-abstract]
        self._inbox = queued
        ctx.agent.register_trigger(EveryMinute(), self.on_tick)

    async def on_tick(self, event: TriggerEvent) -> None:
        if self._inbox is not None:
            self._inbox.deliver(f"tick: {event.payload['reason']}", mode="followup", origin="trigger")
```

- `TriggerScope.PROCESS` (default): one instance per process.
- `TriggerScope.MACHINE`: one instance machine-wide via lock file `~/.zettcode/triggers/<name>.lock`; standby sessions take over within seconds if the holder exits or crashes.
- Use `mode="followup"` on `INBOX.deliver` so background events never interrupt an active request.
- Release long-lived connections or workers in `async def aclose(self)` (invoked newest-first on shutdown).

## Registering an external harness

An external harness runs entire conversation turns (unlike a model provider). Depend on `zettcode-harness` and publish a `HarnessRegistration` entry point:

```toml
[project.entry-points."zettcode.harnesses"]
example = "example_adapter.catalog:registration"
```

Set `registration = HarnessRegistration(descriptor, factory)`:

- `HarnessDescriptor.id` must match the entry-point name and declare a title, `Capabilities`, and optional `HarnessModel(id, label)` entries (no whitespace or colons in model IDs).
- Selectable foreground models require both `resume` and `select_model` capabilities (`select_model` selects a model at open time, not mid-conversation).
- Declare only capabilities the adapter actually honours: daemon features include `operator_approval`, `user_questions`, `daemon_read_only`, `daemon_workspace_write`, `daemon_plan`, `daemon_messaging`, and the effort flags; foreground features include `foreground_approval`, `foreground_interrupt`, `foreground_preview`, `foreground_workspace_write`, `foreground_plan`, and `foreground_broker`. `foreground_resume_tools` defaults to true; set it false when a resumed vendor thread cannot register host tools again.
- Keep the catalog module free of vendor SDK imports; import the vendor SDK inside `factory`, which returns a `Harness` matching the descriptor's ID, title, and capabilities. Malformed or duplicate registrations are ignored.

## Child sessions and rendering aliases

### Child session handoff

Preserve non-secret backend descriptors across `Client.spawn_daemon` or customize extensions for in-process subagents:

```python
from typing import Any
from zettcode.plugin_api import ChildSession, Plugin, PluginContext


class Backend(Plugin[PluginContext]):
    name = "backend"

    def export_child(self, child: ChildSession) -> dict[str, Any] | None:
        return {"host": self.host}  # JSON only, never credentials or a live connection

    def restore_child(self, state: dict[str, Any]) -> None:
        self.host = state["host"]  # Called before activate(); do not overwrite it there.

    def child_extensions(self, child: ChildSession) -> tuple:
        if child.profile == "reasoning":
            return ()
        return (self.make_extension(child.profile),)  # A fresh extension for this child
```

- `ChildSession.kind` is `"daemon"` or `"subagent"`; `profile` names the subagent profile (or `None` for daemons).
- In-process subagents invoke `child_extensions` for **every profile** (not `export_child`/`restore_child`); enforce read-only or tool-free boundaries per profile. Returned extension names replace defaults/shared extensions, and duplicate names are refused.
- `Client.spawn_daemon` exports state keyed by `Plugin.name` (capped at 16 KiB of JSON-safe non-secret data) and restores it before `activate()`. If an inherited plugin is missing, disabled, or fails to activate, daemon startup fails with `PluginActivationError` (SDK `ConfigurationError`) instead of silently dropping the backend.

### Tool rendering aliases

Reuse a built-in tool's transcript presentation without changing tool execution or stored tool identity:

```python
from zettcode.plugin_api import Presenter, ToolRenderingAlias


class RemoteNames(Presenter):
    def tool_rendering_alias(self, name: str) -> ToolRenderingAlias | None:
        if name == "myremote__read":
            return ToolRenderingAlias("read", "remote/")
        return None

    def handle(self, entry, next):
        return next(entry)  # Alias provider delegates drawing to the normal chain.

    def lines(self, entry, width, theme, frame):
        return []  # Never claimed by handle().
```

Register with `ctx.tui.register_presenter(RemoteNames())` when `ctx.tui` is available. `myremote__read` renders using the `read` presenter (highlighting, line count, fold, preview) with a `remote/` title prefix while keeping `myremote__read` for execution, tool-call IDs, and session storage. Return `None` for unknown names; MCP suffixes are never inferred automatically.

## Next steps

- [Plugin API reference](/guide/extend/plugin-reference): exact classes, hooks, methods, and contracts.
- [Plugin quickstart](/guide/extend/plugin-quickstart): minimal setup, testing, and troubleshooting.
- [Themes and UI](/guide/config/themes-and-ui): how built-in palettes, pets, and status lines work.
