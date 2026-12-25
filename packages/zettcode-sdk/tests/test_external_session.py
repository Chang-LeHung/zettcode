from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from zettcode.harness import (
    ApprovalCapability,
    ApprovalDecision,
    ApprovalRequest,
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
    Tool,
    TurnEnd,
    TurnEvent,
    TurnTelemetry,
    UserQuestion,
)
from zettcode.sdk import external_session
from zettcode.sdk.errors import ConfigurationError, SessionLockedError, SessionNotFoundError
from zettcode.sdk.external_session import ForegroundSession, ForegroundStop, list_foreground_sessions
from zettcode.sdk.harnesses import ExternalBackend, external_backends


class ScriptedConversation(Conversation):
    resume_handle = "opaque:vendor-handle"

    def __init__(self, started: asyncio.Event, release: asyncio.Event, telemetry: TurnTelemetry | None = None) -> None:
        self.started = started
        self.release = release
        self.telemetry = telemetry

    async def turn(self, prompt: Prompt) -> AsyncIterator[TurnEvent]:
        yield AssistantText(f"reply to {prompt.text}")
        self.started.set()
        await self.release.wait()
        yield TurnEnd(telemetry=self.telemetry)


class ScriptedHarness(Harness):
    id = "scripted"
    title = "Scripted"
    capabilities = Capabilities(resume=True, select_model=True)

    def __init__(self) -> None:
        self.opened: list[OpenOptions] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.telemetry: TurnTelemetry | None = None

    @asynccontextmanager
    async def open(self, options: OpenOptions) -> AsyncIterator[Conversation]:
        self.opened.append(options)
        yield ScriptedConversation(self.started, self.release, self.telemetry)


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
    with pytest.raises(ConfigurationError, match="do not match"):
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


async def test_foreground_journal_restores_measured_speed_and_model_calls(setup):
    workspace, adapter = setup
    adapter.telemetry = TurnTelemetry(
        input_tokens=100,
        cached_input_tokens=50,
        output_tokens=40,
        generation_seconds=2.0,
        requests=3,
    )
    adapter.release.set()
    session = ForegroundSession.create(workspace, "scripted", "model-a")
    await session.prompt(Prompt("timed"))
    usage, _, _ = ForegroundSession.read(workspace, session.id).saved_status()
    assert (usage.sent, usage.made, usage.output_rate, usage.requests) == (100, 40, 20.0, 3)
    journal = external_session._journal(workspace, session.id)
    end = [event for event in journal.events() if event.kind == "end"][-1]
    assert (
        end.payload["usage"]["seconds"],
        end.payload["usage"]["timed_output"],
        end.payload["usage"]["requests"],
    ) == (2.0, 40, 3)
    # A later turn without a generation window keeps the accumulated speed and model-call count.
    adapter.telemetry = TurnTelemetry(input_tokens=20, cached_input_tokens=10, output_tokens=0)
    restored = ForegroundSession.read(workspace, session.id)
    await restored.prompt(Prompt("untimed"))
    usage, _, _ = restored.saved_status()
    assert (usage.output_rate, usage.requests, usage.made) == (20.0, 3, 40)


