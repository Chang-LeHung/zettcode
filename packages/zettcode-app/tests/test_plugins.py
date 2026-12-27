"""Plugins: the ZettCode-owned API, the adapter, and entry-point loading."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from zettcode.app.plugins import (
    HOST_LINK,
    Activity,
    ActivityState,
    PluginContext,
    PluginUiMixin,
    ShellContext,
    TuiPlugin,
    TuiPlugins,
    load_terminal_plugins,
)
from zettcode.app.plugins.builtins import BuiltinThemes
from zettcode.app.plugins.inbox import InboxPlugin
from zettcode.app.plugins.loader import terminal_context, terminal_plugins
from zettcode.app.plugins.pet_overlay import PetOverlayPlugin
from zettcode.app.plugins.task_panel import TaskPanelPlugin
from zettcode.app.plugins.tree import TreePlugin
from zettcode.app.plugins.updater import UpdaterPlugin
from zettcode.commands.context import ContextPagePlugin
from zettcode.commands.help import HelpCommand
from zettcode.commands.hub_plugin import HubPlugin
from zettcode.commands.plugin import CommandsPlugin
from zettcode.commands.usage import UsageCommand
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine import core as runtime_module
from zettcode.engine.extensions.usage import UsageSnapshot
from zettcode.engine.plugins import (
    PLUGIN_AGENT,
    PLUGIN_COMMANDS,
    PLUGIN_CONFIG,
    PLUGIN_SETTINGS,
    PLUGIN_TUI,
    PLUGIN_WORKSPACE,
    PluginAgentMixin,
    PluginEventMixin,
    PluginExtension,
    PluginMaintenanceMixin,
    PluginMiddlewareMixin,
    PluginModelMixin,
    PluginRunMixin,
    PluginSetupMixin,
    PluginToolMixin,
    PluginTurnMixin,
)
from zettcode.engine.plugins import loader as loader_module
from zettcode.engine.plugins.children import CHILD_STATE
from zettcode.engine.plugins.commands import CommandGroups
from zettcode.engine.plugins.groups import AgentGroups
from zettcode.pets.plugin import PetsPlugin
from zettcode.plugin_api.commands import CommandContext, CommandResult, CommandUi
from zettcode.plugin_api.entries import EditEntry, EntryKind, ReadEntry, TextEntry
from zettcode.plugin_api.presenters import Presenter
from zettcode.presenters.plugin import PresentersPlugin
from zettcode.presenters.rows import ShellRows, TurnLine
from zettcode.providers import ProvidedModel, Provider
from zettcode.sdk.builtins import AGENT_PLUGINS
from zettcode.tui import DARK, Span, Style, TextLine


def test_the_activity_label_prefers_its_note_over_the_state_word():
    state = ActivityState(
        busy=False,
        status=Activity.READY,
        note=None,
        auto_shell=False,
        usage=UsageSnapshot(),
        tasks=(),
        frame=0,
    )

    assert state.label == "ready"
    assert replace(state, status=Activity.RUNNING, note="/model \u2026").label == "/model \u2026"


class FakeEntryPoint:
    """The slice of ``importlib.metadata.EntryPoint`` the loader touches."""

    def __init__(self, name: str, target: object, group: str = "zettcode.plugins") -> None:
        self.name = name
        self.group = group
        self._target = target

    def load(self) -> object:
        if isinstance(self._target, BaseException):
            raise self._target
        return self._target


def agent_parts() -> list[FakeEntryPoint]:
    """The plugins that compose the agent, as their distributions publish them, for a test that starts a whole runtime."""
    from zettcode.ask_user.plugin import AskUser
    from zettcode.files.plugin import FileResources
    from zettcode.guidance.plugin import ToolGuidance
    from zettcode.instructions.plugin import ProjectInstructions
    from zettcode.jit_harness.plugin import Harness
    from zettcode.mcp.plugin import McpTools
    from zettcode.memory.plugin import DaemonGuide, Memory
    from zettcode.messaging.plugin import Messaging
    from zettcode.skills.plugin import SkillResources, SkillTool
    from zettcode.todos.plugin import TodoPlan
    from zettcode.tool_output.plugin import ToolOutput
    from zettcode.truncation.plugin import LongOutput

    own = [FakeEntryPoint(plugin.name, plugin, "zettcode.agent") for plugin in AGENT_PLUGINS]
    parts = (
        AskUser,
        DaemonGuide,
        FileResources,
        Harness,
        LongOutput,
        ProjectInstructions,
        SkillResources,
        SkillTool,
        McpTools,
        Memory,
        Messaging,
        TodoPlan,
        ToolGuidance,
        ToolOutput,
    )
    outside = [FakeEntryPoint(cls.name, cls, "zettcode.agent") for cls in parts]
    return [*own, *outside]


def with_parts(*points: FakeEntryPoint) -> list[FakeEntryPoint]:
    """The parts of the program that are found through an entry point, then the points a test adds.

    A test that passes its own ``entry_points`` replaces discovery altogether, the program's parts included; this is
    how it keeps the palettes, the pets and the presenters beside the plugin it is about.
    """
    from zettcode.jit_harness_tui.command import HarnessCommand

    return [
        FakeEntryPoint("commands", CommandsPlugin, "zettcode.terminal"),
        FakeEntryPoint("harness-command", HarnessCommand, "zettcode.terminal"),
        FakeEntryPoint("help", HelpCommand, "zettcode.terminal"),
        FakeEntryPoint("hub", HubPlugin, "zettcode.terminal"),
        FakeEntryPoint("inbox", InboxPlugin, "zettcode.terminal"),
        FakeEntryPoint("pet-overlay", PetOverlayPlugin, "zettcode.terminal"),
        FakeEntryPoint("pets", PetsPlugin, "zettcode.terminal"),
        FakeEntryPoint("presenters", PresentersPlugin, "zettcode.terminal"),
        FakeEntryPoint("shell", ShellRows, "zettcode.terminal"),
        FakeEntryPoint("task-panel", TaskPanelPlugin, "zettcode.terminal"),
        FakeEntryPoint("turn-line", TurnLine, "zettcode.terminal"),
        FakeEntryPoint("themes", BuiltinThemes, "zettcode.terminal"),
        FakeEntryPoint("tree", TreePlugin, "zettcode.terminal"),
        FakeEntryPoint("updater", UpdaterPlugin, "zettcode.terminal"),
        FakeEntryPoint("usage", UsageCommand, "zettcode.terminal"),
        FakeEntryPoint("context", ContextPagePlugin, "zettcode.terminal"),
        *points,
    ]


class _SilentUi(CommandUi):
    """A set of surfaces that keeps what a command says, for the tests that only read the result."""

    def markdown(self, text: str) -> None:
        self.said.append(text)

    def notice(self, text: str) -> None:
        self.said.append(text)

    def error(self, text: str) -> None:
        self.said.append(text)

    def notify(self, text: str, *, level: str = "info") -> None:
        self.said.append(text)

    said: list[str]

    def __init__(self) -> None:
        self.said = []


class Greeter(TuiPlugin):
    """A plugin with one command and one hook, used across these tests."""

    name = "greeter"
    priority = 42

    def __init__(self) -> None:
        self.seen: list[object] = []

    def activate(self, ctx: PluginContext) -> None:
        assert ctx.tui is not None
        ctx.tui.register_command("greet", "say hello", self.greet)

    async def greet(self, argument: str) -> CommandResult:
        return CommandResult(notification=f"hello {argument}".strip())

    async def before_model(self, context, request) -> None:
        self.seen.append(("before_model", request))

    def accept(self, config, event) -> bool:
        self.seen.append(("accept", event))
        return True


class _TerminalOnly(TuiPlugin):
    """A plugin that registers a command: the shell's, and nobody else's."""

    name = "only-in-the-terminal"
    description = "a command a process without a screen never gets"

    def activate(self, ctx: PluginContext) -> None:
        assert ctx.tui is not None
        ctx.tui.register_command("hello", "say hello", lambda context: _noop())


async def _noop():
    return CommandResult()


def test_a_context_without_a_screen_has_no_tui_group(tmp_path: Path):
    """One context type: what it can hold is the groups it has, and a process with no terminal has no ``tui``."""
    headless = PluginContext(make_config(tmp_path), {})
    terminal = terminal_context(make_config(tmp_path))

    assert headless.tui is None, "no screen, no group: `if ctx.tui is None` is the plugin's guard"
    assert terminal.tui is not None
    assert headless.agent is not None and headless.commands is not None


async def test_a_plain_command_that_fails_is_reported_as_one(tmp_path: Path):
    """The plain result has three cases; the shell has two, so the third has to become its error path."""

    class Failing(TuiPlugin):
        name = "plain-failing"

        def activate(self, ctx: PluginContext) -> None:
            async def fail(context) -> object:
                raise ValueError("no such session")

            ctx.commands.register("/fail", "fail on purpose", fail)

    plugins = load_terminal_plugins(
        make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("failing", Failing)]
    )
    (command,) = plugins.commands

    with pytest.raises(ValueError, match="no such session"):
        await command.handler(CommandContext(argument="", ui=_SilentUi()))


async def test_two_plugins_cannot_claim_one_plain_command_name(tmp_path: Path):
    """``ctx.commands`` shares the shell's one namespace: the second claimant is refused, not shadowed."""

    class First(TuiPlugin):
        name = "first"

        def activate(self, ctx: PluginContext) -> None:
            ctx.commands.register("/dup", "first", _plain("first"))

    class Second(TuiPlugin):
        name = "second"

        def activate(self, ctx: PluginContext) -> None:
            ctx.commands.register("/dup", "second", _plain("second"))

    plugins = load_terminal_plugins(
        make_config(tmp_path),
        builtins=(),
        entry_points=[FakeEntryPoint("first", First), FakeEntryPoint("second", Second)],
    )

    assert plugins.failures and "/dup" in plugins.failures[0], plugins.failures


