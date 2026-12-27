"""Regression tests for Microkernel Phase 3A decomposition and projection unification."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zettcode.app.agent.conversation.projection import (
    TranscriptProjector,
    event_from_server_payload,
    usage_from_payload,
)
from zettcode.app.agent.conversation.transcript import Transcript
from zettcode.app.agent.session_driver import (
    PendingApproval,
    PendingQuestion,
    SessionSink,
    _build_server_projector,
    project_server_event,
)
from zettcode.app.ui import app as app_module
from zettcode.app.ui import workbench_mixin
from zettcode.app.ui.foreground_harness import ForegroundHarnessController
from zettcode.app.ui.workbench_approvals import WorkbenchApprovalsMixin
from zettcode.app.ui.workbench_bots import WorkbenchBotsMixin
from zettcode.app.ui.workbench_discovery import WorkbenchDiscoveryMixin
from zettcode.app.ui.workbench_drivers import WorkbenchDriversMixin
from zettcode.app.ui.workbench_lifecycle import WorkbenchLifecycleMixin
from zettcode.app.ui.workbench_mixin import (
    _SHELL_GLOBAL_COMMANDS,
    MIN_SIDEBAR_TERMINAL_WIDTH,
    RESIZE_SAVE_SECONDS,
    SidebarSlotWidget,
    WorkbenchMixin,
    _build_workbench_sink,
)
from zettcode.app.ui.workbench_right_panel import WorkbenchRightPanelMixin
from zettcode.app.ui.workbench_secondary import WorkbenchSecondaryMixin
from zettcode.app.ui.workbench_sidebar import WorkbenchSidebarMixin, _resize_save_seconds
from zettcode.app.ui.workbench_state import WorkbenchStateBase
from zettcode.daemon.external_usage import ExternalUsage
from zettcode.harness import HarnessCommand, HarnessInputCatalog, TurnTelemetry
from zettcode.plugin_api.entries import (
    EntryKind,
    EntryStatus,
    MarkdownEntry,
    NoticeLevel,
    RelayEntry,
    TextEntry,
    ThinkingEntry,
    ToolEntry,
)
from zettcode.sdk import events as sdk_events
from zettcode.sdk.types import Usage


class _RecordingSink(SessionSink):
    """Minimal SessionSink recording callbacks for server event projection tests."""

    def __init__(self) -> None:
        self.approvals: list[PendingApproval | None] = []
        self.questions: list[PendingQuestion | None] = []
        self.usages: list[Usage] = []
        self.steered: list[str] = []
        self.interrupted: list[str] = []
        self.changed: list[str] = []

    def on_session_bound(self, session_key: str, session_id: str) -> None:
        del session_key, session_id

    def on_status(self, session_key: str, status: str) -> None:
        del session_key, status

    def on_approval(self, session_key: str, pending: PendingApproval | None) -> None:
        del session_key
        self.approvals.append(pending)

    def on_question(self, session_key: str, pending: PendingQuestion | None) -> None:
        del session_key
        self.questions.append(pending)

    def on_usage(self, session_key: str, usage: Usage) -> None:
        del session_key
        self.usages.append(usage)

    def on_title(self, session_key: str, title: str) -> None:
        del session_key, title

    def on_finished(self, session_key: str, completed: bool, outcome: str, turn: Any) -> None:
        del session_key, completed, outcome, turn

    def on_commands(
        self, harness_id: str, commands: tuple[HarnessCommand, ...], *, workspace: Path | None = None
    ) -> None:
        del harness_id, commands, workspace

    def on_changed(self, session_key: str) -> None:
        self.changed.append(session_key)


def _entry_fingerprint(transcript: Transcript) -> list[tuple[Any, ...]]:
    """Return a deterministic structural fingerprint of transcript entries for parity comparisons."""
    out: list[tuple[Any, ...]] = []
    for entry in transcript.entries:
        if isinstance(entry, ThinkingEntry):
            out.append(("thinking", entry.text, entry.status))
        elif isinstance(entry, MarkdownEntry):
            out.append(("markdown", entry.text))
        elif isinstance(entry, ToolEntry):
            out.append(
                (
                    "tool",
                    type(entry).__name__,
                    entry.call_id,
                    entry.tool,
                    entry.title,
                    entry.text,
                    entry.status,
                    getattr(entry, "activity", ""),
                )
            )
        elif isinstance(entry, TextEntry):
            out.append((entry.kind.value, entry.level, entry.text))
        elif isinstance(entry, RelayEntry):
            out.append(("relay", entry.peer, entry.text))
        else:
            out.append((entry.kind.value, getattr(entry, "text", ""), getattr(entry, "status", None)))
    return out


# ---------------------------------------------------------------------------
# Task 3: TranscriptProjector <-> project_server_event parity
# ---------------------------------------------------------------------------


def test_sdk_and_server_projection_full_turn_parity():
    """SDK typed events and server JSON payloads project into identical transcript entries."""
    sid = "sess-parity-1"
    sdk_transcript = Transcript()
    srv_transcript = Transcript()
    sdk_transcript.begin_turn("explain and fix")
    srv_transcript.begin_turn("explain and fix")

    sdk_usages: list[tuple[Usage, str]] = []
    sdk_approvals: list[sdk_events.ApprovalRequested] = []
    sdk_questions: list[sdk_events.QuestionAsked] = []
    sdk_steered: list[str] = []
    sdk_interrupted: list[str] = []

    sdk_projector = TranscriptProjector(
        sdk_transcript,
        on_usage=lambda usage, s: sdk_usages.append((usage, s)),
        on_approval=sdk_approvals.append,
        on_ask=sdk_questions.append,
        on_steering_started=lambda text: (sdk_steered.append(text), None)[1],
        on_steering_interrupted=sdk_interrupted.append,
    )

    sink = _RecordingSink()
    payload_slot: list[dict[str, Any]] = [{}]
    srv_projector = _build_server_projector(
        "k1",
        srv_transcript,
        sink=sink,
        current_payload=payload_slot,
        expected_session_id=sid,
        on_steered=sink.steered.append,
        on_steering_interrupted=sink.interrupted.append,
    )

    usage = Usage(
        input_tokens=120,
        output_tokens=45,
        cache_read_tokens=30,
        cache_write_tokens=10,
        reasoning_tokens=15,
        seconds=1.5,
        requests=2,
        context_tokens=165,
        cache_reported=True,
    )

    pairs: list[tuple[sdk_events.AnyEvent, dict[str, Any]]] = [
        (sdk_events.ReasoningStarted(sid), {"type": "reasoning_started"}),
        (sdk_events.ReasoningDelta(sid, "thinking..."), {"type": "reasoning_delta", "text": "thinking..."}),
        (sdk_events.ReasoningFinished(sid), {"type": "reasoning_finished"}),
        (sdk_events.TextDelta(sid, "Hello "), {"type": "text_delta", "text": "Hello "}),
        (sdk_events.TextDelta(sid, "world"), {"type": "text_delta", "text": "world"}),
        (
            sdk_events.ToolStarted(sid, "c1", "bash", {"command": "pytest"}),
            {"type": "tool_started", "call_id": "c1", "name": "bash", "arguments": {"command": "pytest"}},
        ),
        (
            sdk_events.ToolProgress(sid, "c1", "running..."),
            {"type": "tool_progress", "call_id": "c1", "output": "running..."},
        ),
        (
            sdk_events.SubagentActivity(sid, "c1", "searching files"),
            {"type": "subagent_activity", "call_id": "c1", "activity": "searching files"},
        ),
        (
            sdk_events.ToolFinished(sid, "c1", "bash", "ok", ok=True, skipped=False),
            {"type": "tool_finished", "call_id": "c1", "name": "bash", "output": "ok", "ok": True, "skipped": False},
        ),
        (
            sdk_events.ToolStarted(sid, "c2", "bash", {"command": "false"}),
            {"type": "tool_started", "call_id": "c2", "name": "bash", "arguments": {"command": "false"}},
        ),
        (
            sdk_events.ToolFinished(sid, "c2", "bash", "boom", ok=False, skipped=False),
            {"type": "tool_finished", "call_id": "c2", "name": "bash", "output": "boom", "ok": False, "skipped": False},
        ),
        (
            sdk_events.ToolStarted(sid, "c3", "read_file", {"path": "a.py"}),
            {"type": "tool_started", "call_id": "c3", "name": "read_file", "arguments": {"path": "a.py"}},
        ),
        (
            sdk_events.ToolFinished(sid, "c3", "read_file", "", ok=True, skipped=True),
            {"type": "tool_finished", "call_id": "c3", "name": "read_file", "output": "", "ok": True, "skipped": True},
        ),
        (
            sdk_events.ToolStarted(sid, "c4", "ask_user", {"question": "proceed?"}),
            {"type": "tool_started", "call_id": "c4", "name": "ask_user", "arguments": {"question": "proceed?"}},
        ),
        (
            sdk_events.ToolFinished(sid, "c4", "ask_user", "(the user did not answer)", ok=True, skipped=False),
            {
                "type": "tool_finished",
                "call_id": "c4",
                "name": "ask_user",
                "output": "(the user did not answer)",
                "ok": True,
                "skipped": False,
            },
        ),
        (
            sdk_events.ServerToolStarted(sid, "s1", "web_search", {}),
            {"type": "server_tool_started", "call_id": "s1", "name": "web_search", "arguments": {}},
        ),
        (
            sdk_events.ServerToolFinished(sid, "s1", "web_search", {"query": "zettcode"}, "3 results", ok=True),
            {
                "type": "server_tool_finished",
                "call_id": "s1",
                "name": "web_search",
                "arguments": {"query": "zettcode"},
                "output": "3 results",
                "ok": True,
            },
        ),
        (sdk_events.CompactionStarted(sid), {"type": "compaction_started"}),
        (sdk_events.CompactionDelta(sid, "summary text"), {"type": "compaction_delta", "text": "summary text"}),
        (sdk_events.CompactionFinished(sid, applied=True), {"type": "compaction_finished", "applied": True}),
        (
            sdk_events.ModelStopped(sid, reason="max_output", message="Reached output limit"),
            {"type": "model_stopped", "reason": "max_output", "message": "Reached output limit"},
        ),
        (sdk_events.Steered(sid, "check tests too"), {"type": "steered", "text": "check tests too"}),
        (sdk_events.SteeringFinished(sid), {"type": "steering_finished"}),
        (sdk_events.SteeringInterrupted(sid, "old steer"), {"type": "steering_interrupted", "text": "old steer"}),
        (sdk_events.SteeringInterrupted(sid, "old steer 2"), {"type": "steering_interrupted", "text": "old steer 2"}),
        (sdk_events.Notice(sid, "MCP ready", level="info"), {"type": "notice", "text": "MCP ready", "level": "info"}),
        (
            sdk_events.ApprovalRequested(sid, "a1", "rm -rf /tmp/x", remember_supported=True, work_dir="/tmp"),
            {
                "type": "approval_requested",
                "call_id": "a1",
                "command": "rm -rf /tmp/x",
                "work_dir": "/tmp",
                "approved": None,
                "remember_supported": True,
            },
        ),
        (
            sdk_events.QuestionAsked(sid, "q1", "Pick one", options=("A", "B"), allow_multiple=True),
            {
                "type": "question_asked",
                "call_id": "q1",
                "question": "Pick one",
                "options": ["A", "B"],
                "allow_multiple": True,
                "answered": False,
            },
        ),
        (
            sdk_events.UsageUpdated(sid, usage),
            {
                "type": "usage_updated",
                "session_id": sid,
                "usage": {
                    "input_tokens": 120,
                    "output_tokens": 45,
                    "cache_read_tokens": 30,
                    "cache_write_tokens": 10,
                    "reasoning_tokens": 15,
                    "seconds": 1.5,
                    "requests": 2,
                    "context_tokens": 165,
                    "cache_reported": True,
                },
            },
        ),
        (sdk_events.Finished(sid, "done"), {"type": "finished", "text": "done"}),
    ]

    for sdk_ev, srv_payload in pairs:
        sdk_projector.project(sdk_ev)
        project_server_event(
            "k1",
            srv_transcript,
            "event",
            srv_payload,
            sink=sink,
            expected_session_id=sid,
            projector=srv_projector,
            payload_slot=payload_slot,
        )

    assert _entry_fingerprint(srv_transcript) == _entry_fingerprint(sdk_transcript)
    assert sink.usages == [usage]
    assert sdk_usages == [(usage, sid)]
    assert len(sink.approvals) == 1 and sink.approvals[0] is not None
    assert sink.approvals[0].call_id == sdk_approvals[0].call_id == "a1"
    assert sink.approvals[0].command == sdk_approvals[0].command == "rm -rf /tmp/x"
    assert sink.approvals[0].work_dir == sdk_approvals[0].work_dir == "/tmp"
    assert sink.approvals[0].remember_supported is True
    assert len(sink.questions) == 1 and sink.questions[0] is not None
    assert sink.questions[0].call_id == sdk_questions[0].call_id == "q1"
    assert sink.questions[0].options == sdk_questions[0].options == ("A", "B")
    assert sink.questions[0].allow_multiple is True
    assert sink.steered == sdk_steered == ["check tests too"]
    assert sink.interrupted == sdk_interrupted == ["old steer", "old steer 2"]
    # Repeated SteeringInterrupted only emits one notice because both share TranscriptProjector state.
    superseded = [
        e
        for e in srv_transcript.entries
        if isinstance(e, TextEntry) and e.kind is EntryKind.NOTICE and "superseded" in e.text
    ]
    assert len(superseded) == 1


def test_server_event_filtering_and_error_frame():
    """Already-settled approvals/questions, mismatched session usage, and error frames are handled cleanly."""
    transcript = Transcript()
    sink = _RecordingSink()

    # Already approved/answered payloads produce no SDK event and fire no sink callbacks.
    assert event_from_server_payload("event", {"type": "approval_requested", "call_id": "a1", "approved": True}) is None
    assert event_from_server_payload("event", {"type": "question_asked", "call_id": "q1", "answered": True}) is None
    assert event_from_server_payload("event", {"type": "raw"}) is None
    assert event_from_server_payload("event", {"type": "unknown_future_event"}) is None

    # Usage from another session is ignored when expected_session_id is set.
    project_server_event(
        "k1",
        transcript,
        "event",
        {"type": "usage_updated", "session_id": "other-session", "usage": {"input_tokens": 99}},
        sink=sink,
        expected_session_id="my-session",
    )
    assert sink.usages == []

    # Usage with omitted session_id is still accepted.
    project_server_event(
        "k1",
        transcript,
        "event",
        {"type": "usage_updated", "usage": {"input_tokens": 42}},
        sink=sink,
        expected_session_id="my-session",
    )
    assert len(sink.usages) == 1
    assert sink.usages[0].input_tokens == 42

    # Error frame closes thinking and appends an error notice TextEntry.
    project_server_event("k1", transcript, "event", {"type": "reasoning_started"}, sink=sink)
    project_server_event("k1", transcript, "error", {"message": "worker crashed"}, sink=sink)
    thinking = [e for e in transcript.entries if isinstance(e, ThinkingEntry)]
    errors = [e for e in transcript.entries if isinstance(e, TextEntry) and e.level is NoticeLevel.ERROR]
    assert thinking and thinking[0].status is EntryStatus.COMPLETED
    assert [e.text for e in errors] == ["worker crashed"]
    assert usage_from_payload({"input_tokens": 5, "output_tokens": 3}).total_tokens == 8


# ---------------------------------------------------------------------------
# Task 2: ForegroundHarnessController unit tests
# ---------------------------------------------------------------------------


def test_foreground_harness_controller_external_turn_usage():
    """external_turn_usage computes per-turn deltas cleanly for per-turn and thread-total telemetry."""
    base = ExternalUsage(complete=True)
    assert ForegroundHarnessController.external_turn_usage(base, None) == Usage()

    per_turn = TurnTelemetry(
        input_tokens=100,
        output_tokens=25,
        cached_input_tokens=40,
        generation_seconds=2.5,
        requests=3,
        thread_totals=False,
    )
    snap = ForegroundHarnessController.external_turn_usage(base, per_turn)
    assert snap.input_tokens == 100
    assert snap.output_tokens == 25
    assert snap.cache_read_tokens == 40
    assert snap.cache_reported is True
    assert snap.seconds == 2.5
    assert snap.requests == 3

    # Thread-total delta uses prior baseline.
    after_first = base.observe(
        TurnTelemetry(input_tokens=100, output_tokens=20, cached_input_tokens=10, thread_totals=True)
    )
    second_total = TurnTelemetry(input_tokens=160, output_tokens=55, cached_input_tokens=25, thread_totals=True)
    delta = ForegroundHarnessController.external_turn_usage(after_first, second_total)
    assert delta.input_tokens == 60
    assert delta.output_tokens == 35
    assert delta.cache_read_tokens == 15
    assert delta.requests == 1


@pytest.mark.asyncio
async def test_foreground_harness_controller_input_discovery_and_shutdown(tmp_path: Path, monkeypatch):
    """ForegroundHarnessController caches workspace-scoped input catalogs and cancels tasks on shutdown."""
    primary_ws = tmp_path / "primary"
    other_ws = tmp_path / "other"
    primary_ws.mkdir()
    other_ws.mkdir()

    fake_backend = SimpleNamespace(
        title="MockHarness",
        descriptor=SimpleNamespace(commands=(HarnessCommand("/static", "static cmd"),)),
    )
    monkeypatch.setattr(app_module, "external_backends", lambda: {"mock": fake_backend})

    host: Any = SimpleNamespace(
        client=SimpleNamespace(workspace=primary_ws),
        _workbench=None,
        _foreground_choice=None,
        _foreground_inputs={},
        _foreground_input_discovered=set(),
        _foreground_input_tasks={},
        _foreground_catalog_task=None,
        _foreground_stop=asyncio.Event(),
        _foreground_workspace_write=True,
        _foreground_collaboration="default",
        composer=SimpleNamespace(_hits=object()),
        completions=SimpleNamespace(visible=False),
        app=SimpleNamespace(invalidate=lambda: None),
    )
    controller = ForegroundHarnessController(host)
    host._foreground_input_key = controller.foreground_input_key
    host._active_external_harness = controller.active_external_harness

    assert controller.foreground_input_key("mock", primary_ws) == "mock"
    assert controller.foreground_input_key("mock", other_ws) == f"mock@{other_ws.resolve()}"
    assert ForegroundHarnessController.external_model_argument("mock:v1") is True
    assert ForegroundHarnessController.external_model_argument("unknown:v1") is False

    controller.record_discovered_input("mock", primary_ws, HarnessInputCatalog(commands=(HarnessCommand("/one", "1"),)))
    controller.update_foreground_commands("mock", (HarnessCommand("/two", "2"),), workspace=primary_ws)
    names = [cmd.name for cmd in host._foreground_inputs["mock"].commands]
    assert "/static" in names and "/one" in names and "/two" in names

    # Shutdown revokes stop and cancels background catalog/input tasks cleanly.
    never_catalog: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(60))
    never_input: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(60))
    host._foreground_catalog_task = never_catalog
    host._foreground_input_tasks["mock"] = never_input

    controller.revoke_stop_on_shutdown()
    assert host._foreground_stop.is_set()
    await controller.stop_background_tasks()
    assert never_catalog.cancelled()
    assert never_input.cancelled()
    assert host._foreground_input_tasks == {}


# ---------------------------------------------------------------------------
# Task 1: WorkbenchMixin decomposition invariants
# ---------------------------------------------------------------------------


def test_workbench_mixin_is_thin_composition_facade():
    """WorkbenchMixin composes focused mixins, preserves module symbols, and stays under 800 LOC."""
    expected_bases = (
        WorkbenchSidebarMixin,
        WorkbenchDiscoveryMixin,
        WorkbenchLifecycleMixin,
        WorkbenchSecondaryMixin,
        WorkbenchDriversMixin,
        WorkbenchRightPanelMixin,
        WorkbenchBotsMixin,
        WorkbenchApprovalsMixin,
        WorkbenchStateBase,
    )
    for base in expected_bases:
        assert issubclass(WorkbenchMixin, base), f"WorkbenchMixin must inherit {base.__name__}"

    # Module-level compatibility symbols stay importable from workbench_mixin.
    assert MIN_SIDEBAR_TERMINAL_WIDTH > 0
    assert RESIZE_SAVE_SECONDS > 0
    assert SidebarSlotWidget is not None
    assert "/quit" in _SHELL_GLOBAL_COMMANDS
    assert callable(_build_workbench_sink)

    # Facade file stays thin (< 800 LOC).
    facade_path = Path(workbench_mixin.__file__)
    line_count = len(facade_path.read_text(encoding="utf-8").splitlines())
    assert line_count < 800, f"workbench_mixin.py should stay < 800 LOC, got {line_count}"


def test_workbench_monkeypatch_bridges_and_sink(monkeypatch):
    """Monkeypatching workbench_mixin.time / RESIZE_SAVE_SECONDS reaches extracted mixins, and sink is a SessionSink."""
    monkeypatch.setattr(workbench_mixin, "time", lambda: 12345.5)
    monkeypatch.setattr(workbench_mixin, "RESIZE_SAVE_SECONDS", 0.02)

    assert WorkbenchStateBase._now() == 12345.5
    assert _resize_save_seconds() == 0.02

    seen: list[tuple[str, Any]] = []
    fake_host: Any = SimpleNamespace(
        _on_driver_session_bound=lambda k, sid: seen.append(("bound", (k, sid))),
        _on_driver_status=lambda k, st: seen.append(("status", (k, st))),
        _on_driver_approval=lambda k, p: seen.append(("approval", (k, p))),
        _on_driver_question=lambda k, p: seen.append(("question", (k, p))),
        _on_driver_usage=lambda k, u: seen.append(("usage", (k, u))),
        _on_driver_external_usage=lambda k, u, **kw: seen.append(("ext_usage", (k, u, kw))),
        _on_driver_title=lambda k, t: seen.append(("title", (k, t))),
        _on_driver_finished=lambda k, c, o, t: seen.append(("finished", (k, c, o, t))),
        _update_foreground_commands=lambda h, c, **kw: seen.append(("commands", (h, c, kw))),
        _on_driver_tasks=lambda k, t: seen.append(("tasks", (k, t))),
        _workbench_turn_parts=lambda t: ("seg",),
        _on_driver_steered=lambda k, t: seen.append(("steered", (k, t))),
        _on_driver_steering_interrupted=lambda k, t: seen.append(("interrupted", (k, t))),
        _on_driver_permission=lambda k, p: seen.append(("permission", (k, p))),
        _on_driver_changed=lambda k: seen.append(("changed", k)),
    )
    sink = _build_workbench_sink(fake_host)
    assert isinstance(sink, SessionSink)
    sink.on_session_bound("k1", "s1")
    sink.on_status("k1", "working")
    sink.on_title("k1", "Renamed")
    sink.on_changed("k1")
    assert seen == [
        ("bound", ("k1", "s1")),
        ("status", ("k1", "working")),
        ("title", ("k1", "Renamed")),
        ("changed", "k1"),
    ]
