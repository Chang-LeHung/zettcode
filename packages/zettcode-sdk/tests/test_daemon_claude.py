"""The Claude daemon's stream boundary and broker-only tool surface, without a CLI or broker process."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock, PropertyMock

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock, ToolUseBlock
from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny, ToolPermissionContext

from zettcode import harness_claude
from zettcode.broker.models import Delivered, GroupDelivered, Incoming, SendError
from zettcode.broker.protocol import VIA_AGENT, VIA_USER, PeerInfo
from zettcode.daemon import external
from zettcode.daemon.run import EXIT_UNUSABLE, Options
from zettcode.daemon.state import State
from zettcode.harness import OpenOptions, Prompt, QuestionOption, QuestionRequest, UserQuestion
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

    async def query(self, prompt: AsyncIterator[dict]) -> None:
        async for frame in prompt:
            self.queries.put_nowait(frame["message"]["content"])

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


async def test_external_daemon_reports_work_from_acceptance_until_queue_drains(daemon, monkeypatch):
    from zettcode.sdk.daemons import list_daemons

    client = _StreamingClient()
    statuses: asyncio.Queue[tuple[str, float | None]] = asyncio.Queue()

    def info():
        return next(row for row in list_daemons() if row.session_id == SESSION_ID)

    async def publish(status, **_usage):
        current = info()
        assert current.status == status
        statuses.put_nowait((status, current.work_started_at))

    monkeypatch.setattr(daemon.broker, "set_status", publish)
    monkeypatch.setattr(daemon.broker, "reply", AsyncMock())
    await daemon.report("idle")
    assert statuses.get_nowait() == ("idle", None)
    assert daemon.take(_message("first")).disposition == "started"
    started = info().work_started_at
    assert info().status == "working" and started is not None
    assert daemon.take(_message("second")).disposition == "queued"
    assert info().work_started_at == started

    # The heartbeat must not publish idle if it wakes before the worker takes the first item.
    monkeypatch.setattr(external, "BEAT_SECONDS", 0)
    beat = asyncio.create_task(daemon.heartbeat())
    try:
        assert await asyncio.wait_for(statuses.get(), 2) == ("working", started)
    finally:
        beat.cancel()
        await asyncio.gather(beat, return_exceptions=True)
    while not statuses.empty():
        assert statuses.get_nowait() == ("working", started)

    async with _working(daemon, client):
        await _expect_query(client, "first")
        status, first_started = statuses.get_nowait()
        assert status == "working" and first_started is not None and first_started >= started
        client.finish("first result")
        await _expect_query(client, "second")
        status, second_started = statuses.get_nowait()
        assert status == "working" and second_started is not None and second_started > first_started
        client.finish("second result")
        assert await asyncio.wait_for(statuses.get(), 2) == ("idle", None)


def test_external_daemon_refuses_work_after_stop_has_claimed_its_record(daemon):
    daemon.mark("stopping")
    assert not daemon.take(_message("too late")).accepted
    assert not daemon.ready.is_set()
    daemon.refresh("idle")
    assert State.load(daemon.record.folder).status == "stopping"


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
    if not stream_ends:
        monkeypatch.setattr(
            daemon.harness, "capabilities", replace(daemon.harness.capabilities, interrupt_timeout=0.05)
        )
    # EOF must exercise the stream error, not race a shortened interrupt deadline on busy workers.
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
        HistoryEvent(
            1,
            "user",
            {
                "text": "old",
                "images": [],
                "sender": "old",
                "via": VIA_USER,
                "group": old.group,
                "sender_id": old.sender.session_id,
            },
        ),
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


async def test_turn_scoped_failure_keeps_the_stream_and_daemon_usable(daemon, monkeypatch):
    client = _StreamingClient()
    replies: asyncio.Queue[tuple[Incoming, str]] = asyncio.Queue()

    async def reply(message, text):
        replies.put_nowait((message, text))

    monkeypatch.setattr(daemon.broker, "reply", reply)
    refusal = "Auto mode is unavailable: its safety check does not run for this session, so Write was not run"
    first, second = _message("first"), _message("second")

    async with _working(daemon, client) as worker:
        daemon.take(first)
        await _expect_query(client, "first")
        assert daemon.take(second).disposition == "queued"
        client.events.put_nowait(ResultMessage("error_during_execution", 1, 1, True, 1, SESSION_ID, result=refusal))
        assert await asyncio.wait_for(replies.get(), 2) == (first, f"{DIRECT_FAILED}{refusal}")
        await _expect_query(client, "second")
        client.finish("recovered")
        assert await asyncio.wait_for(replies.get(), 2) == (second, "recovered")
        assert not worker.done()

    assert not daemon.stream_failed
    assert daemon.take(_message("later")).accepted
    ends = [event for event in daemon.history.events() if event.kind == "end"]
    assert [end.payload["error"] for end in ends] == [refusal, None]
    assert ends[-1].payload["text"] == "recovered"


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
    daemon.active = daemon._tool_turn = _message("active")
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
    daemon.active = daemon._tool_turn = _message("active")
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
def test_sdk_options_without_question_opt_in_remain_broker_only(options, resume):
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
    assert configured.can_use_tool is None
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


def test_external_resume_inherits_the_latest_stopped_title_at_claim(options):
    from zettcode.daemon.process import Daemons, UpdateFailed
    from zettcode.daemon.state import Record

    first = external.ExternalDaemon(options, SESSION_ID, ClaudeHarness())
    first.mark("starting", starting=True)
    first.record.end_beat()
    resumed = external.ExternalDaemon(
        replace(options, session=SESSION_ID, token="new", title=None), SESSION_ID, ClaudeHarness()
    )
    daemons = Daemons()
    stopped = Record(first.record.folder)
    daemons.update(stopped, title="New stopped title")
    resumed.mark("starting", starting=True)
    assert resumed.record.state.title == resumed.broker.title == "New stopped title"
    with pytest.raises(UpdateFailed, match="changed owners"):
        daemons.update(stopped, title="Too late")


@pytest.mark.parametrize("remove", [False, True])
def test_external_claim_refuses_a_removed_or_superseded_companion(options, remove):
    first = external.ExternalDaemon(options, SESSION_ID, ClaudeHarness())
    first.mark("starting", starting=True)
    first.record.end_beat()
    before = first.record.state
    resumed = external.ExternalDaemon(
        replace(
            options,
            session=SESSION_ID,
            token="replacement",
            expected_stopped_token=before.token,
            expected_permission_revision=before.permission_revision,
        ),
        SESSION_ID,
        ClaudeHarness(),
    )
    if remove:
        with first.record.editing():
            first.record.remove()
    else:
        first.record.change(lambda current: replace(current, permission="deny", permission_revision="newer"))
    with pytest.raises(RuntimeError, match="removed or replaced|another permission update"):
        resumed.mark("starting", starting=True)
    assert not resumed.record.beating()
    current = State.load(resumed.record.folder)
    assert current is None if remove else current.permission_revision == "newer"


@pytest.mark.parametrize("accepted", [True, False])
async def test_external_daemon_restores_effort_before_accepting_messages(options, monkeypatch, accepted):
    class EffortHarness(ClaudeHarness):
        capabilities = replace(ClaudeHarness.capabilities, select_effort=True)

    class EffortConversation(ClaudeConversation):
        @property
        def confirmed_effort(self):
            return "high" if accepted else "low"

    harness = EffortHarness()
    session = replace(options, session=SESSION_ID, model=None, effort=None, parent_session_id="new-parent")
    daemon = external.ExternalDaemon(session, SESSION_ID, harness)
    daemon.history.initialize(
        SESSION_ID, harness.id, "sonnet", handle=SESSION_ID, effort="high", parent_session_id="previous-parent"
    )
    number = daemon.history.begin(Prompt("prior prompt"), sender="peer", via=VIA_USER, group=None)
    daemon.history.append(number, "end", text="previous reply")
    # A previous owner could finish writing its journal but fail to update this descriptor.
    daemon.record.save(replace(daemon.initial, pid=0, model="opus", effort="low", status="idle", token="previous"))
    before = daemon.history.path.read_bytes()

    @asynccontextmanager
    async def open_harness(opening):
        assert (opening.resume_handle, opening.has_turns, opening.model, opening.effort) == (
            SESSION_ID,
            True,
            "sonnet",
            "high",
        )
        assert not daemon.take(_message("before confirmation")).accepted
        yield EffortConversation(AsyncMock(), SESSION_ID)

    async def work(_conversation):
        assert daemon.accepting
        assert daemon.record.state.effort == "high"
        daemon.stopping.set()

    monkeypatch.setattr(harness, "open", open_harness)
    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: daemon)
    monkeypatch.setattr(external, "_stop_on_signals", lambda _: None)
    monkeypatch.setattr(daemon.broker, "connect", AsyncMock())
    monkeypatch.setattr(daemon.broker, "close", AsyncMock())
    monkeypatch.setattr(daemon, "work", work)
    assert await external.serve_external(session, harness) == (0 if accepted else EXIT_UNUSABLE)
    assert daemon.accepting == accepted
    assert daemon.history.resume_handle() == SESSION_ID and daemon.history.effort() == "high"
    assert daemon.history.summary(SESSION_ID).parent_session_id == ("new-parent" if accepted else "previous-parent")
    assert [event.payload["text"] for event in daemon.history.events() if event.kind == "user"] == ["prior prompt"]
    assert State.load(daemon.record.folder).effort == ("high" if accepted else "low")
    if not accepted:
        assert daemon.history.path.read_bytes() == before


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
    resume = replace(options, session=SESSION_ID, parent_session_id="new-parent")
    daemon = external.ExternalDaemon(resume, SESSION_ID, harness)
    daemon.history.initialize(
        SESSION_ID, harness.id, options.model, handle=SESSION_ID, parent_session_id="previous-parent"
    )
    daemon.history.begin(Prompt("saved prompt"), sender="peer", via=VIA_USER, group=None)
    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: daemon)
    monkeypatch.setattr(external, "_stop_on_signals", lambda _: None)
    monkeypatch.setattr(daemon.broker, "connect", AsyncMock())
    monkeypatch.setattr(daemon.broker, "close", AsyncMock())
    monkeypatch.setattr(harness_claude, "get_session_info", lambda *_, **__: None)
    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", lambda **_: pytest.fail("replaced the lost transcript"))

    assert await external.serve_external(resume, harness) == EXIT_UNUSABLE
    assert "transcript is missing" in capsys.readouterr().err
    assert daemon.history.summary(SESSION_ID).parent_session_id == "previous-parent"
    assert any(event.payload.get("text") == "saved prompt" for event in daemon.history.events())


@pytest.mark.parametrize("permission", ["workspace-write", "read-only", "bogus"])
async def test_serve_refuses_non_claude_permissions_before_constructing_a_daemon(
    options, monkeypatch, capsys, permission
):
    def unexpected_daemon(*args):
        pytest.fail("unsupported permissions must be refused before starting the daemon")

    monkeypatch.setattr(external, "ExternalDaemon", unexpected_daemon)
    assert await external.serve_external(replace(options, permission=permission), ClaudeHarness()) == EXIT_UNUSABLE
    assert "only support --permission deny" in capsys.readouterr().err


async def test_serve_wires_native_questions_and_keeps_only_broker_tools(options, monkeypatch):
    harness = ClaudeHarness()
    daemon = external.ExternalDaemon(options, SESSION_ID, harness)
    client = _StreamingClient()
    started = asyncio.Event()
    asked = []
    configured = None

    def make_client(*, options):
        nonlocal configured
        configured = options
        return client

    async def report(status):
        if status == "working":
            started.set()

    async def request(choice):
        asked.append(choice)
        return ("Amber", (0, 1), "Amber, Violet")[len(asked) - 1]

    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", make_client)
    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: daemon)
    monkeypatch.setattr(external, "_stop_on_signals", lambda _: None)
    monkeypatch.setattr(daemon.broker, "connect", AsyncMock())
    monkeypatch.setattr(daemon.broker, "close", AsyncMock())
    monkeypatch.setattr(daemon.broker, "request_choice", request)
    monkeypatch.setattr(daemon.broker, "reply", AsyncMock())
    monkeypatch.setattr(external.ExternalSession, "connected", PropertyMock(return_value=True))
    monkeypatch.setattr(daemon, "report", report)
    client.connect = client.disconnect = AsyncMock()
    monkeypatch.setattr(harness_claude, "get_session_info", lambda *_, **__: None)
    running = asyncio.create_task(external.serve_external(replace(options, session=SESSION_ID), harness))

    async def accept_message():
        while not daemon.accepting:
            await asyncio.sleep(0)
        assert daemon.take(_message("ask a harmless question")).accepted
        await started.wait()

    try:
        await asyncio.wait_for(accept_message(), 2)
        await _expect_query(client, "ask a harmless question")
        assert configured.tools == ["AskUserQuestion"]
        assert configured.permission_mode == "default"
        assert configured.setting_sources == configured.skills == []
        assert configured.strict_mcp_config and configured.hooks is None
        assert set(configured.allowed_tools) == {f"mcp__zettcode__{tool.name}" for tool in daemon.tools()}
        assert set(configured.allowed_tools) == {
            "mcp__zettcode__list_sessions",
            "mcp__zettcode__list_groups",
            "mcp__zettcode__send_message",
            "mcp__zettcode__message_history",
            "mcp__zettcode__manage_group",
        }
        callback = configured.can_use_tool
        context = ToolPermissionContext(tool_use_id="vendor-call")
        assert isinstance(await callback("Read", {}, context), PermissionResultDeny)
        args = {
            "questions": [
                {"header": "Color", "question": "Which color?", "options": [{"label": "Red"}, {"label": "Blue"}]},
                {
                    "header": "Colors",
                    "question": "Which colors?",
                    "multiSelect": True,
                    "options": [{"label": "Blue", "description": "A cool color"}, {"label": "Green"}],
                },
                {
                    "header": "Other colors",
                    "question": "Any other colors?",
                    "multiSelect": True,
                    "options": [{"label": "Yellow"}, {"label": "Orange"}],
                },
            ]
        }
        result = await asyncio.wait_for(callback("AskUserQuestion", args, context), 2)
        assert isinstance(result, PermissionResultAllow)
        assert result.updated_input == {
            **args,
            "answers": {"Which color?": "Amber", "Which colors?": "Blue, Green", "Any other colors?": "Amber, Violet"},
        }
        assert result.updated_permissions is None
        assert all(choice.session_id == SESSION_ID for choice in asked)
        assert len({choice.id for choice in asked}) == 3
        assert asked[0].options == ("Red", "Blue") and asked[0].allow_text and not asked[0].multiple
        assert asked[1].options == ("Blue", "Green") and asked[1].allow_text and asked[1].multiple
        assert "1. Blue — A cool color" in asked[1].body
        assert asked[2].multiple and asked[2].allow_text

        client.finish("answer")
        delegated = Incoming(
            PeerInfo("original-sender", "renamed-peer", "Sender", "", "idle"),
            "Compute 1 + 2 and send the result back.",
            1,
            VIA_AGENT,
            mode=MODE_FOLLOWUP,
        )
        assert daemon.take(delegated).accepted
        prompt = await asyncio.wait_for(client.queries.get(), 2)
        assert 'send_message(to="original-sender", message=..., mode="followup")' in prompt
        assert "Delegation alone is not a request for a reply" in prompt
        assert prompt.endswith(delegated.text)
        assert "Direct chat prompts get your final answer automatically" in configured.system_prompt["append"]
        client.finish("3")
    finally:
        daemon.stopping.set()
        assert await asyncio.wait_for(running, 2) == 0


async def test_live_choice_is_revoked_by_an_accepted_followup(daemon, monkeypatch):
    daemon.active = _message("old")
    asked = asyncio.Event()
    withdrawn = asyncio.Event()

    async def request(choice):
        assert choice.options == ("Morning", "Afternoon")
        asked.set()
        try:
            await asyncio.Future()
        finally:
            withdrawn.set()

    monkeypatch.setattr(daemon.broker, "request_choice", request)
    question = UserQuestion("Review time", "When?", (QuestionOption("Morning"), QuestionOption("Afternoon")))
    args = QuestionRequest(SESSION_ID, "vendor-call", (question,))
    pending = asyncio.create_task(daemon.ask_question(args))
    await asyncio.wait_for(asked.wait(), 2)
    assert daemon.take(_message("new", mode=MODE_FOLLOWUP)).disposition == "queued"
    assert daemon.choice_revoked.is_set()
    assert await asyncio.wait_for(pending, 2) is None
    assert withdrawn.is_set() and daemon.choice_task is None
    assert await daemon.ask_question(args) is None


async def test_approval_body_keeps_the_complete_scope_and_working_directory(options, monkeypatch):
    from zettcode.broker.choices import MAX_APPROVAL_BODY, Choice
    from zettcode.harness import ApprovalDecision, ApprovalRequest

    daemon = external.ExternalDaemon(replace(options, permission="auto"), SESSION_ID, ClaudeHarness())
    daemon.active = _message("test")
    request_choice = AsyncMock(return_value=1)
    monkeypatch.setattr(daemon.broker, "request_choice", request_choice)
    details = '{"x":"' + "a" * (4096 - len('{"x":""}')) + '"}'
    directory = "📁" * 4096
    request = ApprovalRequest(SESSION_ID, "test", "Review", details, directory)
    assert await daemon.approve_tool(request) is ApprovalDecision.ALLOW_ONCE
    (choice,) = request_choice.call_args.args
    assert Choice.parse(SESSION_ID, choice.line()) == choice
    prefix, body = choice.body.split("\n\n", 1)
    assert json.loads(prefix.removeprefix("Working directory: ")) == directory
    assert body == details and len(body) == 4096
    assert Choice.parse(SESSION_ID, {**choice.line(), "approval": False}) is None

    request_choice.reset_mock()
    assert await daemon.approve_tool(replace(request, details="x" * MAX_APPROVAL_BODY)) is ApprovalDecision.DENY
    request_choice.assert_not_awaited()


async def test_auto_approval_round_trip_waits_withdraws_and_reopens(options, monkeypatch):
    from broker_helpers import Host, RawPeer, eventually, reason
    from zettcode.broker.files import broker_dir
    from zettcode.harness_claude import _approval

    options = replace(options, permission="auto")
    daemon = external.ExternalDaemon(options, SESSION_ID, ClaudeHarness())
    client = _StreamingClient()
    client.connect = client.disconnect = AsyncMock()
    client.get_server_info = AsyncMock(return_value={"current_permission_mode": "auto"})
    configured = []

    def factory(*, options):
        configured.append(options)
        return client

    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", factory)
    monkeypatch.setattr(harness_claude, "get_session_info", lambda *_, **__: None)
    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: daemon)
    monkeypatch.setattr(external, "_stop_on_signals", lambda _: None)
    monkeypatch.setattr(_approval, "_TIMEOUT", 0)  # Auto must not use the foreground timer.
    host = Host(broker_dir())
    broker = await host.start()
    viewer = await RawPeer.connect(broker.port, token=host.token)
    serving = asyncio.create_task(external.serve_external(replace(options, session=SESSION_ID), ClaudeHarness()))

    def listed(status):
        return next(
            (row for row in viewer.listed() if row["session_id"] == SESSION_ID and row["status"] == status), None
        )

    try:
        await eventually(lambda: daemon.accepting)
        assert "error" not in await viewer.register("viewer", "Viewer")
        await eventually(lambda: listed("idle"))
        assert daemon.take(_message("old")).accepted
        await _expect_query(client, "old")
        working = await eventually(lambda: listed("working"))
        assert working["work_started_at"] == State.load(daemon.record.folder).work_started_at
        assert working["work_started_at"] > 0
        callback = configured[0].can_use_tool
        args = {"values": [{"sample": "original"}]}

        async def invoke(id_):
            return await callback(
                "mcp__sample__preview", args, ToolPermissionContext(tool_use_id=id_, blocked_path="/example/outside")
            )

        assert isinstance(await asyncio.wait_for(invoke("nobody"), 2), PermissionResultDeny)
        assert (await viewer.call("choice_subscribe"))["op"] == "done"
        for n, option in enumerate((1, 0), 1):
            pending = asyncio.create_task(invoke(f"call-{n}"))
            await eventually(lambda n=n: len(viewer.pushes("choice_open")) == n)
            shown = viewer.pushes("choice_open")[-1]
            assert shown["approval"] is True and shown["options"] == ["Deny", "Allow once", "Full access"]
            assert not shown["allow_text"] and not pending.done()
            shown_input = json.loads(shown["body"].split("\n\n", 1)[1])
            assert shown_input == {"input": args, "blocked_path": "/example/outside"}
            args["values"][0]["sample"] = "changed while waiting"
            dest = {"session_id": SESSION_ID, "id": shown["id"]}
            assert reason(await viewer.call("choice_answer", **dest, text="Allow once")) == "invalid"
            assert (await viewer.call("choice_answer", **dest, selection=option))["op"] == "done"
            result = await asyncio.wait_for(pending, 2)
            if option:
                assert isinstance(result, PermissionResultAllow)
                assert result.updated_input == shown_input["input"] and result.updated_permissions is None
            else:
                assert isinstance(result, PermissionResultDeny)

        pending = asyncio.create_task(invoke("withdrawn"))
        await eventually(lambda: len(viewer.pushes("choice_open")) == 3)
        stale = viewer.pushes("choice_open")[-1]["id"]
        assert daemon.take(_message("next", mode=MODE_FOLLOWUP)).accepted
        await asyncio.wait_for(client.interrupt_started.wait(), 2)
        assert isinstance(await asyncio.wait_for(pending, 2), PermissionResultDeny)
        assert reason(await viewer.call("choice_answer", session_id=SESSION_ID, id=stale, selection=1)) == "gone"
        client.acknowledge_interrupt.set()
        await asyncio.sleep(0)
        assert client.queries.empty()
        client.finish("old result")
        await _expect_query(client, "next")
        pending = asyncio.create_task(invoke("reopened"))
        await eventually(lambda: len(viewer.pushes("choice_open")) == 4)
        new_id = viewer.pushes("choice_open")[-1]["id"]
        assert new_id != stale
        assert (await viewer.call("choice_answer", session_id=SESSION_ID, id=new_id, selection=1))["op"] == "done"
        assert isinstance(await asyncio.wait_for(pending, 2), PermissionResultAllow)
        next_started = State.load(daemon.record.folder).work_started_at
        assert next_started > working["work_started_at"]
        await eventually(lambda: (listed("working") or {}).get("work_started_at") == next_started)
        client.finish("next result")
        idle = await eventually(lambda: listed("idle"))
        assert idle.get("work_started_at") is None
    finally:
        daemon.stopping.set()
        try:
            assert await asyncio.wait_for(serving, 2) == 0
        finally:
            await viewer.close()
            await host.stop()


async def test_external_daemon_auto_titles_and_streams_preview_without_duplicates(daemon, monkeypatch):
    from zettcode.harness import AssistantPreview, AssistantText, TurnEnd

    streamed: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(daemon.broker, "reply", AsyncMock())
    monkeypatch.setattr(daemon.broker, "set_status", AsyncMock())
    monkeypatch.setattr(type(daemon.broker), "watched", PropertyMock(return_value=True))
    monkeypatch.setattr(daemon.broker, "stream", lambda kind, **fields: streamed.append((kind, fields)))

    class _PreviewConversation:
        resume_handle = SESSION_ID

        async def turn(self, _prompt):
            from zettcode.harness import ToolCall

            yield AssistantPreview("Hello ")
            yield AssistantPreview("world")
            # Multi-block Claude replies emit AssistantPreview(None) before the next block / typed AssistantText.
            yield AssistantPreview(None)
            yield AssistantPreview("Second")
            yield AssistantText("Hello world!")
            yield ToolCall("call-1", "Read", {"path": "a.py"})
            yield AssistantText("Second")
            yield TurnEnd("Hello world!\nSecond")

        async def interrupt(self):
            return None

    worker = asyncio.create_task(daemon.work(_PreviewConversation()))
    try:
        assert daemon.take(_message("Inspect the daemon streaming pipeline")).accepted
        for _ in range(100):
            if (
                daemon.record.state is not None
                and daemon.record.state.title is not None
                and streamed
                and streamed[-1][0] == "end"
            ):
                break
            await asyncio.sleep(0.01)
    finally:
        daemon.stopping.set()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    assert State.load(daemon.record.folder).title == "Inspect the daemon streaming pipeline"
    assert daemon.broker.title == "Inspect the daemon streaming pipeline"
    # Verify exact committed order: "Hello world!" before ToolCall, then "Second" after ToolCall.
    events = [(kind, fields.get("text") if kind == "text" else fields.get("id")) for kind, fields in streamed]
    assert events == [
        ("begin", None),
        ("text", "Hello "),
        ("text", "world"),
        ("text", "!"),
        ("tool", "call-1"),
        ("text", "Second"),
        ("end", None),
    ]


async def test_external_daemon_preview_mid_block_watcher_join_and_discarded_preview(daemon, monkeypatch):
    from zettcode.harness import AssistantPreview, AssistantText, ToolCall, TurnEnd

    streamed: list[tuple[str, dict[str, object]]] = []
    watched = False
    monkeypatch.setattr(daemon.broker, "reply", AsyncMock())
    monkeypatch.setattr(daemon.broker, "set_status", AsyncMock())
    monkeypatch.setattr(type(daemon.broker), "watched", PropertyMock(side_effect=lambda: watched))
    monkeypatch.setattr(daemon.broker, "stream", lambda kind, **fields: streamed.append((kind, fields)))

    class _MidJoinConversation:
        resume_handle = SESSION_ID

        async def turn(self, _prompt):
            nonlocal watched
            # Block 1 starts before any watcher joins; watcher joins mid-block.
            yield AssistantPreview("Hello ")
            watched = True
            yield AssistantPreview("world")
            yield AssistantText("Hello world!")
            # Block 2 previews, is discarded before a ToolCall, and must not leak into Block 3.
            yield AssistantPreview("discarded")
            yield AssistantPreview(None)
            yield ToolCall("call-2", "Read", {"path": "b.py"})
            yield AssistantPreview("Final ")
            yield AssistantText("Final reply")
            yield TurnEnd("Hello world!\nFinal reply")

        async def interrupt(self):
            return None

    worker = asyncio.create_task(daemon.work(_MidJoinConversation()))
    try:
        assert daemon.take(_message("Mid-join test")).accepted
        for _ in range(100):
            if streamed and streamed[-1][0] == "end":
                break
            await asyncio.sleep(0.01)
    finally:
        daemon.stopping.set()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    events = [(kind, fields.get("text") if kind == "text" else fields.get("id")) for kind, fields in streamed]
    assert events == [
        ("begin", None),
        ("text", "Hello world!"),
        ("text", "discarded"),
        ("tool", "call-2"),
        ("text", "Final "),
        ("text", "reply"),
        ("end", None),
    ]


async def test_external_daemon_preview_watcher_joins_between_blocks(daemon, monkeypatch):
    from zettcode.harness import AssistantPreview, AssistantText, TurnEnd

    streamed: list[tuple[str, dict[str, object]]] = []
    watched = False
    monkeypatch.setattr(daemon.broker, "reply", AsyncMock())
    monkeypatch.setattr(daemon.broker, "set_status", AsyncMock())
    monkeypatch.setattr(type(daemon.broker), "watched", PropertyMock(side_effect=lambda: watched))
    monkeypatch.setattr(daemon.broker, "stream", lambda kind, **fields: streamed.append((kind, fields)))

    class _BetweenBlocksConversation:
        resume_handle = SESSION_ID

        async def turn(self, _prompt):
            nonlocal watched
            # Block 1 previews while unwatched; watcher joins right before Block 2 starts previewing.
            yield AssistantPreview("Hello ")
            yield AssistantPreview("world")
            watched = True
            yield AssistantPreview(None)
            yield AssistantPreview("Second")
            yield AssistantText("Hello world!")
            yield AssistantText("Second")
            # Block 3 starts after earlier blocks committed: streams live again.
            yield AssistantPreview("Third ")
            yield AssistantText("Third done")
            yield TurnEnd("Hello world!\nSecond\nThird done")

        async def interrupt(self):
            return None

    worker = asyncio.create_task(daemon.work(_BetweenBlocksConversation()))
    try:
        assert daemon.take(_message("Between-blocks join test")).accepted
        for _ in range(100):
            if streamed and streamed[-1][0] == "end":
                break
            await asyncio.sleep(0.01)
    finally:
        daemon.stopping.set()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    text_chunks = [fields["text"] for kind, fields in streamed if kind == "text"]
    assert text_chunks == ["Hello world!", "Second", "Third ", "done"]


async def test_external_daemon_auto_title_respects_explicit_name_and_runs_once(options, monkeypatch):
    # Explicit --name prevents auto-title from overwriting.
    named_opts = replace(options, name="reviewer")
    named = external.ExternalDaemon(named_opts, "20203040-5060-7080-90a0-b0c0d0e0f001", ClaudeHarness())
    named.mark("starting", starting=True)
    named.history.initialize("20203040-5060-7080-90a0-b0c0d0e0f001", HARNESS_CLAUDE_CODE, named_opts.model)
    named._auto_title("First prompt should not overwrite")
    assert State.load(named.record.folder).title == "reviewer"

    # Blank first message (e.g. image-only) does NOT consume the one-shot auto-title attempt.
    blank_first = external.ExternalDaemon(options, "20203040-5060-7080-90a0-b0c0d0e0f003", ClaudeHarness())
    blank_first.mark("starting", starting=True)
    blank_first.history.initialize("20203040-5060-7080-90a0-b0c0d0e0f003", HARNESS_CLAUDE_CODE, options.model)
    blank_first._auto_title("   ")
    assert State.load(blank_first.record.folder).title == "Claude Code"
    blank_first._auto_title("Real second prompt")
    assert State.load(blank_first.record.folder).title == "Real second prompt"

    # First prompt matching harness.title still marks auto-title done after record write so second prompt does not overwrite it.
    plain = external.ExternalDaemon(options, "20203040-5060-7080-90a0-b0c0d0e0f002", ClaudeHarness())
    plain.mark("starting", starting=True)
    plain.history.initialize("20203040-5060-7080-90a0-b0c0d0e0f002", HARNESS_CLAUDE_CODE, options.model)
    plain._auto_title("Claude Code")
    plain._auto_title("Second prompt must not overwrite")
    assert State.load(plain.record.folder).title == "Claude Code"


async def test_external_daemon_persists_cost_only_telemetry_and_avoids_double_counting(daemon, monkeypatch):
    from zettcode.daemon.external_usage import ExternalUsage
    from zettcode.harness import TurnEnd, TurnTelemetry

    monkeypatch.setattr(daemon.broker, "reply", AsyncMock())
    monkeypatch.setattr(daemon.broker, "set_status", AsyncMock())

    turns = iter([0.01, 0.03])

    class _CostConversation:
        resume_handle = SESSION_ID

        async def turn(self, _prompt):
            cost = next(turns)
            yield TurnEnd("ok", telemetry=TurnTelemetry(model="claude-opus", cost_total_usd=cost))

        async def interrupt(self):
            return None

    conv = _CostConversation()
    daemon.usage = ExternalUsage(complete=True)
    await daemon.turn(conv, _message("turn 1"))
    assert daemon.usage.cost_usd == pytest.approx(0.01)
    await daemon.turn(conv, _message("turn 2"))
    assert daemon.usage.cost_usd == pytest.approx(0.03)
    saved, unfinished = daemon.history.latest_daemon_usage()
    assert not unfinished
    restored = ExternalUsage.from_wire(saved)
    assert restored.cost_usd == pytest.approx(0.03)
    assert restored.cost_total == pytest.approx(0.03)
