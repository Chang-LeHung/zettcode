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
from zettcode.commands.context_page import ContextPage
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
        await eventually(lambda: sec_export.is_file() and sec_export.stat().st_size > 0 and not app._now_tasks)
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


async def test_empty_session_model_opens_instantly_from_swr_cache_and_streams_incremental_updates(
    tmp_path, monkeypatch
) -> None:
    """Opening /model in an empty session renders cached external models in <10ms and streams incremental updates."""
    from zettcode.app.ui import app as app_module
    from zettcode.app.ui import foreground as fg_module
    from zettcode.harness import EffortOption, HarnessCatalog, HarnessModel
    from zettcode.plugin_api.model_page import ModelPage
    from zettcode.sdk.harness_cache import clear_memory_cache, write_cached_catalog
    from zettcode.tui import walk

    ws = (tmp_path / "ws").resolve()
    ws.mkdir()
    write_cached_catalog(
        "codex",
        ws,
        HarnessCatalog(
            models=(
                HarnessModel(
                    "gpt-5.4",
                    "GPT-5.4",
                    efforts=(EffortOption("none", ""), EffortOption("medium", ""), EffortOption("high", "")),
                    default_effort="medium",
                    supports_effort=True,
                ),
            )
        ),
    )
    write_cached_catalog(
        "agy",
        ws,
        HarnessCatalog(models=(HarnessModel("gemini-3-pro", "Gemini 3 Pro"),)),
    )
    clear_memory_cache()

    release_codex = asyncio.Event()
    release_agy = asyncio.Event()

    async def discover_codex(_workspace):
        await release_codex.wait()
        return (
            HarnessModel("gpt-5.4", "GPT-5.4"),
            HarnessModel("gpt-5.4-mini", "GPT-5.4 Mini"),
        )

    async def discover_agy(_workspace):
        await release_agy.wait()
        return HarnessCatalog(
            models=(
                HarnessModel("gemini-3-pro", "Gemini 3 Pro"),
                HarnessModel("gemini-3-flash", "Gemini 3 Flash"),
            ),
            input=HarnessInputCatalog(),
        )

    codex_desc = HarnessDescriptor("codex", "Codex", Capabilities(resume=True, select_model=True, select_effort=True))
    agy_desc = HarnessDescriptor("agy", "AGY", Capabilities(resume=True, select_model=True, bound_effort=True))
    backends = {
        "codex": ExternalBackend(codex_desc, lambda: _Harness(), model_discovery=discover_codex),
        "agy": ExternalBackend(agy_desc, lambda: _Harness(), catalog_discovery=discover_agy),
    }
    monkeypatch.setattr("zettcode.sdk.harnesses.external_backends", lambda: backends)
    monkeypatch.setattr(fg_module, "external_backends", lambda: backends)
    monkeypatch.setattr(app_module, "external_backends", lambda: backends)
    # Restore real _start_model_discovery so incremental background discovery runs.
    monkeypatch.setattr(
        app_module.ZettCodeApp,
        "_start_model_discovery",
        lambda self, *, retry=False: self._foreground_harness.start_model_discovery(retry=retry),
    )

    app = build_app(fresh_session=False)
    app.agent.runtime.config.workspace = ws
    app.adopt(TerminalApp(app.root))
    app.app.resize(120, 30)
    try:
        # Start fresh session and open /model while both live probes are still blocked.
        assert app.submit("/new") is True
        assert app.task is not None
        await asyncio.wait_for(app.task, 2)

        t0 = time.perf_counter()
        assert app.submit("/model") is True
        assert app.task is not None
        await asyncio.wait_for(app.task, 2)
        open_ms = (time.perf_counter() - t0) * 1000.0
        assert open_ms < (200.0 if os.name == "nt" else 50.0)

        page = next(w for w in walk(app.app.screens.top.widget) if isinstance(w, ModelPage))
        ext_args = [item.value.argument for item in page.list.items if isinstance(item.value, ForegroundChoice)]
        assert "codex:gpt-5.4" in ext_args
        assert "agy:gemini-3-pro" in ext_args

        # Release fast harness (codex) while slow harness (agy) stays blocked: picker updates incrementally!
        release_codex.set()
        await eventually(
            lambda: (
                "codex:gpt-5.4-mini"
                in [item.value.argument for item in page.list.items if isinstance(item.value, ForegroundChoice)]
            )
        )
        assert not release_agy.is_set()

        # Release slow harness (agy) -> final incremental update arrives.
        release_agy.set()
        await eventually(
            lambda: (
                "agy:gemini-3-flash"
                in [item.value.argument for item in page.list.items if isinstance(item.value, ForegroundChoice)]
            )
        )
    finally:
        release_codex.set()
        release_agy.set()
        await app.stop_background()