async def test_foreground_journal_pairs_cumulative_api_time_and_drops_a_gap_baseline(setup):
    workspace, adapter = setup
    adapter.release.set()
    # The first turn of a fresh session starts from zero accumulated API time.
    adapter.telemetry = TurnTelemetry(
        input_tokens=100,
        cached_input_tokens=50,
        output_tokens=40,
        generation_total_seconds=2.0,
        requests=3,
    )
    session = ForegroundSession.create(workspace, "scripted", "model-a")
    await session.prompt(Prompt("first"))
    usage, _, _ = ForegroundSession.read(workspace, session.id).saved_status()
    assert (usage.timed_output, usage.seconds, usage.output_rate, usage.requests, usage.generation_total) == (
        40,
        2.0,
        20.0,
        3,
        2.0,
    )
    assert usage.complete is True
    journal = external_session._journal(workspace, session.id)
    first_end = [event for event in journal.events() if event.kind == "end"][0]
    assert first_end.payload["usage"]["generation_total"] == 2.0
    assert first_end.payload["usage"]["output_baseline"] is None
    # A resumed session keeps the baseline: only the increase in the cumulative total is this turn's window.
    adapter.telemetry = TurnTelemetry(
        input_tokens=100,
        cached_input_tokens=50,
        output_tokens=30,
        generation_total_seconds=3.5,
        requests=2,
    )
    resumed = ForegroundSession.read(workspace, session.id)
    await resumed.prompt(Prompt("second"))
    usage, _, _ = resumed.saved_status()
    assert (usage.timed_output, usage.seconds, usage.output_rate, usage.requests, usage.generation_total) == (
        70,
        3.5,
        20.0,
        5,
        3.5,
    )
    # A merged or injected result has no turn usage block but its reported total still advances the baseline.
    adapter.telemetry = TurnTelemetry(generation_total_seconds=4.0)
    merged = ForegroundSession.read(workspace, session.id)
    await merged.prompt(Prompt("merged"))
    usage, _, _ = merged.saved_status()
    assert (usage.timed_output, usage.seconds, usage.generation_total, usage.requests) == (70, 3.5, 4.0, 5)
    # A turn without a total drops the baseline; the next total re-bases without pairing a window.
    adapter.telemetry = TurnTelemetry(input_tokens=10, cached_input_tokens=0, output_tokens=5)
    untimed = ForegroundSession.read(workspace, session.id)
    await untimed.prompt(Prompt("untimed"))
    usage, _, _ = untimed.saved_status()
    assert (usage.timed_output, usage.seconds, usage.generation_total) == (70, 3.5, None)
    adapter.telemetry = TurnTelemetry(
        input_tokens=10, cached_input_tokens=0, output_tokens=20, generation_total_seconds=6.0, requests=1
    )
    rebased = ForegroundSession.read(workspace, session.id)
    await rebased.prompt(Prompt("rebased"))
    usage, _, _ = rebased.saved_status()
    assert (usage.timed_output, usage.seconds, usage.generation_total, usage.requests) == (70, 3.5, 6.0, 6)
    adapter.telemetry = TurnTelemetry(
        input_tokens=10, cached_input_tokens=0, output_tokens=10, generation_total_seconds=7.0, requests=1
    )
    following = ForegroundSession.read(workspace, session.id)
    await following.prompt(Prompt("following"))
    usage, _, _ = following.saved_status()
    assert (usage.timed_output, usage.seconds, usage.output_rate, usage.generation_total, usage.requests) == (
        80,
        4.5,
        80 / 4.5,
        7.0,
        7,
    )


