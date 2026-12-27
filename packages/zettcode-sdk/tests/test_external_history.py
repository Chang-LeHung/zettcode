"""Exercise the host and its persistent history without a vendor SDK or broker process."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from zettcode.broker.models import Incoming
from zettcode.broker.protocol import VIA_USER, PeerInfo
from zettcode.daemon import external, state
from zettcode.daemon.external_usage import ExternalUsage
from zettcode.daemon.run import EXIT_OK, EXIT_UNUSABLE, Options
from zettcode.harness import (
    ApprovalDecision,
    ApprovalRequest,
    AssistantText,
    Capabilities,
    Conversation,
    Harness,
    OpenOptions,
    Prompt,
    QuestionOption,
    QuestionRequest,
    ToolCall,
    ToolOutcome,
    TurnEnd,
    TurnEvent,
    TurnTelemetry,
    UserQuestion,
)
from zettcode.modes import MODE_FOLLOWUP, MODE_STEER
from zettcode.sdk.daemons import daemon_history_page
from zettcode.sdk.external_history import ExternalHistory, HistoryEvent
from zettcode.sdk.types import DIRECT_FAILED

SESSION_ID = "00112233-4455-6677-8899-aabbccddeeff"
HANDLE = "vendor:conversation/session?opaque=1"
requires_read_only_daemon = pytest.mark.skipif(os.name == "nt", reason="read-only daemons cannot launch on Windows")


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


class _InteractiveHarness(_Harness):
    capabilities = Capabilities(
        resume=True,
        user_questions=True,
        daemon_read_only=True,
        daemon_workspace_write=True,
        daemon_plan=True,
        daemon_messaging=True,
        resume_after_first_turn=True,
        text_only=True,
    )


class _ConfirmingConversation(_Conversation):
    """A vendor that names the model only in a turn's telemetry, as Claude Code does."""

    def __init__(self, handle: str | None, model: str | None) -> None:
        super().__init__(handle)
        self.model = model

    async def turn(self, prompt: Prompt) -> AsyncIterator[TurnEvent]:
        self.prompts.put_nowait(prompt)
        answer = await self.answers.get()
        self._handle = HANDLE
        yield AssistantText(answer)
        yield TurnEnd(answer, telemetry=TurnTelemetry(model=self.model))


class _ConfirmingHarness(_Harness):
    def __init__(self, model: str | None) -> None:
        super().__init__()
        self.model = model

    @asynccontextmanager
    async def open(self, options: OpenOptions) -> AsyncIterator[Conversation]:
        conversation = _ConfirmingConversation(options.resume_handle, self.model)
        self.opened.put_nowait((options, conversation))
        yield conversation


def _message(text: str, *, mode: str = MODE_FOLLOWUP) -> Incoming:
    return Incoming(PeerInfo("peer-id", "peer", "Peer", "", "idle"), text, 4, VIA_USER, direct=True, mode=mode)