def _plain(text: str):
    from zettcode.engine.plugins.commands import TextCommandResult

    async def handler(context) -> object:
        return TextCommandResult(message=text)

    return handler


async def test_a_plain_command_reaches_the_shell_beside_the_tuis_own(tmp_path: Path):
    """A plugin's ``ctx.commands`` entry is an ordinary command in the terminal: text and a toast, no page."""

    class Greeter(TuiPlugin):
        name = "plain-greeter"

        def activate(self, ctx: PluginContext) -> None:
            async def greet(context) -> object:
                from zettcode.engine.plugins.commands import TextCommandResult

                return TextCommandResult(message=f"hello {context.argument}", notification="said hello")

            ctx.commands.register("/greet", "say hello", greet)

    plugins = load_terminal_plugins(
        make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("greeter", Greeter)]
    )
    (command,) = plugins.commands

    result = await command.handler(CommandContext(argument="Ada", ui=_SilentUi()))

    assert (command.name, command.type, command.description) == ("/greet", "plugin", "say hello")
    assert (result.message, result.notification, result.widget) == ("hello Ada", "said hello", None)


async def test_a_document_a_plain_command_answers_with_opens_as_a_page(tmp_path: Path):
    """A ``markdown`` document is a page of the terminal's own, not another line in the conversation."""

    class Notes(TuiPlugin):
        name = "plain-notes"

        def activate(self, ctx: PluginContext) -> None:
            from zettcode.engine.plugins.commands import TextCommandResult

            ctx.commands.register(
                "/notes", "read the notes", lambda context: TextCommandResult(markdown="# Notes\n\nAll quiet.")
            )

    plugins = load_terminal_plugins(make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("notes", Notes)])
    (command,) = plugins.commands

    result = await command.handler(CommandContext(argument="", ui=_SilentUi()))

    from zettcode.app.ui.widgets import DocumentPage

    assert result.message == ""
    assert isinstance(result.widget, DocumentPage)
    assert result.widget.document.text == "# Notes\n\nAll quiet."
    assert result.widget.title == "/notes", "the page says which command opened it"


async def test_a_plain_command_with_a_message_only_still_opens_no_page(tmp_path: Path):
    """The document is a field beside the old ones, so a command written before it behaves as it did."""

    class Plain(TuiPlugin):
        name = "plain-only"

        def activate(self, ctx: PluginContext) -> None:
            from zettcode.engine.plugins.commands import TextCommandResult

            ctx.commands.register("/plain", "just words", lambda context: TextCommandResult(message="ok"))

    plugins = load_terminal_plugins(make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("plain", Plain)])
    (command,) = plugins.commands

    result = await command.handler(CommandContext(argument="", ui=_SilentUi()))

    assert (result.message, result.widget) == ("ok", None)


class _RecordingHost:
    """A shell that records the turn a preset asks it to start."""

    class _Client:
        permission = "ask"

    def __init__(self) -> None:
        self.client = self._Client()
        self.prompts: list[tuple[str, str | None, str | None]] = []

    async def prompt(self, text: str, *, shown: str | None = None, cache: str | None = None) -> bool:
        self.prompts.append((text, shown, cache))
        return True


async def test_a_preset_hands_the_cache_mode_it_asked_for_to_the_turn(tmp_path: Path):
    """A one-off report is worth reading the cache without extending it, and the preset says which it is."""

    class Review(TuiPlugin):
        name = "plain-review"

        def activate(self, ctx: PluginContext) -> None:
            from zettcode.engine.plugins.commands import TurnCommandResult

            ctx.commands.register(
                "/review",
                "review it",
                lambda context: TurnCommandResult(prompt="the brief", shown="/review", cache="read"),
            )

    plugins = load_terminal_plugins(make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("review", Review)])
    (command,) = plugins.commands
    host = _RecordingHost()

    await command.handler(CommandContext(argument="", ui=_SilentUi(), host=host))  # type: ignore[arg-type]

    assert host.prompts == [("the brief", "/review", "read")]


def test_a_plugin_declares_its_settings_and_the_readers_value_wins(tmp_path: Path):
    """The configuration cannot know a plugin's keys, so the plugin says what they are and what they default to."""
    source = tmp_path / "config.toml"
    source.write_text(
        '[[models]]\nmodel = "m"\ntoken = "t"\n\n[plugins.recap]\nafter_seconds = 240\nmin_messages = 5\n',
        encoding="utf-8",
    )
    from zettcode.config import load_config

    config = load_config(tmp_path, path=source)
    settings = PluginContext(config, {}, name="recap").settings

    values = settings.declare(after_seconds=180, min_messages=3, min_since_recap=2)

    assert values == {"after_seconds": 240, "min_messages": 5, "min_since_recap": 2}
    assert settings.get("after_seconds") == 240
    assert settings.get("min_since_recap") == 2


def test_a_plugin_setting_that_is_not_what_its_default_is_is_refused_by_name(tmp_path: Path):
    """A number written as text is the reader's mistake, and the message says which table and key to fix."""
    source = tmp_path / "config.toml"
    source.write_text(
        '[[models]]\nmodel = "m"\ntoken = "t"\n\n[plugins.recap]\nafter_seconds = "soon"\n', encoding="utf-8"
    )
    from zettcode.config import load_config

    settings = PluginContext(load_config(tmp_path, path=source), {}, name="recap").settings

    with pytest.raises(ValueError, match=r"after_seconds.*\[plugins\.recap\].*whole number"):
        settings.declare(after_seconds=180)


def test_reading_a_setting_a_plugin_never_declared_is_an_error_not_a_default(tmp_path: Path):
    settings = PluginContext(make_config(tmp_path), {}, name="recap").settings

    with pytest.raises(ValueError, match="not a setting this plugin declared"):
        settings.get("after_seconds")


def test_a_plugin_setting_that_is_not_a_scalar_is_refused_when_the_file_is_read(tmp_path: Path):
    source = tmp_path / "config.toml"
    source.write_text('[[models]]\nmodel = "m"\ntoken = "t"\n\n[plugins.recap]\norbit = [1, 2]\n', encoding="utf-8")
    from zettcode.config import load_config

    with pytest.raises(ValueError, match="must be a string, a number or a boolean"):
        load_config(tmp_path, path=source)


