"""The CLI command shape and the two gateway plugins."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from zettcode.broker.models import Incoming
from zettcode.broker.protocol import PeerInfo
from zettcode.code_agents import (
    CLAUDE,
    CODEX,
    ClaudeCodeAgent,
    CliAgent,
    CodexAgent,
    Command,
    ConfigError,
    _events,
    _timeout,
)
from zettcode.code_agents.config import DEFAULT_PERMISSION, resolve


class _Done:
    """A finished child process, as ``asyncio.create_subprocess_exec`` hands one back."""

    returncode = 0

    def __init__(self, stdout: str) -> None:
        self._stdout = stdout

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout.encode(), b""

    async def wait(self) -> int:
        return 0


@pytest.fixture
def cli(monkeypatch) -> Callable[[Callable[[list[str], Path], str]], None]:
    """Replace starting a program with a function from ``(argv, cwd)`` to what the program prints.

    The plugin's own work is building the command line, choosing the folder, and keeping the session the CLI names. None of
    that needs a real program, and a script cannot stand in for one on every platform (Windows will not run a file that is
    not an executable), so the tests that are about those things use this; one test below runs a real child on POSIX.
    """

    def install(program: Callable[[list[str], Path], str]) -> None:
        async def start(*argv: str, cwd: str, **_: Any) -> _Done:
            return _Done(program(list(argv), Path(cwd)))

        monkeypatch.setattr(asyncio, "create_subprocess_exec", start)

    return install


def test_a_command_uses_the_resume_form_when_a_session_is_known(tmp_path):
    command = Command(
        "claude",
        "-p {prompt} --session-id {session}",
        "-p {prompt} --resume {session}",
    )

    assert command.argv("hello", "new-id", tmp_path, resume=False) == [
        "claude",
        "-p",
        "hello",
        "--session-id",
        "new-id",
    ]
    assert command.argv("hello", "abc", tmp_path) == ["claude", "-p", "hello", "--resume", "abc"]


def test_the_json_answer_and_session_id_are_read():
    stdout = "\n".join(
        json.dumps(event)
        for event in (
            {"session_id": "s-1", "result": ""},
            {"type": "item.completed", "item": {"text": "done"}},
        )
    )

    assert _events(stdout) == ("done", "s-1")


def test_both_plugins_carry_a_name_and_a_logo():
    assert CodexAgent.name == "codex" and CodexAgent.avatar.startswith("data:image/svg+xml;base64,")
    assert ClaudeCodeAgent.name == "claude" and ClaudeCodeAgent.avatar.startswith("data:image/svg+xml;base64,")


def test_a_bad_timeout_is_refused_before_a_command_starts(monkeypatch):
    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_TIMEOUT", "nine")
    with pytest.raises(RuntimeError, match="number of seconds"):
        _timeout()

    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_TIMEOUT", "0")
    with pytest.raises(RuntimeError, match="positive"):
        _timeout()

    monkeypatch.delenv("ZETTCODE_CODE_AGENTS_TIMEOUT")
    assert _timeout() > 0


@pytest.mark.skipif(
    os.name == "nt", reason="the stand-in is a script with a shebang, which Windows will not run directly"
)
async def test_a_real_child_process_turn_saves_the_session_and_returns_its_text(tmp_path, monkeypatch):
    script = tmp_path / "fake"
    script.write_text(
        "#!/usr/bin/env python3\nimport json, sys\nprint(json.dumps({'session_id': 's-1', 'result': sys.argv[1]}))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_DIR", str(tmp_path / "state"))

    agent = CliAgent("agent-1", "Fake", Command(str(script), "{prompt}", "resume {session} {prompt}"))

    assert await agent._run("hello") == "hello"
    assert json.loads((tmp_path / "state" / "agent-1.json").read_text()) == {"session": "s-1"}


async def test_a_cli_turn_saves_the_session_and_returns_its_text(tmp_path, monkeypatch, cli):
    cli(lambda argv, cwd: json.dumps({"session_id": "s-1", "result": argv[1]}))
    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_DIR", str(tmp_path / "state"))

    agent = CliAgent("agent-1", "Fake", Command("fake", "{prompt}", "resume {session} {prompt}"))

    assert await agent._run("hello") == "hello"
    assert json.loads((tmp_path / "state" / "agent-1.json").read_text()) == {"session": "s-1"}


# -- the plugin's own settings ---------------------------------------------------------------------------------------


@pytest.fixture
def settings_file(tmp_path, monkeypatch):
    """Point the plugin at a settings file and a state folder of its own, and return a function that writes the file."""
    path = tmp_path / "config.json"
    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_CONFIG", str(path))
    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_CWD", str(tmp_path))
    for name in ("BIN", "ARGS", "RESUME_ARGS"):
        monkeypatch.delenv(f"ZETTCODE_CODEX_{name}", raising=False)
        monkeypatch.delenv(f"ZETTCODE_CLAUDE_{name}", raising=False)
    monkeypatch.delenv("ZETTCODE_CODE_AGENTS_TIMEOUT", raising=False)

    def write(content) -> None:
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")

    return write


def test_with_no_settings_an_agent_runs_in_the_gateways_folder_and_is_fully_trusted(tmp_path, settings_file):
    settings = resolve(CODEX)

    assert DEFAULT_PERMISSION == "full" and settings.permission == "full"
    assert settings.cwd == tmp_path.resolve()
    assert settings.timeout == 900.0
    assert (settings.binary, settings.args) == ("codex", CODEX.args)


def test_a_tools_own_section_beats_the_top_level_which_beats_the_environment(tmp_path, settings_file, monkeypatch):
    (tmp_path / "top").mkdir()
    (tmp_path / "api").mkdir()
    monkeypatch.setenv("ZETTCODE_CLAUDE_BIN", "from-the-environment")
    settings_file(
        {
            "cwd": str(tmp_path / "top"),
            "permission": "read",
            "timeout": 30,
            "codex": {"cwd": str(tmp_path / "api"), "permission": "workspace", "bin": "/opt/codex"},
        }
    )

    codex, claude = resolve(CODEX), resolve(CLAUDE)

    assert (codex.cwd, codex.permission, codex.timeout, codex.binary) == (
        (tmp_path / "api").resolve(),
        "workspace",
        30.0,
        "/opt/codex",
    )
    # Claude has no section: it takes the shared values, and its own command from the environment.
    assert (claude.cwd, claude.permission, claude.timeout) == ((tmp_path / "top").resolve(), "read", 30.0)
    assert claude.binary == "from-the-environment"


@pytest.mark.parametrize(
    ("content", "needle"),
    [
        ("{not json", "is not valid JSON"),
        ("[1, 2]", "must hold one JSON object"),
        ({"permission": "root"}, '"permission"'),
        ({"permission": 3}, '"permission" in'),
        ({"cwd": "/no/such/folder/anywhere"}, "does not exist"),
        ({"cwd": ""}, '"cwd" in'),
        ({"timeout": 0}, '"timeout"'),
        ({"timeout": True}, '"timeout"'),
        ({"timeout": "soon"}, '"timeout"'),
        ({"codex": "yes"}, '"codex" in'),
        ({"codex": {"bin": ""}}, '"bin" in'),
        # {permission} is several arguments, so it cannot be part of one (--sandbox={permission} cannot work).
        ({"codex": {"args": "exec --sandbox={permission} {prompt}"}}, "word of its own"),
        ({"codex": {"resume_args": "exec resume {session} x{permission} {prompt}"}}, '"resume_args"'),
        ({"codex": {"args": "exec {prmpt}"}}, r"names \{prmpt\}"),
        ({"codex": {"args": "exec 'unclosed {prompt}"}}, "not a command line"),
        ({"codex": {"args": "exec {"}}, "cannot be filled in"),
    ],
)
def test_a_setting_that_cannot_be_used_is_refused_with_the_file_and_the_key(settings_file, content, needle):
    settings_file(content)

    with pytest.raises(ConfigError, match=needle) as caught:
        resolve(CODEX)

    assert "config.json" in str(caught.value)


def test_a_missing_or_empty_settings_file_is_no_settings(settings_file, tmp_path):
    assert resolve(CODEX).permission == "full"
    settings_file("  \n")
    assert resolve(CODEX).permission == "full"


# -- what each trust level asks of each CLI ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "permission", "resumed", "expected"),
    [
        (CODEX, "full", False, ["--dangerously-bypass-approvals-and-sandbox"]),
        (CODEX, "workspace", False, ["--sandbox", "workspace-write"]),
        (CODEX, "read", False, ["--sandbox", "read-only"]),
        # `codex exec resume` has no --sandbox: the same choice goes in as a configuration override.
        (CODEX, "full", True, ["--dangerously-bypass-approvals-and-sandbox"]),
        (CODEX, "workspace", True, ["-c", 'sandbox_mode="workspace-write"']),
        (CODEX, "read", True, ["-c", 'sandbox_mode="read-only"']),
        (CLAUDE, "full", False, ["--permission-mode", "bypassPermissions"]),
        (CLAUDE, "workspace", True, ["--permission-mode", "acceptEdits"]),
        (CLAUDE, "read", False, ["--permission-mode", "plan"]),
    ],
)
async def test_each_trust_level_becomes_the_arguments_of_its_cli(
    tmp_path, settings_file, monkeypatch, cli, tool, permission, resumed, expected
):
    cli(lambda argv, cwd: json.dumps({"session_id": "s-1", "result": json.dumps(argv[1:])}))
    settings_file({"permission": permission, tool.name: {"bin": "fake", "args": tool.args}})
    if resumed:
        (tmp_path / "state").mkdir()
        (tmp_path / "state" / "a.json").write_text(json.dumps({"session": "s-0"}), encoding="utf-8")

    argv = json.loads(await CliAgent("a", "A", tool)._run("do it"))

    # The flags are inside the command, before the prompt (Codex) or before -p (Claude), never glued to it.
    for flag in expected:
        assert flag in argv
    assert argv.index(expected[0]) < argv.index("do it")
    assert ("resume" in argv) is (resumed and tool is CODEX)


async def test_an_edit_of_the_settings_applies_to_the_next_message_with_no_restart(tmp_path, settings_file, cli):
    cli(lambda argv, cwd: json.dumps({"session_id": "s-1", "result": json.dumps({"argv": argv[1:], "cwd": str(cwd)})}))
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    agent = CliAgent("agent-1", "Codex", dataclasses.replace(CODEX, binary="fake"))

    settings_file({"cwd": str(first), "permission": "read", "codex": {"args": CODEX.args}})
    one = json.loads(await agent._run("hello"))
    settings_file({"cwd": str(second), "permission": "workspace", "codex": {"args": CODEX.args}})
    two = json.loads(await agent._run("again"))

    assert one["cwd"] == str(first.resolve()) and "read-only" in one["argv"]
    # The same running agent, the next message: the new folder, and the new level in the form a resumed turn takes.
    assert two["cwd"] == str(second.resolve()) and 'sandbox_mode="workspace-write"' in two["argv"]
    assert "resume" in two["argv"]


async def test_a_broken_settings_file_fails_the_turn_with_a_sentence_and_the_agent_goes_on(
    tmp_path, settings_file, cli
):
    agent = CliAgent("agent-1", "Codex", CODEX)
    settings_file("{oops")

    with pytest.raises(ConfigError, match="not valid JSON"):
        await agent._run("hello")

    # Mended, the very next turn runs; nothing about the agent had to be rebuilt.
    cli(lambda argv, cwd: '{"result": "ok"}')
    settings_file({"codex": {"bin": "fake", "args": CODEX.args}})
    assert await agent._run("hello") == "ok"


@pytest.mark.parametrize("tool", [CODEX, CLAUDE, None])
@pytest.mark.parametrize("group", ["", "review"])
async def test_legacy_turn_delivers_its_final_answer_once(tmp_path, monkeypatch, settings_file, cli, tool, group):
    source = tool or Command("fake", "{prompt}", "resume {session} {prompt}")
    if tool:
        settings_file({tool.name: {"bin": "fake", "args": tool.args}})

    def program(argv, cwd):
        assert "hello" in argv
        assert cwd == tmp_path.resolve()
        # Change settings once the CLI starts: this turn must still use legacy delivery.
        settings_file({})
        return '{"result":"legacy answer"}'

    cli(program)
    agent = CliAgent("a", "Legacy", source)
    reply, send_group = AsyncMock(), AsyncMock()
    monkeypatch.setattr(agent, "reply", reply)
    monkeypatch.setattr(agent, "send_group", send_group)
    message = Incoming(
        PeerInfo("p", "peer", "Peer", "", "idle", "external", False), "hello", 1, "external", group=group
    )
    await agent._turn(message)
    if group:
        send_group.assert_awaited_once_with(group, "legacy answer", hops=message.hops)
        reply.assert_not_awaited()
    else:
        reply.assert_awaited_once_with(message, "legacy answer")
        send_group.assert_not_awaited()


def test_a_command_template_without_the_permission_word_is_run_exactly_as_written(tmp_path):
    own = Command("codex", "exec {prompt}", "exec resume {session} {prompt}")

    assert own.argv("hi", "", tmp_path, permission=("--sandbox", "read-only")) == ["codex", "exec", "hi"]
    shaped = Command("codex", "exec {permission} {prompt}", "x")
    assert shaped.argv("hi", "", tmp_path, permission=("--a", "b")) == ["codex", "exec", "--a", "b", "hi"]
    assert shaped.argv("hi", "", tmp_path) == ["codex", "exec", "hi"], "no flags: the word leaves nothing behind"


def test_a_cli_agent_says_it_takes_a_readers_text_as_its_own_prompt():
    """A chat's text goes to the CLI untouched, with no request to answer by tool that a headless CLI cannot meet."""
    from zettcode.code_agents import CLAUDE, CliAgent

    assert CliAgent("claudecode", "Claude Code", CLAUDE).direct is True


