"""TUI tests for external cold handoff, /context, /export, and foreground auto-title."""

from __future__ import annotations

import asyncio
import os
import time
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from test_zettcode_app import build_app

from zettcode.app.agent.workbench import TuiSessionState
from zettcode.app.ui.foreground import ForegroundChoice
from zettcode.app.ui.input_surface import ExternalInputSurface, HostCommandRoute
from zettcode.app.ui.secondary_host import SecondaryCommandHost
from zettcode.app.ui.widgets.context_page import ContextPage
from zettcode.daemon import external, state
from zettcode.harness import (
    AssistantText,
    Capabilities,
    Conversation,
    Harness,
    HarnessDescriptor,
    HarnessInputCatalog,
    OpenOptions,
    Prompt,
    ReasoningText,
    ToolCall,
    ToolOutcome,
    TurnEnd,
    TurnTelemetry,
)
from zettcode.plugin_api.commands import CommandContext
from zettcode.sdk.errors import SessionLockedError
from zettcode.sdk.external_session import list_foreground_sessions
from zettcode.sdk.harnesses import ExternalBackend
from zettcode.tui import TuiApp as TerminalApp


async def eventually(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("condition not met before timeout")
        await asyncio.sleep(0.01)


class _Conv(Conversation):
    def __init__(self, handle: str, telemetry: TurnTelemetry) -> None:
        self._handle = handle
        self._telemetry = telemetry

    @property
    def resume_handle(self) -> str | None:
        return self._handle

    async def turn(self, prompt: Prompt):
        yield ReasoningText("Analyzing prompt")
        yield ToolCall("call-1", "bash", {"command": "echo hi"})
        yield ToolOutcome("call-1", "hi")
        yield AssistantText(f"Answered: {prompt.text}")
        yield TurnEnd(text=f"Answered: {prompt.text}", telemetry=self._telemetry)


class _Harness(Harness):
    id = "agy"
    title = "AGY"
    capabilities = Capabilities(
        resume=True,
        select_model=True,
        interrupt_timeout=1.0,
        operator_approval=True,
        foreground_preview=True,
    )

    def __init__(self, telemetry: TurnTelemetry | None = None) -> None:
        self.opened: list[OpenOptions] = []
        self.telemetry = telemetry or TurnTelemetry(
            model="vendor-model",
            context_tokens=18_500,
            context_window=200_000,
            input_tokens=18_500,
            cached_input_tokens=6_000,
            output_tokens=320,
        )

    @asynccontextmanager
    async def open(self, options: OpenOptions):
        self.opened.append(options)
        yield _Conv(options.resume_handle or "vendor:h-1", self.telemetry)


def _install_vendor(monkeypatch: pytest.MonkeyPatch, app, vendor: _Harness) -> None:
    backend = ExternalBackend(HarnessDescriptor(vendor.id, vendor.title, vendor.capabilities), lambda: vendor)
    mapping = {vendor.id: backend}
    monkeypatch.setattr("zettcode.sdk.harnesses.external_backends", lambda: mapping)
    monkeypatch.setattr("zettcode.sdk.external_session.external_backends", lambda: mapping)
    monkeypatch.setattr("zettcode.app.ui.app.external_backends", lambda: mapping)
    app._foreground_choice = ForegroundChoice(vendor.id, vendor.title, "vendor-model", "Vendor Model")
    app._harness_draft = False


def test_external_input_surface_unblocks_context_and_export() -> None:
    app = build_app()
    surface = ExternalInputSurface("agy", "AGY", app.commands, HarnessInputCatalog())
    slash_names = {item.value for item in surface.slash_items("/")}
    assert "/context" in slash_names
    assert "/export" in slash_names
    assert isinstance(surface.route_submit("/context"), HostCommandRoute)
    assert isinstance(surface.route_submit("/export notes.md"), HostCommandRoute)


async def test_primary_foreground_external_auto_title_context_and_export(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    app = build_app()
    app.adopt(TerminalApp(app.root))
    app.app.resize(120, 30)
    vendor = _Harness()
    _install_vendor(monkeypatch, app, vendor)
    try:
        app._ensure_workbench()
        app._sync_primary_workbench()

        # First user prompt on an untitled primary external session auto-titles & persists to ExternalHistory.
        assert app.submit("Fix the external context view") is True
        await eventually(lambda: app._foreground_session is not None and not app._busy)
        assert app._session_title == "Fix the external context view"
        listed = list_foreground_sessions(app.client.workspace)
        assert len(listed) == 1 and listed[0].title == "Fix the external context view"

        # /context opens ContextPage with live vendor-reported occupancy & window.
        assert app.submit("/context") is True
        assert app.task is not None
        await asyncio.wait_for(app.task, 2)
        top_widget = app.app.screens.top.widget
        assert isinstance(top_widget, ContextPage)
        assert top_widget.title == "Context  18,500 / 200,000 tokens"
        rendered = "\n".join("".join(text for text, _ in line) for line in top_widget.lines(100))
        assert "Vendor-reported context" in rendered
        app.close_page()

        # /export writes Markdown with user/thinking/tool/assistant content.
        export_target = tmp_path / "primary_export.md"
        assert app.submit(f"/export {export_target}") is True
        assert app.task is not None
        await asyncio.wait_for(app.task, 2)
        assert export_target.is_file()
        content = export_target.read_text(encoding="utf-8")
        assert "# Fix the external context view" in content
        assert "Analyzing prompt" in content
        assert "### Tool: `bash`" in content
        assert "Answered: Fix the external context view" in content
    finally:
        await app.stop_background()


async def test_secondary_foreground_external_auto_title_context_and_export(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    app = build_app()
    app.adopt(TerminalApp(app.root))
    app.app.resize(120, 30)
    vendor = _Harness()
    _install_vendor(monkeypatch, app, vendor)
    try:
        wb = app._ensure_workbench()
        sec = TuiSessionState(
            key="draft:sec-parity",
            session_id=None,
            workspace=app.client.workspace,
            runtime_kind="external",
            title="New session",
            harness_id="agy",
            model="vendor-model",
            is_primary_local=False,
        )
        wb.add_session(sec)
        wb.active_session_key = sec.key

        # First user prompt on an untitled secondary external session auto-titles & persists.
        assert app._workbench_submit_secondary_prompt(sec, "Audit secondary external parity") is True
        await eventually(lambda: sec.session_id is not None and not sec.is_working)
        assert sec.title == "Audit secondary external parity"
        listed = {item.id: item.title for item in list_foreground_sessions(app.client.workspace)}
        assert listed[sec.session_id] == "Audit secondary external parity"

        # /context via SecondaryCommandHost returns ContextPage with live vendor context.
        sec_host = SecondaryCommandHost(app, sec)
        context_cmd = next(cmd for cmd in app.commands if cmd.name == "/context")
        result = await context_cmd.handler(CommandContext(argument="", ui=sec_host, host=sec_host, draft="/context"))
        assert isinstance(result.widget, ContextPage)
        assert result.widget.title == "Context  18,500 / 200,000 tokens"

        # /export on secondary external session writes Markdown cleanly.
        sec_export = tmp_path / "secondary_export.md"
        assert app._workbench_run_command(sec, f"/export {sec_export}") is True
        await eventually(lambda: sec_export.is_file())
        md = sec_export.read_text(encoding="utf-8")
        assert "# Audit secondary external parity" in md
        assert "Answered: Audit secondary external parity" in md
    finally:
        await app.stop_background()


async def test_tui_resume_adopts_stopped_external_daemon_and_refuses_live_daemon(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    app = build_app()
    app.adopt(TerminalApp(app.root))
    app.app.resize(120, 30)
    vendor = _Harness()
    _install_vendor(monkeypatch, app, vendor)
    app._foreground_choice = None
    try:
        registry = state.Registry()
        workspace = app.client.workspace.expanduser().resolve()

        # 1. Stopped external daemon journal is adopted into foreground via resume_session.
        stopped_id = str(uuid4())
        stopped_rec = registry.record(workspace, stopped_id, create=True)
        stopped_rec.save(
            state.State(
                session_id=stopped_id,
                workspace=str(workspace),
                pid=0,
                status="idle",
                token="dead-tok",
                started_at=1.0,
                model="vendor-model",
                title="Stopped Daemon Task",
                permission="auto",
                harness=vendor.id,
            )
        )
        stopped_journal = external.history_for(registry, str(workspace), stopped_id)
        stopped_journal.initialize(stopped_id, vendor.id, "vendor-model", foreground=False, handle="vendor:dead-h")
        turn = stopped_journal.begin(Prompt("daemon prompt"), sender="User", via="user", group=None)
        stopped_journal.append(turn, "assistant", text="daemon reply")
        stopped_journal.append(turn, "end", text="daemon reply", error=None, interrupted=False)

        await app.resume_session(stopped_id, allow_foreground=True)
        assert app._foreground_session is not None
        assert app._foreground_session.id == stopped_id
        assert app._session_title == "Stopped Daemon Task"

        # 2. Live external daemon cannot be adopted in foreground.
        live_id = str(uuid4())
        live_rec = registry.record(workspace, live_id, create=True)
        live_rec.save(
            state.State(
                session_id=live_id,
                workspace=str(workspace),
                pid=os.getpid(),
                status="idle",
                token="live-tok",
                started_at=time.time(),
                model="vendor-model",
                title="Live Daemon Task",
                permission="auto",
                harness=vendor.id,
            )
        )
        live_rec.beat()
        live_journal = external.history_for(registry, str(workspace), live_id)
        live_journal.initialize(live_id, vendor.id, "vendor-model", foreground=False, handle="vendor:live-h")

        with pytest.raises(SessionLockedError, match="currently running"):
            await app.resume_session(live_id, allow_foreground=True)
    finally:
        await app.stop_background()
