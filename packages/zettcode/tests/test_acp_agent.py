"""The editor-facing ACP lifecycle, without a live model or editor."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import cast

import pytest
from acp import Agent, RequestError
from acp.agent.router import build_agent_router
from acp.schema import (
    AgentMessageChunk,
    RequestPermissionRequest,
    RequestPermissionResponse,
    SessionNotification,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
)
from acp.utils import serialize_params
from zett_agent.messages import AssistantMessage
from zett_agent.stop import StopInfo, StopReason

from sdk_helpers import ScriptedModel, Stopped, asks_for, call, config_for, refusal, wire
from zettcode import acp_agent
from zettcode.sdk import Client as SDKClient
from zettcode.sdk.events import ApprovalRequested, TextDelta, ToolFinished, ToolStarted


def _isolated_env(tmp_path: Path) -> dict[str, str]:
    """Keep a subprocess away from the developer's configuration, plugins and session store."""
    return {
        **os.environ,
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "ZETTCODE_CONFIG": str(tmp_path / "config.toml"),
        "ZETTCODE_PLUGINS_DIR": str(tmp_path / "plugins"),
    }


class Approval(ApprovalRequested):
    def approve(self, *, remember=False):
        object.__setattr__(self, "decision", "allow")

    def deny(self):
        object.__setattr__(self, "decision", "reject")

    @property
    def answered(self):
        return hasattr(self, "decision")


class Run:
    def __init__(self, events):
        self.events = events
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True

    async def __aiter__(self):
        for event in self.events:
            yield event


class Session:
    def __init__(self, session_id):
        self.id = session_id
        self.runs = []
        self.approval = Approval(self.id, "shell", "printf hello")

    def prompt(self, text, *, defer_answers):
        assert defer_answers
        self.runs.append(
            run := Run(
                [
                    ToolStarted(self.id, "shell", "bash", {"command": self.approval.command}),
                    self.approval,
                    ToolFinished(self.id, "shell", "bash", "done", True),
                    TextDelta(self.id, text),
                ]
            )
        )
        return run


class Client:
    def __init__(self, workspace, *, ask_user_enabled):
        assert not ask_user_enabled
        self.workspace = workspace
        self.sessions = self
        self.count = 0
        self.closed = False

    def new(self):
        self.count += 1
        return Session(str(self.count))

    async def aclose(self):
        self.closed = True


class Editor:
    def __init__(self, option_id):
        self.option_id = option_id
        self.approval_started = asyncio.Event()
        self.updates = []

    async def session_update(self, session_id, update):
        self.updates.append((session_id, update))

    async def request_permission(self, session_id, tool_call, options):
        assert self.updates[-1][1].tool_call_id == tool_call.tool_call_id
        wire = serialize_params(RequestPermissionRequest(session_id=session_id, tool_call=tool_call, options=options))
        assert wire == {
            "sessionId": session_id,
            "toolCall": {"toolCallId": tool_call.tool_call_id, "title": tool_call.title, "kind": "execute"},
            "options": [
                {"optionId": "allow", "name": "Allow once", "kind": "allow_once"},
                {"optionId": "reject", "name": "Reject", "kind": "reject_once"},
            ],
        }
        self.approval_started.set()
        if self.option_id is None:
            await asyncio.Future()
        if self.option_id == "malformed":
            raise ValueError("outcome must be an object")
        outcome = (
            {"outcome": "cancelled"}
            if self.option_id == "cancelled"
            else {"outcome": "selected", "optionId": self.option_id}
        )
        return RequestPermissionResponse.model_validate({"outcome": outcome})


@pytest.fixture
def agent(monkeypatch):
    monkeypatch.setattr(acp_agent, "Client", Client)
    return acp_agent.ZettCodeAgent()


@pytest.mark.asyncio
async def test_workspace_binding(agent, tmp_path):
    with pytest.raises(RequestError, match="Initialize"):
        await agent.new_session(str(tmp_path))
    initialize = await agent.initialize(1)
    assert initialize.protocol_version == 1
    assert not initialize.agent_capabilities.load_session
    with pytest.raises(RequestError, match="absolute directory"):
        await agent.new_session(".")
    with pytest.raises(RequestError, match="MCP servers"):
        await agent.new_session(str(tmp_path), mcp_servers=[object()])
    with pytest.raises(RequestError, match="additional directories"):
        await agent.new_session(str(tmp_path), additional_directories=["/tmp"])
    with pytest.raises(RequestError, match="system prompt"):
        await agent.new_session(str(tmp_path), system_prompt="be brief")
    first = await agent.new_session(str(tmp_path))
    second = await agent.new_session(str(tmp_path / "."))
    assert first.session_id != second.session_id
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(RequestError, match="one workspace"):
        await agent.new_session(str(other))
    await agent.aclose()
    assert agent._client.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("option", "decision"), [("allow", "allow"), ("reject", "reject"), ("unknown", "reject"), ("cancelled", "reject")]
)
async def test_stream_and_approval(agent, tmp_path, option, decision):
    editor = Editor(option)
    agent.on_connect(editor)
    await agent.initialize(1)
    session_id = (await agent.new_session(str(tmp_path))).session_id
    assert (await agent.prompt(session_id, [TextContentBlock(text="hello")])).stop_reason == "end_turn"
    assert agent._sessions[session_id].approval.decision == decision
    assert [type(update) for _, update in editor.updates] == [ToolCallStart, ToolCallProgress, AgentMessageChunk]
    assert editor.updates[-1][1].content.text == "hello"
    payloads = [serialize_params(SessionNotification(session_id=sid, update=update)) for sid, update in editor.updates]
    assert payloads[0]["update"] == {
        "sessionUpdate": "tool_call",
        "toolCallId": "shell",
        "title": "bash",
        "status": "in_progress",
        "rawInput": {"command": "printf hello"},
    }
    assert payloads[1]["update"] == {
        "sessionUpdate": "tool_call_update",
        "toolCallId": "shell",
        "status": "completed",
        "content": [{"type": "content", "content": {"type": "text", "text": "done"}}],
    }
    await agent.aclose()


