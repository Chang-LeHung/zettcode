# Plugin quickstart

Write, test, and install a ZettCode plugin in 10 minutes. To install or toggle existing plugins, see [Plugins](/guide/extend/plugins).

## What the loader looks for

A plugin is either a Python distribution declaring an entry point or a single `.py` file placed in `~/.zettcode/plugins`:

```toml
[project.entry-points."zettcode.plugin"]
journal = "my_package.plugin:Journal"
```

- **Origin** (`journal`, left side): matched by `[plugins] disable`, `/plugins`, and `PLUGIN_CLI` flag groups.
- **Identity** (`Plugin.name`, defaults to the entry-point name): used by `[plugins.<name>]` settings and `deps`. Keeping origin and `name` distinct matters if a package is ever renamed.
- **Target** (`my_package.plugin:Journal`, right side): a `Plugin` subclass (preferred), a zero-argument factory, or an instance.

Depend only on `zettcode-plugin-api`. If your type annotations import SDK types (`Client` from `zettcode.sdk`, `ModelInfo` from `zettcode.sdk.types`, `Usage` from either), install `zettcode-plugin-api[types]>=0.4,<0.5` in your lint/CI environment so mypy resolves them without affecting runtime dependencies. `Theme` comes from `zettcode.tui`, which ships with `zettcode-plugin-api`.

## A minimal plugin

```python
from zettcode.plugin_api import CommandContext, CommandResult
from zettcode.plugin_api import PluginContext, TuiPlugin


class Greeter(TuiPlugin):
    name = "greeter"
    description = "say hello"

    def activate(self, ctx: PluginContext) -> None:
        if ctx.tui is None:
            return
        ctx.tui.register_command("greet", "say hello", self.greet)

    async def greet(self, context: CommandContext) -> CommandResult:
        return CommandResult(notification=f"hello {context.argument}")
```

Install the package with the entry point above and restart ZettCode. Running `/greet Ada` displays a toast reading `hello Ada`. Plugin commands cannot shadow built-in commands such as `/model` or `/resume`.

## How a plugin loads

The loader executes these steps once at startup:

1. Discover installed entry points and single `.py` files in `~/.zettcode/plugins`.
2. Instantiate each plugin class. Keep `__init__` cheap — do not read the workspace or call a model.
3. Create a `PluginContext` and call synchronous `activate(ctx)`. Register contributions only; never `await` or start background work here so every registration completes before the shell or agent initializes.
4. Validate uniqueness of command, extension, service, theme, pet, trigger, and provider names.
5. Merge contributions into the application. `Plugin` hooks run inside one shared host extension; extensions registered via `register_extension()` run beside it.
6. On shutdown, call `await plugin.aclose()` once per plugin in reverse activation order.

