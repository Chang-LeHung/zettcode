"""Exercise the host and its persistent history without a vendor SDK or broker process."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import UUID

from zettcode.broker.models import Incoming
from zettcode.broker.protocol import VIA_USER, PeerInfo
from zettcode.daemon import external, state
from zettcode.daemon.run import EXIT_OK, EXIT_UNUSABLE, Options
from zettcode.harness import (
    AssistantText,
    Capabilities,
    Conversation,
    Harness,
    OpenOptions,
    Prompt,
    ToolCall,
    ToolOutcome,
    TurnEnd,
    TurnEvent,
    TurnTelemetry,
)
from zettcode.modes import MODE_FOLLOWUP, MODE_STEER
from zettcode.sdk.daemons import daemon_history_page
from zettcode.sdk.external_history import ExternalHistory, HistoryEvent

SESSION_ID = "00112233-4455-6677-8899-aabbccddeeff"
HANDLE = "vendor:conversation/session?opaque=1"


class _Conversation(Conversation):
    def __init__(self, handle: str | None) -> None:
        self._handle = handle
        self.prompts: asyncio.Queue[Prompt] = asyncio.Queue()
        self.answers: asyncio.Queue[str] = asyncio.Queue()

    @property
    def resume_handle(self) -> str | None:
        return self._handle

    async def turn(self, prompt: Prompt) -> AsyncIterator[TurnEvent]:
        self.prompts.put_nowait(prompt)
        answer = await self.answers.get()
        self._handle = HANDLE
        yield AssistantText(answer)
        yield ToolCall("first", "send_message", {"to": "peer", "text": answer})
        yield ToolCall("second", "list_sessions", {})
        yield ToolOutcome("second", "Peer")
        yield ToolOutcome("first", "Not delivered", error=True)
        yield TurnEnd(answer)


class _Harness(Harness):
    id = "fake-harness"
    title = "Fake Harness"
    capabilities = Capabilities(resume=True)

    def __init__(self) -> None:
        self.opened: asyncio.Queue[tuple[OpenOptions, _Conversation]] = asyncio.Queue()

    @asynccontextmanager
    async def open(self, options: OpenOptions) -> AsyncIterator[Conversation]:
        conversation = _Conversation(options.resume_handle)
        self.opened.put_nowait((options, conversation))
        yield conversation


def _message(text: str, *, mode: str = MODE_FOLLOWUP) -> Incoming:
    return Incoming(PeerInfo("peer-id", "peer", "Peer", "", "idle"), text, 4, VIA_USER, direct=True, mode=mode)


async def test_external_daemon_refuses_a_held_journal_writer_lock(tmp_path, monkeypatch, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    monkeypatch.setattr(external, "_stop_on_signals", lambda _: None)
    monkeypatch.setattr(external, "uuid4", lambda: UUID(SESSION_ID))
    harness = _Harness()
    options = Options(workspace, None, permission="deny", harness=harness.id)
    daemon = external.ExternalDaemon(options, SESSION_ID, harness)
    lock = daemon.history.writer_lock()
    # Claim the same workspace the daemon will use before the lock creates the session directory.
    external.claim_workspace(daemon.history.path.parent.parent, workspace)
    assert lock.acquire()
    try:
        assert await external.serve_external(options, harness) == EXIT_UNUSABLE
        assert "already has a writer" in capsys.readouterr().err
        assert harness.opened.empty() and not daemon.history.path.exists()
    finally:
        lock.release()


async def test_external_daemon_queues_without_interrupt_and_reopens_history(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    monkeypatch.setattr(external, "_stop_on_signals", lambda _: None)
    monkeypatch.setattr(external, "uuid4", lambda: UUID(SESSION_ID))

    harness = _Harness()
    options = Options(workspace, "first", permission="deny", harness=harness.id, system_prompt="Review only.")
    first = external.ExternalDaemon(options, SESSION_ID, harness)
    reopening = replace(options, session=SESSION_ID, token="second")
    second = external.ExternalDaemon(reopening, SESSION_ID, harness)
    daemons = iter((first, second))
    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: next(daemons))
    replies: asyncio.Queue[tuple[Incoming, str]] = asyncio.Queue()

    async def reply(message, text):
        replies.put_nowait((message, text))

    for daemon in (first, second):
        monkeypatch.setattr(daemon.broker, "connect", AsyncMock())
        monkeypatch.setattr(daemon.broker, "close", AsyncMock())
        monkeypatch.setattr(daemon.broker, "reply", reply)

    async def finish(conversation, message):
        answer = f"answer to {message.text}"
        conversation.answers.put_nowait(answer)
        assert await asyncio.wait_for(replies.get(), 2) == (message, answer)

    async def wait_until_accepting(daemon):
        # The adapter yields before the host finishes startup and admits broker messages.
        while not daemon.accepting:
            await asyncio.sleep(0.001)

    worker = asyncio.create_task(external.serve_external(options, harness))
    try:
        opening, conversation = await asyncio.wait_for(harness.opened.get(), 2)
        assert opening.session_id == SESSION_ID and opening.resume_handle is None and not opening.resuming
        assert opening.instructions.endswith("\n\nReview only.")
        await asyncio.wait_for(wait_until_accepting(first), 2)
        contender = first.history.writer_lock()
        assert not contender.acquire(), "the daemon holds the writer lock for its entire lifetime"
        active, followup, steer = _message("active"), _message("followup"), _message("steer", mode=MODE_STEER)
        assert first.take(active).disposition == "started"
        assert await asyncio.wait_for(conversation.prompts.get(), 2) == Prompt(active.text)
        assert first.take(followup).disposition == "queued"
        assert first.take(steer).disposition == "queued"
        await finish(conversation, active)
        for message in (steer, followup):
            assert await asyncio.wait_for(conversation.prompts.get(), 2) == Prompt(message.text)
            await finish(conversation, message)
    finally:
        first.stopping.set()
        assert await asyncio.wait_for(worker, 2) == EXIT_OK

    def turn_events(turn: int, text: str) -> list[HistoryEvent]:
        answer = f"answer to {text}"
        return [
            HistoryEvent(turn, "user", {"text": text, "images": [], "sender": "peer", "via": VIA_USER, "group": ""}),
            HistoryEvent(turn, "assistant", {"text": answer}),
            HistoryEvent(
                turn,
                "tool_call",
                {"call_id": "first", "name": "send_message", "arguments": {"to": "peer", "text": answer}},
            ),
            HistoryEvent(turn, "tool_call", {"call_id": "second", "name": "list_sessions", "arguments": {}}),
            HistoryEvent(turn, "tool_result", {"call_id": "second", "text": "Peer", "error": False}),
            HistoryEvent(turn, "tool_result", {"call_id": "first", "text": "Not delivered", "error": True}),
            HistoryEvent(turn, "end", {"text": answer, "error": None, "interrupted": False}),
        ]

    saved = [HistoryEvent(0, "open", {"model": None})]
    for turn, text in enumerate(("active", "steer", "followup"), 1):
        saved.extend(turn_events(turn, text))
    journal = ExternalHistory(first.history.path)
    assert journal.resume_handle() == HANDLE
    assert list(journal.events()) == saved

    worker = asyncio.create_task(external.serve_external(reopening, harness))
    try:
        opening, conversation = await asyncio.wait_for(harness.opened.get(), 2)
        assert opening.resuming and opening.session_id == SESSION_ID and opening.resume_handle == HANDLE
        await asyncio.wait_for(wait_until_accepting(second), 2)
        resumed = _message("resumed")
        assert second.take(resumed).disposition == "started"
        assert await asyncio.wait_for(conversation.prompts.get(), 2) == Prompt(resumed.text)
        await finish(conversation, resumed)
    finally:
        second.stopping.set()
        assert await asyncio.wait_for(worker, 2) == EXIT_OK

    assert journal.resume_handle() == HANDLE
    expected = [*saved, HistoryEvent(0, "open", {"model": None}), *turn_events(4, "resumed")]
    assert list(journal.events()) == expected
    second.record.remove()
    assert state.Registry().find(SESSION_ID) is None
    assert list(journal.events()) == expected

    # The viewer can still read after record deletion, in row order and without mixing in new appends.
    visible = [event for event in expected if event.turn]
    latest = await daemon_history_page(workspace, SESSION_ID, harness.id, limit=4)
    assert latest.events == tuple(visible[-4:]) and latest.older is not None
    journal.begin(Prompt("newer"), sender="peer", via=VIA_USER, group=None)
    older = await daemon_history_page(workspace, SESSION_ID, harness.id, before=latest.older, limit=200)
    assert older.events + latest.events == tuple(visible) and older.older is None


async def test_context_needs_the_turns_own_confirmed_model_but_cache_does_not(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    harness = _Harness()
    options = Options(tmp_path, "token", model="requested", permission="deny", harness=harness.id)
    daemon = external.ExternalDaemon(options, SESSION_ID, harness)
    daemon.history.initialize(SESSION_ID, harness.id, options.model, handle=HANDLE)

    class UnidentifiedReading(_Conversation):
        async def turn(self, prompt):
            yield TurnEnd(
                telemetry=TurnTelemetry(context_tokens=20, context_window=100, input_tokens=20, cached_input_tokens=5)
            )

    await daemon.turn(UnidentifiedReading(HANDLE), _message("prompt"))
    assert daemon.broker.model == "requested"
    assert daemon.usage.context is None and daemon.usage.window is None
    assert daemon.usage.cache.rate == 0.25


async def test_failed_thread_overflow_clears_usage_from_descriptor_and_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    harness = _Harness()
    options = Options(tmp_path, "token", model="requested", permission="deny", harness=harness.id)
    daemon = external.ExternalDaemon(options, SESSION_ID, harness)
    daemon.history.initialize(SESSION_ID, harness.id, options.model, handle=HANDLE)
    daemon.mark("starting", starting=True)
    daemon.accepting = True
    monkeypatch.setattr(daemon.broker, "reply", AsyncMock())

    class Overflow(_Conversation):
        async def turn(self, prompt):
            if prompt.text == "measured":
                yield TurnEnd(telemetry=TurnTelemetry(input_tokens=100, cached_input_tokens=50, thread_totals=True))
            else:
                yield TurnEnd(error="overflow", conversation_closed=True, telemetry=TurnTelemetry(thread_totals=True))

    conversation = Overflow(HANDLE)
    await daemon.turn(conversation, _message("measured"))
    daemon.mark("idle")
    assert state.State.load(daemon.record.folder).session_cache.rate == 0.5
    assert daemon.take(_message("overflow")).accepted
    await asyncio.wait_for(daemon.work(conversation), 2)
    assert state.State.load(daemon.record.folder).session_cache is None
    snapshot, gap = daemon.history.latest_daemon_usage()
    assert not gap and snapshot["cache"] is None


def test_resume_reads_the_latest_usage_snapshot_across_legacy_and_unfinished_turns(tmp_path):
    history = ExternalHistory(tmp_path / "events.jsonl")
    history.initialize(SESSION_ID, "agy", None, handle=HANDLE)
    turn = history.begin(Prompt("measured"), sender="peer", via=VIA_USER, group=None)
    snapshot = {"sent": 120, "made": 20}
    history.append(turn, "end", usage=snapshot)
    assert history.latest_daemon_usage() == (snapshot, False)
    turn = history.begin(Prompt("legacy"), sender="peer", via=VIA_USER, group=None)
    history.append(turn, "end", text="no usage")
    history.initialize(SESSION_ID, "agy", None, handle=HANDLE)
    history.begin(Prompt("interrupted before acknowledgement"), sender="peer", via=VIA_USER, group=None)
    assert history.latest_daemon_usage() == (snapshot, True)
