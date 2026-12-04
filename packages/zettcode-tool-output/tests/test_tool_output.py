"""Shell capture is scoped to the session before the command starts."""

from __future__ import annotations

import asyncio
import shlex
import subprocess
import sys
from importlib.metadata import entry_points
from pathlib import Path
from types import SimpleNamespace

import pytest
from zett_agent.agent import AgentRunConfig
from zett_agent.client import create_agent
from zett_agent.messages import AssistantMessage, ToolCall, ToolMessage
from zett_agent.model import ModelEvent, ModelResponse, RetryOptions

from plugin_helpers import runtime_state
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine.extensions.files import CodingBundle
from zettcode.engine.plugins import AgentBuild, load_plugins
from zettcode.engine.plugins.loader import PLUGIN_ENTRY_POINT_GROUP
from zettcode.engine.storage import SessionStore
from zettcode.tool_output import ToolOutput
from zettcode.tool_output.extension import ToolOutputExtension
from zettcode.tools.shell import CommandFailed, shell_tool

posix = pytest.mark.skipif(sys.platform == "win32", reason="drives the bash tool with POSIX shell commands")
BIG = "yes line | head -n 20000"
LEGACY_ROOT = ".zett-tool-output"


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return project


@pytest.fixture
def store(tmp_path: Path, workspace: Path) -> SessionStore:
    return SessionStore(tmp_path / "store with spaces", workspace)


async def _run(extension, session_id, command):
    context = SimpleNamespace(config=SimpleNamespace(session_id=session_id))
    call = ToolCall(id="c1", name="bash", arguments={})
    return await extension.on_tool_call(context, call, lambda: shell_tool().handler(command=command))


@posix
@pytest.mark.parametrize("suffix", ["", "; exit 3"])
async def test_capture_starts_in_the_session_and_names_the_streams_even_on_failure(workspace, store, suffix):
    keep = store.session_dir("s1") / "tool-output"
    # The subprocess sees the capture files while running, not only after the result is returned.
    command = f"test ! -e {LEGACY_ROOT} && ls {shlex.quote(str(keep))}/shell-*/stdout.txt >/dev/null || exit 42; {BIG}{suffix}"
    if suffix:
        with pytest.raises(CommandFailed, match="exited with code 3") as error:
            await _run(ToolOutputExtension(store), "s1", command)
        result = str(error.value)
    else:
        result = await _run(ToolOutputExtension(store), "s1", command)

    (stderr, stdout) = sorted(keep.glob("shell-*/*"))
    assert stdout.read_text() == "line\n" * 20_000
    assert stderr.read_bytes() == b""
    assert stdout.as_posix() in result and stderr.as_posix() in result
    assert not list(workspace.iterdir())


@posix
async def test_short_output_leaves_no_capture_in_the_session(workspace, store):
    result = await _run(ToolOutputExtension(store), "s1", "echo hi")

    assert result == "hi\n"
    assert not list((store.session_dir("s1") / "tool-output").glob("shell-*"))
    assert not list(workspace.iterdir())


@posix
async def test_parallel_calls_capture_only_in_their_own_sessions(workspace, store):
    extension = ToolOutputExtension(store)
    first, second = await asyncio.gather(_run(extension, "s1", BIG), _run(extension, "s2", BIG))
    for session_id, own, other in [("s1", first, second), ("s2", second, first)]:
        (stdout,) = (store.session_dir(session_id) / "tool-output").glob("*/stdout.txt")
        assert stdout.as_posix() in own and stdout.as_posix() not in other
    assert not list(workspace.iterdir())


@posix
@pytest.mark.parametrize("session_id", [None, "../../escape", "blocked"])
async def test_missing_invalid_or_unwritable_session_uses_temp_storage(
    workspace, store, tmp_path, monkeypatch, session_id
):
    temp = tmp_path / "tmp"
    temp.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temp))
    blocked = store.session_dir("blocked") / "tool-output"
    blocked.parent.mkdir(parents=True)
    blocked.touch()

    result = await _run(ToolOutputExtension(store), session_id, BIG)

    (stdout,) = temp.glob("zett-shell-*/stdout.txt")
    assert stdout.as_posix() in result
    assert not list(workspace.iterdir())


class _CallsBashOnce:
    retry = RetryOptions(max_retries=0)

    def __init__(self) -> None:
        self.calls = 0
        self.told: str | None = None

    async def stream(self, request):
        self.calls += 1
        if self.calls == 1:
            call = ToolCall(id="c1", name="bash", arguments={"command": BIG, "timeout_seconds": 30})
            message = AssistantMessage(content="", tool_calls=[call])
        else:
            self.told = next(m for m in reversed(request.messages) if isinstance(m, ToolMessage)).content
            message = AssistantMessage(content="done")
        yield ModelEvent.completed(ModelResponse(message))


@posix
async def test_model_and_history_get_the_session_path(workspace, store):
    model = _CallsBashOnce()
    client = await create_agent(
        model,
        config=AgentRunConfig(session_id="s1"),
        system_prompt="x",
        extensions=[CodingBundle(), ToolOutputExtension(store), store],
    )

    async for _ in client.stream("run it", config=AgentRunConfig(session_id="s1"), model=model):
        pass

    (stdout,) = (store.session_dir("s1") / "tool-output").glob("*/stdout.txt")
    assert model.told is not None and stdout.as_posix() in model.told
    stored = [line.message[0] for line in store.read("s1").messages if isinstance(line.message[0], ToolMessage)]
    assert len(stored) == 1 and stored[0].content == model.told
    assert not list(workspace.iterdir())


def test_plugin_registers_the_extension_over_the_session_store(tmp_path):
    config = ZettCodeConfig(
        workspace=tmp_path,
        models=(ModelConfig(model="m", token="t"),),
        store=tmp_path / "sessions",
        mcp_config=tmp_path / "absent-mcp.json",
    )
    entry = next(point for point in entry_points(group=PLUGIN_ENTRY_POINT_GROUP) if point.name == ToolOutput.name)
    plugins = load_plugins(config, builtins=(), entry_points=[entry], shared=runtime_state(config))

    assert plugins.failures == ()
    assert [extension.name for extension in plugins.agent_extensions(AgentBuild(model=object()))] == [
        "ToolOutputExtension"
    ]


def test_the_extension_is_loaded_without_the_schema_library():
    code = (
        "import sys; import zettcode.tool_output.extension, zettcode.engine.permission; "
        "print(any(name.startswith('zettcode.tools.') and name != 'zettcode.tools.boundary' "
        "for name in sys.modules))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "False"
