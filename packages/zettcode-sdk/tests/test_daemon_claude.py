"""The Claude daemon's stream boundary and broker-only tool surface, without a CLI or broker process."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk import ResultMessage, SystemMessage

from zettcode.broker.models import Delivered, GroupDelivered, Incoming
from zettcode.broker.protocol import VIA_AGENT, VIA_USER, PeerInfo
from zettcode.daemon import claude
from zettcode.daemon.run import EXIT_UNUSABLE, Options
from zettcode.modes import MODE_FOLLOWUP, MODE_STEER
from zettcode.sdk.types import DIRECT_FAILED, DIRECT_UNFINISHED
from zettcode.wire import HARNESS_CLAUDE_CODE

SESSION_ID = "10203040-5060-7080-90a0-b0c0d0e0f000"


@pytest.fixture
def options(tmp_path, monkeypatch) -> Options:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    return Options(workspace, "token", permission="deny", harness=HARNESS_CLAUDE_CODE)


@pytest.fixture
def daemon(options) -> claude.ClaudeDaemon:
    daemon = claude.ClaudeDaemon(options, SESSION_ID)
    daemon.mark("starting", starting=True)
    daemon.accepting = True
    return daemon


def _message(text: str, *, mode: str = MODE_FOLLOWUP) -> Incoming:
    return Incoming(PeerInfo(f"sender-{text}", text, text, "", "idle"), text, 4, VIA_USER, direct=True, mode=mode)


class _StreamingClient:
    """One shared stream across queries, with independently controlled interrupt and terminal result."""

    def __init__(self) -> None:
        self.queries: asyncio.Queue[str] = asyncio.Queue()
        self.events: asyncio.Queue[ResultMessage | SystemMessage | None] = asyncio.Queue()
        self.interrupt_started = asyncio.Event()
        self.acknowledge_interrupt = asyncio.Event()
        self.interrupt_count = 0

    async def query(self, prompt: str) -> None:
        self.queries.put_nowait(prompt)

    async def interrupt(self) -> None:
        self.interrupt_count += 1
        self.interrupt_started.set()
        await self.acknowledge_interrupt.wait()

    async def receive_messages(self) -> AsyncIterator[ResultMessage | SystemMessage]:
        while (event := await self.events.get()) is not None:
            yield event

    def finish(self, text: str) -> None:
        self.events.put_nowait(ResultMessage("success", 1, 1, False, 1, SESSION_ID, result=text))


@asynccontextmanager
async def _working(daemon, client):
    worker = asyncio.create_task(daemon.work(client))
    try:
        yield worker
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def _expect_query(client: _StreamingClient, text: str) -> None:
    assert await asyncio.wait_for(client.queries.get(), 2) == text


@pytest.mark.parametrize("first_gate", ["interrupt-ack", "old-result"])
async def test_steering_waits_for_both_gates_then_runs_fifo_before_followups(daemon, monkeypatch, first_gate):
    client = _StreamingClient()
    replies: asyncio.Queue[tuple[Incoming, str]] = asyncio.Queue()

    async def reply(message, text):
        replies.put_nowait((message, text))

    monkeypatch.setattr(daemon.broker, "reply", reply)
    old = _message("old")
    followup1, followup2 = _message("followup1"), _message("followup2")
    steer1, steer2 = _message("steer1", mode=MODE_STEER), _message("steer2", mode=MODE_STEER)

    async with _working(daemon, client):
        assert daemon.take(old).disposition == "started"
        await _expect_query(client, "old")
        assert daemon.take(followup1).disposition == "queued"
        assert daemon.take(steer1).disposition == "queued"
        await asyncio.wait_for(client.interrupt_started.wait(), 2)
        assert daemon.take(followup2).disposition == "queued"
        assert daemon.take(steer2).disposition == "queued"

        if first_gate == "interrupt-ack":
            client.acknowledge_interrupt.set()
            client.events.put_nowait(SystemMessage("init", {}))
        else:
            client.finish("discard this old direct result")
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(client.queries.get(), 0.02)
        assert replies.empty()

        if first_gate == "interrupt-ack":
            client.finish("discard this old direct result")
        else:
            client.acknowledge_interrupt.set()
        assert await asyncio.wait_for(replies.get(), 2) == (old, DIRECT_UNFINISHED)

        for message in (steer1, steer2, followup1, followup2):
            await _expect_query(client, message.text)
            answer = f"answer to {message.text}"
            client.finish(answer)
            assert await asyncio.wait_for(replies.get(), 2) == (message, answer)
        assert client.interrupt_count == 1
        assert client.queries.empty() and replies.empty()


@pytest.mark.parametrize("stream_ends", [True, False], ids=["eof", "timeout"])
async def test_no_terminal_result_fails_closed_and_never_runs_pending_turns(daemon, monkeypatch, stream_ends):
    client = _StreamingClient()
    reply = AsyncMock()
    monkeypatch.setattr(daemon.broker, "reply", reply)
    monkeypatch.setattr(claude, "_INTERRUPT_TIMEOUT", 0.05)
    old, steer, followup = _message("old"), _message("steer", mode=MODE_STEER), _message("followup")

    async with _working(daemon, client) as worker:
        daemon.take(old)
        await _expect_query(client, "old")
        daemon.take(followup)
        daemon.take(steer)
        await asyncio.wait_for(client.interrupt_started.wait(), 2)
        client.acknowledge_interrupt.set()
        client.events.put_nowait(SystemMessage("init", {}))
        if stream_ends:
            client.events.put_nowait(None)
        await asyncio.wait_for(worker, 2)

    assert client.queries.empty()
    assert daemon.active is None
    assert not daemon.take(_message("after stream failure")).accepted
    sent = {call.args[0]: call.args[1] for call in reply.await_args_list}
    assert reply.await_count == 3
    assert sent == {
        old: f"{DIRECT_FAILED}Claude Code connection lost; resume the daemon to retry.",
        steer: f"{DIRECT_FAILED}Claude Code connection lost before this message ran.",
        followup: f"{DIRECT_FAILED}Claude Code connection lost before this message ran.",
    }


async def test_message_tool_sends_as_agent_and_preserves_active_hops(daemon, monkeypatch):
    # Stub the transport, not ExternalSession: the latter supplies the agent origin and non-raw delivery.
    transport = daemon.broker._client
    target = _message("peer").sender
    send = AsyncMock(return_value=Delivered(target, "queued"))
    send_group = AsyncMock(return_value=GroupDelivered("team", ((target, "queued"),)))
    monkeypatch.setattr(transport, "_connected", True)
    monkeypatch.setattr(transport, "send", send)
    monkeypatch.setattr(transport, "send_group", send_group)
    handler = {tool.name: tool.handler for tool in daemon.tools()}["send_message"]
    direct = {"to": " peer ", "message": "hello"}

    assert (await handler(direct))["is_error"]
    daemon.active = _message("active")
    for bad_args in ({**direct, "group": "team"}, {**direct, "mode": "invalid"}, {**direct, "message": " "}):
        assert (await handler(bad_args))["is_error"]
    send.assert_not_awaited()
    send_group.assert_not_awaited()

    answer = await handler(direct)
    assert not answer["is_error"]
    send.assert_awaited_once_with("peer", "hello", via=VIA_AGENT, mode=MODE_FOLLOWUP, raw=False, hops=4)
    answer = await handler({"group": " #team ", "message": "change focus", "mode": MODE_STEER})
    assert not answer["is_error"]
    assert json.loads(answer["content"][0]["text"]) == {"delivered": [[target.handle, "queued"]], "failed": []}
    send_group.assert_awaited_once_with("team", "change focus", via=VIA_AGENT, mode=MODE_STEER, hops=4)

    daemon.stopping.set()
    assert (await handler(direct))["is_error"]
    assert send.await_count == 1


@pytest.mark.parametrize("resume", [False, True])
def test_sdk_options_grant_only_broker_tools_without_settings_or_permission_prompts(options, resume):
    daemon = claude.ClaudeDaemon(replace(options, model="fake-model", system_prompt="Review only."), SESSION_ID)
    configured = claude._claude_options(daemon, resume=resume)

    assert configured.cwd == options.workspace
    assert configured.model == "fake-model"
    assert (configured.session_id, configured.resume) == ((None, SESSION_ID) if resume else (SESSION_ID, None))
    assert configured.system_prompt["append"].endswith("\n\nReview only.")
    assert configured.permission_mode == "dontAsk"
    assert configured.tools == []
    assert configured.setting_sources == []
    assert configured.strict_mcp_config is True
    assert set(configured.mcp_servers) == {"zettcode"}
    assert set(configured.allowed_tools) == {
        "mcp__zettcode__list_sessions",
        "mcp__zettcode__list_groups",
        "mcp__zettcode__send_message",
    }


async def test_second_start_cannot_replace_the_starting_owner(options, monkeypatch):
    first = claude.ClaudeDaemon(options, SESSION_ID)
    second = claude.ClaudeDaemon(replace(options, token="second"), SESSION_ID)
    first.mark("starting", starting=True)
    with pytest.raises(RuntimeError, match="already running or starting"):
        second.mark("starting", starting=True)
    assert first.record.state.token == options.token
    assert claude.State.load(first.record.folder).token == options.token

    first.record.end_beat()
    second.mark("starting", starting=True)
    with pytest.raises(RuntimeError, match="record was replaced"):
        await first.report("idle")
    first.record.end_owned_beat(options.token)
    assert second.record.beating()

    second.record.change(lambda current: replace(current, remove=True))
    second.record.end_owned_beat("second")
    with pytest.raises(RuntimeError, match="finish the kill"):
        first.mark("starting", starting=True)


async def test_sdk_connect_failure_does_not_accept_messages(options, monkeypatch):
    daemon = claude.ClaudeDaemon(options, SESSION_ID)
    client = AsyncMock()

    async def connect():
        receipt = daemon.take(_message("during startup"))
        assert not receipt.accepted and receipt.busy
        raise RuntimeError("failed to initialize Claude")

    client.connect.side_effect = connect
    monkeypatch.setattr(claude, "ClaudeDaemon", lambda *_: daemon)
    monkeypatch.setattr(claude, "ClaudeSDKClient", lambda **_: client)
    monkeypatch.setattr(claude, "_stop_on_signals", lambda _: None)
    monkeypatch.setattr(daemon.broker, "connect", AsyncMock())
    monkeypatch.setattr(daemon.broker, "close", AsyncMock())
    assert await claude.serve_claude(options) == EXIT_UNUSABLE
    assert not daemon.ready.is_set() and not daemon.record.beating()
    client.disconnect.assert_awaited_once()


@pytest.mark.parametrize("permission", ["ask", "safe", "full"])
async def test_serve_refuses_non_deny_permissions_before_constructing_a_daemon(
    options, monkeypatch, capsys, permission
):
    def unexpected_daemon(*args):
        pytest.fail("unsupported permissions must be refused before starting the daemon")

    monkeypatch.setattr(claude, "ClaudeDaemon", unexpected_daemon)
    assert await claude.serve_claude(replace(options, permission=permission)) == EXIT_UNUSABLE
    assert "only support --permission deny" in capsys.readouterr().err
