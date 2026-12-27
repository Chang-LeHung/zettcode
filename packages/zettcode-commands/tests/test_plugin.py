"""The commands plugin registers every command group, in the order /help lists them."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from zettcode.app.plugins.loader import terminal_context
from zettcode.commands.hub import HubCommand
from zettcode.commands.hub_plugin import HubPlugin
from zettcode.commands.plugin import CommandsPlugin
from zettcode.config import ModelConfig, ZettCodeConfig


def _config(tmp_path: Path) -> ZettCodeConfig:
    return replace(ZettCodeConfig(workspace=tmp_path, models=(ModelConfig(model="m", token="t"),)))


def test_the_commands_are_registered_in_the_order_help_lists_them(tmp_path: Path):
    ctx = terminal_context(_config(tmp_path))

    CommandsPlugin().activate(ctx)

    names = [command.name for command in ctx.tui.registered_commands]
    assert names[0] == "/plugins"
    assert "/help" not in names, "the help plugin registers its own command"
    assert "/hub" not in names, "the hub plugin is optional and registers /hub separately"
    assert not any(isinstance(group, HubCommand) for group in CommandsPlugin().groups)
    assert {"/resume", "/model", "/btw", "/bash", "/clear", "/quit"} <= set(names)
    assert next(command for command in ctx.tui.registered_commands if command.name == "/btw").when_busy == "now"
    assert ctx.commands.commands == (), "`/code-review` is the SDK's plain command, not a page of this plugin"


def test_hub_plugin_registers_hub_command_and_skips_headless(tmp_path: Path):
    from zettcode.engine.plugins.context import PluginContext

    headless = PluginContext(_config(tmp_path), {})
    HubPlugin().activate(headless)
    assert headless.tui is None and headless.commands.commands == ()

    ctx = terminal_context(_config(tmp_path))
    plugin = HubPlugin()
    plugin.activate(ctx)

    assert plugin.name == "hub"
    assert [command.name for command in ctx.tui.registered_commands] == ["/hub"]
    assert ctx.tui.registered_commands[0].when_busy == "now"
    assert plugin.tips == HubCommand.tips


def test_without_a_screen_it_registers_nothing_and_does_not_fail(tmp_path: Path):
    from zettcode.engine.plugins.context import PluginContext

    ctx = PluginContext(_config(tmp_path), {})

    CommandsPlugin().activate(ctx)

    assert ctx.tui is None and ctx.commands.commands == ()


def test_parent_aggregates_group_instance_tips_after_activation(tmp_path: Path):
    from zettcode.plugin_api.plugin import TuiPlugin

    class DynamicGroup(TuiPlugin):
        tips = ("Before activation.",)

        def activate(self, ctx):
            self.tips = ("Activated group hint.",)

    plugin = CommandsPlugin()
    plugin.groups = (DynamicGroup(),)
    plugin.activate(terminal_context(_config(tmp_path)))

    assert plugin.tips == ("Activated group hint.", *CommandsPlugin.tips)
    assert "Before activation." not in plugin.tips


def test_subclass_can_replace_the_whole_command_deck(tmp_path: Path):
    class QuietCommands(CommandsPlugin):
        tips = ()

    plugin = QuietCommands()
    plugin.activate(terminal_context(_config(tmp_path)))

    assert plugin.tips == ()


def test_the_model_menu_offers_a_name_with_spaces_beside_the_plain_ones():
    from types import SimpleNamespace

    from zettcode.commands.handlers import model_words
    from zettcode.sdk.types import ModelInfo

    def info(model: str, display: str | None = None, provider: str | None = None) -> ModelInfo:
        return ModelInfo(
            name=display or model,
            model=model,
            context_window=1_000,
            multimodal=False,
            efforts=(),
            display_model=display,
            provider=provider,
            api="anthropic",
        )

    models = (info("plain-model"), info("deepseek-flash", "DeepSeek V4.1 Flash", "deepseek"))
    host = SimpleNamespace(client=SimpleNamespace(models=models))

    words = model_words(host)  # type: ignore[arg-type]

    assert [word.name for word in words] == ["plain-model", "DeepSeek V4.1 Flash"]
    assert words[0].description == "using ZettCode harness · file · anthropic · plain-model"
    assert words[1].description == "using ZettCode harness · plugin deepseek · anthropic · deepseek-flash"