async def test_pre_turn_draft_switching_canonical_effort_and_post_turn_same_harness_switching(
    tmp_path, monkeypatch
) -> None:
    """Verify 0-turn cross-harness freedom after /effort, canonical effort clamping, and post-Turn-1 same-harness switching."""
    from zettcode.app.ui import app as app_module
    from zettcode.app.ui import foreground as fg_module
    from zettcode.harness import EffortOption, EffortOptions, HarnessCatalog, HarnessCommand, HarnessModel
    from zettcode.sdk.harness_cache import clear_memory_cache, write_cached_catalog

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    ws = (tmp_path / "ws").resolve()
    ws.mkdir()

    opened_calls: list[tuple[str, str, str | None, str | None]] = []

    class _MultiAdapter(Harness):
        def __init__(self, hid: str, title: str) -> None:
            from zettcode.harness import ApprovalCapability

            self.id = hid
            self.title = title
            self.capabilities = Capabilities(
                resume=True,
                select_model=True,
                select_effort=True,
                open_effort=True,
                foreground_approval=ApprovalCapability.FULL,
                operator_approval=True,
                foreground_preview=True,
                foreground_workspace_write=(hid == "codex"),
                foreground_plan=(hid == "codex"),
            )

        async def effort_options(self, options: OpenOptions) -> EffortOptions:
            if self.id == "codex":
                opts = (
                    EffortOption("none", "No reasoning"),
                    EffortOption("low", "Low"),
                    EffortOption("medium", "Medium"),
                    EffortOption("high", "High"),
                )
                return EffortOptions(opts, options.effort or "medium")
            if options.model == "haiku":
                return EffortOptions()
            opts = (
                EffortOption("off", "Off"),
                EffortOption("low", "Low"),
                EffortOption("medium", "Medium"),
                EffortOption("high", "High"),
                EffortOption("max", "Max"),
            )
            return EffortOptions(opts, options.effort or "high")

        @asynccontextmanager
        async def open(self, options: OpenOptions):
            opened_calls.append((self.id, options.model or "", options.effort, options.resume_handle))

            class _C(Conversation):
                resume_handle = options.resume_handle or f"{self.id}:handle-1"
                confirmed_model = options.model
                confirmed_effort = options.effort

                async def turn(self, prompt: Prompt):
                    yield AssistantText(f"reply from {options.model}")
                    yield TurnEnd(
                        text=f"reply from {options.model}",
                        telemetry=TurnTelemetry(model=options.model, effort=options.effort),
                    )

            yield _C()

    codex_adapter = _MultiAdapter("codex", "Codex")
    claude_adapter = _MultiAdapter("claude-code", "Claude Code")
    codex_models = (HarnessModel("gpt-5.4", "GPT-5.4"),)
    claude_models = (
        HarnessModel(
            "opus",
            "Claude Opus",
            efforts=(
                EffortOption("off", ""),
                EffortOption("low", ""),
                EffortOption("medium", ""),
                EffortOption("high", ""),
                EffortOption("max", ""),
            ),
            default_effort="high",
            supports_effort=True,
        ),
        HarnessModel(
            "sonnet",
            "Claude Sonnet",
            efforts=(EffortOption("low", ""), EffortOption("medium", ""), EffortOption("high", "")),
            default_effort="medium",
            supports_effort=True,
        ),
        HarnessModel("haiku", "Claude Haiku", supports_effort=False),
    )
    write_cached_catalog("codex", ws, HarnessCatalog(models=codex_models))
    write_cached_catalog(
        "claude-code",
        ws,
        HarnessCatalog(
            models=claude_models,
            input=HarnessInputCatalog(commands=(HarnessCommand("/compact", "Compact"),)),
        ),
    )
    clear_memory_cache()

    backends = {
        "codex": ExternalBackend(
            HarnessDescriptor("codex", "Codex", codex_adapter.capabilities, models=codex_models),
            lambda: codex_adapter,
        ),
        "claude-code": ExternalBackend(
            HarnessDescriptor(
                "claude-code",
                "Claude Code",
                claude_adapter.capabilities,
                models=claude_models,
                commands=(HarnessCommand("/compact", "Compact"),),
            ),
            lambda: claude_adapter,
        ),
    }
    monkeypatch.setattr("zettcode.sdk.harnesses.external_backends", lambda: backends)
    monkeypatch.setattr("zettcode.sdk.external_session.external_backends", lambda: backends)
    monkeypatch.setattr(fg_module, "external_backends", lambda: backends)
    monkeypatch.setattr(app_module, "external_backends", lambda: backends)

    app = build_app(fresh_session=True)
    ws = app.client.workspace.expanduser().resolve()
    write_cached_catalog("codex", ws, HarnessCatalog(models=codex_models))
    write_cached_catalog("claude-code", ws, HarnessCatalog(models=claude_models))
    clear_memory_cache()
    app._foreground_catalog = fg_module.foreground_choices(ws)
    app.adopt(TerminalApp(app.root))
    app.app.resize(120, 30)

    async def run_cmd(line: str) -> None:
        assert app.submit(line) is True
        if app.task is not None:
            await asyncio.wait_for(app.task, 2)

    try:
        # 1. Pick Codex on 0-turn draft and set /effort off -> adapted to Codex wire "none".
        await run_cmd("/model codex:gpt-5.4")
        await run_cmd("/effort off")
        assert app._foreground_session is not None
        assert app._foreground_session.saved_effort() == "none"
        assert app._foreground_effort == "off"
        # Header plays the live effort transition gauge animation right after /effort, then settles to (draft).
        assert "off" in app._model_header_right().text
        app._end_effort_animation()
        assert "gpt-5.4 · off · Default (draft)" in app._model_header_right().text

        # /codex remains editable on a 0-turn effort-bound session!
        await run_cmd("/codex read-only")
        assert app._foreground_workspace_write is False
        assert app._foreground_session.workspace_write is False

        # 2. Still 0 turns -> switching cross-harness to claude-code:opus succeeds and discards 0-turn Codex journal.
        await run_cmd("/model claude-code:opus")
        assert app._foreground_choice is not None and app._foreground_choice.argument == "claude-code:opus"
        assert app._foreground_session is None

        # Vendor /compact is hidden and blocked on a 0-turn external draft!
        slash_before = {item.value for item in app._input_surface().slash_items("/")}
        assert "/compact" not in slash_before
        assert "/codex" not in slash_before
        assert "/effort" in slash_before
        assert app.submit("/compact") is False

        # /effort ultra clamps cleanly onto Claude Opus's highest supported tier ("max").
        await run_cmd("/effort ultra")
        assert app._foreground_effort == "max"
        assert app._foreground_session is not None and app._foreground_session.saved_effort() == "max"

        # 3. Run Turn 1 -> binds session to Claude Code; vendor /compact now appears!
        assert app.submit("First Claude prompt") is True
        await eventually(lambda: not app._busy)
        assert opened_calls[-1] == ("claude-code", "opus", "max", None)
        bound_sid = app._foreground_session.id

        slash_after = {item.value for item in app._input_surface().slash_items("/")}
        assert "/compact" in slash_after

        # Cross-harness switching after Turn 1 is refused, while same-harness switching succeeds in-place!
        await run_cmd("/model codex:gpt-5.4")
        assert app._foreground_choice.argument == "claude-code:opus"
        assert any("cannot switch models across harnesses" in getattr(e, "text", "") for e in app.transcript.entries)

        # Switch in-place to claude-code:sonnet (supported: low..high -> clamps "max" down to "high").
        await run_cmd("/model claude-code:sonnet")
        assert app._foreground_choice.argument == "claude-code:sonnet"
        assert app._foreground_session.id == bound_sid
        assert app._foreground_effort == "high"
        assert app._foreground_session.saved_effort() == "high"

        assert app.submit("Second prompt on Sonnet") is True
        await eventually(lambda: not app._busy)
        assert opened_calls[-1] == ("claude-code", "sonnet", "high", "claude-code:handle-1")

        # Switch in-place to claude-code:haiku (supports_effort=False) -> clears effort and hides /effort!
        await run_cmd("/model claude-code:haiku")
        assert app._foreground_choice.argument == "claude-code:haiku"
        assert app._foreground_effort is None
        assert app._foreground_session.saved_effort() is None
        slash_haiku = {item.value for item in app._input_surface().slash_items("/")}
        assert "/effort" not in slash_haiku
        assert app.submit("/effort high") is False
    finally:
        await app.stop_background()


