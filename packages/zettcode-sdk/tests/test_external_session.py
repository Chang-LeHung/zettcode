from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from zettcode.harness import (
    ApprovalCapability,
    AssistantText,
    Capabilities,
    Conversation,
    EffortOption,
    EffortOptions,
    Harness,
    HarnessDescriptor,
    HarnessUnavailable,
    OpenOptions,
    Prompt,
    QuestionOption,
    QuestionRequest,
    TurnEnd,
    TurnEvent,
    UserQuestion,
)
from zettcode.sdk import external_session
from zettcode.sdk.errors import ConfigurationError, SessionLockedError, SessionNotFoundError
from zettcode.sdk.external_session import ForegroundSession, list_foreground_sessions
from zettcode.sdk.harnesses import ExternalBackend, external_backends


class ScriptedConversation(Conversation):
    resume_handle = "opaque:vendor-handle"

    def __init__(self, started: asyncio.Event, release: asyncio.Event) -> None:
        self.started = started
        self.release = release

    async def turn(self, prompt: Prompt) -> AsyncIterator[TurnEvent]:
        yield AssistantText(f"reply to {prompt.text}")
        self.started.set()
        await self.release.wait()
        yield TurnEnd()


class ScriptedHarness(Harness):
    id = "scripted"
    title = "Scripted"
    capabilities = Capabilities(resume=True, select_model=True)

    def __init__(self) -> None:
        self.opened: list[OpenOptions] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    @asynccontextmanager
    async def open(self, options: OpenOptions) -> AsyncIterator[Conversation]:
        self.opened.append(options)
        yield ScriptedConversation(self.started, self.release)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    adapter = ScriptedHarness()
    descriptor = HarnessDescriptor(adapter.id, adapter.title, adapter.capabilities)
    backends = {**external_backends(), adapter.id: ExternalBackend(descriptor, lambda: adapter)}
    monkeypatch.setattr(external_session, "external_backends", lambda: backends)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace, adapter


async def test_saved_binding_is_used_for_every_turn_and_cannot_be_replaced(setup):
    workspace, adapter = setup
    session = ForegroundSession.create(workspace, "scripted", "model-a")
    assert not adapter.opened
    restored = ForegroundSession.read(workspace, session.id)
    assert restored == session
    with pytest.raises(ConfigurationError, match="does not match"):
        await replace(restored, model="model-b").prompt(Prompt("wrong model"))
    adapter.release.set()
    visible = []
    await restored.prompt(Prompt("first"), on_event=visible.append)
    await ForegroundSession.read(workspace, session.id).prompt(Prompt("second"), on_event=visible.append)
    assert visible == [AssistantText("reply to first"), AssistantText("reply to second")]
    first, second = adapter.opened
    assert first.vendor_managed_tools and second.vendor_managed_tools
    assert (first.session_id, first.model, first.resuming, first.resume_handle) == (session.id, "model-a", False, None)
    assert (second.session_id, second.model, second.resuming, second.resume_handle) == (
        session.id,
        "model-a",
        True,
        "opaque:vendor-handle",
    )
    journal = external_session._journal(workspace, session.id)
    expected_turn = ["user", "assistant", "end"]
    assert [event.kind for event in journal.events()] == ["open", *expected_turn, *expected_turn]
    with pytest.raises(ValueError, match="reinitialized"):
        journal.initialize(session.id, session.harness, "model-b")