def test_a_plain_command_is_ui_free(tmp_path: Path):
    """``ctx.commands`` takes a handler whose result cannot carry a widget, so a front end without one can run it."""
    ctx = PluginContext(make_config(tmp_path), {})

    async def greet(context) -> object:
        return type("Result", (), {"message": f"hello {context.argument}", "notification": "", "error": ""})()

    registered = ctx.commands.register("/greet", "say hello", greet)

    assert registered.name == "/greet"
    assert [command.name for command in ctx.commands.commands] == ["/greet"]
    with pytest.raises(ValueError, match="already registered"):
        ctx.commands.register("/greet", "again", greet)


def make_config(tmp_path: Path, **overrides: object) -> ZettCodeConfig:
    """Return a minimal validated config, optionally changed for one test."""
    config = ZettCodeConfig(
        workspace=tmp_path, models=(ModelConfig(model="gpt", token="t"),), plugins_dir=tmp_path / "plugins"
    )
    return replace(config, **overrides) if overrides else config


def test_the_context_attributes_are_services_too(tmp_path: Path):
    config = make_config(tmp_path)
    ctx = PluginContext(config, {})

    assert ctx.agent is ctx.service(PLUGIN_AGENT, AgentGroups)
    assert ctx.commands is ctx.service(PLUGIN_COMMANDS, CommandGroups)
    assert ctx.config is ctx.service(PLUGIN_CONFIG, object)
    assert ctx.workspace is ctx.service(PLUGIN_WORKSPACE, Path)
    assert ctx.settings is ctx.service(PLUGIN_SETTINGS, object)
    assert ctx.tui is None

    terminal = terminal_context(config, {}, name="test")
    assert terminal.tui is not None and terminal.tui is terminal.service(PLUGIN_TUI, type(terminal.tui))


def loaded_names(plugins: TuiPlugins) -> list[str]:
    """Return the plugin identities in the order the host will call them."""
    return [plugin.name for plugin in plugins.plugins]


async def test_a_class_entry_point_lands_in_the_host_with_its_commands(tmp_path: Path):
    plugins = load_terminal_plugins(
        make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("greeter", Greeter)]
    )

    # One host carries every plugin, so the agent sees one extension.
    (host,) = plugins.extensions
    assert isinstance(host, PluginExtension)
    assert [type(plugin) for plugin in host.plugins] == [Greeter]
    # The plugin's priority is the host's: the bundle rises to meet it.
    assert host.priority == 42
    (command,) = plugins.commands
    assert (command.name, command.description, command.type) == ("/greet", "say hello", "plugin")
    assert await command.handler("world") == CommandResult(notification="hello world")
    assert plugins.failures == ()


async def test_a_factory_or_an_instance_is_accepted(tmp_path: Path):
    class Factory(TuiPlugin):
        name = "factory"

    class Instance(TuiPlugin):
        name = "instance"

    plugins = load_terminal_plugins(
        make_config(tmp_path),
        builtins=(),
        entry_points=[
            FakeEntryPoint("factory", lambda: Factory()),
            FakeEntryPoint("instance", Instance()),
        ],
    )

    assert loaded_names(plugins) == ["factory", "instance"]


async def test_a_name_falls_back_to_the_entry_point_and_the_slash_is_optional(tmp_path: Path):
    class Anonymous(TuiPlugin):
        def activate(self, ctx: PluginContext) -> None:
            ctx.tui.register_command("/alias", "no slash needed", self.noop)

        async def noop(self, argument: str) -> CommandResult:
            return CommandResult()

    plugins = load_terminal_plugins(
        make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("anon", Anonymous)]
    )

    # The entry-point name is unique within the group, so it is the safer default
    # identity when the author did not name the plugin.
    assert loaded_names(plugins) == ["anon"]
    assert [command.name for command in plugins.commands] == ["/alias"]


async def test_many_plugins_share_one_host(tmp_path: Path):
    class Alpha(TuiPlugin):
        def activate(self, ctx: PluginContext) -> None:
            ctx.tui.register_command("alpha", "first", self.noop)

        async def noop(self, argument: str) -> CommandResult:
            return CommandResult()

    class Beta(TuiPlugin):
        def activate(self, ctx: PluginContext) -> None:
            ctx.tui.register_command("beta", "second", self.noop)

        async def noop(self, argument: str) -> CommandResult:
            return CommandResult()

    plugins = load_terminal_plugins(
        make_config(tmp_path),
        builtins=(),
        entry_points=[FakeEntryPoint("alpha", Alpha), FakeEntryPoint("beta", Beta)],
    )

    (host,) = plugins.extensions
    assert isinstance(host, PluginExtension)
    assert host.priority == 100  # both plugins kept the default
    assert loaded_names(plugins) == ["alpha", "beta"]
    assert [command.name for command in plugins.commands] == ["/alpha", "/beta"]


async def test_two_plugins_with_the_same_class_name_stay_distinct(tmp_path: Path):
    """Same class shipped by two distributions: the entry-point name tells them apart."""

    class Tool(TuiPlugin):
        def __init__(self, command: str) -> None:
            self.command = command

        def activate(self, ctx: PluginContext) -> None:
            ctx.tui.register_command(self.command, "do the thing", self.noop)

        async def noop(self, argument: str) -> CommandResult:
            return CommandResult()

    plugins = load_terminal_plugins(
        make_config(tmp_path),
        builtins=(),
        entry_points=[
            FakeEntryPoint("alpha", lambda: Tool("alpha")),
            FakeEntryPoint("beta", lambda: Tool("beta")),
        ],
    )

    assert loaded_names(plugins) == ["alpha", "beta"]
    assert [command.name for command in plugins.commands] == ["/alpha", "/beta"]
    assert plugins.failures == ()


async def test_two_plugins_cannot_claim_the_same_command(tmp_path: Path):
    """Command lookup takes the first match, so the second claim is rejected."""

    class First(TuiPlugin):
        name = "first"

        def activate(self, ctx: PluginContext) -> None:
            ctx.tui.register_command("run", "first", self.noop)

        async def noop(self, argument: str) -> CommandResult:
            return CommandResult()

    class Second(TuiPlugin):
        name = "second"

        def activate(self, ctx: PluginContext) -> None:
            ctx.tui.register_command("run", "second", self.noop)

        async def noop(self, argument: str) -> CommandResult:
            return CommandResult()

    plugins = load_terminal_plugins(
        make_config(tmp_path),
        builtins=(),
        entry_points=[FakeEntryPoint("first", First), FakeEntryPoint("second", Second)],
    )

    assert loaded_names(plugins) == ["first"]
    assert [command.name for command in plugins.commands] == ["/run"]
    assert plugins.failures == ("second: command /run is already registered by another plugin",)


async def test_a_plugin_cannot_register_a_blank_or_duplicate_command(tmp_path: Path):
    class Blank(TuiPlugin):
        name = "blank"

        def activate(self, ctx: PluginContext) -> None:
            ctx.tui.register_command("", "nothing", self.noop)

        async def noop(self, argument: str) -> CommandResult:
            return CommandResult()

    class Twice(TuiPlugin):
        name = "twice"

        def activate(self, ctx: PluginContext) -> None:
            ctx.tui.register_command("twice", "first", self.noop)
            ctx.tui.register_command("twice", "second", self.noop)

        async def noop(self, argument: str) -> CommandResult:
            return CommandResult()

    plugins = load_terminal_plugins(
        make_config(tmp_path),
        builtins=(),
        entry_points=[FakeEntryPoint("blank", Blank), FakeEntryPoint("twice", Twice)],
    )

    assert plugins.extensions == () and plugins.plugins == ()
    assert plugins.commands == ()
    assert plugins.failures == (
        "blank: Command name cannot be empty",
        "twice: Command already registered: /twice",
    )