@pytest.mark.parametrize("workspace_write,collaboration_mode", [(False, "default"), (True, "plan")])
async def test_effort_is_confirmed_before_and_between_turns_on_the_exact_handle(
    setup, monkeypatch, workspace_write, collaboration_mode
):
    workspace, adapter = setup
    _with_foreground_modes(adapter, monkeypatch, select_effort=True)
    monkeypatch.setattr(external_session, "os_name", "posix")
    modes = dict(workspace_write=workspace_write, collaboration_mode=collaboration_mode)
    changes = []
    offered = {"model-a": ("low", "max"), "model-b": ("regular",)}
    confirm = True

    async def effort_options(options):
        changes.append(options)
        assert (options.workspace_write, options.collaboration_mode) == (workspace_write, collaboration_mode)
        assert options.request_question is None and not options.operator_approval
        if workspace_write:
            assert await options.request_approval(None) is ApprovalDecision.DENY
        else:
            assert options.request_approval is None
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
    assert await ForegroundSession.draft_efforts(workspace, adapter.id, "model-b", **modes) == EffortOptions(
        (EffortOption("regular"),)
    )
    confirm = False
    with pytest.raises(ConfigurationError, match="did not confirm"):
        await ForegroundSession.create_with_effort(workspace, adapter.id, "model-a", "low", **modes)
    assert not list_foreground_sessions(workspace)
    confirm = True
    session = await ForegroundSession.create_with_effort(workspace, adapter.id, "model-a", "low", **modes)
    assert changes[-1].resume_handle is None and session.saved_effort() == "low"
    assert not adapter.opened and not session.history().events
    assert (session.workspace_write, session.collaboration_mode) == (workspace_write, collaboration_mode)

    async def approve(_request, _capability):
        return ApprovalDecision.DENY

    running = asyncio.create_task(session.prompt(Prompt("first"), on_approval=approve))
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
        await restored.prompt(Prompt("do not send"), on_approval=approve)
    assert restored.history() == original_history and restored.saved_effort() == "max"
    offered["model-a"] = ("low", "max")
    await restored.prompt(Prompt("second"), on_approval=approve)
    assert adapter.opened[-1].resume_handle == ScriptedConversation.resume_handle
    assert adapter.opened[-1].effort == "max"
    assert [event.payload["text"] for event in restored.history().events if event.kind == "user"] == ["first", "second"]


@pytest.mark.parametrize("use_picker", [True, False])
async def test_bound_effort_reuses_the_first_handle_and_never_commits_failed_settings(setup, monkeypatch, use_picker):
    workspace, adapter = setup
    _with_foreground_modes(adapter, monkeypatch, open_effort=True, bound_effort=True)
    adapter.release.set()
    levels = (EffortOption("low"), EffortOption("medium"))
    model = "model-a"
    handle = ScriptedConversation.resume_handle
    failure = None

    class BoundConversation(ScriptedConversation):
        def __init__(self, options):
            super().__init__(adapter.started, adapter.release)
            self.requested = options
            if failure == "wrong-handle":
                self.resume_handle = "replacement"

        @property
        def confirmed_model(self):
            return self.requested.model

        @property
        def confirmed_effort(self):
            return "low" if failure == "unconfirmed" else self.requested.effort or "low"

        @property
        def efforts(self):
            return EffortOptions(levels, self.confirmed_effort)

    @asynccontextmanager
    async def bound_open(options):
        adapter.opened.append(options)
        assert options.model == model and options.vendor_managed_tools
        if options.effort is not None and options.effort not in {level.id for level in levels}:
            raise HarnessUnavailable("configuration", "not offered")
        if failure == "open":
            raise HarnessUnavailable("connection", "cannot open")
        yield BoundConversation(options)
        if failure == "close":
            raise HarnessUnavailable("connection", "cannot close")

    monkeypatch.setattr(adapter, "open", bound_open)
    with pytest.raises(ConfigurationError, match="not offered"):
        await ForegroundSession.create_with_effort(workspace, adapter.id, model, "unsupported")
    assert not list_foreground_sessions(workspace)
    adapter.opened.clear()
    if use_picker:
        session, offered = await ForegroundSession.bind_efforts(workspace, adapter.id, model)
        assert offered == EffortOptions(levels, "low") and session.saved_effort() is None
        await session.use_effort("low")
        assert adapter.opened[-1].resuming and not adapter.opened[-1].has_turns
        assert adapter.opened[-1].resume_handle == handle
    else:
        session = await ForegroundSession.create_with_effort(workspace, adapter.id, model, "low")
    assert not adapter.opened[0].resuming and not session.history().events
    assert all(not opened.tools for opened in adapter.opened)
    assert not adapter.started.is_set()
    session = ForegroundSession.read(workspace, session.id)
    assert session.saved_effort() == "low"

    async def no_call(_):
        pytest.fail("the fake reply does not call host tools")

    tool = Tool("test", "A turn-only tool", {}, no_call)
    await session.prompt(Prompt("first"), tools=(tool,))
    assert adapter.opened[-1].resuming and not adapter.opened[-1].has_turns
    assert adapter.opened[-1].resume_handle == handle and adapter.opened[-1].effort == "low"
    assert [item.name for item in adapter.opened[-1].tools] == [tool.name]

    journal = external_session._journal(workspace, session.id)
    saved = journal._metadata_path.read_bytes(), journal.path.read_bytes()
    assert await session.efforts() == EffortOptions(levels, "low")
    with pytest.raises(ConfigurationError, match="not offered"):
        await session.use_effort("unsupported")
    for kind, message in (
        ("unconfirmed", "did not confirm"),
        ("open", "cannot open"),
        ("close", "cannot close"),
        ("wrong-handle", "expected vendor conversation"),
    ):
        failure = kind
        with pytest.raises(ConfigurationError, match=message):
            await session.use_effort("medium")
    assert (journal._metadata_path.read_bytes(), journal.path.read_bytes()) == saved

    failure = None
    await session.use_effort("medium")
    assert session.saved_effort() == "medium" and journal.resume_handle() == handle
    assert journal.path.read_bytes() == saved[1]
    failure = "unconfirmed"
    with pytest.raises(ConfigurationError, match="did not confirm"):
        await session.prompt(Prompt("do not send"))
    assert journal.path.read_bytes() == saved[1] and session.saved_effort() == "medium"
    failure = None
    await ForegroundSession.read(workspace, session.id).prompt(Prompt("second"))
    assert adapter.opened[-1].has_turns and adapter.opened[-1].resume_handle == handle
    assert adapter.opened[-1].effort == "medium"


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


