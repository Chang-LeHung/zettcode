"""The terminal's plain-command adapters tell plugins which session they run in."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from zettcode.app.plugins.loader import plain_commands
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine.plugins.commands import PlainCommandContext, TurnCommandResult
from zettcode.engine.plugins.context import PluginContext
from zettcode.plugin_api.commands import CommandContext, CommandHost, CommandUi
from zettcode.session_mode import MODE_BOT, MODE_GENERAL


@pytest.mark.parametrize(
    ("session", "expected"),
    [
        pytest.param(SimpleNamespace(mode=MODE_BOT, bot_id="reviewer"), (MODE_BOT, "reviewer"), id="bot"),
        pytest.param(None, (MODE_GENERAL, None), id="no-session"),
    ],
)
async def test_plain_command_adapters_forward_session_mode(
    tmp_path: Path, session: SimpleNamespace | None, expected: tuple[str, str | None]
) -> None:
    plugin = PluginContext(ZettCodeConfig(workspace=tmp_path, models=(ModelConfig(model="fake-model", token="k"),)))
    seen: list[tuple[str, str | None]] = []

    def build(context: PlainCommandContext) -> TurnCommandResult:
        seen.append((context.mode, context.bot_id))
        return TurnCommandResult(prompt="the brief")

    plugin.commands.register("/inspect", "inspect the session", build, when_busy="prompt")
    (command,) = plain_commands(plugin)
    host = Mock(spec=CommandHost, client=SimpleNamespace(permission="safe", session=session))
    context = CommandContext(argument="", ui=Mock(spec=CommandUi), host=host)

    await command.handler(context)
    assert seen == [expected]
    host.prompt.assert_awaited_once_with("the brief", shown=None, cache=None)

    assert command.build_prompt is not None
    assert command.build_prompt(context).prompt == "the brief"
    assert seen == [expected, expected]
    host.prompt.assert_awaited_once()


async def test_plugin_bot_command_helpers_and_external_harness_visibility(tmp_path: Path) -> None:
    from zettcode.app.ui.input_surface import (
        BlockedCommandRoute,
        ExternalInputSurface,
        HostCommandRoute,
        NativeInputSurface,
    )
    from zettcode.engine.plugins.commands import TextCommandResult
    from zettcode.harness import HarnessCommand, HarnessInputCatalog
    from zettcode.plugin_api import CommandResult, bot_command

    plugin = PluginContext(ZettCodeConfig(workspace=tmp_path, models=(ModelConfig(model="fake-model", token="k"),)))
    plugin.register_bot_command("bot-status", "inspect bot state", lambda _ctx: TextCommandResult(message="ok"))
    plugin.register_bot_command(
        "/bot-ext",
        "opt-in external bot command",
        lambda _ctx: TextCommandResult(message="ext"),
        external_visible=True,
    )
    adapted = plain_commands(plugin)
    assert [c.name for c in adapted] == ["/bot-status", "/bot-ext"]
    assert all(c.modes == (MODE_BOT,) for c in adapted)
    assert adapted[0].external_visible is False
    assert adapted[1].external_visible is True

    tui_bot_cmd = bot_command("bot-ping", "ping bot", lambda _ctx: CommandResult(message="pong"))  # type: ignore[arg-type]
    assert tui_bot_cmd.name == "/bot-ping"
    assert tui_bot_cmd.modes == (MODE_BOT,)
    assert tui_bot_cmd.external_visible is False

    all_commands = (*adapted, tui_bot_cmd)

    # Native general session hides Bot-only commands; Bot session exposes them.
    gen_surface = NativeInputSurface(lambda: all_commands, lambda: None, session_mode=lambda: MODE_GENERAL)
    bot_surface = NativeInputSurface(lambda: all_commands, lambda: None, session_mode=lambda: MODE_BOT)
    assert gen_surface.help_commands() == ()
    assert isinstance(gen_surface.route_submit("/bot-status"), BlockedCommandRoute)
    assert [c.name for c in bot_surface.help_commands()] == ["/bot-status", "/bot-ext", "/bot-ping"]
    assert isinstance(bot_surface.route_submit("/bot-status"), HostCommandRoute)

    # External harness hides normal plugin/Bot commands by default and shows only vendor commands + opt-ins.
    catalog = HarnessInputCatalog(commands=(HarnessCommand("/compact", "compact vendor context"),))
    ext_general = ExternalInputSurface("claude-code", "Claude Code", all_commands, catalog, session_mode=MODE_GENERAL)
    assert [c.name for c in ext_general.help_commands()] == ["/compact"]
    assert isinstance(ext_general.route_submit("/bot-status"), BlockedCommandRoute)
    assert isinstance(ext_general.route_submit("/bot-ext"), BlockedCommandRoute)

    ext_bot = ExternalInputSurface("claude-code", "Claude Code", all_commands, catalog, session_mode=MODE_BOT)
    assert [c.name for c in ext_bot.help_commands()] == ["/bot-ext", "/compact"]
    assert isinstance(ext_bot.route_submit("/bot-status"), BlockedCommandRoute)
    assert isinstance(ext_bot.route_submit("/bot-ext"), HostCommandRoute)


async def test_bot_session_new_resets_context_without_changing_session_id(tmp_path: Path) -> None:
    from zettcode.app.agent import TerminalAgent
    from zettcode.app.ui.app import ZettCodeApp
    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.tui import TuiApp

    cfg = ZettCodeConfig(
        workspace=tmp_path,
        store=tmp_path / "store",
        models=(ModelConfig(model="fake-model", token="k"),),
    )
    agent = await TerminalAgent.create(cfg)
    try:
        sid = agent.new_session(mode=MODE_BOT, bot_id="bot-alpha")
        # Persist one message so persistence.rewind(sid, None) exercises the real durable HeadLine path.
        from zett_agent.messages import UserMessage

        await agent.runtime.persistence.append(sid, "req-1", UserMessage(content="hello bot"))
        assert agent.runtime.persistence.read(sid).head_id is not None

        app = ZettCodeApp(agent, auto_theme=False)
        app.adopt(TuiApp(app.root))
        app.transcript.user_message("hello bot")
        assert app.client.session.id == sid
        assert app.client.session.mode == MODE_BOT

        await app._run_command("/new")

        # Session ID and Bot ownership stay identical; context head is reset to empty root (None).
        assert app.client.session.id == sid
        assert app.client.session.mode == MODE_BOT
        assert agent.bot_id == "bot-alpha"
        assert agent.runtime.persistence.read(sid).head_id is None
        assert not any("hello bot" in getattr(entry, "text", "") for entry in app.transcript.entries)
    finally:
        await agent.aclose()
