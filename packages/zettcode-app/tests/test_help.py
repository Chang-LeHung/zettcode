"""The help plugin reads live commands and only accepts notes from loaded plugins."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from test_plugins import FakeEntryPoint, _SilentUi, make_config

from zettcode.app.plugins import load_terminal_plugins
from zettcode.app.plugins.loader import terminal_context
from zettcode.commands.help import HelpCommand
from zettcode.plugin_api import HELP, CommandContext, CommandResult, HelpService, PluginContext, TuiPlugin, add_help


async def test_help_lists_only_accepted_notes_under_available_commands(tmp_path):
    async def run(context: CommandContext) -> CommandResult:
        return CommandResult()

    class Usage(TuiPlugin):
        name = "usage-notes"
        rank = -100  # Would run before the help plugin without its dependency.
        deps = ("help",)

        def activate(self, ctx: PluginContext) -> None:
            assert ctx.tui is not None
            ctx.tui.register_command("demo", "show a demo", run)
            add_help(ctx, "demo", "Use `/demo` to see an example.")
            service = ctx.find(HELP, HelpService)
            assert service is not None
            service.add(ctx, "/demo", "Second note.")
            add_help(ctx, "/absent", "This note has no command.")

    class Broken(TuiPlugin):
        name = "broken-notes"
        deps = ("help",)

        def activate(self, ctx: PluginContext) -> None:
            add_help(ctx, "/demo", "Activation failed after adding this.")
            raise ValueError("broken")

    class Conflicting(TuiPlugin):
        name = "conflicting-notes"
        deps = ("help", "usage-notes")

        def activate(self, ctx: PluginContext) -> None:
            assert ctx.tui is not None
            add_help(ctx, "/demo", "This plugin claimed a taken command.")
            ctx.tui.register_command("demo", "duplicate", run)

    bundle = load_terminal_plugins(
        make_config(tmp_path),
        entry_points=[
            FakeEntryPoint("usage-notes", Usage),
            FakeEntryPoint("broken-notes", Broken),
            FakeEntryPoint("conflicting-notes", Conflicting),
            FakeEntryPoint("help", HelpCommand),
        ],
    )
    assert {origin for origin, _ in bundle.failed} == {"broken-notes", "conflicting-notes"}
    help_command = next(command for command in bundle.commands if command.name == "/help")
    assert help_command.when_busy == "now"
    assert help_command.handler is not None
    host = SimpleNamespace(commands=bundle.commands)
    ctx = CommandContext("", _SilentUi(), host)
    result = await help_command.handler(ctx)
    assert "- `/demo` — show a demo (`plugin`)\n\n  Use `/demo` to see an example.\n\n  Second note." in result.message
    assert "**Keys**" in result.message
    assert "This note has no command." not in result.message
    assert "Activation failed" not in result.message
    assert "This plugin claimed" not in result.message

    host.commands = (help_command,)
    result = await help_command.handler(ctx)
    assert "`/demo`" not in result.message


@pytest.mark.parametrize("command", ["", "/", "//demo", "/demo extra"])
def test_help_rejects_invalid_command_names(tmp_path, command):
    ctx = terminal_context(make_config(tmp_path))
    HelpCommand().activate(ctx)
    with pytest.raises(ValueError, match="Invalid help command name"):
        add_help(ctx, command, "Usage note.")


def test_add_help_explains_what_to_do_when_the_service_is_missing(tmp_path):
    ctx = terminal_context(make_config(tmp_path))
    with pytest.raises(LookupError, match='declare deps = \\("help",\\) or use ctx.find'):
        add_help(ctx, "/demo", "Usage note.")


def test_help_rejects_empty_notes(tmp_path):
    ctx = terminal_context(make_config(tmp_path))
    HelpCommand().activate(ctx)
    with pytest.raises(ValueError, match="Help note cannot be empty"):
        add_help(ctx, "/demo", " \n ")
