"""Exercise the Claude adapter, foreground journal, and painted terminal with a gated SDK stream."""

import asyncio

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from test_zettcode_app import _harness, build_app

from zettcode import harness_claude
from zettcode.app.ui.foreground import ForegroundChoice
from zettcode.plugin_api.entries import EntryStatus, MarkdownEntry, ToolEntry
from zettcode.sdk import external_session
from zettcode.sdk.harnesses import ExternalBackend


@pytest.mark.parametrize("outcome", ["complete", "interrupt", "disconnect"])
async def test_claude_paints_deltas_before_commit_and_replays_only_committed_blocks(tmp_path, monkeypatch, outcome):
    received, release = asyncio.Event(), asyncio.Event()

    class Wire:
        def __init__(self, *, options):
            assert options.include_partial_messages is True
            assert options.permission_mode == "auto"
            self.session_id = options.session_id

        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def get_server_info(self):
            return {"current_permission_mode": "auto"}

        async def query(self, prompt):
            async for frame in prompt:
                assert frame["message"]["content"] == "first prompt"
                self.prompt_id = frame["uuid"]

        def stream(self, kind, *, scope=None, session=None, parent=None, **event):
            return StreamEvent(
                "event", session or self.session_id, {"type": kind, **event}, parent, user_message_uuid=scope
            )

        async def receive_messages(self):
            def start(index, block_type="text"):
                return self.stream("content_block_start", index=index, content_block={"type": block_type})

            def delta(index, text, **scope):
                return self.stream(
                    "content_block_delta", index=index, delta={"type": "text_delta", "text": text}, **scope
                )

            yield self.stream("message_start", message={"id": "old"}, scope="unrelated-prompt")
            yield start(0)
            yield delta(0, "BAD unrelated")
            yield self.stream("message_start", message={"id": "first"})
            yield start(0, "thinking")
            yield delta(0, "BAD thinking")
            yield start(1)
            yield delta(0, "BAD index")
            yield delta(1, "BAD child", parent="child")
            yield delta(1, "BAD session", session="other")
            yield delta(1, "BAD before attribution")
            yield delta(1, "first fragment", scope=self.prompt_id)
            received.set()
            await release.wait()
            if outcome == "disconnect":
                return
            if outcome == "interrupt":
                yield ResultMessage(
                    "error_during_execution", 1, 1, True, 1, self.session_id, terminal_reason="aborted_streaming"
                )
                return
            yield delta(1, " continued")
            yield AssistantMessage(
                [TextBlock("first fragment continued"), ToolUseBlock("tool", "Read", {"file_path": "note.md"})],
                "sonnet",
                message_id="first",
            )
            yield delta(1, "BAD late")
            yield self.stream("content_block_stop", index=1)
            yield self.stream("message_stop")
            yield UserMessage([ToolResultBlock("tool", "contents")])
            yield self.stream("message_start", message={"id": "second"})
            yield start(0)
            yield delta(0, "last")
            yield self.stream("content_block_stop", index=0)
            yield self.stream("message_stop")
            yield AssistantMessage([TextBlock("last answer")], "sonnet", message_id="second")
            yield ResultMessage("success", 1, 1, False, 1, self.session_id, result="last answer")

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", Wire)
    descriptor = harness_claude.CLAUDE_CODE
    backend = ExternalBackend(descriptor, harness_claude.ClaudeHarness)
    monkeypatch.setattr(external_session, "external_backends", lambda: {descriptor.id: backend})
    app = build_app()
    app.agent.runtime.config.workspace = tmp_path
    draw = _harness(app)
    app._foreground_choice = ForegroundChoice(descriptor.id, descriptor.title, "sonnet", "Sonnet")

    def rows():
        return [
            row.text if isinstance(row, MarkdownEntry) else row.status
            for row in app.transcript.entries
            if isinstance(row, (MarkdownEntry, ToolEntry)) and row.kind in ("answer", "tool")
        ]

    assert app.submit("first prompt")
    try:
        await asyncio.wait_for(received.wait(), 2)
        session = app.foreground_session
        assert session is not None and app.busy
        frame = draw.text()
        assert "first fragment" in frame and "BAD" not in frame and "last answer" not in frame
        assert rows() == ["first fragment"]
        assert [event.kind for event in session.history().events] == ["user"]
    finally:
        release.set()
        await asyncio.wait_for(app.task, 2)

    expected = ["first fragment continued", EntryStatus.COMPLETED, "last answer"] if outcome == "complete" else []
    assert rows() == expected
    history = session.history().events
    kinds = {
        "complete": ["user", "assistant", "tool_call", "tool_result", "assistant", "end"],
        "interrupt": ["user", "end"],
        "disconnect": ["user"],
    }
    assert [event.kind for event in history] == kinds[outcome]
    app._leave_foreground()
    app.restore_foreground(session)
    assert rows() == expected