async def test_effort_is_confirmed_before_and_between_turns_on_the_exact_handle(setup, monkeypatch):
    workspace, adapter = setup
    adapter.capabilities = replace(adapter.capabilities, select_effort=True)
    changes = []
    offered = {"model-a": ("low", "max"), "model-b": ("regular",)}
    confirm = True

    async def effort_options(options):
        changes.append(options)
        levels = offered[options.model]
        if options.effort is not None and options.effort not in levels:
            raise HarnessUnavailable("configuration", "model does not offer this level")
        return EffortOptions(tuple(EffortOption(level) for level in levels), options.effort if confirm else None)

    original = adapter.open

    @asynccontextmanager
    async def open_with_effort(options):
        async with original(options) as conversation:
            if options.effort in offered[options.model]:
                conversation.effective = options.effort
            yield conversation

    monkeypatch.setattr(adapter, "effort_options", effort_options)
    monkeypatch.setattr(adapter, "open", open_with_effort)
    monkeypatch.setattr(
        ScriptedConversation, "confirmed_effort", property(lambda self: getattr(self, "effective", None))
    )
    descriptor = HarnessDescriptor(adapter.id, adapter.title, adapter.capabilities)
    monkeypatch.setattr(
        external_session, "external_backends", lambda: {adapter.id: ExternalBackend(descriptor, lambda: adapter)}
    )
    assert await ForegroundSession.draft_efforts(workspace, adapter.id, "model-b") == EffortOptions(
        (EffortOption("regular"),)
    )
    confirm = False
    with pytest.raises(ConfigurationError, match="did not confirm"):
        await ForegroundSession.create_with_effort(workspace, adapter.id, "model-a", "low")
    assert not list_foreground_sessions(workspace)
    confirm = True
    session = await ForegroundSession.create_with_effort(workspace, adapter.id, "model-a", "low")
    assert changes[-1].resume_handle is None and session.saved_effort() == "low"
    assert not adapter.opened and not session.history().events

    running = asyncio.create_task(session.prompt(Prompt("first")))
    await asyncio.wait_for(adapter.started.wait(), 2)
    with pytest.raises(SessionLockedError, match="busy"):
        await session.use_effort("max")
    adapter.release.set()
    await running
    original_history = session.history()
    restored = ForegroundSession.read(workspace, session.id)
    assert restored.saved_effort() == "low"
    confirm = False
    with pytest.raises(ConfigurationError, match="did not confirm"):
        await restored.use_effort("max")
    with pytest.raises(ConfigurationError, match="does not offer"):
        await restored.use_effort("regular")
    assert restored.saved_effort() == "low" and restored.history() == original_history
    confirm = True
    await restored.use_effort("max")
    assert changes[-1].resume_handle == ScriptedConversation.resume_handle
    assert changes[-1].session_id == session.id and changes[-1].has_turns
    assert restored.saved_effort() == "max" and restored.history() == original_history

    offered["model-a"] = ("low",)
    with pytest.raises(ConfigurationError, match="did not confirm"):
        await restored.prompt(Prompt("do not send"))
    assert restored.history() == original_history and restored.saved_effort() == "max"
    offered["model-a"] = ("low", "max")
    await restored.prompt(Prompt("second"))
    assert adapter.opened[-1].resume_handle == ScriptedConversation.resume_handle
    assert adapter.opened[-1].effort == "max"
    assert [event.payload["text"] for event in restored.history().events if event.kind == "user"] == ["first", "second"]


async def test_old_external_metadata_and_an_adapter_without_effort_keep_default(setup):
    import json

    workspace, adapter = setup
    session = ForegroundSession.create(workspace, adapter.id, "model-a")
    path = external_session._journal(workspace, session.id)._metadata_path
    old = json.loads(path.read_text())
    old.pop("effort")
    path.write_text(json.dumps(old))
    restored = ForegroundSession.read(workspace, session.id)
    assert restored.saved_effort() is None
    with pytest.raises(ConfigurationError, match="does not support selecting"):
        await restored.use_effort("high")
    adapter.release.set()
    await restored.prompt(Prompt("old session"))
    assert adapter.opened[-1].effort is None


@pytest.mark.parametrize("capability, presenter", [(None, True), (ApprovalCapability.FULL, False)])
async def test_foreground_approval_refuses_unsupported_or_missing_presenter(setup, monkeypatch, capability, presenter):
    workspace, adapter = setup
    adapter.capabilities = replace(adapter.capabilities, foreground_approval=capability)
    descriptor = HarnessDescriptor(adapter.id, adapter.title, adapter.capabilities)
    monkeypatch.setattr(
        external_session, "external_backends", lambda: {adapter.id: ExternalBackend(descriptor, lambda: adapter)}
    )
    session = ForegroundSession.create(workspace, adapter.id, "model-a")

    async def unexpected(*args):
        pytest.fail("no approval route was authorized")

    adapter.release.set()
    await session.prompt(Prompt("first"), on_approval=unexpected if presenter else None)
    assert adapter.opened[-1].request_approval is None