def _with_foreground_modes(adapter, monkeypatch, **overrides):
    values = dict(
        foreground_approval=ApprovalCapability.ONCE,
        foreground_workspace_write=True,
        foreground_plan=True,
        user_questions=True,
    )
    values.update(overrides)
    adapter.capabilities = replace(adapter.capabilities, **values)
    descriptor = HarnessDescriptor(adapter.id, adapter.title, adapter.capabilities)
    monkeypatch.setattr(
        external_session, "external_backends", lambda: {adapter.id: ExternalBackend(descriptor, lambda: adapter)}
    )


def test_foreground_plan_is_available_on_windows_but_workspace_write_is_not(setup, monkeypatch):
    workspace, adapter = setup
    _with_foreground_modes(adapter, monkeypatch)
    monkeypatch.setattr(external_session, "os_name", "nt")
    session = ForegroundSession.create(workspace, adapter.id, "model-a", collaboration_mode="plan")
    assert ForegroundSession.read(workspace, session.id).collaboration_mode == "plan"
    with pytest.raises(ConfigurationError, match="supported POSIX sandbox"):
        ForegroundSession.create(workspace, adapter.id, "model-a", workspace_write=True)


@pytest.mark.parametrize("workspace_write", [False, True])
@pytest.mark.parametrize("collaboration_mode", ["default", "plan"])
async def test_explicit_foreground_modes_are_independent_and_resumed(
    setup, monkeypatch, workspace_write, collaboration_mode
):
    workspace, adapter = setup
    _with_foreground_modes(adapter, monkeypatch)
    monkeypatch.setattr(external_session, "os_name", "posix")
    session = ForegroundSession.create(
        workspace, adapter.id, "model-a", workspace_write=workspace_write, collaboration_mode=collaboration_mode
    )
    adapter.release.set()

    async def approve(_request, capability):
        assert capability is ApprovalCapability.ONCE
        return ApprovalDecision.ALLOW_ONCE

    async def ask(_request):
        return ((1,),)

    if workspace_write:
        with pytest.raises(ConfigurationError, match="live approval presenter"):
            await session.prompt(Prompt("headless"))
    if workspace_write or collaboration_mode == "plan":
        with pytest.raises(ConfigurationError, match="requires ForegroundStop"):
            await session.prompt(Prompt("unsafe stop"), stop=asyncio.Event(), on_approval=approve, on_question=ask)
    with pytest.raises(ConfigurationError, match="do not match"):
        await replace(session, workspace_write=not workspace_write).prompt(Prompt("sandbox override"))
    with pytest.raises(ConfigurationError, match="do not match"):
        await replace(session, collaboration_mode="default" if collaboration_mode == "plan" else "plan").prompt(
            Prompt("mode override")
        )
    assert not adapter.opened

    restored = ForegroundSession.read(workspace, session.id)
    assert restored == session
    await restored.prompt(Prompt("first"), on_approval=approve, on_question=ask)
    await ForegroundSession.read(workspace, session.id).prompt(Prompt("second"), on_approval=approve, on_question=ask)
    first, second = adapter.opened
    assert not first.resuming and first.resume_handle is None
    assert second.resuming and second.resume_handle == ScriptedConversation.resume_handle
    for opening in (first, second):
        assert (opening.workspace_write, opening.collaboration_mode) == (workspace_write, collaboration_mode)
        assert not opening.operator_approval and not opening.tools
        assert (opening.request_approval is not None) is workspace_write
        assert (opening.request_question is not None) is (collaboration_mode == "plan")
        assert (opening.commit_interaction is not None) is (workspace_write or collaboration_mode == "plan")