@requires_read_only_daemon
@pytest.mark.parametrize("permission", ["read-only", "workspace-write"])
@pytest.mark.parametrize("mode", ["default", "plan"])
@pytest.mark.parametrize("saved_messaging", [None, False, True])
async def test_interactive_daemon_modes_and_exact_resume(tmp_path, monkeypatch, permission, mode, saved_messaging):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setattr(external, "_stop_on_signals", lambda _: None)
    monkeypatch.setattr(external, "uuid4", lambda: UUID(SESSION_ID))
    harness = _InteractiveHarness()
    resume = None if saved_messaging is None else SESSION_ID
    options = Options(tmp_path, "t", session=resume, permission=permission, harness=harness.id, collaboration_mode=mode)
    daemon = external.ExternalDaemon(options, SESSION_ID, harness)
    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: daemon)
    monkeypatch.setattr(daemon.broker, "connect", AsyncMock())
    monkeypatch.setattr(daemon.broker, "close", AsyncMock())
    if resume is not None:
        external.claim_workspace(daemon.history.path.parent.parent, tmp_path)
        daemon.history.initialize(SESSION_ID, harness.id, None)
        daemon.history.begin(Prompt("previous turn"), sender="peer", via=VIA_USER, group="")
        daemon.history.set_resume_handle(HANDLE, daemon_messaging=saved_messaging)

    async def ready():
        while not daemon.accepting:
            await asyncio.sleep(0)

    worker = asyncio.create_task(external.serve_external(options, harness))
    try:
        opening, _ = await asyncio.wait_for(harness.opened.get(), 2)
        await asyncio.wait_for(ready(), 2)
        assert opening.workspace_write is (permission == "workspace-write")
        assert opening.vendor_managed_tools and not opening.operator_approval
        assert opening.collaboration_mode == mode
        assert opening.resuming is opening.has_turns is (resume is not None)
        assert opening.resume_handle == (HANDLE if resume is not None else None)
        expected = () if saved_messaging is False else ("list_sessions", "list_groups", "send_message")
        assert tuple(tool.name for tool in opening.tools) == expected
        assert (opening.request_approval is not None) is opening.workspace_write
        assert (opening.request_question is not None) is (mode == "plan")
        daemon.active = _message("current turn")
        request_choice = AsyncMock(return_value=1)
        monkeypatch.setattr(daemon.broker, "request_choice", request_choice)
        if opening.request_approval is not None:
            opening.begin_interaction()
            details = '{"command": ["echo", "literal\\\\ntext"]}\n'
            request = ApprovalRequest(SESSION_ID, "approval", "Review once", details, "/workspace")
            assert await opening.request_approval(request) is ApprovalDecision.ALLOW_ONCE
            choice = request_choice.await_args.args[0]
            assert choice.title == request.action and choice.approval
            assert choice.body == 'Working directory: "/workspace"\n\n' + details
        if opening.request_question is not None:
            opening.begin_interaction()
            request_choice.return_value = "not an option"
            question = UserQuestion("Select", "Which?", (QuestionOption("One"),), allow_text=False)
            request = QuestionRequest(SESSION_ID, "question", (question,))
            assert await opening.request_question(request) is None
            assert request_choice.await_args.args[0].allow_text is False
            request_choice.return_value = 0
            assert await opening.request_question(request) == ((0,),)
    finally:
        daemon.stopping.set()
        assert await asyncio.wait_for(worker, 2) == EXIT_OK
    assert daemon.record.state.permission == permission
    assert daemon.record.state.collaboration_mode == mode
    assert daemon.history.has_daemon_messaging() is (saved_messaging is not False)


@pytest.mark.parametrize("revoke", ["steer", "followup", "stop", "withdrawn", None])
async def test_codex_host_revokes_an_answer_after_broker_return_before_commit(tmp_path, monkeypatch, revoke):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    harness = _InteractiveHarness()
    daemon = external.ExternalDaemon(Options(tmp_path, "t", permission="workspace-write"), SESSION_ID, harness)
    daemon.accepting = True
    daemon.active = _message("current turn")
    daemon.record.save(replace(daemon.initial, status="working"))
    monkeypatch.setattr(daemon.broker, "request_choice", AsyncMock(return_value=1))
    request = ApprovalRequest(SESSION_ID, "approval", "Review once", '{"command": "/bin/echo fixture"}', "/tmp")
    daemon.begin_interaction()
    assert await daemon.approve_tool(request) is ApprovalDecision.ALLOW_ONCE
    assert daemon.choice_task is None  # Broker no longer has a pending choice to retract.

    released = asyncio.Event()
    sent = []

    async def deferred_transport():
        await released.wait()
        return await asyncio.to_thread(daemon.commit_interaction, lambda: sent.append(True))

    commit = asyncio.create_task(deferred_transport())
    if revoke == "stop":
        daemon.stopping.set()
    elif revoke == "withdrawn":
        assert not daemon.commit_interaction(None)
        assert daemon.take(_message("new request", mode=MODE_FOLLOWUP)).accepted
        assert not daemon.steer.is_set()
        commit.cancel()  # Vendor retirement also drops the pending send.
        with pytest.raises(asyncio.CancelledError):
            await commit
        assert not sent
        return
    elif revoke is not None:
        assert daemon.take(_message("new request", mode=revoke)).accepted
        assert daemon.steer.is_set()
    released.set()
    assert (await commit) is (revoke is None)
    assert sent == ([True] if revoke is None else [])