The loader isolates failures: a plugin that fails to import or activate is reported as `plugin: …` while the rest of ZettCode continues normally. For dependencies and ordering, see [Depending on another plugin](/guide/extend/plugin-guides#deps).

Every process passes the same `PluginContext`; in headless processes (scripts, server, daemons), `ctx.tui` is `None`. Write portable logic against `ctx.agent`, `ctx.commands`, and services, and guard terminal-only registrations:

```text
if ctx.tui is None:
    return
```

Because the loader activates plugins in every process regardless of front end, missing this guard fails activation and discards all other registrations from that plugin.

## Waiting-row tips

Contribute rotating tips shown beneath the waiting row during model requests by setting `tips` on `Plugin` or `TuiPlugin`:

```python
from zettcode.plugin_api import Plugin, PluginContext


class HelpfulTips(Plugin[PluginContext]):
    name = "helpful-tips"
    tips: tuple[str, ...] = ("Ask the agent to explain a change before applying it.",)
```

Rules for `tips`:

- Default is `()`. Provide a tuple of non-empty, single-line strings with no leading or trailing whitespace (include the trailing comma for a single tip).
- Aim for one short sentence of at most 110 characters (style guidance, not a runtime limit).
- Tips are validated and snapshotted immediately after `activate`. If a feature is disabled, set `self.tips = ()` during `activate`. Nested groups must contribute tips through their loaded parent plugin.
- Invalid values fail the plugin (and can block startup if the plugin is required).
- Only successfully loaded plugins contribute tips. Duplicates are deduplicated in activation order, shuffled at startup, and hidden when `[transcript] tips = false`. Restart to refresh the deck after changing settings. Tips are display-only and never sent to the model.

## A complete plugin

This example registers a portable `/journal` plain command, declares a `[plugins.journal]` setting, defines a `--journal-limit` CLI flag, and reads the `PLUGIN_CLI` service. Save it as `plugin.py`, add the entry point from [What the loader looks for](#what-the-loader-looks-for), install the package, and restart.

```python
from zettcode.plugin_api import (
    PLUGIN_CLI,
    CliOption,
    PlainCommandContext,
    Plugin,
    PluginContext,
    TextCommandResult,
)


class Journal(Plugin[PluginContext]):
    name = "journal"
    description = "Keep a short, local journal of what this session is doing"

    @classmethod
    def cli_arguments(cls) -> tuple[CliOption, ...]:
        """Read before activation; values arrive in the PLUGIN_CLI service."""
        return (
            CliOption(
                ("--journal-limit",),
                "limit",
                help="how many recent entries to show",
                default="3",
                metavar="N",
            ),
        )

    def activate(self, ctx: PluginContext) -> None:
        given = ctx.settings.declare(prefix="session")
        cli = ctx.service(PLUGIN_CLI, dict).get("journal", {})
        self.prefix = str(given["prefix"])
        self.limit = int(cli.get("limit", "3"))
        ctx.commands.register("/journal", "show recent journal entries", self.show)

    async def show(self, context: PlainCommandContext) -> TextCommandResult:
        if not context.argument:
            return TextCommandResult(message=f"{self.prefix}: nothing chosen")
        return TextCommandResult(message=f"## {self.prefix}\n\nLast {self.limit} entries about: {context.argument}")
```

Run `zettcode --journal-limit 5` and type `/journal tests` in the composer. The same flag works with `zettcode daemon spawn --journal-limit 5`.

## Testing a plugin

Test plugins as ordinary Python by building a context and calling `activate` directly — no terminal required:

```python
from zettcode.app.plugins.loader import terminal_context
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.plugin_api import PLUGIN_CLI


def activate_for_test(tmp_path):
    config = ZettCodeConfig(
        workspace=tmp_path,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="example", token="test"),),
    )
    ctx = terminal_context(config, {PLUGIN_CLI: {"journal": {"limit": "5"}}}, name="journal")
    Journal().activate(ctx)
    return ctx
```

- For headless plugins, use `PluginContext(config, services)` and `ctx.commands` (only `zettcode-plugin-api` is needed).
- For terminal plugins, `terminal_context` requires `zettcode` (`zettcode.app`) to be installed.
- Invoke command handlers directly with `PlainCommandContext(argument="...")` or `CommandContext(argument="...", ui=...)`.
- Always use temporary directories (`tmp_path`); never write to `~/.zettcode` or the repository checkout.

## Troubleshooting {#when-something-goes-wrong}

Plugin failures are isolated rather than fatal. Behavior by failure type:

| Failure | Behavior |
| --- | --- |
| Import error, `activate` error, duplicate identity, or name clash (command owned by another plugin, theme, pet, provider, mention, extension, trigger, service) | Plugin is rejected and all of its registrations are discarded; `origin: why` appears in the transcript and `Plugins.failures`. |
| Missing, disabled, failed, or cyclic dependency | Dependent plugin is rejected with `needs plugin 'x' …`. |
| Command raises `ValueError` or `ZettCodeError` | Shell displays the exception message as the command error. |
| Command raises any other exception | Displays `/<name>: <reason>` and logs the traceback. |
| Focus / turn-start / turn-end handler raises | Logs `a plugin hook failed: …` once; later events still invoke the handler. Agent hooks (`before_turn`, `on_tool`, …) propagate and fail the request. |
| Trigger raises | Trigger is marked failed and not restarted; a handler exception drops only that event. |
| Presenter raises while painting | Not isolated — always return consistent rows for every frame and do not raise. |

Diagnostic tips:

- A failed plugin provides no services (`ctx.find` returns `None`; `ctx.service` raises `LookupError`).
- Inspect failures in the transcript (`plugin: …`), `/plugins`, or `client.plugins.failures` on an SDK client (`zettcode plugin list` shows install and switch state, not failure reasons).
- Read structured JSON-lines logs under `~/.zettcode/log/` (`terminal.jsonl` by default); set `ZETTCODE_LOG_LEVEL=debug` for verbose output.
- Check `Plugins.taken` for names lost to an earlier plugin.
- Commands owned by the shell (`/config`, `/theme`, `/pet`, `/statusline`) or agent (`/new`, `/compact`, `/export`) are silently dropped without failing the plugin — check `/help` after installing. Commands owned by another plugin (including built-in plugins like `/model` or `/resume`) fail the plugin with `command … is already registered by another plugin`.

## Next steps

- [Plugin guides](/guide/extend/plugin-guides): deep dives into commands, hooks, providers, themes, pets, presenters, tools, triggers, and external harnesses.
- [Plugin API reference](/guide/extend/plugin-reference): concise tables of classes, hooks, methods, and contracts.
- [Plugins](/guide/extend/plugins): installing, toggling, and configuring plugins.