async def test_foreground_auto_and_full_follow_the_adapter_capabilities(setup, monkeypatch):
    workspace, adapter = setup
    _with_foreground_modes(
        adapter,
        monkeypatch,
        foreground_workspace_write=False,
        operator_approval=True,
        foreground_approval=ApprovalCapability.FULL,
    )
    session = ForegroundSession.create(workspace, adapter.id, "model-a")
    adapter.release.set()
    decisions = []

    async def approve(_request, capability):
        assert capability is ApprovalCapability.FULL
        return ApprovalDecision.FULL

    async def turn(self, prompt):
        opening = adapter.opened[-1]
        assert opening.operator_approval
        assert opening.request_approval is not None
        decisions.append(await opening.request_approval(ApprovalRequest(session.id, f"r-{prompt.text}", "Bash", "ls")))
        yield TurnEnd()

    monkeypatch.setattr(ScriptedConversation, "turn", turn)
    await session.prompt(Prompt("one"), on_approval=approve)
    await session.prompt(Prompt("two"), on_approval=approve)
    # Full is for that connection only: the next foreground turn uses a fresh connection and presenter.
    assert decisions == [ApprovalDecision.FULL, ApprovalDecision.FULL]
    assert all(opening.operator_approval for opening in adapter.opened)


async def test_foreground_full_is_denied_when_the_adapter_only_offers_once(setup, monkeypatch):
    workspace, adapter = setup
    _with_foreground_modes(adapter, monkeypatch, foreground_workspace_write=False)
    session = ForegroundSession.create(workspace, adapter.id, "model-a")
    adapter.release.set()
    decisions = []

    async def approve(_request, capability):
        assert capability is ApprovalCapability.ONCE
        return ApprovalDecision.FULL

    async def turn(self, prompt):
        approve_handler = adapter.opened[-1].request_approval
        assert approve_handler is not None
        decisions.append(await approve_handler(ApprovalRequest(session.id, "r-once", "Bash", "ls")))
        yield TurnEnd()

    monkeypatch.setattr(ScriptedConversation, "turn", turn)
    await session.prompt(Prompt("one"), on_approval=approve)
    assert decisions == [ApprovalDecision.DENY]


async def test_foreground_workspace_write_accepts_a_full_capability(setup, monkeypatch):
    workspace, adapter = setup
    _with_foreground_modes(adapter, monkeypatch, foreground_approval=ApprovalCapability.FULL)
    monkeypatch.setattr(external_session, "os_name", "posix")
    session = ForegroundSession.create(workspace, adapter.id, "model-a", workspace_write=True)
    assert session.workspace_write