async def test_ctrl_c_interrupts_a_claude_foreground_turn_and_keeps_the_conversation(tmp_path, monkeypatch):
    received, interrupted = asyncio.Event(), asyncio.Event()

    class Wire:
        def __init__(self, *, options):
            self.session_id = options.session_id

        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def get_server_info(self):
            return {"current_permission_mode": "auto"}

        async def query(self, prompt):
            async for _frame in prompt:
                pass

        async def receive_messages(self):
            received.set()
            await interrupted.wait()
            yield ResultMessage(
                "error_during_execution", 1, 1, True, 1, self.session_id, terminal_reason="aborted_streaming"
            )

        async def interrupt(self):
            interrupted.set()

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", Wire)
    descriptor = harness_claude.CLAUDE_CODE
    backend = ExternalBackend(descriptor, harness_claude.ClaudeHarness)
    monkeypatch.setattr(external_session, "external_backends", lambda: {descriptor.id: backend})
    app = build_app()
    app.agent.runtime.config.workspace = tmp_path
    draw = _harness(app)
    app._foreground_choice = ForegroundChoice(descriptor.id, descriptor.title, "sonnet", "Sonnet")

    assert app.submit("first prompt")
    await asyncio.wait_for(received.wait(), 2)
    draw.press("ctrl_c")
    await asyncio.wait_for(app.task, 2)

    assert interrupted.is_set(), "Ctrl-C asks Claude Code to interrupt instead of cancelling the stream"
    session = app.foreground_session
    assert session is not None
    assert [event.kind for event in session.history().events] == ["user", "end"]
    assert session.history().events[-1].payload["interrupted"] is True
    assert app._foreground_choice is not None and app._foreground_choice.harness == descriptor.id


@pytest.mark.parametrize(
    ("mode", "expected_label", "expected_tokens"),
    [
        ("interrupted", "Stopped", 15),
        ("error", "Failed", 21),
        ("exception", "Failed", 0),
        ("cancelled", "Stopped", 0),
    ],
)
async def test_foreground_turn_stop_and_failure_paths_settle_with_turn_context(
    tmp_path, monkeypatch, mode, expected_label, expected_tokens
):
    """Foreground interrupted, error, exception, and task-cancel turns settle with Stopped/Failed + TurnContext."""
    from zettcode.harness import TurnEnd, TurnTelemetry
    from zettcode.plugin_api.entries import WaitEntry

    started_event = asyncio.Event()
    release_event = asyncio.Event()

    class _FakeSession:
        def __init__(self) -> None:
            self.id = f"ext-{mode}"
            self.model = "sonnet"
            self.harness = "claude"

        async def prompt(self, prompt, **kwargs):
            del prompt, kwargs
            if mode == "interrupted":
                return TurnEnd(interrupted=True, telemetry=TurnTelemetry(input_tokens=15, output_tokens=3))
            if mode == "error":
                return TurnEnd(error="provider exploded", telemetry=TurnTelemetry(input_tokens=21, output_tokens=4))
            if mode == "exception":
                raise RuntimeError("transport broke")
            started_event.set()
            await release_event.wait()
            return TurnEnd()

    class _FakeBackend:
        descriptor = harness_claude.CLAUDE_CODE

    monkeypatch.setattr(external_session, "external_backends", lambda: {"claude": _FakeBackend()})

    app = build_app()
    app.agent.runtime.config.workspace = tmp_path
    app._foreground_choice = ForegroundChoice("claude", "Claude Code", "sonnet", "Sonnet")
    app._foreground_session = _FakeSession()  # type: ignore[assignment]

    captured: list[tuple[str, object]] = []
    real_settle = app._settle_wait

    def _spy_settle(text: str, turn=None) -> None:
        captured.append((text, turn))
        real_settle(text, turn=turn)

    monkeypatch.setattr(app, "_settle_wait", _spy_settle)

    assert app.submit("run turn")
    assert app.task is not None
    if mode == "cancelled":
        await asyncio.wait_for(started_event.wait(), 2)
        app.task.cancel()
    await asyncio.wait_for(app.task, 2)

    assert len(captured) == 1
    outcome, turn_ctx = captured[0]
    assert outcome.startswith(f"{expected_label} for ")
    assert turn_ctx is not None
    assert turn_ctx.label == expected_label
    assert turn_ctx.usage.input_tokens == expected_tokens
    wait_rows = [e for e in app.transcript.entries if isinstance(e, WaitEntry)]
    assert len(wait_rows) == 1 and wait_rows[0].text == outcome