@pytest.mark.parametrize(
    "outcome", ["answer", "timeout", "withdraw", "terminal", "partial", "no-capability", "no-presenter"]
)
async def test_foreground_questions_are_bound_to_one_turn(setup, monkeypatch, outcome):
    workspace, adapter = setup
    adapter.capabilities = replace(adapter.capabilities, user_questions=outcome != "no-capability")
    descriptor = HarnessDescriptor(adapter.id, adapter.title, adapter.capabilities)
    monkeypatch.setattr(
        external_session, "external_backends", lambda: {adapter.id: ExternalBackend(descriptor, lambda: adapter)}
    )
    if outcome == "timeout":
        monkeypatch.setattr(external_session, "_QUESTION_TIMEOUT", 0.01)
    session = ForegroundSession.create(workspace, adapter.id, "model-a")
    question = UserQuestion("Heading", "Pick one", (QuestionOption("First"), QuestionOption("Second")))
    request = QuestionRequest(session.id, "vendor-id", (question, question))
    started, dismissed = asyncio.Event(), asyncio.Event()
    replies = []
    exact = ((1,), "  literal, not a label  ")

    async def present(current):
        assert current is request
        started.set()
        try:
            if outcome == "answer":
                return exact
            if outcome == "partial":
                return exact[:1]
            await asyncio.Future()
        finally:
            dismissed.set()

    original_open = adapter.open

    @asynccontextmanager
    async def open_with_questions(options):
        ask = options.request_question
        assert options.vendor_managed_tools and options.request_approval is None and not options.operator_approval
        if outcome in {"no-capability", "no-presenter"}:
            assert ask is None
        else:
            assert ask is not None and await ask(request) is None  # Not active during open.
        async with original_open(options) as connection:
            yield connection
        if ask is not None:
            assert await ask(replace(request, request_id="after-close")) is None
            assert dismissed.is_set()

    async def turn(self, prompt):
        ask = adapter.opened[-1].request_question
        pending = None
        if ask is not None:
            assert await ask(replace(request, session_id="different-session")) is None
            pending = asyncio.create_task(ask(request))
            await asyncio.wait_for(started.wait(), 2)
            assert await ask(request) is None
            if outcome in {"withdraw", "terminal", "timeout"}:
                assert await ask(replace(request, request_id="concurrent")) is None
            if outcome == "withdraw":
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
                assert dismissed.is_set()
                pending = None
            elif outcome != "terminal":
                replies.append(await pending)
                assert dismissed.is_set()
                pending = None
        yield TurnEnd()
        if pending is not None:
            assert await pending is None and dismissed.is_set()
        if ask is not None:
            assert await ask(replace(request, request_id="after-terminal")) is None

    monkeypatch.setattr(adapter, "open", open_with_questions)
    monkeypatch.setattr(ScriptedConversation, "turn", turn)
    await asyncio.wait_for(session.prompt(Prompt("ask"), on_question=None if outcome == "no-presenter" else present), 2)
    assert replies == ([exact] if outcome == "answer" else [None] if outcome in {"timeout", "partial"} else [])
    assert [event.kind for event in session.history().events] == ["user", "end"]


async def test_cancellation_leaves_no_terminal_event_and_releases_the_session_lock(setup):
    workspace, adapter = setup
    session = ForegroundSession.create(workspace, "scripted", "model-a")
    task = asyncio.create_task(session.prompt(Prompt("cancel this")))
    try:
        await asyncio.wait_for(adapter.started.wait(), 2)
        with pytest.raises(SessionLockedError):
            await session.prompt(Prompt("no parallel turn"))
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    history = external_session._journal(workspace, session.id)
    assert [event.kind for event in history.events()] == ["open", "user", "assistant"]
    adapter.release.set()
    await session.prompt(Prompt("a new turn"))
    assert adapter.opened[-1].resuming
    assert [event.kind for event in history.events()] == ["open", "user", "assistant", "user", "assistant", "end"]


async def test_stop_during_foreground_open_cancels_without_journaling_a_prompt(setup, monkeypatch):
    workspace, adapter = setup
    opening = asyncio.Event()
    closed = asyncio.Event()

    @asynccontextmanager
    async def stalled(_opts):
        try:
            opening.set()
            await asyncio.Future()
            yield  # pragma: no cover
        finally:
            closed.set()

    monkeypatch.setattr(adapter, "open", stalled)
    stop = asyncio.Event()
    session = ForegroundSession.create(workspace, adapter.id, "model-a")
    turn = asyncio.create_task(session.prompt(Prompt("not submitted"), stop=stop))
    await asyncio.wait_for(opening.wait(), 2)
    stop.set()
    assert (await asyncio.wait_for(turn, 2)).interrupted
    assert closed.is_set() and not session.history().events


async def test_unknown_session_prompt_does_not_create_a_directory(setup):
    workspace, adapter = setup
    session = ForegroundSession(workspace.resolve(), "00112233-4455-6677-8899-aabbccddeeff", adapter.id, "model-a")
    journal = external_session._journal(workspace, session.id)
    with pytest.raises(SessionNotFoundError):
        await session.prompt(Prompt("missing"))
    assert not journal.path.parent.exists()