async def test_foreground_stop_revokes_before_interrupt_and_drains(setup, monkeypatch):
    workspace, adapter = setup
    _with_foreground_modes(adapter, monkeypatch, interrupt_timeout=2.0)
    stop = ForegroundStop()
    interrupt_started, interrupt_ack = asyncio.Event(), asyncio.Event()
    writes = []

    async def interrupt(self):
        commit = adapter.opened[-1].commit_interaction
        assert not await asyncio.to_thread(commit, lambda: writes.append("stale"))
        interrupt_started.set()
        self.release.set()
        await interrupt_ack.wait()

    monkeypatch.setattr(ScriptedConversation, "interrupt", interrupt)
    session = ForegroundSession.create(workspace, adapter.id, "model-a", collaboration_mode="plan")
    running = asyncio.create_task(session.prompt(Prompt("test"), stop=stop))
    try:
        await asyncio.wait_for(adapter.started.wait(), 2.0)
        stop.set()
        await asyncio.wait_for(interrupt_started.wait(), 2.0)
        with pytest.raises(SessionLockedError):
            await session.prompt(Prompt("another turn"))
        assert not writes
    finally:
        interrupt_ack.set()
        await running


@pytest.mark.parametrize("revoke", ["stop", "closed-presenter", "terminal"])
async def test_foreground_commit_refuses_answers_after_revocation(setup, monkeypatch, revoke):
    workspace, adapter = setup
    _with_foreground_modes(adapter, monkeypatch)
    stop = ForegroundStop()
    writes = []

    async def turn(self, prompt):
        commit = adapter.opened[-1].commit_interaction
        assert await asyncio.to_thread(commit, lambda: writes.append("live"))
        if revoke == "stop":
            stop.set()
        elif revoke == "closed-presenter":
            stop.revoke()
        else:
            yield TurnEnd()
        assert not await asyncio.to_thread(commit, lambda: writes.append("stale"))
        if revoke != "terminal":
            yield TurnEnd()

    monkeypatch.setattr(ScriptedConversation, "turn", turn)
    session = ForegroundSession.create(workspace, adapter.id, "model-a", collaboration_mode="plan")
    await session.prompt(Prompt("test"), stop=stop)
    assert writes == ["live"]


async def test_foreground_ownership_loss_revokes_a_positive_reply_before_commit(setup, monkeypatch):
    workspace, adapter = setup
    _with_foreground_modes(adapter, monkeypatch)
    stop = ForegroundStop()
    owns_turn = True
    writes = []

    def is_current():
        asyncio.get_running_loop()  # A loop-affine predicate must not run on the transport worker.
        return owns_turn

    async def ask(_request):
        return ((0,),)

    async def turn(self, prompt):
        nonlocal owns_turn
        opening = adapter.opened[-1]
        request = QuestionRequest(
            opening.session_id, "review", (UserQuestion("Pick", "Which?", (QuestionOption("Alpha"),)),)
        )
        answer = await opening.request_question(request)
        assert answer == ((0,),)
        stop.revoke()
        owns_turn = False
        assert not await asyncio.to_thread(opening.commit_interaction, lambda: writes.append(answer))
        assert not stop.is_set()  # Relinquishing review ownership does not interrupt the vendor turn.
        yield TurnEnd()

    monkeypatch.setattr(ScriptedConversation, "turn", turn)
    session = ForegroundSession.create(workspace, adapter.id, "model-a", collaboration_mode="plan")
    with pytest.raises(ConfigurationError, match="ownership requires ForegroundStop"):
        await session.prompt(Prompt("unsafe owner"), on_question=ask, is_current=is_current)
    assert not adapter.opened
    await session.prompt(Prompt("test"), on_question=ask, is_current=is_current, stop=stop)
    assert not writes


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