async def test_two_stage_auto_title_manual_protection_btw_review_and_usage_on_external_harness(
    tmp_path, monkeypatch
) -> None:
    """Verify Stage-2 LLM auto-title, /new title reset, external /btw, /code-review, and /usage external ledger."""
    from zettcode.app.ui import app as app_module
    from zettcode.app.ui import foreground as fg_module
    from zettcode.commands.usage_page import UsagePage
    from zettcode.tui import walk

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    ws = (tmp_path / "ws").resolve()
    ws.mkdir()

    vendor = _Harness(
        telemetry=TurnTelemetry(
            model="sonnet",
            context_tokens=12_000,
            context_window=200_000,
            input_tokens=1_200,
            cached_input_tokens=300,
            output_tokens=240,
            generation_seconds=1.2,
            requests=1,
        )
    )
    from zettcode.harness import HarnessModel

    vendor.id = "claude-code"
    vendor.title = "Claude Code"
    desc = HarnessDescriptor(
        vendor.id,
        vendor.title,
        vendor.capabilities,
        models=(HarnessModel("sonnet", "Claude Sonnet"),),
    )
    backend = ExternalBackend(desc, lambda: vendor)
    mapping = {vendor.id: backend}
    monkeypatch.setattr("zettcode.sdk.harnesses.external_backends", lambda: mapping)
    monkeypatch.setattr("zettcode.sdk.external_session.external_backends", lambda: mapping)
    monkeypatch.setattr(fg_module, "external_backends", lambda: mapping)
    monkeypatch.setattr(app_module, "external_backends", lambda: mapping)

    async def fake_llm_title(_client, *, question: str, answer: str) -> str:
        return "Summarized External Title"

    monkeypatch.setattr("zettcode.sdk.external_title._summarize_via_native_provider", fake_llm_title)

    app = build_app(fresh_session=True)
    app.agent.runtime.config.workspace = ws
    app._foreground_catalog = fg_module.foreground_choices(ws)
    app.adopt(TerminalApp(app.root))
    app.app.resize(120, 30)
    monkeypatch.setattr(type(app.app), "presenting", property(lambda _self: True))
    app._use_foreground(ForegroundChoice("claude-code", "Claude Code", "sonnet", "Claude Sonnet"))
    try:
        app._ensure_workbench()
        app._sync_primary_workbench()

        # 1. Usable commands are exposed on external harnesses (/broker, /code-review, /btw, /usage).
        slash = {item.value for item in app._input_surface().slash_items("/")}
        assert {"/broker", "/code-review", "/btw", "/usage"} <= slash

        # 2. Submit Turn 1 -> Stage-1 provisional title upgrades asynchronously to Stage-2 LLM title!
        assert app.submit("Investigate external session title generation") is True
        await eventually(lambda: app._session_title == "Summarized External Title")
        assert app._foreground_session is not None
        assert app._foreground_session.saved_title() == "Summarized External Title"

        # 3. External /btw reads recent ExternalHistory context and answers via side lane without mutating journal.
        asked_prompts: list[str] = []

        async def fake_ask(prompt_text: str, *, cache: str = "off", origin: str = "btw") -> str:
            asked_prompts.append(prompt_text)
            return "Side answer from external history"

        monkeypatch.setattr(app.client.session, "ask", fake_ask)
        assert app.submit("/btw what did we just ask?") is True
        if app.task is not None:
            await asyncio.wait_for(app.task, 2)
        await eventually(
            lambda: app.side_answer_panel.answer is not None and app.side_answer_panel.answer.state == "answered"
        )
        assert len(asked_prompts) == 1
        assert "Investigate external session title generation" in asked_prompts[0]
        assert app.side_answer_panel.answer.body == "Side answer from external history"

        # 4. /code-review routes its prompt through the foreground external session instead of native ZettCode.
        prev_opens = len(vendor.opened)
        assert app.submit("/code-review focus on title safety") is True
        if app.task is not None:
            await asyncio.wait_for(app.task, 2)
        assert len(vendor.opened) == prev_opens + 1

        # 5. /usage workspace ledger merges external-history token spend alongside native sessions.
        assert app.submit("/usage") is True
        await eventually(lambda: any(isinstance(w, UsagePage) for w in walk(app.app.screens.top.widget)))
        usage_page = next(w for w in walk(app.app.screens.top.widget) if isinstance(w, UsagePage))
        assert usage_page.ledger.total.input_tokens >= 2_400
        assert any(m.model == "claude-code:sonnet" for m in usage_page.ledger.models)
        app.close_page()

        # 6. /new clears _session_title completely so stale titles never leak into the next draft.
        assert app.submit("/new") is True
        if app.task is not None:
            await asyncio.wait_for(app.task, 2)
        assert app._session_title is None

        # 7. Explicit /title before Turn 1 is protected and never overwritten by Stage-1 or Stage-2 auto-title.
        app._use_foreground(ForegroundChoice("claude-code", "Claude Code", "sonnet", "Claude Sonnet"))
        assert app.submit("/title Handcrafted Name") is True
        if app.task is not None:
            await asyncio.wait_for(app.task, 2)
        assert app.submit("Another first turn") is True
        await eventually(lambda: not app._busy)
        await asyncio.sleep(0.05)
        assert app._session_title == "Handcrafted Name"
        assert app._foreground_session is not None
        assert app._foreground_session.saved_title() == "Handcrafted Name"
    finally:
        await app.stop_background()