async def test_a_plugin_registers_into_the_four_row_slots(tmp_path: Path):
    class Badge(TuiPlugin):
        name = "badge"

        def activate(self, ctx: PluginContext) -> None:
            ctx.tui.register_header_left(lambda context: f"h:{context.model.name}", name="app")
            ctx.tui.register_status_right(self.status, name="tokens")

        def status(self, context: ShellContext) -> TextLine:
            return TextLine((Span("s"),))

    plugins = load_terminal_plugins(make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("badge", Badge)])

    rows = {row.region: row for row in plugins.rows}
    assert [segment.name for segment in rows["header"].left] == ["app"]
    assert [segment.name for segment in rows["status"].right] == ["tokens"]
    assert rows["header"].right == rows["status"].left == ()
    assert plugins.failures == ()


def test_the_plugin_base_composes_the_hook_groups():
    """Plugin is the two top-level groups; each agent group sits under the umbrella."""
    assert issubclass(TuiPlugin, PluginAgentMixin) and issubclass(TuiPlugin, PluginUiMixin)
    for group in (
        PluginSetupMixin,
        PluginRunMixin,
        PluginTurnMixin,
        PluginModelMixin,
        PluginToolMixin,
        PluginMaintenanceMixin,
        PluginEventMixin,
        PluginMiddlewareMixin,
    ):
        assert issubclass(PluginAgentMixin, group)


async def test_overriding_a_builder_fills_that_named_slot(tmp_path: Path):
    """The method name is the slot name, so an override lands where the builtin was."""

    class Declared(TuiPlugin):
        name = "declared"

        def render_header_left(self, context: ShellContext) -> str:
            return "h"

        def render_status_right(self, context: ShellContext) -> TextLine:
            return TextLine((Span("s"),))

    plugins = load_terminal_plugins(
        make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("declared", Declared)]
    )

    rows = {row.region: row for row in plugins.rows}
    assert [segment.name for segment in rows["header"].left] == ["header_left"]
    assert [segment.name for segment in rows["status"].right] == ["status_right"]
    assert plugins.failures == ()


async def test_a_plugin_with_a_plain_status_helper_is_not_captured(tmp_path: Path):
    """Only the documented builder names contribute a segment."""

    class Quiet(TuiPlugin):
        name = "quiet"

        def status(self, context: ShellContext) -> str:  # a private helper, not a segment
            return "not a segment"

    plugins = load_terminal_plugins(make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("quiet", Quiet)])

    assert all(row.left == () and row.right == () for row in plugins.rows)


async def test_the_terminal_bundle_keeps_the_plugins_that_are_off_by_default(tmp_path: Path):
    """The terminal rebuilds the engine's bundle field by field; a field it forgets makes the page call them on."""

    class Off(TuiPlugin):
        name = "off"

        @classmethod
        def default_enabled(cls) -> bool:
            return False

    plugins = load_terminal_plugins(make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("off", Off)])

    assert plugins.plugins == ()
    assert plugins.default_off == ("off",), "the page reads this to draw the row off, so it has to survive here"


async def test_a_plugin_overrides_a_builtin_segment_by_name(tmp_path: Path):
    """Bare ``load_plugins`` merges the builtin rows in first, so a same-named
    registration replaces that segment instead of adding a second one."""

    class Mine(TuiPlugin):
        name = "mine"

        def render_header_right(self, context: ShellContext) -> str:
            return "mine"

    plugins = load_terminal_plugins(make_config(tmp_path), entry_points=with_parts(FakeEntryPoint("mine", Mine)))

    rows = {row.region: row for row in plugins.rows}
    assert [segment.name for segment in rows["header"].right] == ["header_right"]
    assert [segment.name for segment in rows["status"].right] == ["status_right"]  # untouched


async def test_a_new_segment_appends_after_the_builtin_one(tmp_path: Path):
    class Branch(TuiPlugin):
        name = "branch"

        def activate(self, ctx: PluginContext) -> None:
            ctx.tui.register_header_right(self.draw, name="branch")

        def draw(self, context: ShellContext) -> str:
            return "main"

    plugins = load_terminal_plugins(make_config(tmp_path), entry_points=with_parts(FakeEntryPoint("branch", Branch)))

    rows = {row.region: row for row in plugins.rows}
    assert [segment.name for segment in rows["header"].right] == ["header_right", "branch"]


async def test_override_clears_the_side_it_names(tmp_path: Path):
    """``override=True`` leaves only the registering plugin's segments there."""

    class Banner(TuiPlugin):
        name = "banner"

        def activate(self, ctx: PluginContext) -> None:
            segment, displaced = ctx.tui.register_status_left(self.draw, override=True)
            assert displaced is True  # the builtin's status_left was already there
            assert segment.name.startswith("segment-")

        def draw(self, context: ShellContext) -> str:
            return "banner"

    plugins = load_terminal_plugins(make_config(tmp_path), entry_points=with_parts(FakeEntryPoint("banner", Banner)))

    rows = {row.region: row for row in plugins.rows}
    assert [segment.builder(None) for segment in rows["status"].left] == ["banner"]
    assert rows["status"].right[0].name == "status_right"  # the other side survives


async def test_registering_reports_whether_it_displaced_a_segment(tmp_path: Path):
    """The tuple says what each registration cost: append, replace, or clear."""

    def draw(context: ShellContext) -> str:
        return "x"

    ctx = terminal_context(make_config(tmp_path))
    assert ctx.tui.register_status_left(draw, override=True)[1] is False  # nothing to clear yet
    assert ctx.tui.register_status_left(draw, name="mine")[1] is False  # a new name appends
    assert ctx.tui.register_status_left(draw, name="mine")[1] is True  # the same name replaces
    assert ctx.tui.register_status_left(draw, override=True)[1] is True  # clears the whole side


async def test_disabled_and_switched_off_plugins_are_not_loaded(tmp_path: Path):
    one = FakeEntryPoint("greeter", Greeter)

    def nothing(plugins: TuiPlugins) -> TuiPlugins:
        """Return the bundle without the link to the shell, which every load provides and which holds no plugin."""
        # The loader always provides the inherited-child table beside the shell's link.
        assert set(plugins.services) - {CHILD_STATE} == {HOST_LINK}
        return replace(plugins, services={})

    assert (
        nothing(load_terminal_plugins(make_config(tmp_path, plugins_enabled=False), entry_points=[one], builtins=()))
        == TuiPlugins()
    )
    assert (
        nothing(
            load_terminal_plugins(make_config(tmp_path, disabled_plugins=("greeter",)), entry_points=[one], builtins=())
        )
        == TuiPlugins()
    )

    # `[plugins] enabled = false` leaves out everything the program does not require, the terminal's own plugins too.
    required = ("commands", "help", "presenters", "shell", "turn-line")
    loaded = load_terminal_plugins(
        make_config(tmp_path, plugins_enabled=False),
        entry_points=with_parts(one),
        builtins=(),
        required=required,
    )
    assert set(loaded_names(loaded)) == set(required)
    assert [row.region for row in loaded.rows] == ["header", "status"]
    assert all(row.left for row in loaded.rows)


async def test_a_broken_plugin_is_reported_and_never_stops_the_others(tmp_path: Path):
    class Exploding(TuiPlugin):
        name = "exploding"

        def activate(self, ctx: PluginContext) -> None:
            raise RuntimeError("bad config")

    class NotAPlugin:
        pass

    class Working(TuiPlugin):
        name = "working"

    plugins = load_terminal_plugins(
        make_config(tmp_path),
        builtins=(),
        entry_points=[
            FakeEntryPoint("exploding", Exploding),
            FakeEntryPoint("not-a-plugin", NotAPlugin),
            FakeEntryPoint("import-error", RuntimeError("cannot import")),
            FakeEntryPoint("working", Working),
        ],
    )

    assert loaded_names(plugins) == ["working"]
    assert plugins.failures == (
        "exploding: bad config",
        "not-a-plugin: factory returned NotAPlugin, not a Plugin",
        "import-error: cannot import",
    )


async def test_a_duplicate_plugin_name_is_rejected(tmp_path: Path):
    class Copy(TuiPlugin):
        name = "greeter"

    plugins = load_terminal_plugins(
        make_config(tmp_path),
        builtins=(),
        entry_points=[FakeEntryPoint("greeter", Greeter), FakeEntryPoint("copy", Copy)],
    )

    assert loaded_names(plugins) == ["greeter"]
    assert plugins.failures == ("copy: duplicate plugin name 'greeter'",)