async def test_withdrawn_codex_choice_does_not_interrupt_followups_during_broker_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    harness = _InteractiveHarness()
    daemon = external.ExternalDaemon(Options(tmp_path, "t", permission="workspace-write"), SESSION_ID, harness)
    daemon.accepting = True
    daemon.active = _message("current turn")
    daemon.record.save(replace(daemon.initial, status="working"))
    shown, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def display(_choice):
        shown.set()
        try:
            await asyncio.Future()
        finally:
            cleaning.set()
            await release.wait()

    monkeypatch.setattr(daemon.broker, "request_choice", display)
    request = ApprovalRequest(SESSION_ID, "id", "Review once", "fixture")
    daemon.begin_interaction()
    pending = asyncio.create_task(daemon.approve_tool(request))
    try:
        await shown.wait()
        daemon.commit_interaction(None)
        pending.cancel()
        await cleaning.wait()
        assert daemon.choice_task is not None
        assert daemon.take(_message("queued followup")).accepted
        assert daemon.followups and not daemon.steer.is_set()
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)

    daemon.begin_interaction()
    daemon.commit_interaction(None)
    assert await daemon.approve_tool(request) is ApprovalDecision.DENY  # Host dispatch lost the withdrawal race.


@pytest.mark.skipif(os.name != "nt", reason="checks the daemon cleanup gate on Windows")
@pytest.mark.parametrize("permission", ["read-only", "workspace-write"])
async def test_windows_refuses_interactive_daemon_before_construction(tmp_path, monkeypatch, capsys, permission):
    harness = _InteractiveHarness()
    options = Options(tmp_path, "t", harness=harness.id, permission=permission, collaboration_mode="plan")
    daemon = Mock()
    monkeypatch.setattr(external, "ExternalDaemon", daemon)

    assert await external.serve_external(options, harness) == EXIT_UNUSABLE
    assert "the daemon cannot guarantee App Server cleanup" in capsys.readouterr().err
    daemon.assert_not_called()
    assert harness.opened.empty()


