"""What an external-harness daemon streams to watchers while a vendor turn runs, and what it does not."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import pytest

from broker_helpers import Host, eventually
from zettcode.broker.external import STREAM_BATCH, ExternalSession
from zettcode.broker.models import Incoming
from zettcode.broker.protocol import VIA_USER, PeerInfo
from zettcode.daemon import external
from zettcode.daemon.run import Options
from zettcode.harness import (
    AssistantText,
    Capabilities,
    Conversation,
    Harness,
    OpenOptions,
    PlanUpdate,
    Prompt,
    ReasoningText,
    ToolCall,
    ToolOutcome,
    TurnEnd,
    TurnEvent,
)
from zettcode.modes import MODE_FOLLOWUP

SESSION_ID = "10203040-5060-7080-90a0-b0c0d0e0f000"
WATCHER_ID = "20304050-6070-8090-a0b0-c0d0e0f00000"


class _Harness(Harness):
    id = "fake-harness"
    title = "Fake Harness"
    capabilities = Capabilities()

    @asynccontextmanager
    async def open(self, options: OpenOptions) -> AsyncIterator[Conversation]:
        pytest.fail("the stream tests drive their own conversations")
        yield


class _Conversation(Conversation):
    resume_handle = None

    def __init__(
        self,
        *events: TurnEvent,
        error: BaseException | None = None,
        block: asyncio.Event | None = None,
    ) -> None:
        self.events = events
        self.error = error
        self.block = block
        self.blocking = asyncio.Event()

    async def turn(self, prompt: Prompt) -> AsyncIterator[TurnEvent]:
        for event in self.events:
            yield event
        if self.error is not None:
            raise self.error
        if self.block is not None:
            self.blocking.set()
            await self.block.wait()
            yield TurnEnd("later")


class _GatedConversation(Conversation):
    """A turn that pauses after each piece so a watcher can join and leave between them."""

    resume_handle = None

    def __init__(self) -> None:
        self.first = asyncio.Event()
        self.second = asyncio.Event()
        self.first_gate = asyncio.Event()
        self.second_gate = asyncio.Event()

    async def turn(self, prompt: Prompt) -> AsyncIterator[TurnEvent]:
        yield AssistantText("before any watcher")
        self.first.set()
        await self.first_gate.wait()
        yield AssistantText("while watched")
        self.second.set()
        await self.second_gate.wait()
        yield TurnEnd("late")


def _message(text: str = "go") -> Incoming:
    return Incoming(
        PeerInfo("external:peer-id", "peer", "Peer", "", "idle"), text, 4, VIA_USER, direct=True, mode=MODE_FOLLOWUP
    )


@pytest.fixture
async def broker(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    host = Host(tmp_path / "broker")
    await host.start()
    try:
        yield host
    finally:
        await host.stop()


@asynccontextmanager
async def _daemon(broker: Host) -> AsyncIterator[external.ExternalDaemon]:
    workspace = broker.directory.parent / "ws"
    workspace.mkdir(exist_ok=True)
    harness = _Harness()
    options = Options(workspace, "token", permission="deny", harness=harness.id)
    daemon = external.ExternalDaemon(options, SESSION_ID, harness)
    daemon.mark("starting", starting=True)
    daemon.history.initialize(SESSION_ID, harness.id, options.model)
    daemon.accepting = True
    await daemon.broker.connect()
    try:
        yield daemon
    finally:
        await daemon.broker.close()


@asynccontextmanager
async def _working(daemon: external.ExternalDaemon, conversation: Conversation) -> AsyncIterator[asyncio.Task[None]]:
    worker = asyncio.create_task(daemon.work(conversation))
    try:
        yield worker
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@asynccontextmanager
async def _watcher(
    broker: Host, callback: Callable[[str, dict[str, object]], None] | None = None
) -> AsyncIterator[list[tuple[str, dict[str, object]]]]:
    heard: list[tuple[str, dict[str, object]]] = []

    def hear(session_id: str, event: dict[str, object]) -> None:
        heard.append((session_id, event))
        if callback is not None:
            callback(session_id, event)

    watcher = ExternalSession(WATCHER_ID, "Watcher", directory=broker.directory)
    watcher.on_stream(hear)
    await watcher.connect()
    watcher.watch(SESSION_ID)
    try:
        yield heard
    finally:
        await watcher.close()


async def test_a_turn_streams_begin_text_thinking_tool_tool_end_and_end_in_order(broker):
    journal_at_end: list[str] = []
    async with _daemon(broker) as daemon:
        journal = daemon.history

        def watch(_session_id: str, event: dict[str, object]) -> None:
            if event.get("t") == "end":
                journal_at_end.append([entry.kind for entry in journal.events()][-1])

        async with _watcher(broker, watch) as heard:
            await eventually(lambda: daemon.broker.watched)
            conversation = _Conversation(
                AssistantText("Hello"),
                ReasoningText("thinking hard"),
                ToolCall("c1", "read", {"path": "notes.md"}),
                ToolOutcome("c1", "contents"),
                TurnEnd("Hello"),
            )
            async with _working(daemon, conversation):
                daemon.take(_message("go"))
                await eventually(lambda: any(event.get("t") == "end" for _, event in heard))

    assert heard == [
        (SESSION_ID, {"t": "begin"}),
        (SESSION_ID, {"t": "text", "text": "Hello"}),
        (SESSION_ID, {"t": "thinking"}),
        (SESSION_ID, {"t": "tool", "id": "c1", "name": "read", "brief": "notes.md"}),
        (SESSION_ID, {"t": "tool_end", "id": "c1", "ok": True}),
        (SESSION_ID, {"t": "end"}),
    ]
    assert journal_at_end == ["end"], "the journal's end event is committed before the stream's end"


async def test_a_failing_turn_still_streams_end_and_nothing_after(broker):
    async with _daemon(broker) as daemon, _watcher(broker) as heard:
        await eventually(lambda: daemon.broker.watched)
        conversation = _Conversation(AssistantText("partial"), error=RuntimeError("vendor stream broke"))

        with pytest.raises(RuntimeError, match="vendor stream broke"):
            await daemon.turn(conversation, _message("go"))
        await eventually(lambda: heard and heard[-1][1].get("t") == "end")
        settled = list(heard)
        await asyncio.sleep(STREAM_BATCH * 3)
        assert heard == settled

    assert [event for _, event in heard] == [
        {"t": "begin"},
        {"t": "text", "text": "partial"},
        {"t": "end"},
    ]


async def test_a_cancelled_turn_still_streams_end_and_nothing_after(broker):
    async with _daemon(broker) as daemon, _watcher(broker) as heard:
        await eventually(lambda: daemon.broker.watched)
        conversation = _Conversation(AssistantText("partial"), block=asyncio.Event())
        turn = asyncio.create_task(daemon.turn(conversation, _message("go")))
        try:
            await eventually(lambda: conversation.blocking.is_set())
            turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn
            await eventually(lambda: heard and heard[-1][1].get("t") == "end")
            settled = list(heard)
            await asyncio.sleep(STREAM_BATCH * 3)
            assert heard == settled
        finally:
            if not turn.done():
                turn.cancel()
                await asyncio.gather(turn, return_exceptions=True)

    assert [event for _, event in heard] == [
        {"t": "begin"},
        {"t": "text", "text": "partial"},
        {"t": "end"},
    ]


async def test_nothing_is_streamed_when_nobody_watches(broker):
    async with _daemon(broker) as daemon:
        heard: list[tuple[str, dict[str, object]]] = []
        watcher = ExternalSession(WATCHER_ID, "Watcher", directory=broker.directory)
        watcher.on_stream(lambda session_id, event: heard.append((session_id, event)))
        await watcher.connect()
        try:
            watcher.watch(SESSION_ID)
            await eventually(lambda: daemon.broker.watched)
            watcher.unwatch(SESSION_ID)
            await eventually(lambda: not daemon.broker.watched)

            conversation = _Conversation(
                AssistantText("quiet"),
                ReasoningText("quiet thoughts"),
                ToolCall("c1", "bash", {"command": "ls"}),
                ToolOutcome("c1", "out"),
                TurnEnd("quiet"),
            )
            await daemon.turn(conversation, _message("go"))
            await asyncio.sleep(STREAM_BATCH * 3)

            assert heard == []
            assert daemon.broker._piece is None and daemon.broker._flush is None
            assert [entry.kind for entry in daemon.history.events()] == [
                "open",
                "user",
                "assistant",
                "reasoning",
                "tool_call",
                "tool_result",
                "end",
            ]
        finally:
            await watcher.close()


async def test_failed_or_cancelled_tools_stream_tool_end_not_ok_and_plans_are_not_streamed(broker):
    async with _daemon(broker) as daemon, _watcher(broker) as heard:
        await eventually(lambda: daemon.broker.watched)
        conversation = _Conversation(
            PlanUpdate((("pending", "write the report"),)),
            ToolCall("c1", "bash", {"command": "exit 1"}),
            ToolOutcome("c1", "boom", error=True),
            ToolCall("c2", "read", {"path": "notes.md"}),
            ToolOutcome("c2", None, cancelled=True),
            TurnEnd(""),
        )

        await daemon.turn(conversation, _message("go"))
        await eventually(lambda: heard and heard[-1][1].get("t") == "end")

    assert heard == [
        (SESSION_ID, {"t": "begin"}),
        (SESSION_ID, {"t": "tool", "id": "c1", "name": "bash", "brief": "exit 1"}),
        (SESSION_ID, {"t": "tool_end", "id": "c1", "ok": False}),
        (SESSION_ID, {"t": "tool", "id": "c2", "name": "read", "brief": "notes.md"}),
        (SESSION_ID, {"t": "tool_end", "id": "c2", "ok": False}),
        (SESSION_ID, {"t": "end"}),
    ]


async def test_a_watcher_that_leaves_mid_turn_drops_its_pending_piece_at_end(broker, monkeypatch):
    from zettcode.broker import external as broker_external

    monkeypatch.setattr(broker_external, "STREAM_BATCH", 30.0)
    async with _daemon(broker) as daemon:
        conversation = _GatedConversation()
        turn = asyncio.create_task(daemon.turn(conversation, _message("go")))
        try:
            await eventually(lambda: conversation.first.is_set())
            assert not daemon.broker.watched

            watcher = ExternalSession(WATCHER_ID, "Watcher", directory=broker.directory)
            heard: list[tuple[str, dict[str, object]]] = []
            watcher.on_stream(lambda session_id, event: heard.append((session_id, event)))
            await watcher.connect()
            try:
                watcher.watch(SESSION_ID)
                await eventually(lambda: daemon.broker.watched)
                conversation.first_gate.set()
                await eventually(lambda: conversation.second.is_set())
                assert daemon.broker._piece is not None and daemon.broker._flush is not None
                watcher.unwatch(SESSION_ID)
                await eventually(lambda: not daemon.broker.watched)
            finally:
                await watcher.close()

            conversation.second_gate.set()
            await turn
            assert daemon.broker._piece is None and daemon.broker._flush is None
            await asyncio.sleep(0)
            assert heard == []
        finally:
            if not turn.done():
                turn.cancel()
                await asyncio.gather(turn, return_exceptions=True)