async def test_secondary_external_stage2_title_btw_recap_zero_turn_switch_and_busy_commands(
    tmp_path, monkeypatch
) -> None:
    """Pin Round-1 fixes on secondary external sessions: Stage-2 title, /btw, /recap, 0-turn switching, busy /title & /model."""
    from zettcode.app.ui import app as app_module
    from zettcode.app.ui import foreground as fg_module
    from zettcode.harness import ApprovalCapability, EffortOption, EffortOptions, HarnessCatalog, HarnessModel
    from zettcode.sdk.harness_cache import CACHE_ENV_VAR, clear_memory_cache, write_cached_catalog

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv(CACHE_ENV_VAR, str(tmp_path / "cache" / "harness-catalogs.json"))
    clear_memory_cache()
    ws = (tmp_path / "ws").resolve()
    ws.mkdir()

    turn_gate = asyncio.Event()
    turn_gate.set()
    turn_started = asyncio.Event()
    opened: list[tuple[str, str | None, str | None]] = []

    class _SecAdapter(Harness):
        def __init__(self, hid: str, title: str) -> None:
            self.id = hid
            self.title = title
            self.capabilities = Capabilities(
                resume=True,
                select_model=True,
                select_effort=True,
                open_effort=True,
                interrupt_timeout=2.0,
                foreground_approval=ApprovalCapability.FULL,
                operator_approval=True,
                foreground_interrupt=True,
                foreground_preview=True,
                foreground_workspace_write=(hid == "codex"),
                foreground_plan=(hid == "codex"),
            )

        async def effort_options(self, options: OpenOptions) -> EffortOptions:
            if self.id == "codex":
                opts = (EffortOption("none", "Off"), EffortOption("medium", "Med"), EffortOption("high", "High"))
                if options.effort is not None and all(o.id != options.effort for o in opts):
                    raise ValueError(f"Codex rejects {options.effort!r}")
                return EffortOptions(opts, options.effort or "medium")
            opts = (EffortOption("off", "Off"), EffortOption("medium", "Med"), EffortOption("high", "High"))
            if options.effort is not None and all(o.id != options.effort for o in opts):
                raise ValueError(f"Claude rejects {options.effort!r}")
            return EffortOptions(opts, options.effort or "high")

        @asynccontextmanager
        async def open(self, options: OpenOptions):
            opened.append((self.id, options.model, options.effort))

            class _C(Conversation):
                resume_handle = options.resume_handle or f"{self.id}:sec-1"
                confirmed_model = options.model
                confirmed_effort = options.effort

                async def turn(self, prompt: Prompt):
                    turn_started.set()
                    await turn_gate.wait()
                    yield AssistantText(f"sec reply: {prompt.text}")
                    yield TurnEnd(
                        text=f"sec reply: {prompt.text}",
                        telemetry=TurnTelemetry(
                            model=options.model,
                            effort=options.effort,
                            input_tokens=500,
                            output_tokens=100,
                            requests=1,
                        ),
                    )

            yield _C()

    codex_models = (
        HarnessModel(
            "gpt-5.4",
            "GPT-5.4",
            efforts=(EffortOption("none", ""), EffortOption("medium", ""), EffortOption("high", "")),
            default_effort="medium",
            supports_effort=True,
        ),
    )
    claude_models = (
        HarnessModel(
            "sonnet",
            "Claude Sonnet",
            efforts=(EffortOption("off", ""), EffortOption("medium", ""), EffortOption("high", "")),
            default_effort="high",
            supports_effort=True,
        ),
        HarnessModel(
            "opus",
            "Claude Opus",
            efforts=(EffortOption("off", ""), EffortOption("medium", ""), EffortOption("high", "")),
            default_effort="high",
            supports_effort=True,
        ),
    )
    write_cached_catalog("codex", ws, HarnessCatalog(models=codex_models))
    write_cached_catalog("claude-code", ws, HarnessCatalog(models=claude_models))
    clear_memory_cache()

    backends = {
        "codex": ExternalBackend(
            HarnessDescriptor("codex", "Codex", _SecAdapter("codex", "Codex").capabilities, models=codex_models),
            lambda: _SecAdapter("codex", "Codex"),
        ),
        "claude-code": ExternalBackend(
            HarnessDescriptor(
                "claude-code",
                "Claude Code",
                _SecAdapter("claude-code", "Claude Code").capabilities,
                models=claude_models,
            ),
            lambda: _SecAdapter("claude-code", "Claude Code"),
        ),
    }
    monkeypatch.setattr("zettcode.sdk.harnesses.external_backends", lambda: backends)
    monkeypatch.setattr("zettcode.sdk.external_session.external_backends", lambda: backends)
    monkeypatch.setattr(fg_module, "external_backends", lambda: backends)
    monkeypatch.setattr(app_module, "external_backends", lambda: backends)

    async def fake_llm_title(_client, *, question: str, answer: str) -> str:
        return "Secondary LLM Summarized Title"

    monkeypatch.setattr("zettcode.sdk.external_title._summarize_via_native_provider", fake_llm_title)

    side_prompts: list[str] = []

    async def fake_side_ask(_client, prompt_text: str, **_kwargs) -> str:
        side_prompts.append(prompt_text)
        on_delta = _kwargs.get("on_delta")
        if callable(on_delta):
            on_delta("Secondary side answer")
        return "Secondary side answer"

    monkeypatch.setattr("zettcode.sdk.external_title.ask_external_side", fake_side_ask)

    app = build_app(fresh_session=True)
    ws = app.client.workspace.expanduser().resolve()
    write_cached_catalog("codex", ws, HarnessCatalog(models=codex_models))
    write_cached_catalog("claude-code", ws, HarnessCatalog(models=claude_models))
    clear_memory_cache()
    app._foreground_catalog = fg_module.foreground_choices(ws)
    app.adopt(TerminalApp(app.root))
    app.app.resize(120, 30)
    try:
        wb = app._ensure_workbench()
        app._workbench_new_session(ws)
        sec = wb.active_session()
        assert sec is not None and not sec.is_primary_local

        # 1. Secondary 0-turn external draft: /model codex:gpt-5.4 -> /effort off translates to wire "none".
        assert app._workbench_run_command(sec, "/model codex:gpt-5.4") is True
        assert app._workbench_run_command(sec, "/effort off") is True
        if sec.command_task is not None:
            await asyncio.wait_for(sec.command_task, 2)
        assert sec.session_id is not None
        old_codex_sid = sec.session_id
        assert sec.effort == "off"
        rebuilt_driver = app._build_external_driver(sec)
        assert rebuilt_driver.effort == "none"

        # /export and /recap are hidden on 0-turn drafts!
        slash_0 = {item.value for item in app._input_surface().slash_items("/")}
        assert "/export" not in slash_0
        assert "/recap" not in slash_0

        # Still 0 turns -> cross-harness /model claude-code:sonnet succeeds and deletes the unused 0-turn Codex journal!
        assert app._workbench_run_command(sec, "/model claude-code:sonnet") is True
        assert sec.harness_id == "claude-code" and sec.model == "sonnet"
        assert sec.session_id is None
        assert old_codex_sid not in {s.id for s in list_foreground_sessions(ws)}

        # 2. Submit Turn 1 -> Stage-1 provisional auto-title upgrades to Stage-2 LLM title!
        assert app._workbench_submit("Refactor JWT middleware rotation") is True
        await eventually(lambda: not sec.is_working and sec.title == "Secondary LLM Summarized Title")
        assert sec.session_id is not None
        listed = {s.id: s.title for s in list_foreground_sessions(ws)}
        assert listed[sec.session_id] == "Secondary LLM Summarized Title"

        # 3. Secondary external /btw succeeds via isolated ask_external_side with ExternalHistory excerpt!
        assert app._workbench_run_command(sec, "/btw summarize secondary") is True
        if sec.command_task is not None:
            await asyncio.wait_for(sec.command_task, 2)
        await eventually(lambda: sec.side_answer is not None and sec.side_answer.state == "answered")
        assert any("Refactor JWT middleware rotation" in p for p in side_prompts)
        assert sec.side_answer.body == "Secondary side answer"

        # 4. Busy mid-turn /title, /model, and /effort on secondary external session never hit SessionLockedError!
        turn_gate.clear()
        turn_started.clear()
        assert app._workbench_submit("Second turn while busy") is True
        await asyncio.wait_for(turn_started.wait(), 2)
        assert sec.is_working is True

        assert app._workbench_run_command(sec, "/title Mid-Turn Manual Title") is True
        if sec.command_task is not None:
            await asyncio.wait_for(sec.command_task, 2)
        assert sec.title == "Mid-Turn Manual Title"

        assert app._workbench_run_command(sec, "/model claude-code:opus") is True
        assert app._workbench_run_command(sec, "/effort medium") is True
        turn_gate.set()
        await eventually(
            lambda: (
                not sec.is_working
                and not sec.queued_commands
                and (sec.command_task is None or sec.command_task.done())
                and sec.model == "opus"
                and sec.effort == "medium"
            )
        )
        await eventually(
            lambda: (
                {s.id: s.title for s in list_foreground_sessions(ws)}.get(sec.session_id or "")
                == "Mid-Turn Manual Title"
            )
        )

        # 5. Resumed untitled multi-turn secondary external session does not mutate in-memory title on Turn 2+ (#14).
        from zettcode.wording import UNTITLED_SESSION

        sec.title = UNTITLED_SESSION
        assert sec.has_messages is True
        assert app._workbench_submit("Turn three on untitled") is True
        await eventually(lambda: not sec.is_working)
        assert sec.title == UNTITLED_SESSION
    finally:
        turn_gate.set()
        await app.stop_background()