def test_creation_requires_a_known_harness_and_nonblank_model(setup):
    workspace, adapter = setup
    with pytest.raises(ConfigurationError, match="Unknown external harness"):
        ForegroundSession.create(workspace, "other", "model-a")
    with pytest.raises(ConfigurationError, match="Select a model"):
        ForegroundSession.create(workspace, adapter.id, "   ")


@pytest.mark.parametrize("capabilities", [Capabilities(resume=True), Capabilities(select_model=True)])
async def test_a_turn_requires_a_resumable_model_bound_adapter(setup, capabilities):
    workspace, adapter = setup
    session = ForegroundSession.create(workspace, adapter.id, "model-a")
    adapter.capabilities = capabilities
    with pytest.raises(ConfigurationError, match="does not match its harness descriptor"):
        await session.prompt(Prompt("unsupported"))
    assert not adapter.opened


async def test_history_without_a_handle_is_not_resumed_as_a_fresh_turn(setup):
    workspace, adapter = setup
    session = ForegroundSession.create(workspace, adapter.id, "model-a")
    journal = external_session._journal(workspace, session.id)
    journal.begin(Prompt("previous"), sender="User", via="user", group=None)
    with pytest.raises(ConfigurationError, match="history but no vendor resume handle"):
        await session.prompt(Prompt("do not start fresh"))
    assert not adapter.opened


def test_a_daemon_journal_is_not_opened_as_an_interactive_session(setup):
    workspace, adapter = setup
    session_id = "00112233-4455-6677-8899-aabbccddeeff"
    journal = external_session._journal(workspace, session_id)
    journal.initialize(session_id, adapter.id, "model-a")
    with pytest.raises(SessionNotFoundError):
        ForegroundSession.read(workspace, session_id)
    assert not list_foreground_sessions(workspace)


def test_saved_foreground_listing_and_history_are_local_and_adapter_independent(setup, monkeypatch):
    workspace, adapter = setup
    session = ForegroundSession.create(workspace, adapter.id, "model-a")
    other = workspace.parent / "other"
    ForegroundSession.create(other, adapter.id, "model-b")
    journal = external_session._journal(workspace, session.id)
    lock = journal.writer_lock()
    assert lock.acquire()
    try:
        turn = journal.begin(Prompt("first"), sender="User", via="user", group=None)
        journal.append(turn, "assistant", text="answer")
        monkeypatch.setattr(external_session, "external_backends", lambda: pytest.fail("catalog should not load"))
        listed = list_foreground_sessions(workspace)
        assert [(item.id, item.harness, item.model) for item in listed] == [(session.id, adapter.id, "model-a")]
        assert not list_foreground_sessions(workspace.parent / "unknown")
        read = ForegroundSession.read(workspace, session.id)
        with pytest.raises(SessionNotFoundError):
            ForegroundSession.read(other, session.id)
        newest = read.history(limit=1)
        assert newest.older is not None
        assert [item.kind for item in newest.events] == ["assistant"]
        older = read.history(before=newest.older, limit=1)
        assert [item.kind for item in older.events] == ["user"]
        assert older.older is None
    finally:
        lock.release()
    assert not adapter.opened


def test_malformed_foreground_log_reports_configuration_error(setup):
    workspace, adapter = setup
    session = ForegroundSession.create(workspace, adapter.id, "model-a")
    journal = external_session._journal(workspace, session.id)
    with journal.path.open("ab") as output:
        output.write(b"[]\n")
    with pytest.raises(ConfigurationError, match="Cannot read history for external session"):
        session.history()
    assert not adapter.opened


@pytest.mark.parametrize("metadata, message", [(None, "Missing metadata"), ("{}", "Cannot read metadata")])
def test_bad_foreground_metadata_is_reported_and_does_not_hide_other_rows(setup, metadata, message):
    workspace, adapter = setup
    good = ForegroundSession.create(workspace, adapter.id, "model-a")
    bad = ForegroundSession.create(workspace, adapter.id, "model-b")
    journal = external_session._journal(workspace, bad.id)
    path = journal.path.with_name(journal.path.name + ".meta.json")
    if metadata is None:
        path.unlink()
    else:
        path.write_text(metadata, encoding="utf-8")
    with pytest.raises(ConfigurationError, match=message):
        ForegroundSession.read(workspace, bad.id)
    assert [row.id for row in list_foreground_sessions(workspace)] == [good.id]
    assert not adapter.opened