@pytest.mark.asyncio
async def test_router_passes_session_options_and_prompt_blocks(agent, tmp_path):
    router = build_agent_router(cast(Agent, agent))
    editor = Editor("allow")
    agent.on_connect(editor)
    await router("initialize", {"protocolVersion": 1}, False)
    params = {"cwd": str(tmp_path), "mcpServers": [{"name": "example", "command": "example", "args": [], "env": []}]}
    with pytest.raises(RequestError, match="MCP servers"):
        await router("session/new", params, False)
    session = await router("session/new", {"cwd": str(tmp_path), "mcpServers": []}, False)
    blocks = [{"type": "text", "text": "Look at"}, {"type": "resource_link", "uri": "file:///x/y.py", "name": "y.py"}]
    await router("session/prompt", {"sessionId": session.session_id, "prompt": blocks}, False)
    assert editor.updates[-1][1].content.text == "Look at\n\nResource: y.py (file:///x/y.py)"
    await agent.aclose()


@pytest.mark.asyncio
async def test_cancel_during_approval_releases_turn(agent, tmp_path):
    editor = Editor(None)
    agent.on_connect(editor)
    await agent.initialize(1)
    session_id = (await agent.new_session(str(tmp_path))).session_id
    other_id = (await agent.new_session(str(tmp_path))).session_id
    prompt = [TextContentBlock(text="hello")]
    task = asyncio.create_task(agent.prompt(session_id, prompt))
    await asyncio.wait_for(editor.approval_started.wait(), 2)
    with pytest.raises(RequestError, match="already running"):
        await agent.prompt(other_id, prompt)
    router = build_agent_router(cast(Agent, agent))
    await router("session/cancel", {"sessionId": other_id}, True)
    assert not task.done()
    await router("session/cancel", {"sessionId": session_id}, True)
    await router("session/cancel", {"sessionId": session_id}, True)
    assert (await asyncio.wait_for(task, 2)).stop_reason == "cancelled"
    session = agent._sessions[session_id]
    assert session.approval.decision == "reject"
    assert session.runs[0].closed
    assert editor.updates[-1][1].status == "failed"
    editor.option_id = "allow"
    assert (await agent.prompt(other_id, prompt)).stop_reason == "end_turn"
    await agent.aclose()


@pytest.mark.asyncio
async def test_prompt_written_right_after_cancel_runs(agent, tmp_path):
    editor = Editor(None)
    agent.on_connect(editor)
    await agent.initialize(1)
    session_id = (await agent.new_session(str(tmp_path))).session_id
    other_id = (await agent.new_session(str(tmp_path))).session_id
    prompt = [TextContentBlock(text="hello")]
    cancelled = asyncio.create_task(agent.prompt(session_id, prompt))
    await asyncio.wait_for(editor.approval_started.wait(), 2)
    await agent.cancel(session_id)
    # No await between the cancel and the next request: the editor sent them in one batch, as it does on "stop, send".
    editor.option_id = "allow"
    assert (await agent.prompt(other_id, prompt)).stop_reason == "end_turn"
    assert (await asyncio.wait_for(cancelled, 2)).stop_reason == "cancelled"
    await agent.aclose()


@pytest.mark.asyncio
async def test_malformed_permission_answer_denies_and_keeps_the_turn(agent, tmp_path):
    editor = Editor("malformed")
    agent.on_connect(editor)
    await agent.initialize(1)
    session_id = (await agent.new_session(str(tmp_path))).session_id
    prompt = [TextContentBlock(text="hello")]
    assert (await agent.prompt(session_id, prompt)).stop_reason == "end_turn"
    assert agent._sessions[session_id].approval.decision == "reject"
    editor.option_id = "allow"
    assert (await agent.prompt(session_id, prompt)).stop_reason == "end_turn"
    assert agent._sessions[session_id].approval.decision == "allow"
    await agent.aclose()