async def test_cancelling_while_waiting_for_the_external_writer_never_stalls_or_leaks_the_lock(setup, monkeypatch):
    import threading

    workspace, adapter = setup
    session = ForegroundSession.create(workspace, adapter.id, "model-a")
    journal = external_session._journal(workspace, session.id)
    lifecycle = journal.lifecycle_lock()
    assert lifecycle.acquire()
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    waiting = asyncio.Event()
    released = asyncio.Event()
    lock_type = type(lifecycle)
    real_acquire = lock_type.acquire
    real_release = lock_type.release
    writer_path = journal.writer_lock().path

    def observe_acquire(lock, wait=0.0):
        if lock.path == lifecycle.path:
            assert threading.get_ident() != loop_thread, "waiting must not block the event loop"
            loop.call_soon_threadsafe(waiting.set)
        return real_acquire(lock, wait)

    def observe_release(lock):
        real_release(lock)
        if lock.path == writer_path:
            loop.call_soon_threadsafe(released.set)

    monkeypatch.setattr(lock_type, "acquire", observe_acquire)
    monkeypatch.setattr(lock_type, "release", observe_release)
    turn = asyncio.create_task(session.prompt(Prompt("not submitted")))
    try:
        ready = asyncio.create_task(waiting.wait())
        try:
            done, _ = await asyncio.wait({turn, ready}, timeout=2.0, return_when=asyncio.FIRST_COMPLETED)
            if turn in done:
                await turn  # Report the underlying failure, not just a missing signal.
            assert ready in done
        finally:
            ready.cancel()
            await asyncio.gather(ready, return_exceptions=True)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
    finally:
        lifecycle.release()
        if not turn.done():
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)

    # The acquire thread can now get the writer, but must give it back without starting a turn.
    await asyncio.wait_for(released.wait(), 2.0)
    assert not adapter.opened
    assert not session.history().events
    adapter.release.set()
    await session.prompt(Prompt("try again"))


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


async def test_foreground_timeouts_can_be_disabled_for_background_wait(setup, monkeypatch):
    workspace, adapter = setup
    adapter.capabilities = replace(
        adapter.capabilities, user_questions=True, foreground_approval=ApprovalCapability.FULL
    )
    descriptor = HarnessDescriptor(adapter.id, adapter.title, adapter.capabilities)
    monkeypatch.setattr(
        external_session, "external_backends", lambda: {adapter.id: ExternalBackend(descriptor, lambda: adapter)}
    )
    monkeypatch.setattr(external_session, "_QUESTION_TIMEOUT", 0.01)
    monkeypatch.setattr(external_session, "_APPROVAL_TIMEOUT", 0.01)
    session = ForegroundSession.create(workspace, adapter.id, "model-a")
    question = UserQuestion("Heading", "Pick one", (QuestionOption("First"),))
    q_request = QuestionRequest(session.id, "q-1", (question,))
    a_request = ApprovalRequest(session.id, "a-1", "bash", "ls")
    gate = asyncio.Event()
    got: dict[str, object] = {}

    async def present_q(_req):
        await gate.wait()
        return ((0,),)

    async def present_a(_req, _cap):
        await gate.wait()
        return ApprovalDecision.ALLOW_ONCE

    async def turn(self, prompt):
        ask = adapter.opened[-1].request_question
        approve = adapter.opened[-1].request_approval
        q_task = asyncio.create_task(ask(q_request))
        a_task = asyncio.create_task(approve(a_request))
        await asyncio.sleep(0.05)
        assert not q_task.done() and not a_task.done()
        gate.set()
        got["q"] = await q_task
        got["a"] = await a_task
        yield TurnEnd()

    monkeypatch.setattr(ScriptedConversation, "turn", turn)
    await asyncio.wait_for(
        session.prompt(
            Prompt("wait"),
            on_question=present_q,
            on_approval=present_a,
            approval_timeout=None,
            question_timeout=None,
        ),
        2,
    )
    assert got["q"] == ((0,),)
    assert got["a"] is ApprovalDecision.ALLOW_ONCE
