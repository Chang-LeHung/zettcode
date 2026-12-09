from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from zettcode.harness import (
    AssistantText,
    Capabilities,
    Conversation,
    Harness,
    HarnessDescriptor,
    OpenOptions,
    Prompt,
    TurnEnd,
    TurnEvent,
)
from zettcode.sdk import external_session
from zettcode.sdk.errors import ConfigurationError, SessionLockedError, SessionNotFoundError
from zettcode.sdk.external_session import ForegroundSession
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