async def test_the_host_forwards_every_hook_to_each_plugin():
    one, two = Greeter(), Greeter()
    two.name = "second"
    host = PluginExtension([one, two])
    context, request = object(), object()

    await host.on_tool(context)
    await host.on_state(context)
    await host.on_message(context)
    await host.before_run(context)
    await host.before_turn(context)
    await host.before_model(context, request)
    await host.before_tool(context, request)
    await host.on_compact(context)

    assert host.accept(None, request) is True
    expected = [("before_model", request), ("accept", request)]
    assert one.seen == expected and two.seen == expected


async def test_hooks_fan_out_in_priority_order_and_the_host_rises_with_them():
    calls: list[str] = []

    class Recorder(TuiPlugin):
        def __init__(self, tag: str, priority: int) -> None:
            self.tag = tag
            self.priority = priority

        async def before_model(self, context, request) -> None:
            calls.append(self.tag)

    host = PluginExtension([Recorder("late", 100), Recorder("early", 10), Recorder("middle", 50)])
    await host.before_model(None, None)

    assert calls == ["early", "middle", "late"]
    assert host.priority == 10  # the earliest plugin decides where the bundle sits


async def test_every_plugin_sees_an_external_event_even_after_one_accepts():
    """The agent broadcasts to all extensions; one accept must not mute the rest."""
    seen: list[str] = []

    class Listener(TuiPlugin):
        def __init__(self, tag: str, answer: bool) -> None:
            self.tag = tag
            self.answer = answer

        def accept(self, config, event) -> bool:
            seen.append(self.tag)
            return self.answer

    host = PluginExtension([Listener("first", True), Listener("second", False), Listener("third", True)])

    assert host.accept(None, "event") is True
    assert seen == ["first", "second", "third"]


async def test_the_host_nests_the_model_and_tool_middleware():
    order: list[str] = []

    class Wrapper(TuiPlugin):
        def __init__(self, tag: str, priority: int) -> None:
            self.tag = tag
            self.priority = priority

        async def on_model_request(self, context, request, call_next):
            order.append(f"{self.tag}:in")
            async for event in call_next(request):
                yield event
            order.append(f"{self.tag}:out")

        async def on_tool_call(self, context, call, call_next):
            order.append(f"{self.tag}:tool")
            return await call_next()

    host = PluginExtension([Wrapper("late", 100), Wrapper("early", 10)])

    async def call_next(request):
        order.append("provider")
        yield "event"

    async def tool_next() -> str:
        return "result"

    assert [event async for event in host.on_model_request(None, "request", call_next)] == ["event"]
    assert await host.on_tool_call(None, None, tool_next) == "result"
    assert order == ["early:in", "late:in", "provider", "late:out", "early:out", "early:tool", "late:tool"]


def test_an_empty_host_keeps_the_default_priority():
    host = PluginExtension([])

    assert host.plugins == ()
    assert host.priority == 100


def test_a_plugin_can_say_it_is_off_by_default_and_the_configuration_can_enable_it(tmp_path: Path):
    """The loader reads the plugin's own default; ``[plugins] enable`` is what turns it on."""
    from zettcode.engine.plugins import load_plugins

    points = agent_parts()
    default = load_plugins(make_config(tmp_path), builtins=(), entry_points=points)
    enabled = load_plugins(make_config(tmp_path, enabled_plugins=("memory",)), builtins=(), entry_points=points)

    assert "memory" not in [plugin.name for plugin in default.plugins]
    assert "memory" in [plugin.name for plugin in enabled.plugins]


async def test_the_runtime_preview_installs_plugin_extensions_and_commands(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(runtime_module.os, "chdir", lambda path: None)
    monkeypatch.setattr(
        loader_module,
        "installed_entry_points",
        lambda **_: tuple(agent_parts() + with_parts(FakeEntryPoint("greeter", Greeter))),
    )

    runtime = runtime_module.ZettCodeEngine.preview(make_config(tmp_path), terminal_plugins)

    # The builtin rows load too; a lower priority sorts it after the plugin.
    names = loaded_names(runtime.plugins)
    assert names[0] == "greeter"
    assert set(names) == {
        "greeter",
        "shell",
        "turn-line",
        "presenters",
        "help",
        "commands",
        "hub",
        "inbox",
        "pet-overlay",
        "pets",
        "task-panel",
        "themes",
        "tree",
        "updater",
        "usage",
        "context",
        "ask-user",
        "daemon-guide",
        "coding",
        "files",
        "harness",
        "harness-command",
        "long-output",
        "mcp",
        "messaging",
        "project-instructions",
        "skill-tool",
        "skills",
        "todos",
        "tool-guidelines",
        "tool-output",
        *(plugin.name for plugin in AGENT_PLUGINS if plugin.name != "coding"),
    }
    assert len(runtime.plugins.extensions) == 1
    # Every plugin's commands, in the order the plugins load; there is no "program's own" kind to put first.
    names = [command.name for command in runtime.plugins.commands]
    assert set(names) >= {"/harness", "/code-review", "/help", "/plugins", "/resume", "/model", "/usage", "/greet"}
    assert len(names) == len(set(names)), "and none twice"
    assert names.index("/help") < names.index("/plugins"), "one plugin's commands keep the order it registered them in"
    assert [row.region for row in runtime.plugins.rows] == ["header", "status"]


async def test_the_built_client_receives_the_plugin_extension(tmp_path: Path, monkeypatch):
    """The host rides in the same extensions list as the built-ins — once."""

    class Second(TuiPlugin):
        name = "second"

    monkeypatch.setattr(runtime_module.os, "chdir", lambda path: None)
    monkeypatch.setattr(
        loader_module,
        "installed_entry_points",
        lambda **_: tuple(
            agent_parts() + with_parts(FakeEntryPoint("greeter", Greeter), FakeEntryPoint("second", Second))
        ),
    )
    captured: dict[str, object] = {}

    class FakeProvider:
        def __init__(self, model, token, *, base_url, response, **options) -> None:
            pass

        async def aclose(self) -> None:
            pass

    async def fake_create_agent(model, **kwargs):
        captured.update(kwargs)
        return type("FakeClient", (), {"event_dispatcher": None})()

    monkeypatch.setattr("zett_agent.providers.openai.OpenAIProvider", FakeProvider)
    monkeypatch.setattr("zett_agent.client.create_agent", fake_create_agent)

    runtime = runtime_module.ZettCodeEngine.preview(make_config(tmp_path), terminal_plugins)
    await runtime.start()

    names = [type(extension).__name__ for extension in captured["extensions"]]
    assert names.count("PluginExtension") == 1


def test_the_config_reads_the_plugin_switches(tmp_path: Path):
    source = tmp_path / "config.toml"
    source.write_text(
        '[[models]]\nmodel = "m"\ntoken = "t"\n\n[plugins]\nenabled = false\ndisable = ["one"]\n',
        encoding="utf-8",
    )
    from zettcode.config import load_config

    config = load_config(tmp_path, path=source)

    assert config.plugins_enabled is False
    assert config.disabled_plugins == ("one",)


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ('[plugins]\nrotos = ["."]\n', "must be a table for that plugin's settings"),
        ('[plugins]\ndisable = "one"\n', "must be an array of non-empty strings"),
        ('[plugins]\ndisable = [""]\n', "must be an array of non-empty strings"),
        ('[plugins]\nenabled = "yes"\n', "must be bool"),
    ],
)
def test_the_config_rejects_bad_plugin_settings(tmp_path: Path, table: str, message: str):
    source = tmp_path / "config.toml"
    source.write_text(f'[[models]]\nmodel = "m"\ntoken = "t"\n\n{table}', encoding="utf-8")
    from zettcode.config import load_config

    with pytest.raises(ValueError, match=message):
        load_config(tmp_path, path=source)


# -- plugins can offer models --------------------------------------------------------------------------------