async def test_primary_code_review_trusted_live_review_and_mid_turn_staging_safety(tmp_path, monkeypatch) -> None:
    """Pin Round-1 fixes #3, #5, #9, #10: trusted /code-review ForegroundStop, mid-turn _UNSET & invalid effort rejection."""
    from zettcode.app.ui import app as app_module
    from zettcode.app.ui import foreground as fg_module
    from zettcode.harness import ApprovalCapability, EffortOption, EffortOptions, HarnessCommand, HarnessModel
    from zettcode.sdk.external_session import ForegroundSession, ForegroundStop
    from zettcode.sdk.harness_cache import CACHE_ENV_VAR, clear_memory_cache

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv(CACHE_ENV_VAR, str(tmp_path / "cache" / "harness-catalogs.json"))
    clear_memory_cache()
    ws = (tmp_path / "ws").resolve()
    ws.mkdir()

    turn_gate = asyncio.Event()
    turn_started = asyncio.Event()
    prompts_seen: list[str] = []

    class _TrustedHarness(Harness):
        id = "claude-code"
        title = "Claude Code"
        capabilities = Capabilities(
            resume=True,
            select_model=True,
            select_effort=True,
            open_effort=True,
            interrupt_timeout=2.0,
            foreground_approval=ApprovalCapability.FULL,
            operator_approval=True,
            user_questions=True,
            foreground_interrupt=True,
            foreground_preview=True,
            foreground_broker=True,
            foreground_workspace_write=True,
            foreground_plan=True,
        )

        async def effort_options(self, options: OpenOptions) -> EffortOptions:
            if options.model == "haiku":
                if options.effort is not None:
                    raise ValueError("haiku has no effort")
                return EffortOptions()
            opts = (EffortOption("low", ""), EffortOption("medium", ""), EffortOption("high", ""))
            if options.effort is not None and all(o.id != options.effort for o in opts):
                raise ValueError(f"Unsupported effort {options.effort!r}")
            return EffortOptions(opts, options.effort or "high")

        @asynccontextmanager
        async def open(self, options: OpenOptions):
            class _C(Conversation):
                resume_handle = options.resume_handle or "claude:trusted-1"
                confirmed_model = options.model
                confirmed_effort = options.effort

                async def turn(self, prompt: Prompt):
                    prompts_seen.append(prompt.text)
                    turn_started.set()
                    await turn_gate.wait()
                    yield AssistantText(f"ok:{options.model}:{options.effort}")
                    yield TurnEnd(text=f"ok:{options.model}:{options.effort}")

            yield _C()

    adapter = _TrustedHarness()
    models = (
        HarnessModel("sonnet", "Claude Sonnet"),
        HarnessModel("opus", "Claude Opus"),
        HarnessModel("haiku", "Claude Haiku"),
    )
    desc = HarnessDescriptor("claude-code", "Claude Code", adapter.capabilities, models=models)
    mapping = {"claude-code": ExternalBackend(desc, lambda: adapter)}
    monkeypatch.setattr("zettcode.sdk.harnesses.external_backends", lambda: mapping)
    monkeypatch.setattr("zettcode.sdk.external_session.external_backends", lambda: mapping)
    monkeypatch.setattr(fg_module, "external_backends", lambda: mapping)
    monkeypatch.setattr(app_module, "external_backends", lambda: mapping)

    app = build_app(fresh_session=True)
    app.agent.runtime.config.workspace = ws
    app.agent.runtime.config.trusted_foreground_harnesses = ("claude-code",)
    app._foreground_catalog = fg_module.foreground_choices(ws)
    app.adopt(TerminalApp(app.root))
    app.app.resize(120, 30)
    monkeypatch.setattr(type(app.app), "presenting", property(lambda _self: True))
    app._use_foreground(ForegroundChoice("claude-code", "Claude Code", "sonnet", "Claude Sonnet"))
    app._foreground_workspace_write = fg_module.codex_workspace_write_supported()
    app._foreground_collaboration = "plan"
    try:
        # 1. record_discovered_input replaces stale leaked commands instead of unioning them (#10).
        key = app._foreground_input_key("claude-code", ws)
        app._foreground_inputs[key] = HarnessInputCatalog(commands=(HarnessCommand("/leaked-old", "Leaked"),))
        app._record_discovered_input(
            "claude-code", ws, HarnessInputCatalog(commands=(HarnessCommand("/fresh-ws", "Fresh"),))
        )
        assert [c.name for c in app._foreground_inputs[key].commands] == ["/fresh-ws"]

        # 2. Bind session with effort="high", then run inline command turn via app.prompt (as /code-review does)
        # under trusted_foreground_harnesses + workspace_write=True (requires ForegroundStop!).
        turn_gate.clear()
        turn_started.clear()
        assert app.submit("/effort high") is True
        if app.task is not None:
            await asyncio.wait_for(app.task, 2)
        assert app._foreground_session is not None
        assert app._foreground_session.saved_effort() == "high"

        async def _inline_review_cmd() -> None:
            app._set_busy(True)
            try:
                ok = await app.prompt("Perform thorough code review", shown="/code-review")
                assert ok is True
            finally:
                app._settle_queues(True, turn=False)
                app._set_busy(False)
                app._start_next_command()

        app._task = asyncio.create_task(_inline_review_cmd())
        await asyncio.wait_for(turn_started.wait(), 2)
        # During the inline command turn, ForegroundStop is allocated and _turn_running is True!
        assert app._turn_running is True
        assert isinstance(app._foreground_stop, ForegroundStop)

        # Queue a follow-up during the inline review turn, reject invalid mid-turn /effort, and stage /model opus
        # while cache is cold (preserving saved effort "high" via _UNSET rather than wiping to None!).
        assert app.submit("Follow-up after review") is True
        assert len(app._follow_ups) == 1

        app._run_command_now(
            next(c for c in app.commands if c.name == "/effort"),
            "bogus_invalid_tier",
            draft="/effort bogus_invalid_tier",
        )
        await eventually(lambda: not app._now_tasks)
        assert app._foreground_effort == "high"

        # Temporarily simulate uncached model switch mid-turn -> must preserve saved_effort() == "high"!
        monkeypatch.setattr("zettcode.app.ui.foreground_harness.cached_model_efforts", lambda *_a, **_kw: None)
        monkeypatch.setattr("zettcode.app.ui.foreground_harness.cached_model_supports_effort", lambda *_a, **_kw: None)
        app._run_command_now(
            next(c for c in app.commands if c.name == "/model"), "claude-code:opus", draft="/model claude-code:opus"
        )
        await eventually(lambda: not app._now_tasks)

        # Let both the inline review turn AND the queued follow-up turn finish!
        turn_gate.set()
        await eventually(lambda: not app._busy and len(prompts_seen) == 2)
        assert ForegroundSession.read(app.client.workspace, app._foreground_session.id).model == "opus"
        assert ForegroundSession.read(app.client.workspace, app._foreground_session.id).saved_effort() == "high"
    finally:
        turn_gate.set()
        await app.stop_background()