@requires_read_only_daemon
async def test_exact_resume_does_not_replace_a_thread_with_a_missing_handle(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setattr(external, "_stop_on_signals", lambda _: None)
    harness = _InteractiveHarness()
    options = Options(tmp_path, "t", session=SESSION_ID, harness=harness.id, permission="workspace-write")
    journal = external.history_for(state.Registry(), str(tmp_path), SESSION_ID)
    external.claim_workspace(journal.path.parent.parent, tmp_path)
    journal.initialize(SESSION_ID, harness.id, None)
    journal.begin(Prompt("previous turn"), sender="peer", via=VIA_USER, group="")

    assert await external.serve_external(options, harness) == EXIT_UNUSABLE
    assert "refusing to create a replacement" in capsys.readouterr().err
    assert harness.opened.empty()
    assert journal.has_turns()


async def _accepting(daemon: external.ExternalDaemon) -> None:
    # The adapter yields before the host finishes startup and admits broker messages.
    while not daemon.accepting:
        await asyncio.sleep(0.001)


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
            HistoryEvent(
                turn,
                "user",
                {"text": text, "images": [], "sender": "peer", "via": VIA_USER, "group": "", "sender_id": "peer-id"},
            ),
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


async def test_a_turn_observes_only_the_model_the_vendor_confirmed(tmp_path, monkeypatch):
    """The request never moves; only the display observation follows a confirmed turn."""
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    harness = _Harness()
    options = Options(tmp_path, "token", model="requested", permission="deny", harness=harness.id)
    daemon = external.ExternalDaemon(options, SESSION_ID, harness)
    daemon.history.initialize(SESSION_ID, harness.id, options.model, handle=HANDLE)
    assert daemon.history.summary(SESSION_ID).effective_model is None

    async def turn(model: str | None, *, telemetry: bool = True) -> None:
        conversation = _ConfirmingConversation(HANDLE, model) if telemetry else _Conversation(HANDLE)
        conversation.answers.put_nowait("answer")
        await daemon.turn(conversation, _message("prompt"))

    await turn("vendor-x")
    saved = daemon.history.summary(SESSION_ID)
    assert (saved.model, saved.effective_model) == ("requested", "vendor-x")
    assert daemon.broker.model == "vendor-x"
    # A turn that cannot identify its model changes neither the request nor the observation.
    await turn(None)
    assert daemon.history.summary(SESSION_ID).effective_model == "vendor-x"
    # Nor does a turn with no telemetry at all.
    await turn(None, telemetry=False)
    assert daemon.history.summary(SESSION_ID).effective_model == "vendor-x"
    assert daemon.broker.model == "vendor-x"
    # A turn that confirms another model replaces the observation, never the request.
    await turn("vendor-y")
    saved = daemon.history.summary(SESSION_ID)
    assert (saved.model, saved.effective_model) == ("requested", "vendor-y")
    assert daemon.broker.model == "vendor-y"
    assert [event.turn for event in daemon.history.events() if event.kind == "end"] == [1, 2, 3, 4]


def test_an_effective_model_is_saved_once_and_only_for_a_daemon(tmp_path):
    history = ExternalHistory(tmp_path / "events.jsonl")
    history.initialize(SESSION_ID, "agy", None, handle=HANDLE)
    history.set_effective_model("vendor-x")
    metadata = history.path.with_name("events.jsonl.meta.json")
    written = metadata.stat()
    assert history.effective_model() == "vendor-x"
    assert history.summary(SESSION_ID).model is None, "an observation is not the requested selection"
    history.set_effective_model("vendor-x")
    again = metadata.stat()
    assert (again.st_ino, again.st_mtime_ns) == (written.st_ino, written.st_mtime_ns)

    # The interactive binding has no display observation; its model is what it opens with.
    foreground = ExternalHistory(tmp_path / "interactive.jsonl")
    foreground.initialize("interactive", "claude-code", "vendor-x", foreground=True, handle=HANDLE)
    before = foreground.path.with_name("interactive.jsonl.meta.json").read_bytes()
    with pytest.raises(ValueError, match="only a daemon journal"):
        foreground.set_effective_model("vendor-y")
    assert foreground.path.with_name("interactive.jsonl.meta.json").read_bytes() == before


@pytest.mark.parametrize(
    ("requested", "resume_model", "opened"),
    [(None, None, None), ("vendor-a", None, "vendor-a"), ("vendor-a", "vendor-a", "vendor-a")],
)
async def test_a_resumed_daemon_opens_on_its_request_and_shows_the_observed_model(
    tmp_path, monkeypatch, requested, resume_model, opened
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    monkeypatch.setattr(external, "_stop_on_signals", lambda _: None)
    monkeypatch.setattr(external, "uuid4", lambda: UUID(SESSION_ID))
    harness = _ConfirmingHarness("vendor-b")
    options = Options(workspace, "token", model=requested, permission="deny", harness=harness.id)
    resuming = replace(options, session=SESSION_ID, token="second", model=resume_model)
    first = external.ExternalDaemon(options, SESSION_ID, harness)
    resumed = external.ExternalDaemon(resuming, SESSION_ID, harness)
    daemons = iter((first, resumed))
    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: next(daemons))
    replies: asyncio.Queue[tuple[Incoming, str]] = asyncio.Queue()

    async def reply(message, text):
        replies.put_nowait((message, text))

    for daemon in (first, resumed):
        monkeypatch.setattr(daemon.broker, "connect", AsyncMock())
        monkeypatch.setattr(daemon.broker, "close", AsyncMock())
        monkeypatch.setattr(daemon.broker, "reply", reply)

    worker = asyncio.create_task(external.serve_external(options, harness))
    try:
        opening, conversation = await asyncio.wait_for(harness.opened.get(), 2)
        assert (opening.model, opening.resuming) == (requested, False)
        await asyncio.wait_for(_accepting(first), 2)
        message = _message("first")
        assert first.take(message).accepted
        assert await asyncio.wait_for(conversation.prompts.get(), 2) == Prompt(message.text)
        conversation.answers.put_nowait("answer")
        assert await asyncio.wait_for(replies.get(), 2) == (message, "answer")
    finally:
        first.stopping.set()
        assert await asyncio.wait_for(worker, 2) == EXIT_OK

    journal = ExternalHistory(first.history.path)
    saved = journal.summary(SESSION_ID)
    assert (saved.model, saved.effective_model) == (requested, "vendor-b")
    assert journal.resume_handle() == HANDLE

    # The vendor reports another model for the resumed turn, so the observation follows it.
    harness.model = "vendor-a"
    worker = asyncio.create_task(external.serve_external(resuming, harness))
    try:
        opening, conversation = await asyncio.wait_for(harness.opened.get(), 2)
        assert (opening.model, opening.resuming, opening.resume_handle) == (opened, True, HANDLE)
        await asyncio.wait_for(_accepting(resumed), 2)
        # The record shows what the vendor reported, before the resumed conversation runs another turn.
        assert state.State.load(resumed.record.folder).model == "vendor-b"
        assert resumed.broker.model == "vendor-b"
        assert [event.turn for event in journal.events() if event.kind == "user"] == [1]
        assert journal.summary(SESSION_ID).model == requested, "resume never rewrites the request"
        message = _message("after resume")
        assert resumed.take(message).accepted
        assert await asyncio.wait_for(conversation.prompts.get(), 2) == Prompt(message.text)
        conversation.answers.put_nowait("answer")
        assert await asyncio.wait_for(replies.get(), 2) == (message, "answer")
    finally:
        resumed.stopping.set()
        assert await asyncio.wait_for(worker, 2) == EXIT_OK

    saved = journal.summary(SESSION_ID)
    assert (saved.model, saved.effective_model) == (requested, "vendor-a")
    assert resumed.broker.model == "vendor-a"


async def test_a_new_request_is_shown_until_a_turn_confirms_another(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    monkeypatch.setattr(external, "_stop_on_signals", lambda _: None)
    harness = _ConfirmingHarness("vendor-y")
    resuming = Options(workspace, "token", model="vendor-x", permission="deny", harness=harness.id, session=SESSION_ID)
    daemon = external.ExternalDaemon(resuming, SESSION_ID, harness)
    journal = daemon.history
    journal.initialize(SESSION_ID, harness.id, "vendor-a", handle=HANDLE)
    journal.append(journal.begin(Prompt("saved prompt"), sender="peer", via=VIA_USER, group=None), "end", text="old")
    journal.set_effective_model("vendor-b")

    @asynccontextmanager
    async def open_harness(opening):
        assert (opening.model, opening.resuming, opening.resume_handle) == ("vendor-x", True, HANDLE)
        yield _ConfirmingConversation(opening.resume_handle, harness.model)

    async def work(conversation):
        assert daemon.accepting
        # The new request is what the reader asked for, and the old observation is gone with the old selection.
        saved = journal.summary(SESSION_ID)
        assert (saved.model, saved.effective_model) == ("vendor-x", None)
        assert state.State.load(daemon.record.folder).model == "vendor-x"
        conversation.answers.put_nowait("answer")
        await daemon.turn(conversation, _message("after the request"))
        daemon.stopping.set()

    monkeypatch.setattr(harness, "open", open_harness)
    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: daemon)
    monkeypatch.setattr(daemon.broker, "connect", AsyncMock())
    monkeypatch.setattr(daemon.broker, "close", AsyncMock())
    monkeypatch.setattr(daemon.broker, "reply", AsyncMock())
    monkeypatch.setattr(daemon, "work", work)
    assert await external.serve_external(resuming, harness) == EXIT_OK
    saved = journal.summary(SESSION_ID)
    assert (saved.model, saved.effective_model) == ("vendor-x", "vendor-y")
    assert daemon.broker.model == "vendor-y"


async def test_a_failed_observation_write_leaves_the_turn_unconfirmed(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    harness = _Harness()
    options = Options(tmp_path, "token", model="requested", permission="deny", harness=harness.id)
    daemon = external.ExternalDaemon(options, SESSION_ID, harness)
    daemon.history.initialize(SESSION_ID, harness.id, options.model, handle=HANDLE)
    daemon.mark("starting", starting=True)
    daemon.accepting = True
    monkeypatch.setattr(daemon.broker, "reply", AsyncMock())

    original = ExternalHistory._save_metadata

    def failing(history: ExternalHistory, metadata) -> None:
        if metadata.effective_model is not None:
            raise OSError("no space left")
        original(history, metadata)

    monkeypatch.setattr(ExternalHistory, "_save_metadata", failing)
    conversation = _ConfirmingConversation(HANDLE, "vendor-x")
    conversation.answers.put_nowait("answer")
    message = _message("prompt")
    assert daemon.take(message).accepted
    await asyncio.wait_for(daemon.work(conversation), 2)

    # The turn never committed: no end event, no new observation, and the sender was told it failed.
    assert daemon.history.effective_model() is None
    assert [event.kind for event in daemon.history.events()] == ["open", "user", "assistant"]
    ((sent, text),) = (call.args for call in daemon.broker.reply.await_args_list)
    assert sent.text == message.text and text.startswith(DIRECT_FAILED) and "no space left" not in text


def test_an_observation_without_a_recorded_end_is_display_only(tmp_path):
    """A process that dies between the observation and the end leaves no committed turn or reopen input."""
    history = ExternalHistory(tmp_path / "events.jsonl")
    history.initialize(SESSION_ID, "agy", "vendor-a", handle=HANDLE)
    history.begin(Prompt("died mid-turn"), sender="peer", via=VIA_USER, group=None)
    history.set_effective_model("vendor-b")
    assert [event.kind for event in history.events()] == ["open", "user"]
    assert history.effective_model() == "vendor-b"
    assert history.summary(SESSION_ID).model == "vendor-a", "the request still opens the conversation"


@pytest.mark.parametrize(("resume_model", "opened"), [(None, "reported-model"), ("vendor-z", "vendor-z")])
async def test_a_daemon_with_no_journal_inherits_the_displaced_records_model(
    tmp_path, monkeypatch, resume_model, opened
):
    """A permitted pre-journal resume falls back to the descriptor, unless `--model` names one."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    monkeypatch.setattr(external, "_stop_on_signals", lambda _: None)
    harness = _ConfirmingHarness("vendor-x")
    resuming = Options(
        workspace, "token", model=resume_model, permission="deny", harness=harness.id, session=SESSION_ID
    )
    daemon = external.ExternalDaemon(resuming, SESSION_ID, harness)
    # A previous owner committed its configuration but failed before its journal could say what it asked for.
    daemon.record.save(replace(daemon.initial, pid=0, model="reported-model", status="idle", token="previous"))

    @asynccontextmanager
    async def open_harness(opening):
        assert (opening.model, opening.resuming, opening.resume_handle) == (opened, True, None)
        yield _ConfirmingConversation(None, "vendor-x")

    async def work(_conversation):
        daemon.stopping.set()

    monkeypatch.setattr(harness, "open", open_harness)
    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: daemon)
    monkeypatch.setattr(daemon.broker, "connect", AsyncMock())
    monkeypatch.setattr(daemon.broker, "close", AsyncMock())
    monkeypatch.setattr(daemon, "work", work)
    assert await external.serve_external(resuming, harness) == EXIT_OK
    assert daemon.history.summary(SESSION_ID).model == opened


def test_a_missing_metadata_file_is_never_treated_as_a_pre_journal_daemon(tmp_path):
    """Only a journal that never existed permits the descriptor fallback; a read-only resume needs the journal."""
    history = ExternalHistory(tmp_path / "events.jsonl")
    with pytest.raises(ValueError, match="metadata is missing; refusing to recreate it"):
        history.daemon_resume("session", "fake", require_existing=True)
    history.path.touch()
    with pytest.raises(ValueError, match="metadata is missing; refusing to recreate it"):
        history.daemon_resume("session", "fake", require_existing=False)
    assert not history.path.with_name("events.jsonl.meta.json").exists()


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


async def test_external_daemon_turn_publishes_measured_speed_and_model_calls(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    harness = _Harness()
    options = Options(tmp_path, "token", model="requested", permission="deny", harness=harness.id)
    daemon = external.ExternalDaemon(options, SESSION_ID, harness)
    daemon.history.initialize(SESSION_ID, harness.id, options.model, handle=HANDLE)
    daemon.mark("starting", starting=True)

    class Timed(_Conversation):
        async def turn(self, prompt):
            self.prompts.put_nowait(prompt)
            self._handle = HANDLE
            yield AssistantText("done")
            yield TurnEnd(
                "done",
                telemetry=TurnTelemetry(
                    model="vendor-x",
                    input_tokens=100,
                    cached_input_tokens=50,
                    output_tokens=40,
                    generation_seconds=2.0,
                    requests=3,
                ),
            )

    await daemon.turn(Timed(HANDLE), _message("prompt"))
    daemon.mark("idle")
    record = state.State.load(daemon.record.folder)
    assert record is not None and record.status == "idle"
    assert (record.input_tokens, record.output_tokens) == (100, 40)
    assert (record.output_rate, record.requests) == (20.0, 3)
    snapshot, gap = daemon.history.latest_daemon_usage()
    assert not gap and snapshot is not None
    restored = ExternalUsage.from_wire(snapshot)
    assert (restored.output_rate, restored.requests) == (20.0, 3)
    # A resumed daemon that restores the usage snapshot republishes its speed and model calls on mark.
    daemon.usage = ExternalUsage()
    daemon.mark("idle")
    cleared = state.State.load(daemon.record.folder)
    assert cleared is not None and (cleared.output_rate, cleared.requests) == (None, None)
    daemon.usage = restored
    daemon.mark("idle")
    restored_record = state.State.load(daemon.record.folder)
    assert restored_record is not None
    assert (restored_record.output_rate, restored_record.requests) == (20.0, 3)


async def test_external_daemon_pairs_claude_cumulative_api_time_across_a_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    harness = _Harness()
    options = Options(tmp_path, "token", model="requested", permission="deny", harness=harness.id)
    daemon = external.ExternalDaemon(options, SESSION_ID, harness)
    daemon.usage = ExternalUsage(complete=True)
    daemon.history.initialize(SESSION_ID, harness.id, options.model, handle=HANDLE)
    daemon.mark("starting", starting=True)

    class Cumulative(_Conversation):
        async def turn(self, prompt):
            self.prompts.put_nowait(prompt)
            self._handle = HANDLE
            yield AssistantText("done")
            total, made, calls = (2.0, 40, 3) if prompt.text == "first" else (3.0, 20, 1)
            yield TurnEnd(
                "done",
                telemetry=TurnTelemetry(
                    model="vendor-x",
                    input_tokens=100,
                    cached_input_tokens=0,
                    output_tokens=made,
                    generation_total_seconds=total,
                    requests=calls,
                ),
            )

    await daemon.turn(Cumulative(HANDLE), _message("first"))
    daemon.mark("idle")
    record = state.State.load(daemon.record.folder)
    assert record is not None and (record.output_rate, record.requests) == (20.0, 3)
    snapshot, gap = daemon.history.latest_daemon_usage()
    assert not gap and snapshot is not None
    restored = ExternalUsage.from_wire(snapshot)
    assert (restored.timed_output, restored.seconds, restored.generation_total) == (40, 2.0, 2.0)
    # A resumed daemon restores the cumulative baseline, so the next turn adds only its positive increase.
    daemon.usage = restored
    await daemon.turn(Cumulative(HANDLE), _message("second"))
    daemon.mark("idle")
    record = state.State.load(daemon.record.folder)
    assert record is not None and (record.output_rate, record.requests) == (20.0, 4)
    final, gap = daemon.history.latest_daemon_usage()
    assert not gap and final is not None
    final_usage = ExternalUsage.from_wire(final)
    assert (final_usage.timed_output, final_usage.seconds, final_usage.generation_total, final_usage.requests) == (
        60,
        3.0,
        3.0,
        4,
    )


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