async def test_a_picture_sent_to_a_cli_agent_is_refused_in_words_and_no_turn_starts():
    """A headless CLI has nowhere to put a picture: it must not look as though it was seen."""
    from zettcode.broker.models import Incoming
    from zettcode.broker.protocol import PeerInfo
    from zettcode.code_agents import CLAUDE, CliAgent

    agent = CliAgent("claudecode", "Claude Code", CLAUDE)
    sender = PeerInfo("web-1", "web-gateway", "Web", "", "idle", "external", False)
    started: list[object] = []
    agent._turn = lambda message: started.append(message)  # type: ignore[method-assign]

    receipt = agent._start_turn(Incoming(sender, "look", 1, "external", True, images=(object(),)))  # type: ignore[arg-type]

    assert receipt.accepted is False and "cannot take pictures" in receipt.reason
    assert not started and not agent._turns


def test_a_missing_program_is_reported_before_an_agent_is_made_and_a_present_one_is_not(monkeypatch, tmp_path):
    from zettcode.code_agents import CLAUDE, ClaudeCodeAgent
    from zettcode.code_agents.config import problem

    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_DIR", str(tmp_path))
    monkeypatch.setenv("ZETTCODE_CLAUDE_BIN", str(tmp_path / "no-such-claude"))
    reason = ClaudeCodeAgent().probe()
    assert "no-such-claude" in reason and "PATH" in reason and "ZETTCODE_CLAUDE_BIN" in reason

    # Windows finds a program by its extension, so a file with none is not there.
    present = tmp_path / ("claude.exe" if os.name == "nt" else "claude")
    present.write_text("#!/bin/sh\n")
    present.chmod(0o755)
    monkeypatch.setenv("ZETTCODE_CLAUDE_BIN", str(present))
    assert problem(CLAUDE) == ""


def test_a_settings_file_that_cannot_be_used_is_the_reason(monkeypatch, tmp_path):
    from zettcode.code_agents import CODEX
    from zettcode.code_agents.config import problem

    broken = tmp_path / "config.json"
    broken.write_text("{not json")
    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_CONFIG", str(broken))
    assert "config.json" in problem(CODEX)