class Acme(TuiPlugin):
    name = "acme"

    def activate(self, ctx: PluginContext) -> None:
        ctx.agent.register_provider(
            Provider(
                "acme",
                "Acme AI",
                base_url="https://api.acme.example/v1",
                token_env="ACME_API_KEY",
                note="from the acme plugin",
                models=(ProvidedModel("acme-large", display_model="Acme Large"),),
            )
        )
        ctx.agent.register_model("acme", ProvidedModel("acme-small", context_window=64_000))


def test_a_plugin_can_offer_models_at_a_provider(tmp_path):
    plugins = load_terminal_plugins(make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("acme", Acme)])

    (provider,) = plugins.providers
    assert provider.name == "acme"
    assert [model.model for model in provider.models] == ["acme-large", "acme-small"]
    assert plugins.failures == ()


def test_a_provider_handle_keeps_working_after_models_were_added(tmp_path):
    class Handle(TuiPlugin):
        name = "handle"

        def activate(self, ctx: PluginContext) -> None:
            provider = ctx.agent.register_provider(Provider("acme", "Acme", base_url="https://a.example/v1"))
            ctx.agent.register_model(provider, ProvidedModel("one"))
            ctx.agent.register_model(provider, ProvidedModel("two"))
            ctx.agent.register_models(provider, (ProvidedModel("three"), ProvidedModel("four")))

    plugins = load_terminal_plugins(make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("handle", Handle)])

    (provider,) = plugins.providers
    assert [model.model for model in provider.models] == ["one", "two", "three", "four"]
    assert plugins.failures == ()


def test_two_plugins_cannot_claim_one_provider_name(tmp_path):
    class Other(Acme):
        name = "other"

    plugins = load_terminal_plugins(
        make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("acme", Acme), FakeEntryPoint("other", Other)]
    )

    assert [p.name for p in plugins.providers] == ["acme"]
    assert any("provider acme is already registered" in f for f in plugins.failures)


def test_a_plugin_registering_one_name_twice_fails_to_activate(tmp_path):
    class Twice(TuiPlugin):
        name = "twice"

        def activate(self, ctx: PluginContext) -> None:
            ctx.agent.register_provider(Provider("dup", "Dup", base_url="https://d.example/v1"))
            ctx.agent.register_provider(Provider("dup", "Dup", base_url="https://d.example/v1"))

    plugins = load_terminal_plugins(make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("twice", Twice)])

    assert plugins.providers == () and any("Provider already registered: dup" in f for f in plugins.failures)


def test_two_plugins_cannot_offer_models_shown_by_one_name(tmp_path):
    class Other(Acme):
        name = "other"

        def activate(self, ctx: PluginContext) -> None:
            ctx.agent.register_provider(
                Provider("other", "Other", base_url="https://o.example/v1", models=(ProvidedModel("x"),))
            )
            ctx.agent.register_model("other", ProvidedModel("y", display_model="Acme Large"))

    plugins = load_terminal_plugins(
        make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("acme", Acme), FakeEntryPoint("other", Other)]
    )

    assert [p.name for p in plugins.providers] == ["acme"]
    assert any("already registered" in f for f in plugins.failures)


def test_a_provided_model_cannot_take_a_name_the_file_shows(tmp_path):
    config = make_config(tmp_path)
    config = replace(config, models=(ModelConfig("gpt-5", display_model="Taken"),))

    class Collides(TuiPlugin):
        name = "collides"

        def activate(self, ctx: PluginContext) -> None:
            ctx.agent.register_provider(
                Provider("c", "C", base_url="https://c.example/v1", models=(ProvidedModel("m", display_model="Taken"),))
            )

    plugins = load_terminal_plugins(config, builtins=(), entry_points=[FakeEntryPoint("collides", Collides)])

    assert plugins.providers == () and any("already shown as 'Taken'" in f for f in plugins.failures)


def test_a_plugin_must_register_real_things(tmp_path):
    class Wrong(TuiPlugin):
        name = "wrong"

        def activate(self, ctx: PluginContext) -> None:
            ctx.agent.register_provider({"name": "x"})  # type: ignore[arg-type]
            ctx.agent.register_provider(Provider("ok", "Ok", base_url="https://o.example/v1"))
            ctx.agent.register_model("ok", {"model": "x"})  # type: ignore[arg-type]

    plugins = load_terminal_plugins(make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("wrong", Wrong)])

    assert plugins.providers == () and any("must be a zettcode.providers" in f for f in plugins.failures)


def test_a_model_at_a_provider_that_is_not_registered_is_refused(tmp_path):
    class Orphan(TuiPlugin):
        name = "orphan"

        def activate(self, ctx: PluginContext) -> None:
            ctx.agent.register_model("nope", ProvidedModel("m"))

    plugins = load_terminal_plugins(make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("orphan", Orphan)])

    assert plugins.providers == () and any(
        "Provider is not registered by this plugin: nope" in f for f in plugins.failures
    )


def test_a_plugin_that_fails_after_registering_a_provider_leaves_none_behind(tmp_path):
    class Late(TuiPlugin):
        name = "late"

        def activate(self, ctx: PluginContext) -> None:
            ctx.agent.register_provider(Provider("late", "Late", base_url="https://l.example/v1"))
            raise RuntimeError("boom")

    plugins = load_terminal_plugins(make_config(tmp_path), builtins=(), entry_points=[FakeEntryPoint("late", Late)])

    assert plugins.providers == () and any("boom" in f for f in plugins.failures)


def test_providers_are_absent_from_a_bundle_with_no_plugins(tmp_path):
    assert load_terminal_plugins(make_config(tmp_path), builtins=(), entry_points=[]).providers == ()


# -- drawing a row: a presenter a plugin offers, and the built-ins it replaces -----------------------


class LoudNotice(Presenter):
    """Draw notices as one word, so a test can tell it apart from the built-in presenter."""

    def handle(self, entry, next):
        return self if entry.kind is EntryKind.NOTICE else next(entry)

    def lines(self, entry, width, theme, frame):
        return [TextLine((Span("LOUD", Style(bold=True)),))]


def test_a_plugin_can_draw_a_kind_of_row_and_the_built_ins_stay_the_default_for_the_rest(tmp_path: Path):
    class Drawing(TuiPlugin):
        name = "drawing"
        deps = ("presenters",)

        def activate(self, ctx: PluginContext) -> None:
            ctx.tui.register_presenter(LoudNotice())

    plugins = load_terminal_plugins(
        make_config(tmp_path),
        entry_points=[FakeEntryPoint("drawing", Drawing), FakeEntryPoint("presenters", PresentersPlugin)],
    )
    from zettcode.plugin_api.presenters import Presenters

    rows = Presenters(plugins.presenters)
    notice = TextEntry(id=1, kind="notice", text="saved")
    user = TextEntry(id=2, kind="user", text="hello")

    assert type(rows.for_entry(notice)) is LoudNotice
    assert type(rows.for_entry(user)).__name__ == "UserPresenter", "the kinds it did not claim are untouched"
    assert plugins.presenters[-1].__class__ is LoudNotice, "registered after the built-ins"


def test_a_plugin_can_raise_the_claim_on_a_family_without_taking_the_whole_kind(tmp_path: Path):
    class QuietEdit(TuiPlugin):
        name = "quiet-edits"
        deps = ("presenters",)

        def activate(self, ctx: PluginContext) -> None:
            from zettcode.presenters.presenters import EditPresenter

            class Quiet(EditPresenter):
                priority = 7

                def after_title(self, entry, theme):
                    return []

            ctx.tui.register_presenter(Quiet())

    plugins = load_terminal_plugins(
        make_config(tmp_path),
        entry_points=with_parts(FakeEntryPoint("quiet", QuietEdit)),
    )
    from zettcode.plugin_api.presenters import Presenters

    rows = Presenters(plugins.presenters)
    edit = EditEntry(id=1, call_id="c", tool="edit", title="Edited a.py", path="a.py", added=9)

    assert not any("+9" in line.text for line in rows.lines(edit, 60, DARK, 0))
    read = ReadEntry(id=2, call_id="d", tool="read_file", title="Read a.py")
    assert type(rows.for_entry(read)).__name__ == "ReadPresenter"