@pytest.mark.asyncio
async def test_stop_reasons_follow_the_model(monkeypatch, tmp_path):
    config = config_for(tmp_path, plugins_file=tmp_path / "plugins.json", harness_dir=tmp_path / "harness")
    wire(
        monkeypatch,
        ScriptedModel(
            refusal(),
            Stopped(AssistantMessage(content="cut off"), StopInfo(StopReason.MAX_OUTPUT, message="output limit")),
        ),
    )
    monkeypatch.setattr(
        acp_agent, "Client", lambda workspace, **settings: SDKClient(workspace, config=config, **settings)
    )
    agent = acp_agent.ZettCodeAgent()
    agent.on_connect(Editor("reject"))
    await agent.initialize(1)
    try:
        session_id = (await agent.new_session(str(config.workspace))).session_id
        assert (await agent.prompt(session_id, [TextContentBlock(text="Say something")])).stop_reason == "refusal"
        assert (await agent.prompt(session_id, [TextContentBlock(text="Keep going")])).stop_reason == "max_tokens"
    finally:
        await agent.aclose()


@pytest.mark.asyncio
async def test_real_sdk_edits_and_keeps_context_across_threads(monkeypatch, tmp_path):
    config = config_for(tmp_path, plugins_file=tmp_path / "plugins.json", harness_dir=tmp_path / "harness")
    model = wire(
        monkeypatch,
        ScriptedModel(
            asks_for(call("write_file", {"file_path": "hello.txt", "content": "hello"})), "done", "other", "back"
        ),
    )
    monkeypatch.setattr(
        acp_agent, "Client", lambda workspace, **settings: SDKClient(workspace, config=config, **settings)
    )
    agent = acp_agent.ZettCodeAgent()
    editor = Editor("reject")
    agent.on_connect(editor)
    await agent.initialize(1)
    try:
        first = (await agent.new_session(str(config.workspace))).session_id
        second = (await agent.new_session(str(config.workspace))).session_id
        await agent.prompt(first, [TextContentBlock(text="Write a greeting")])
        assert (config.workspace / "hello.txt").read_text() == "hello"
        await agent.prompt(second, [TextContentBlock(text="Unrelated request")])
        await agent.prompt(first, [TextContentBlock(text="Continue")])
        assert any(message.content == "Write a greeting" for message in model.requests[-1].messages)
        assert not any(message.content == "Unrelated request" for message in model.requests[-1].messages)
    finally:
        await agent.aclose()


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX shell command")
@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_real_sdk_does_not_execute_declined_command(monkeypatch, tmp_path, cancel):
    config = config_for(tmp_path, plugins_file=tmp_path / "plugins.json", harness_dir=tmp_path / "harness")
    wire(monkeypatch, ScriptedModel(asks_for(call("bash", {"command": "touch forbidden.txt"})), "done"))
    monkeypatch.setattr(
        acp_agent,
        "Client",
        lambda workspace, **settings: SDKClient(workspace, config=config, permission="ask", **settings),
    )
    agent = acp_agent.ZettCodeAgent()
    editor = Editor(None if cancel else "reject")
    agent.on_connect(editor)
    await agent.initialize(1)
    try:
        session_id = (await agent.new_session(str(config.workspace))).session_id
        task = asyncio.create_task(agent.prompt(session_id, [TextContentBlock(text="Make a file")]))
        await asyncio.wait_for(editor.approval_started.wait(), 5)
        if cancel:
            await agent.cancel(session_id)
        assert (await asyncio.wait_for(task, 5)).stop_reason == ("cancelled" if cancel else "end_turn")
        assert not (config.workspace / "forbidden.txt").exists()
        editor.option_id = "reject"
        assert (await agent.prompt(session_id, [TextContentBlock(text="Continue")])).stop_reason == "end_turn"
    finally:
        await agent.aclose()


@pytest.mark.asyncio
async def test_cli_uses_json_lines_on_stdout(tmp_path: Path):
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "zettcode",
        "acp",
        cwd=tmp_path,
        env=_isolated_env(tmp_path),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert process.stdin and process.stdout and process.stderr
    try:
        request = {"jsonrpc": "2.0", "id": 42, "method": "initialize", "params": {"protocolVersion": 1}}
        process.stdin.write(json.dumps(request).encode() + b"\n")
        await process.stdin.drain()
        line = await asyncio.wait_for(process.stdout.readline(), 10)
        assert line, (await asyncio.wait_for(process.stderr.read(), 2)).decode()
        response = json.loads(line)
        assert response["id"] == 42
        assert response["result"]["protocolVersion"] == 1
        assert response["result"]["agentInfo"]["name"] == "zettcode"
        process.stdin.close()
        assert await asyncio.wait_for(process.wait(), 10) == 0
        assert not await process.stdout.read()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX stdio transport is what rejects a regular file")
@pytest.mark.asyncio
async def test_cli_refuses_stdio_that_is_not_a_pipe(tmp_path: Path):
    transcript = tmp_path / "in.jsonl"
    transcript.write_text("")
    with transcript.open("rb") as stdin:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "zettcode",
            "acp",
            cwd=tmp_path,
            env=_isolated_env(tmp_path),
            stdin=stdin,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stderr
        try:
            assert await asyncio.wait_for(process.wait(), 10) == 2
            assert b"stdin and stdout pipes" in await asyncio.wait_for(process.stderr.read(), 5)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