async def test_round2_cross_workspace_secondary_side_lane_canonical_reload_and_rename_before_followup(
    tmp_path, monkeypatch
) -> None:
    """Pin Round-2 fixes: cross-workspace worker side routing (HIGH-2), canonical effort reload (MEDIUM-2), and awaited rename before follow-ups (MEDIUM-1/3)."""
    from pathlib import Path
    from types import SimpleNamespace

    from zettcode.app.agent.workbench import discover_disk_sessions
    from zettcode.app.ui import app as app_module
    from zettcode.app.ui import foreground as fg_module
    from zettcode.harness import ApprovalCapability, EffortOption, EffortOptions, HarnessModel
    from zettcode.sdk.external_session import ForegroundSession

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    other_ws = (tmp_path / "repo-b").resolve()
    other_ws.mkdir()

    turn_gate = asyncio.Event()
    turn_started = asyncio.Event()
    turns_run = 0

    class _R2Codex(Harness):
        id = "codex"
        title = "Codex"
        capabilities = Capabilities(
            resume=True,
            select_model=True,
            select_effort=True,
            open_effort=True,
            interrupt_timeout=2.0,
            foreground_approval=ApprovalCapability.FULL,
            operator_approval=True,
            foreground_interrupt=True,
            foreground_preview=True,
        )

        async def effort_options(self, options: OpenOptions) -> EffortOptions:
            opts = (EffortOption("none", "Off"), EffortOption("medium", "Med"), EffortOption("high", "High"))
            return EffortOptions(opts, options.effort or "none")

        @asynccontextmanager
        async def open(self, options: OpenOptions):
            class _C(Conversation):
                resume_handle = options.resume_handle or "codex:r2-1"
                confirmed_model = options.model
                confirmed_effort = options.effort

                async def turn(self, prompt: Prompt):
                    nonlocal turns_run
                    turns_run += 1
                    turn_started.set()
                    await turn_gate.wait()
                    yield AssistantText(f"r2:{prompt.text}")
                    yield TurnEnd(text=f"r2:{prompt.text}")

            yield _C()

    adapter = _R2Codex()
    models = (HarnessModel("gpt-5.4", "GPT-5.4"),)
    mapping = {
        "codex": ExternalBackend(
            HarnessDescriptor("codex", "Codex", adapter.capabilities, models=models), lambda: adapter
        )
    }
    monkeypatch.setattr("zettcode.sdk.harnesses.external_backends", lambda: mapping)
    monkeypatch.setattr("zettcode.sdk.external_session.external_backends", lambda: mapping)
    monkeypatch.setattr(fg_module, "external_backends", lambda: mapping)
    monkeypatch.setattr(app_module, "external_backends", lambda: mapping)

    # 1. MEDIUM-2: Codex journal saved with wire effort "none" discovers & reloads as canonical "off".
    saved_fg = await ForegroundSession.create_with_effort(other_ws, "codex", "gpt-5.4", "none", title="Repo B Codex")
    turn_gate.set()
    await saved_fg.prompt(Prompt("Seed repo-b history"))
    discovered = discover_disk_sessions(store=tmp_path / "native-store")
    disc_match = next(d for d in discovered if d.session_id == saved_fg.id)
    assert disc_match.effort == "off"

    app = build_app(fresh_session=True)
    app._foreground_catalog = fg_module.foreground_choices(app.client.workspace)
    app.adopt(TerminalApp(app.root))
    app.app.resize(120, 30)
    try:
        wb = app._ensure_workbench()
        unloaded = TuiSessionState(
            key=f"ext:codex:{saved_fg.id}",
            workspace=other_ws,
            runtime_kind="external",
            session_id=saved_fg.id,
            harness_id="codex",
            model="gpt-5.4",
            title="Repo B Codex",
            status="unloaded",
        )
        wb.add_session(unloaded)
        await app._workbench_activate(unloaded.key)
        assert unloaded.effort == "off"

        # 2. HIGH-2: Cross-workspace secondary /btw and ask_external_ephemeral route to repo-b's worker!
        worker_calls: list[tuple[str, Path, str]] = []

        class _FakeRepoBWorker:
            def ask_side_question_stream(self, question: str, *, session_id=None, ephemeral: bool = False):
                assert ephemeral is True and session_id is None
                worker_calls.append(("stream", other_ws, question))

                async def _gen():
                    yield ("event", {"type": "text_delta", "text": "Read from repo-b README"})
                    yield ("result", {"type": "result", "text": "Read from repo-b README"})

                return _gen()

            async def ask_ephemeral_side(self, question: str, *, timeout=None) -> str:
                worker_calls.append(("ask", other_ws, question))
                return "Recap from repo-b worker"

        async def _fake_acquire(target_ws):
            assert target_ws.expanduser().resolve() == other_ws
            return _FakeRepoBWorker()

        monkeypatch.setattr(app, "_ensure_worker_pool", lambda: SimpleNamespace(acquire=_fake_acquire))

        assert app._workbench_run_command(unloaded, "/btw check README.md") is True
        if unloaded.command_task is not None:
            await asyncio.wait_for(unloaded.command_task, 2)
        await eventually(lambda: unloaded.side_answer is not None and unloaded.side_answer.state == "answered")
        assert unloaded.side_answer.body == "Read from repo-b README"
        assert worker_calls[0][0] == "stream"
        assert str(other_ws) in worker_calls[0][2]

        sec_host = SecondaryCommandHost(app, unloaded)
        ephemeral_reply = await sec_host.ask_external_ephemeral("Summarize repo-b")
        assert ephemeral_reply == "Recap from repo-b worker"
        assert worker_calls[1][0] == "ask"

        # 3. MEDIUM-1 & MEDIUM-3: Primary mid-turn /title + queued follow-up flushes rename BEFORE follow-up locks journal!
        app._switch_active_view(app._primary_session_state())
        app._use_foreground(ForegroundChoice("codex", "Codex", "gpt-5.4", "GPT-5.4"))
        app._foreground_workspace_write = False
        turns_run = 0
        turn_gate.clear()
        turn_started.clear()
        assert app.submit("Primary turn 1") is True
        await asyncio.wait_for(turn_started.wait(), 2)
        primary_sid = app._foreground_session.id
        assert app.submit("Primary queued follow-up") is True
        assert app.submit("/title Primary Mid-Turn Renamed") is True
        await eventually(lambda: app._session_title == "Primary Mid-Turn Renamed" and not app._now_tasks)
        turn_gate.set()
        await eventually(lambda: not app._busy and turns_run == 2)
        assert ForegroundSession.read(app.client.workspace, primary_sid).saved_title() == "Primary Mid-Turn Renamed"
    finally:
        turn_gate.set()
        await app.stop_background()