def test_registering_something_that_is_not_a_presenter_is_refused_and_the_plugin_is_reported(tmp_path: Path):
    ctx = terminal_context(make_config(tmp_path))
    with pytest.raises(ValueError, match="Presenter"):
        ctx.tui.register_presenter(object())

    class Broken(TuiPlugin):
        name = "broken-presenter"

        def activate(self, inner: PluginContext) -> None:
            inner.tui.register_presenter(object())

    plugins = load_terminal_plugins(make_config(tmp_path), entry_points=[FakeEntryPoint("broken", Broken)])

    assert any("broken: A presenter must be" in failure for failure in plugins.failures)
    assert all(presenter.__class__.__name__.endswith("Presenter") for presenter in plugins.presenters)
    assert not any(presenter.__class__.__name__ == "object" for presenter in plugins.presenters)


# -- single-file plugins in the plugins folder --------------------------------------------------------


def write_file_plugin(folder: Path, name: str, body: str) -> None:
    folder.mkdir(exist_ok=True)
    (folder / f"{name}.py").write_text(body, encoding="utf-8")


SIMPLE_PLUGIN = "from zettcode.engine.plugins import Plugin\n\n\nclass {cls}(Plugin):\n    name = {name!r}\n\n    def activate(self, ctx):\n        pass\n"


def file_config(tmp_path: Path, folder: Path, **changes: object) -> ZettCodeConfig:
    return replace(make_config(tmp_path), plugins_dir=folder, plugins_file=tmp_path / "off.json", **changes)


def test_a_single_file_plugin_is_loaded_under_its_stem(tmp_path: Path):
    folder = tmp_path / "plugins"
    write_file_plugin(folder, "greeter", SIMPLE_PLUGIN.format(cls="Greeter", name="greeter"))

    plugins = loader_module.load_plugins(file_config(tmp_path, folder), builtins=(), entry_points=())

    assert [plugin.name for plugin in plugins.plugins] == ["greeter"]
    assert plugins.plugins[0].origin == "greeter"


def test_every_plugin_class_a_file_defines_is_loaded(tmp_path: Path):
    folder = tmp_path / "plugins"
    write_file_plugin(
        folder,
        "pair",
        SIMPLE_PLUGIN.format(cls="Greeter", name="greeter") + "\n\n" + SIMPLE_PLUGIN.format(cls="Later", name="later"),
    )

    plugins = loader_module.load_plugins(file_config(tmp_path, folder), builtins=(), entry_points=())

    assert [plugin.name for plugin in plugins.plugins] == ["greeter", "later"]
    assert [plugin.origin for plugin in plugins.plugins] == ["pair", "pair"]


def test_a_switched_off_file_plugin_is_left_out(tmp_path: Path):
    folder = tmp_path / "plugins"
    write_file_plugin(folder, "greeter", SIMPLE_PLUGIN.format(cls="Greeter", name="greeter"))
    config = file_config(tmp_path, folder)
    config.plugins_file.write_text('{"disabled": ["greeter"]}', encoding="utf-8")

    plugins = loader_module.load_plugins(config, builtins=(), entry_points=())

    assert plugins.plugins == ()


def test_a_broken_file_plugin_is_reported_and_the_rest_still_load(tmp_path: Path):
    folder = tmp_path / "plugins"
    write_file_plugin(folder, "broken", "class (\n")
    write_file_plugin(folder, "greeter", SIMPLE_PLUGIN.format(cls="Greeter", name="greeter"))

    plugins = loader_module.load_plugins(file_config(tmp_path, folder), builtins=(), entry_points=())

    assert [plugin.name for plugin in plugins.plugins] == ["greeter"]
    assert [origin for origin, _why in plugins.failed] == ["broken"]


def test_a_bad_plugin_class_does_not_take_its_sibling(tmp_path: Path):
    folder = tmp_path / "plugins"
    write_file_plugin(
        folder,
        "pair",
        SIMPLE_PLUGIN.format(cls="Good", name="good")
        + "\n\n"
        + "class Bad(Plugin):\n    name = 'bad'\n\n    def __init__(self):\n        raise RuntimeError('no')\n",
    )

    plugins = loader_module.load_plugins(file_config(tmp_path, folder), builtins=(), entry_points=())

    assert [plugin.name for plugin in plugins.plugins] == ["good"]
    assert [origin for origin, _why in plugins.failed] == ["pair"]
    assert "Bad" in plugins.failures[0]


def test_the_same_stem_in_two_folders_is_two_modules(tmp_path: Path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    write_file_plugin(first, "greeter", SIMPLE_PLUGIN.format(cls="First", name="first"))
    write_file_plugin(second, "greeter", SIMPLE_PLUGIN.format(cls="Second", name="second"))

    one = loader_module.load_plugins(file_config(tmp_path, first), builtins=(), entry_points=())
    two = loader_module.load_plugins(file_config(tmp_path, second), builtins=(), entry_points=())

    assert [plugin.name for plugin in one.plugins] == ["first"]
    assert [plugin.name for plugin in two.plugins] == ["second"]


def test_a_file_plugin_whose_activate_exits_does_not_end_the_load(tmp_path: Path):
    folder = tmp_path / "plugins"
    write_file_plugin(
        folder,
        "exit",
        SIMPLE_PLUGIN.format(cls="Good", name="good")
        + "\n\n"
        + "class Exit(Plugin):\n    name = 'exit'\n\n    def activate(self, ctx):\n        raise SystemExit(1)\n",
    )

    plugins = loader_module.load_plugins(file_config(tmp_path, folder), builtins=(), entry_points=())

    assert [plugin.name for plugin in plugins.plugins] == ["good"]
    assert [origin for origin, _why in plugins.failed] == ["exit"]
    assert "Exit:" in plugins.failures[0]


def test_a_clash_in_a_file_plugin_names_the_class(tmp_path: Path):
    folder = tmp_path / "plugins"
    folder.mkdir()
    body = (
        "from zettcode.engine.plugins import Plugin\n"
        "from zettcode.providers import Provider\n\n\n"
        "class One(Plugin):\n    name = 'one'\n\n    def activate(self, ctx):\n"
        "        ctx.agent.register_provider(Provider('acme', 'One', base_url='https://one.example/v1'))\n\n\n"
        "class Two(Plugin):\n    name = 'two'\n\n    def activate(self, ctx):\n"
        "        ctx.agent.register_provider(Provider('acme', 'Two', base_url='https://two.example/v1'))\n"
    )
    (folder / "pair.py").write_text(body, encoding="utf-8")

    plugins = loader_module.load_plugins(file_config(tmp_path, folder), builtins=(), entry_points=())

    assert [plugin.name for plugin in plugins.plugins] == ["one"]
    assert any("Two:" in failure for failure in plugins.failures)


def test_the_headless_commands_do_not_replace_a_terminal_s_own_but_the_review_stays(tmp_path: Path):
    """The terminal has its own `/compact`, `/title`, `/export` and `/hub`; those plain ones need no screen.

    `/code-review` is the exception, because it is a preset for a turn rather than a page: the SDK registers it in
    every process, and the shell runs it beside its own commands. `/hub` is the other kind: the plain document and the
    terminal's graph are one name with two forms, and the exact list below is what says the page kept its own. A
    regression would be silent for the other two headless commands: `/title` would be refused by the clash check, but
    `/compact` and `/export` would replace the terminal's versions in the shell's registry before they are noticed.
    """
    from zettcode.app.plugins.loader import terminal_context
    from zettcode.sdk.commandline import CommandLine

    ctx = terminal_context(make_config(tmp_path))

    CommandLine().activate(ctx)

    assert [command.name for command in ctx.commands.commands] == ["/code-review"], "the review needs no screen"
    assert ctx.tui.registered_commands == (), "a screen keeps the terminal's own versions of the other three"


def test_the_terminal_s_contract_bases_are_concrete():
    """The contract is last in each MRO; a reordering that puts an abstract property first must fail here."""
    from zettcode.app.agent.agent import TerminalAgent
    from zettcode.app.agent.conversation.transcript import Transcript
    from zettcode.app.ui.app import ZettCodeApp

    assert not TerminalAgent.__abstractmethods__
    assert not Transcript.__abstractmethods__
    assert not ZettCodeApp.__abstractmethods__


def test_a_plugin_can_register_a_fallback_presenter(tmp_path: Path):
    class Fallback(TuiPlugin):
        name = "fallback-rows"
        deps = ("presenters",)

        def activate(self, ctx: PluginContext) -> None:
            from zettcode.plugin_api.entries import Entry
            from zettcode.plugin_api.presenters import Presenter
            from zettcode.tui import TextLine

            class AnyRow(Presenter[Entry]):
                def handle(self, entry, next):
                    return self

                def lines(self, entry, width, theme, frame):
                    return [TextLine()]

            ctx.tui.register_presenter(AnyRow())

    plugins = load_terminal_plugins(
        make_config(tmp_path),
        entry_points=with_parts(FakeEntryPoint("fallback", Fallback)),
    )

    assert any(presenter.__class__.__name__ == "AnyRow" for presenter in plugins.presenters)


def test_register_overlay_supports_provider_and_callable_and_rejects_clashes(tmp_path: Path):
    from zettcode.plugin_api.overlay import OverlayContext, OverlayProvider
    from zettcode.tui import Widget

    class BadgeWidget(Widget):
        pass

    class HighOverlay(OverlayProvider):
        name = "badge-high"
        priority = 200

        def build(self, context: OverlayContext) -> Widget:
            return BadgeWidget()

    class First(TuiPlugin):
        name = "first-overlay"

        def activate(self, ctx: PluginContext) -> None:
            assert ctx.tui is not None
            ctx.tui.register_overlay(HighOverlay())
            ctx.tui.register_overlay("badge-low", lambda: BadgeWidget(), priority=10)

    class Clashing(TuiPlugin):
        name = "clashing-overlay"

        def activate(self, ctx: PluginContext) -> None:
            assert ctx.tui is not None
            ctx.tui.register_overlay("badge-low", lambda: BadgeWidget())

    plugins = load_terminal_plugins(
        make_config(tmp_path),
        entry_points=with_parts(FakeEntryPoint("first", First), FakeEntryPoint("clash", Clashing)),
    )

    assert [provider.name for provider in plugins.overlays] == ["badge-low", "pet", "badge-high"]
    assert any("overlay badge-low is already registered" in failure for failure in plugins.failures)


def test_register_overlay_validates_name_factory_and_priority(tmp_path: Path):
    ctx = terminal_context(make_config(tmp_path))
    assert ctx.tui is not None

    with pytest.raises(ValueError, match="lowercase slug"):
        ctx.tui.register_overlay("Bad Name", lambda: None)
    with pytest.raises(ValueError, match="callable"):
        ctx.tui.register_overlay("good", "not-callable")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="integer"):
        ctx.tui.register_overlay("good", lambda: None, priority=True)  # type: ignore[arg-type]

    ctx.tui.register_overlay("once", lambda: None)
    with pytest.raises(ValueError, match="already registered"):
        ctx.tui.register_overlay("once", lambda: None)


