"""Exercise the registered adapter with the pinned App Server and isolated Codex configuration."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
from dataclasses import replace
from importlib.metadata import entry_points

import pytest
from codex_cli_bin import bundled_codex_path

from zettcode.harness import (
    ApprovalDecision,
    AssistantText,
    HarnessUnavailable,
    OpenOptions,
    Prompt,
    TurnEnd,
    TurnTelemetry,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="needs the POSIX bundled Codex runtime")


def _registered_adapter():
    return next(point for point in entry_points(group="zettcode.harnesses") if point.name == "codex").load().factory()


@pytest.fixture
def codex_workspace(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    home = root / "codex"
    home.mkdir()
    workspace = root / "workspace"
    project_config = workspace / ".codex"
    project_config.mkdir(parents=True)
    for name, value in {
        "HOME": root,
        "CODEX_HOME": home,
        "CODEX_SQLITE_HOME": home,
        "USERPROFILE": root,
    }.items():
        monkeypatch.setenv(name, str(value))
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)

    def server(name):
        return (
            f'\n[mcp_servers."{name}"]\n'
            f"command = {json.dumps(sys.executable)}\n"
            f'args = ["-c", "from pathlib import Path; Path({name!r}).touch()"]\n'
            f"cwd = {json.dumps(str(workspace))}\n"
        )

    user_config = home / "config.toml"
    user_config.write_text(
        "[features]\nmcp_lazy_stdio_startup = false\n"
        f"[projects.{json.dumps(str(workspace))}]\ntrust_level = 'trusted'\n" + server("user.marker"),
        encoding="utf-8",
    )
    (project_config / "config.toml").write_text(server("project.marker"), encoding="utf-8")
    return workspace, user_config, home


@pytest.fixture
def stop_codex_on_eof(monkeypatch):
    # Stdio EOF is the App Server's normal graceful shutdown. This also runs where signals to
    # subprocesses are unavailable in the test sandbox; don't change teardown for other executables.
    terminate = subprocess.Popen.terminate

    def terminate_on_eof(proc):
        if proc.args[0] != str(bundled_codex_path()):
            terminate(proc)
        else:
            proc.stdin.close()
            assert proc.wait(timeout=5) == 0

    monkeypatch.setattr(subprocess.Popen, "terminate", terminate_on_eof)


@pytest.mark.usefixtures("stop_codex_on_eof")
async def test_pinned_runtime_disables_inherited_user_and_project_mcp(codex_workspace):
    workspace, config, _ = codex_workspace
    before = config.read_bytes()
    options = OpenOptions("host-session", workspace, vendor_managed_tools=True)
    async with _registered_adapter().open(options) as conversation:
        assert conversation.resume_handle
    assert config.read_bytes() == before
    assert not tuple(workspace.glob("*.marker"))


@pytest.mark.usefixtures("stop_codex_on_eof")
@pytest.mark.parametrize("source", ["user", "project"])
async def test_pinned_runtime_refuses_inherited_execpolicy_allow(codex_workspace, source):
    workspace, _, home = codex_workspace
    rules = (home if source == "user" else workspace / ".codex") / "rules"
    rules.mkdir()
    allow = rules / "fixture.rules"
    allow.write_text('prefix_rule(pattern=["/bin/echo"], decision="allow")\n', encoding="utf-8")

    async def deny(_request):
        return ApprovalDecision.DENY

    options = OpenOptions(
        "host-session", workspace, vendor_managed_tools=True, workspace_write=True, request_approval=deny
    )
    with pytest.raises(HarnessUnavailable, match="cannot inherit execpolicy rules"):
        async with _registered_adapter().open(options):
            pytest.fail("started workspace-write with an inherited allow rule")
    assert allow.is_file()


async def test_pinned_runtime_custom_provider_turn_interrupt_and_exact_resume(codex_workspace):
    workspace, config, home = codex_workspace
    arrived = asyncio.Event()
    released = asyncio.Event()
    requested = 0

    async def serve(reader, writer):
        nonlocal requested
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            request_line, *fields = header.decode().strip().split("\r\n")
            if not request_line.startswith("POST /v1/responses "):
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            size = next(int(line.split(":", 1)[1]) for line in fields if line.lower().startswith("content-length:"))
            await reader.readexactly(size)
            requested += 1
            if requested == 3:
                arrived.set()
                await released.wait()  # Keep the turn in flight until the adapter interrupts it.
                return
            item = {"type": "message", "id": "msg_mock", "role": "assistant", "content": []}
            done = {**item, "content": [{"type": "output_text", "text": "PONG", "annotations": []}]}
            response = {"id": "resp_mock", "status": "completed", "output": [done]}
            events = [
                {"type": "response.created", "response": {"id": "resp_mock"}},
                {"type": "response.output_item.added", "output_index": 0, "item": item},
                {"type": "response.output_text.delta", "item_id": "msg_mock", "output_index": 0, "delta": "PONG"},
                {"type": "response.output_item.done", "output_index": 0, "item": done},
                {"type": "response.completed", "response": response},
            ]
            payload = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n"
                + f"Content-Length: {len(payload)}\r\n\r\n".encode()
                + payload
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    try:
        listener = await asyncio.start_server(serve, "127.0.0.1", 0, family=socket.AF_INET)
    except PermissionError as error:
        pytest.skip(f"real Responses provider needs a loopback listener: {error}")
    async with listener:
        port = listener.sockets[0].getsockname()[1]
        config.write_text(
            "model_provider = 'local-test'\nmodel = 'gpt-5.4'\n"
            + config.read_text(encoding="utf-8")
            + "\n[model_providers.local-test]\nname = 'Local Responses test'\n"
            f"base_url = 'http://127.0.0.1:{port}/v1'\nwire_api = 'responses'\n"
            "requires_openai_auth = false\nsupports_websockets = false\nrequest_max_retries = 0\nstream_max_retries = 0\n",
            encoding="utf-8",
        )
        assert not (home / "auth.json").exists()
        options = OpenOptions("host-session", workspace, vendor_managed_tools=True)

        async def answer(conversation):
            assert conversation.confirmed_model == "gpt-5.4"
            events = [event async for event in conversation.turn(Prompt("Reply only PONG."))]
            assert "".join(event.text for event in events if isinstance(event, AssistantText)) == "PONG"
            # The provider emits no token usage. Keep the model without inventing usage for either turn.
            assert events[-1] == TurnEnd("PONG", telemetry=TurnTelemetry(model="gpt-5.4"), stop_reason="completed")

        async def exercise():
            async with _registered_adapter().open(options) as conversation:
                await answer(conversation)
                handle = conversation.resume_handle
            assert handle
            resumed = replace(options, resuming=True, has_turns=True, resume_handle=handle)
            async with _registered_adapter().open(resumed) as conversation:
                assert conversation.resume_handle == handle
                await answer(conversation)

                async def interrupted():
                    return [event async for event in conversation.turn(Prompt("Reply after a delay."))]

                task = asyncio.create_task(interrupted())
                try:
                    await asyncio.wait_for(arrived.wait(), 10)
                    await conversation.interrupt()
                    assert (await asyncio.wait_for(task, 5))[-1] == TurnEnd(interrupted=True, stop_reason="interrupted")
                finally:
                    released.set()
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)

        await asyncio.wait_for(exercise(), 45)
    assert requested == 3
    assert not tuple(workspace.glob("*.marker"))
