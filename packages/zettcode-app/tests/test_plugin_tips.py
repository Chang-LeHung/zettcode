"""The terminal keeps plugin tips and the shell displays that loaded deck."""

from pathlib import Path

import pytest
from test_zettcode_app import FakeClient, FakeConfig, FakeRuntime, _harness, _wait_seconds, rows_and_commands

from zettcode.app.agent import TerminalAgent
from zettcode.app.plugins import HOST_LINK, PluginContext, TuiPlugin, load_terminal_plugins
from zettcode.app.ui.app import ZettCodeApp
from zettcode.commands.help import HelpCommand
from zettcode.commands.plugin import CommandsPlugin
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine.plugins import Plugin
from zettcode.presenters.plugin import PresentersPlugin
from zettcode.presenters.rows import ShellRows, TurnLine


def config(tmp_path: Path) -> ZettCodeConfig:
    return ZettCodeConfig(
        workspace=tmp_path,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="test", token="test"),),
        plugins_dir=tmp_path / "plugins",
        plugins_file=tmp_path / "off.json",
        themes_dir=tmp_path / "themes",
        update_enabled=False,
    )


def test_terminal_aggregates_plain_and_tui_plugin_tips(tmp_path: Path):
    class Plain(Plugin[PluginContext]):
        name = "plain"
        tips = ("Plain hint.", "Shared hint.")

    class Screen(TuiPlugin):
        name = "screen"
        tips = ("Shared hint.", "Screen hint.")

        def activate(self, ctx: PluginContext) -> None:
            assert ctx.tui is not None
            self.tips = (*self.tips, "Activated screen hint.")

    class Silent(TuiPlugin):
        name = "silent"

    bundle = load_terminal_plugins(config(tmp_path), entry_points=(), builtins=(Plain, Screen, Silent))

    assert bundle.tips == ("Plain hint.", "Shared hint.", "Screen hint.", "Activated screen hint.")
    assert bundle.failed == ()
    assert [plugin.name for plugin in bundle.plugins] == ["plain", "screen", "silent"]


@pytest.mark.parametrize("enabled", [True, False])
def test_app_displays_the_actual_loaded_plugin_deck_unless_config_turns_it_off(tmp_path: Path, enabled: bool):
    class Hint(Plugin[PluginContext]):
        name = "hint"
        tips = ("Only the loaded plugin knows this hint.",)

    class QuietShell(ShellRows):
        tips = ()

    class QuietTurn(TurnLine):
        tips = ()

    class QuietCommands(CommandsPlugin):
        tips = ()

    settings = config(tmp_path)
    # Borrow the offline runtime's services, not its hand-built tips or registrations.
    shared = rows_and_commands().services
    assert HOST_LINK in shared
    bundle = load_terminal_plugins(
        settings,
        entry_points=(),
        builtins=(QuietShell, QuietTurn, HelpCommand, QuietCommands, PresentersPlugin, Hint),
        shared=shared,
    )
    assert bundle.failed == ()
    assert bundle.tips == Hint.tips
    runtime = FakeRuntime(
        FakeClient(),
        plugins=bundle,
        config=FakeConfig(
            workspace=tmp_path,
            store=tmp_path / "sessions",
            tips=enabled,
            plugins_dir=tmp_path / "plugins",
            plugins_file=tmp_path / "off.json",
            themes_dir=tmp_path / "themes",
            harness_dir=tmp_path / "harness",
            update_file=tmp_path / "update.json",
            update_enabled=False,
        ),
    )
    app = ZettCodeApp(TerminalAgent(runtime))
    app.app.resize(100, 20)
    app.app.mount()
    now = [1000.0]
    app.transcript.clock = lambda: now[0]
    app.transcript.begin_turn("a question")
    _wait_seconds(app, now, 7)

    text = _harness(app).text()
    if enabled:
        assert app.transcript.tip_deck is not None
        assert app.transcript.tip_deck.next() == Hint.tips
        assert f"Tip: {Hint.tips[0]}" in text
    else:
        assert app.transcript.tip_deck is None
        assert "Tip:" not in text
        assert Hint.tips[0] not in text