async def test_overlay_build_can_read_busy_and_startup_hooks_deduplicate_unsubscribe_and_run_late(
    tmp_path: Path,
):
    from test_zettcode_app import FakeClient, FakeRuntime

    from zettcode.app.agent.agent import TerminalAgent
    from zettcode.app.plugins.inbox import InboxPlugin
    from zettcode.app.plugins.updater import UpdaterPlugin
    from zettcode.app.ui.app import ZettCodeApp
    from zettcode.plugin_api.host import HOST_LINK, HostLink
    from zettcode.plugin_api.overlay import OverlayContext, OverlayProvider
    from zettcode.tui import Widget

    # 1. Overlay factory can call context.busy() during ZettCodeApp.__init__ without AttributeError.
    observed_busy: list[bool] = []

    class BusyAwareOverlay(OverlayProvider):
        name = "busy-aware"
        priority = 50

        def build(self, context: OverlayContext) -> Widget:
            observed_busy.append(context.busy())
            return Widget()

    class OverlayPlugin(TuiPlugin):
        name = "overlay-busy-test"

        def activate(self, ctx: PluginContext) -> None:
            assert ctx.tui is not None
            ctx.tui.register_overlay(BusyAwareOverlay())

    config = make_config(tmp_path)
    plugins = load_terminal_plugins(
        config,
        entry_points=with_parts(FakeEntryPoint("overlay-busy-test", OverlayPlugin)),
    )
    shell = ZettCodeApp(TerminalAgent(FakeRuntime(FakeClient([]), config=config, plugins=plugins)), auto_theme=False)
    assert observed_busy == [False]
    assert "busy-aware" in shell._overlays

    # 2. Re-attaching UpdaterPlugin / InboxPlugin deduplicates named startup hooks, aclose() unsubscribes,
    #    and a hook registered after start_background() runs immediately.
    link = HostLink()
    ctx = terminal_context(make_config(tmp_path), {HOST_LINK: link})
    inbox_plugin = InboxPlugin()
    updater_plugin = UpdaterPlugin()
    inbox_plugin.activate(ctx)
    updater_plugin.activate(ctx)

    link.attach(shell)
    link.attach(shell)
    assert list(shell._startup_hooks).count("updater") == 1
    assert list(shell._startup_hooks).count("inbox") == 1

    await inbox_plugin.aclose()
    await updater_plugin.aclose()
    assert inbox_plugin._unsub_attach is None
    assert updater_plugin._unsub_attach is None
    assert link._on_attach == []

    late_calls: list[str] = []
    shell._background_started = True
    shell._register_startup_hook("late-plugin", lambda: late_calls.append("ran"))
    shell._register_startup_hook("late-plugin", lambda: late_calls.append("dup"))
    assert late_calls == ["ran"]


def test_terminal_loader_forwards_contributions_and_validates_composer_slots(tmp_path: Path):
    from zettcode.plugin_api import ComposerSlotContext, ComposerSlotProvider
    from zettcode.tui import Widget

    class HighSlot(ComposerSlotProvider):
        name = "alpha-slot"
        priority = 200

        def build(self, context: ComposerSlotContext) -> Widget:
            return Widget()

    class FirstPlugin(TuiPlugin):
        name = "slot-one"

        def activate(self, ctx: PluginContext) -> None:
            ctx.contribute("custom.point", "one", {"from": "slot-one"})
            assert ctx.tui is not None
            ctx.tui.register_composer_slot(HighSlot())
            ctx.tui.register_composer_slot("beta-slot", lambda: Widget(), priority=10)

    class ClashingPlugin(TuiPlugin):
        name = "slot-clash"

        def activate(self, ctx: PluginContext) -> None:
            assert ctx.tui is not None
            ctx.tui.register_composer_slot("alpha-slot", lambda: Widget(), priority=5)

    config = make_config(tmp_path)
    bundle = load_terminal_plugins(
        config,
        entry_points=(
            FakeEntryPoint("slot-one", FirstPlugin),
            FakeEntryPoint("slot-clash", ClashingPlugin),
        ),
    )

    assert dict(bundle.contributions("custom.point")) == {"one": {"from": "slot-one"}}
    assert [provider.name for provider in bundle.composer_slots] == ["beta-slot", "alpha-slot"]
    assert any("composer slot alpha-slot is already registered" in reason for _, reason in bundle.failed)

    ctx = terminal_context(config)
    assert ctx.tui is not None
    with pytest.raises(ValueError, match="lowercase slug"):
        ctx.tui.register_composer_slot("Bad Name", lambda: Widget())
    with pytest.raises(ValueError, match="callable"):
        ctx.tui.register_composer_slot("valid-slot", None)
    with pytest.raises(ValueError, match="integer"):
        ctx.tui.register_composer_slot("valid-slot", lambda: Widget(), priority=True)  # type: ignore[arg-type]
