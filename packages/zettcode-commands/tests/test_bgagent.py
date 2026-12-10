"""Background delegation is a plain plugin preset, not a process started by its handler."""

from __future__ import annotations

from pathlib import Path

import pytest

from zettcode.commands.bgagent import BackgroundAgent
from zettcode.plugin_api import (
    ModelConfig,
    PlainCommandContext,
    PluginContext,
    TextCommandResult,
    TurnCommandResult,
    ZettCodeConfig,
)


def test_bgagent_registers_a_plain_command_that_queues(tmp_path: Path):
    ctx = PluginContext(
        ZettCodeConfig(workspace=tmp_path, models=(ModelConfig(model="m", token="t"),)), {}, name="bgagent"
    )
    BackgroundAgent().activate(ctx)
    commands = {command.name: command for command in ctx.commands.commands}
    assert set(commands) == {"/bgagent", "/daemon"}
    assert commands["/daemon"].handler == commands["/bgagent"].handler
    for name, argument in [("/bgagent", "prompt"), ("/daemon", "task")]:
        command = commands[name]
        assert command.when_busy == "queue"
        assert f"{name} <{argument}>" in command.summary
        with pytest.raises(ValueError, match="Usage: /bgagent <prompt>"):
            command.handler(PlainCommandContext(argument=""))
        denied = command.handler(PlainCommandContext(argument="run tests", level="deny"))
        assert isinstance(denied, TextCommandResult)
        assert "no task was sent" in denied.notification


def test_bgagent_returns_a_prompt_without_starting_a_process(monkeypatch: pytest.MonkeyPatch):
    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("The handler must not run a process")

    monkeypatch.setattr("subprocess.Popen", unexpected)
    task = '实现缓存\n保留 "a b"、{key} 和 `--flag`'
    result = BackgroundAgent().delegate(PlainCommandContext(argument=f"  {task}\n", level="safe"))
    assert isinstance(result, TurnCommandResult)
    assert result.shown == f"/bgagent {task}"
    assert result.prompt.endswith(task)
    assert f"{BackgroundAgent.command()} spawn --name BG_NAME --permission safe" in result.prompt
    assert 'send_message(to="<session id>", message=...)' in result.prompt
    assert "cannot see this conversation" in result.prompt
    assert "send its result or concrete blocker back" in result.prompt
    assert "return without waiting" in result.prompt
    assert "do not claim the task was sent" in result.prompt
    assert "coding subagent" in result.prompt


@pytest.mark.parametrize(("level", "expected"), [("ask", "safe"), ("safe", "safe"), ("full", "full")])
def test_bgagent_never_raises_the_daemons_permission(level: str, expected: str):
    result = BackgroundAgent().delegate(PlainCommandContext(argument="run tests", level=level))
    assert isinstance(result, TurnCommandResult)
    assert f"--permission {expected}" in result.prompt
    assert "--permission ask" not in result.prompt


@pytest.mark.parametrize("level", ["deny", "unknown"])
def test_bgagent_without_shell_access_does_not_start_a_turn(level: str):
    result = BackgroundAgent().delegate(PlainCommandContext(argument="run tests", level=level))
    assert isinstance(result, TextCommandResult)
    assert "no task was sent" in result.notification


@pytest.mark.parametrize("argument", ["", "  \n\t"])
def test_bgagent_requires_a_task(argument: str):
    with pytest.raises(ValueError, match="Usage: /bgagent <prompt>"):
        BackgroundAgent().delegate(PlainCommandContext(argument=argument))


def test_bgagent_command_quotes_this_interpreter(monkeypatch: pytest.MonkeyPatch):
    import shlex

    monkeypatch.setattr("sys.executable", "/path with spaces/python")
    if __import__("os").name != "nt":
        assert shlex.split(BackgroundAgent.command()) == ["/path with spaces/python", "-m", "zettcode.daemon"]