async def test_foreground_done_pre_start_cancellation_settles_with_stopped_turn_context(tmp_path, monkeypatch):
    """Cancelling a foreground task before its coroutine begins settles as 'Stopped for 0s · HH:MM' + TurnContext."""
    from zettcode.plugin_api.entries import EntryKind, TextEntry

    class _FakeBackend:
        descriptor = harness_claude.CLAUDE_CODE

    monkeypatch.setattr(external_session, "external_backends", lambda: {"claude": _FakeBackend()})
    app = build_app()
    app.agent.runtime.config.workspace = tmp_path
    app._foreground_choice = ForegroundChoice("claude", "Claude Code", "sonnet", "Sonnet")

    captured: list[tuple[str, object]] = []
    real_settle = app._settle_wait

    def _spy_settle(text: str, turn=None) -> None:
        captured.append((text, turn))
        real_settle(text, turn=turn)

    monkeypatch.setattr(app, "_settle_wait", _spy_settle)

    assert app.submit("cancel before start")
    task = app.task
    assert task is not None
    # Cancel before yielding to the event loop so the coroutine never starts and foreground_done runs.
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(captured) == 1
    outcome, turn_ctx = captured[0]
    assert outcome.startswith("Stopped for 0s")
    assert turn_ctx is not None and turn_ctx.label == "Stopped"
    # Because the coroutine never opened a WaitEntry, R10 falls back to a notice entry carrying the outcome line.
    notices = [e for e in app.transcript.entries if isinstance(e, TextEntry) and e.kind is EntryKind.NOTICE]
    assert any(n.text.startswith("Stopped for 0s") for n in notices)


@pytest.mark.parametrize(
    ("permission", "capability_name", "expected_decision"),
    [
        ("full", "FULL", "FULL"),
        ("full", "ONCE", "ALLOW_ONCE"),
        ("deny", "FULL", "DENY"),
    ],
)
async def test_foreground_and_secondary_external_sessions_intercept_approvals_under_full_and_deny(
    tmp_path, monkeypatch, permission, capability_name, expected_decision
):
    """When ZettCode permission is 'full', external ApprovalRequests are directly auto-approved with no modal/sink."""
    from zettcode.app.agent.conversation.transcript import Transcript
    from zettcode.app.agent.session_driver import ExternalSessionDriver, SessionSink
    from zettcode.harness import ApprovalCapability, ApprovalDecision, ApprovalRequest, TurnEnd

    cap = getattr(ApprovalCapability, capability_name)
    expected = getattr(ApprovalDecision, expected_decision)
    decisions: list[ApprovalDecision] = []

    class _ApprovingSession:
        def __init__(self) -> None:
            self.id = "ext-perm"
            self.model = "sonnet"
            self.harness = "claude-code"

        async def prompt(self, prompt, *, on_approval=None, **kwargs):
            del prompt, kwargs
            assert on_approval is not None, "on_approval must be passed under full/deny even without presenting"
            req = ApprovalRequest(
                request_id="req-1",
                session_id=self.id,
                action="bash",
                details="echo hi",
                work_dir=str(tmp_path),
            )
            decisions.append(await on_approval(req, cap))
            return TurnEnd(text="done")

    class _FakeBackend:
        descriptor = harness_claude.CLAUDE_CODE

    monkeypatch.setattr(external_session, "external_backends", lambda: {"claude-code": _FakeBackend()})

    # 1. Primary foreground turn
    app = build_app()
    app.agent.runtime.config.workspace = tmp_path
    app.client.use_permission(permission)
    app._foreground_choice = ForegroundChoice("claude-code", "Claude Code", "sonnet", "Sonnet")
    app._foreground_session = _ApprovingSession()  # type: ignore[assignment]
    monkeypatch.setattr(
        app,
        "_foreground_approval",
        lambda *a, **kw: pytest.fail("foreground approval modal must not open under full/deny"),
    )
    assert app.submit("run tool")
    assert app.task is not None
    await asyncio.wait_for(app.task, 2)
    assert decisions == [expected]

    # 2. Secondary workbench ExternalSessionDriver
    decisions.clear()
    approval_events: list[object] = []

    class _NullSink(SessionSink):
        def on_session_bound(self, session_key: str, session_id: str) -> None: ...
        def on_status(self, session_key: str, status) -> None: ...
        def on_approval(self, session_key: str, pending) -> None:
            if pending is not None:
                approval_events.append(pending)

        def on_question(self, session_key: str, pending) -> None: ...
        def on_usage(self, session_key: str, usage) -> None: ...
        def on_title(self, session_key: str, title: str) -> None: ...
        def on_tasks(self, session_key: str, tasks) -> None: ...
        def on_commands(self, harness_id: str, commands) -> None: ...
        def on_finished(self, session_key: str, completed: bool, outcome: str, turn) -> None: ...
        def on_changed(self, session_key: str) -> None: ...

    driver = ExternalSessionDriver(
        session_key="ext:1",
        workspace=tmp_path,
        harness_id="claude-code",
        model="sonnet",
        transcript=Transcript(),
        sink=_NullSink(),
        session=_ApprovingSession(),  # type: ignore[arg-type]
        permission=permission,
    )
    await driver.send_prompt("run tool")
    assert decisions == [expected]
    assert approval_events == [], "secondary external sink must not receive PendingApproval under full/deny"
