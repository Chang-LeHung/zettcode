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
