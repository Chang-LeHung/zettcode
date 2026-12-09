"""The Claude daemon's stream boundary and broker-only tool surface, without a CLI or broker process."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock, ToolUseBlock

from zettcode import harness_claude
from zettcode.broker.models import Delivered, GroupDelivered, Incoming, SendError
from zettcode.broker.protocol import VIA_AGENT, VIA_USER, PeerInfo
from zettcode.daemon import external
from zettcode.daemon.run import EXIT_UNUSABLE, Options
from zettcode.daemon.state import State
from zettcode.harness import OpenOptions, Prompt
from zettcode.harness_claude import ClaudeConversation, ClaudeHarness
from zettcode.modes import MODE_FOLLOWUP, MODE_STEER
from zettcode.sdk.external_history import HistoryEvent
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
def daemon(options) -> external.ExternalDaemon:
    daemon = external.ExternalDaemon(options, SESSION_ID, ClaudeHarness())
    daemon.mark("starting", starting=True)
    daemon.history.initialize(SESSION_ID, HARNESS_CLAUDE_CODE, options.model)
    daemon.accepting = True
    return daemon


def _message(text: str, *, mode: str = MODE_FOLLOWUP) -> Incoming:
    return Incoming(PeerInfo(f"sender-{text}", text, text, "", "idle"), text, 4, VIA_USER, direct=True, mode=mode)


class _StreamingClient:
    """One shared stream across queries, with independently controlled interrupt and terminal result."""

    def __init__(self) -> None:
        self.queries: asyncio.Queue[str] = asyncio.Queue()
        self.events: asyncio.Queue[AssistantMessage | ResultMessage | SystemMessage | None] = asyncio.Queue()
        self.interrupt_started = asyncio.Event()
        self.acknowledge_interrupt = asyncio.Event()
        self.interrupt_count = 0

    async def query(self, prompt: str) -> None:
        self.queries.put_nowait(prompt)

    async def interrupt(self) -> None:
        self.interrupt_count += 1
        self.interrupt_started.set()
        await self.acknowledge_interrupt.wait()

    async def receive_messages(self) -> AsyncIterator[AssistantMessage | ResultMessage | SystemMessage]:
        while (event := await self.events.get()) is not None:
            yield event

    def finish(self, text: str) -> None:
        self.events.put_nowait(ResultMessage("success", 1, 1, False, 1, SESSION_ID, result=text))


@asynccontextmanager
async def _working(daemon, client):
    worker = asyncio.create_task(daemon.work(ClaudeConversation(client, SESSION_ID)))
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

        client.events.put_nowait(
            AssistantMessage(
                [TextBlock("partial answer"), ToolUseBlock("pending", "mcp__zettcode__list_sessions", {})],
                "fake-model",
            )
        )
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

    assert [event for event in daemon.history.events() if event.turn == 1 and event.kind != "user"] == [
        HistoryEvent(1, "assistant", {"text": "partial answer"}),
        HistoryEvent(1, "tool_call", {"call_id": "pending", "name": "list_sessions", "arguments": {}}),
        HistoryEvent(1, "end", {"text": "discard this old direct result", "error": None, "interrupted": True}),
    ]


@pytest.mark.parametrize("stream_ends", [True, False], ids=["eof", "timeout"])
async def test_no_terminal_result_fails_closed_and_never_runs_pending_turns(daemon, monkeypatch, stream_ends):
    client = _StreamingClient()
    reply = AsyncMock()
    monkeypatch.setattr(daemon.broker, "reply", reply)
    monkeypatch.setattr(daemon.harness, "capabilities", replace(daemon.harness.capabilities, interrupt_timeout=0.05))
    old, steer, followup = _message("old"), _message("steer", mode=MODE_STEER), _message("followup")

    async with _working(daemon, client) as worker:
        daemon.take(old)
        await _expect_query(client, "old")
        daemon.take(followup)
        daemon.take(steer)
        await asyncio.wait_for(client.interrupt_started.wait(), 2)
        client.acknowledge_interrupt.set()
        client.events.put_nowait(AssistantMessage([TextBlock("partial answer")], "fake-model"))
        if stream_ends:
            client.events.put_nowait(None)
        await asyncio.wait_for(worker, 2)

    assert client.queries.empty()
    assert daemon.active is None
    assert not daemon.take(_message("after stream failure")).accepted
    sent = {call.args[0]: call.args[1] for call in reply.await_args_list}
    assert reply.await_count == 3
    reason = "Claude Code closed its stream without a result" if stream_ends else "Claude Code connection lost"
    assert sent == {
        old: f"{DIRECT_FAILED}{reason}; resume the daemon to retry.",
        steer: f"{DIRECT_FAILED}Message not run: {reason}",
        followup: f"{DIRECT_FAILED}Message not run: {reason}",
    }
    assert list(daemon.history.events()) == [
        HistoryEvent(0, "open", {"model": None}),
        HistoryEvent(1, "user", {"text": "old", "images": [], "sender": "old", "via": VIA_USER, "group": old.group}),
        HistoryEvent(1, "assistant", {"text": "partial answer"}),
    ]


async def test_vendor_failure_closes_conversation_before_the_next_query(daemon, monkeypatch):
    client = _StreamingClient()
    reply = AsyncMock()
    monkeypatch.setattr(daemon.broker, "reply", reply)
    active, waiting = _message("active"), _message("waiting")

    async with _working(daemon, client) as worker:
        daemon.take(active)
        await _expect_query(client, "active")
        assert daemon.take(waiting).disposition == "queued"
        client.events.put_nowait(
            ResultMessage(
                "success", 1, 1, True, 1, SESSION_ID, result="API Error: quota exhausted", api_error_status=402
            )
        )
        await asyncio.wait_for(worker, 2)

    assert client.queries.empty()
    assert not daemon.take(_message("later")).accepted
    assert [call.args for call in reply.await_args_list] == [
        (active, f"{DIRECT_FAILED}API Error: quota exhausted"),
        (waiting, f"{DIRECT_FAILED}Message not run: API Error: quota exhausted"),
    ]
    assert list(daemon.history.events())[-1].payload["error_kind"] == "quota"


async def test_vendor_reported_interruption_is_not_a_success_or_a_failure(daemon, monkeypatch):
    client = _StreamingClient()
    replies = asyncio.Queue()

    async def reply(message, text):
        replies.put_nowait((message, text))

    monkeypatch.setattr(daemon.broker, "reply", reply)
    active = _message("active")
    async with _working(daemon, client):
        daemon.take(active)
        await _expect_query(client, "active")
        client.events.put_nowait(
            ResultMessage("success", 1, 1, False, 1, SESSION_ID, terminal_reason="aborted_streaming")
        )
        assert await asyncio.wait_for(replies.get(), 2) == (active, DIRECT_UNFINISHED)
    assert list(daemon.history.events())[-1].payload["interrupted"] is True


async def test_message_tool_sends_as_agent_and_preserves_active_hops(daemon, monkeypatch):
    # Stub the transport, not ExternalSession: the latter supplies the agent origin and non-raw delivery.
    transport = daemon.broker._client
    target = _message("peer").sender
    send = AsyncMock(return_value=Delivered(target, "queued"))
    send_group = AsyncMock(return_value=GroupDelivered("team", ((target, "queued"),)))
    monkeypatch.setattr(transport, "_connected", True)
    monkeypatch.setattr(transport, "send", send)
    monkeypatch.setattr(transport, "send_group", send_group)
    handler = {tool.name: tool.call for tool in daemon.tools()}["send_message"]
    direct = {"to": " peer ", "message": "hello"}

    assert (await handler(direct)).error
    daemon.active = _message("active")
    for bad_args in ({**direct, "group": "team"}, {**direct, "mode": "invalid"}, {**direct, "message": " "}):
        assert (await handler(bad_args)).error
    send.assert_not_awaited()
    send_group.assert_not_awaited()

    answer = await handler(direct)
    assert not answer.error
    send.assert_awaited_once_with("peer", "hello", via=VIA_AGENT, mode=MODE_STEER, raw=False, hops=4)
    assert (await handler({**direct, "mode": MODE_FOLLOWUP})).error is False
    send.assert_awaited_with("peer", "hello", via=VIA_AGENT, mode=MODE_FOLLOWUP, raw=False, hops=4)
    answer = await handler({"group": " #team ", "message": "change focus", "mode": MODE_STEER})
    assert not answer.error
    assert json.loads(answer.text) == {"delivered": [[target.handle, "queued"]], "failed": []}
    send_group.assert_awaited_once_with("team", "change focus", via=VIA_AGENT, mode=MODE_STEER, hops=4)

    daemon.stopping.set()
    assert (await handler(direct)).error
    assert send.await_count == 2


async def test_group_and_history_tools_use_session_scoped_broker_calls(daemon, monkeypatch):
    transport = daemon.broker._client
    monkeypatch.setattr(transport, "_connected", True)
    manage = AsyncMock(return_value=None)
    history = AsyncMock(return_value=([{"text": "remember this"}], "peer-id"))
    monkeypatch.setattr(transport, "manage_group", manage)
    monkeypatch.setattr(transport, "history", history)
    tools = {tool.name: tool.call for tool in daemon.tools()}
    group_tool, history_tool = tools["manage_group"], tools["message_history"]

    for action in ("create", "add", "remove", "leave", "delete"):
        result = await group_tool({"action": action, "group": "review", "members": " alice, , bob "})
        assert not result.error
        manage.assert_awaited_with(action, "review", ["alice", "bob"])
    assert (await group_tool({"action": "join", "group": "review"})).error
    manage.side_effect = SendError("denied", "not a group member")
    assert (await group_tool({"action": "delete", "group": "review"})).error

    assert (await history_tool({"session": "peer", "group": "review"})).error
    history.assert_not_awaited()
    history.return_value = ([{"text": "x" * 601}], "peer-id")
    result = await history_tool({"session": "peer"})
    assert not result.error and result.text.startswith("1 message, oldest first:")
    assert result.text.endswith("x" * 600 + "... [601 characters]")
    history.assert_awaited_once_with(with_="peer", group="", limit=20)
    await history_tool({"group": "review", "limit": 500})
    history.assert_awaited_with(with_="", group="review", limit=100)
    history.side_effect = SendError("denied", "not a group member")
    assert (await history_tool({"group": "review"})).error


@pytest.mark.parametrize("resume", [False, True])
def test_sdk_options_grant_only_broker_tools_without_settings_or_permission_prompts(options, resume):
    daemon = external.ExternalDaemon(options, SESSION_ID, ClaudeHarness())
    opening = OpenOptions(
        SESSION_ID, options.workspace, model="fake-model", instructions="Review only.", tools=daemon.tools()
    )
    configured = harness_claude._options(opening, session_id=SESSION_ID, resume=resume)

    assert configured.cwd == options.workspace
    assert configured.model == "fake-model"
    assert (configured.session_id, configured.resume) == ((None, SESSION_ID) if resume else (SESSION_ID, None))
    assert configured.system_prompt["append"] == "Review only."
    assert configured.permission_mode == "dontAsk"
    assert configured.tools == []
    assert configured.setting_sources == []
    assert configured.strict_mcp_config is True
    assert set(configured.mcp_servers) == {"zettcode"}
    assert set(configured.allowed_tools) == {
        "mcp__zettcode__list_sessions",
        "mcp__zettcode__list_groups",
        "mcp__zettcode__send_message",
        "mcp__zettcode__message_history",
        "mcp__zettcode__manage_group",
    }


async def test_second_start_cannot_replace_the_starting_owner(options):
    first = external.ExternalDaemon(options, SESSION_ID, ClaudeHarness())
    second = external.ExternalDaemon(replace(options, token="second"), SESSION_ID, ClaudeHarness())
    first.mark("starting", starting=True)
    with pytest.raises(RuntimeError, match="already running or starting"):
        second.mark("starting", starting=True)
    assert first.record.state.token == options.token
    assert State.load(first.record.folder).token == options.token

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
    harness = ClaudeHarness()
    daemon = external.ExternalDaemon(options, SESSION_ID, harness)
    client = AsyncMock()

    async def connect():
        receipt = daemon.take(_message("during startup"))
        assert not receipt.accepted and receipt.busy
        raise RuntimeError("failed to initialize Claude")

    client.connect.side_effect = connect
    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: daemon)
    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", lambda **_: client)
    monkeypatch.setattr(external, "_stop_on_signals", lambda _: None)
    monkeypatch.setattr(daemon.broker, "connect", AsyncMock())
    monkeypatch.setattr(daemon.broker, "close", AsyncMock())
    assert await external.serve_external(options, harness) == EXIT_UNUSABLE
    assert not daemon.ready.is_set() and not daemon.record.beating()
    client.disconnect.assert_awaited_once()


async def test_resume_refuses_missing_vendor_transcript_but_keeps_local_history(options, monkeypatch, capsys):
    harness = ClaudeHarness()
    resume = replace(options, session=SESSION_ID)
    daemon = external.ExternalDaemon(resume, SESSION_ID, harness)
    daemon.history.initialize(SESSION_ID, harness.id, options.model)
    daemon.history.set_resume_handle(SESSION_ID)
    daemon.history.begin(Prompt("saved prompt"), sender="peer", via=VIA_USER, group=None)
    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: daemon)
    monkeypatch.setattr(external, "_stop_on_signals", lambda _: None)
    monkeypatch.setattr(daemon.broker, "connect", AsyncMock())
    monkeypatch.setattr(daemon.broker, "close", AsyncMock())
    monkeypatch.setattr(harness_claude, "get_session_info", lambda *_, **__: None)
    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", lambda **_: pytest.fail("replaced the lost transcript"))

    assert await external.serve_external(resume, harness) == EXIT_UNUSABLE
    assert "transcript is missing" in capsys.readouterr().err
    assert any(event.payload.get("text") == "saved prompt" for event in daemon.history.events())


@pytest.mark.parametrize("permission", ["ask", "safe", "full"])
async def test_serve_refuses_non_deny_permissions_before_constructing_a_daemon(
    options, monkeypatch, capsys, permission
):
    def unexpected_daemon(*args):
        pytest.fail("unsupported permissions must be refused before starting the daemon")

    monkeypatch.setattr(external, "ExternalDaemon", unexpected_daemon)
    assert await external.serve_external(replace(options, permission=permission), ClaudeHarness()) == EXIT_UNUSABLE
    assert "only support --permission deny" in capsys.readouterr().err
