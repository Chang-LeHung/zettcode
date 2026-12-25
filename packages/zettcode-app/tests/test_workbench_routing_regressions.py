"""Regressions for command routing, draft detachment, and workbench history paging."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest
from test_zettcode_app import FakeClient, FakeConfig, FakeRuntime, rows_and_commands

from zettcode.app.agent.agent import TerminalAgent
from zettcode.app.agent.workbench import DiscoveredSession, TuiSessionState, native_session_key
from zettcode.app.ui.app import ZettCodeApp
from zettcode.app.ui.followups import FollowUp
from zettcode.app.ui.foreground import ForegroundChoice
from zettcode.plugin_api.commands import Command
from zettcode.plugin_api.entries import NoticeLevel, TextEntry
from zettcode.session_mode import MODE_BOT, MODE_GENERAL
from zettcode.tui import ConfirmDialog, KeyEvent, walk


@pytest.fixture
async def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ZettCodeApp]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = FakeConfig(workspace=workspace, store=tmp_path / "sessions", update_enabled=False)
    runtime = FakeRuntime(FakeClient(), config=config, plugins=rows_and_commands(config=config))
    runtime.persistence.root = config.store
    shell = ZettCodeApp(TerminalAgent(runtime))
    shell._workspaces_file = tmp_path / "workspaces.json"
    monkeypatch.setattr(shell, "_warm_workspace_worker", lambda _workspace: None)
    shell.app.resize(140, 28)
    shell.app.mount()
    try:
        yield shell
    finally:
        await shell._stop_workbench()


@pytest.fixture
def bot_command(app: ZettCodeApp) -> Command:
    command = Command(
        name="/bot-only-test",
        description="Test Bot-only command",
        handler=Mock(side_effect=AssertionError("a Bot-only command ran in a general session")),
        type="plugin",
        modes=(MODE_BOT,),
    )
    app._commands = (*app._commands, command)
    return command


def _open_secondary_draft(app: ZettCodeApp) -> TuiSessionState:
    app._workbench_new_session(app.client.workspace)
    draft = app._ensure_workbench().active_session()
    assert draft is not None and not draft.is_primary_local and draft.session_id is None
    assert draft.runtime_kind == "native" and draft.mode == MODE_GENERAL
    return draft


def test_submit_blocks_bot_only_command_with_hidden_foreground_primary(
    app: ZettCodeApp, bot_command: Command, monkeypatch: pytest.MonkeyPatch
) -> None:
    workbench = app._ensure_workbench()
    secondary = _open_secondary_draft(app)
    # A foreground choice on the hidden primary must not change how the visible draft routes commands.
    app._foreground_choice = ForegroundChoice("claude-code", "Claude Code", "sonnet", "Sonnet")
    # If submit skips the native route, the mode-filtered slash token can be mistaken for a prompt.
    monkeypatch.setattr(app, "_build_native_driver", Mock(side_effect=AssertionError("started a secondary prompt")))
    monkeypatch.setattr(app, "_submit_foreground", Mock(side_effect=AssertionError("sent to the hidden harness")))
    raw = f"{bot_command.name} example"
    app.composer.set_text(raw)

    assert app.submit(raw) is False

    assert app._flash is not None
    assert app._flash[0] == f"{bot_command.name} is only available in bot sessions."
    assert app._flash[2] == "error"
    assert app.composer.text == raw
    assert workbench.active_session() is secondary
    assert app._foreground_choice is not None


def test_switching_views_keeps_a_hidden_foreground_conversation(app: ZettCodeApp) -> None:
    workbench = app._ensure_workbench()
    draft = _open_secondary_draft(app)
    primary = next(item for item in workbench.sessions.values() if item.is_primary_local)
    app._switch_active_view(primary)
    app._foreground_choice = ForegroundChoice("claude-code", "Claude Code", "sonnet", "Sonnet")
    app._primary_transcript.notice("foreground transcript")
    rows = list(app._primary_transcript.entries)

    # Viewing an existing draft is not a new-session action: the primary binding and transcript stay.
    app._turn_running = True
    try:
        app._switch_active_view(draft)
        app._switch_active_view(primary)
    finally:
        app._turn_running = False
    assert app._foreground_choice is not None
    assert list(app._primary_transcript.entries) == rows


def test_new_session_waits_for_a_running_hidden_foreground_turn(app: ZettCodeApp) -> None:
    workbench = app._ensure_workbench()
    draft = _open_secondary_draft(app)
    app._foreground_choice = ForegroundChoice("claude-code", "Claude Code", "sonnet", "Sonnet")
    app._primary_transcript.notice("foreground transcript")
    rows = list(app._primary_transcript.entries)

    app._turn_running = True
    try:
        app._workbench_new_session()
    finally:
        app._turn_running = False

    assert app._foreground_choice is not None
    assert list(app._primary_transcript.entries) == rows
    assert workbench.active_session() is draft
    assert app._flash is not None and "Wait for the current turn to finish" in app._flash[0]


def test_workbench_run_command_rejects_known_wrong_mode_with_transcript_error(
    app: ZettCodeApp, bot_command: Command
) -> None:
    secondary = _open_secondary_draft(app)

    assert app._workbench_run_command(secondary, f"{bot_command.name} example") is False

    assert secondary.command_task is None
    assert secondary.queued_commands == []
    error = secondary.transcript.entries[-1]
    assert isinstance(error, TextEntry)
    assert error.level is NoticeLevel.ERROR
    assert error.text == f"{bot_command.name} is only available in bot sessions."


def _draft_dialog(app: ZettCodeApp) -> ConfirmDialog:
    assert app.app.screens.top.modal
    dialog = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, ConfirmDialog))
    assert dialog.title == "Discard draft"
    assert [action.label for action in dialog.actions] == ["Discard", "Keep"]
    return dialog


@pytest.mark.parametrize("content", ["text", "follow-up", "steering", "queued-command"])
@pytest.mark.parametrize("active", [True, False], ids=["active", "background"])
async def test_detach_nonempty_secondary_draft_offers_keep_and_discard(
    app: ZettCodeApp, content: str, active: bool
) -> None:
    workbench = app._ensure_workbench()
    primary = workbench.active_session()
    assert primary is not None
    draft = _open_secondary_draft(app)
    text = "Unsent text" if content == "text" else ""
    follow_ups = [FollowUp("Follow up", ("Follow up",))] if content == "follow-up" else []
    steering = ["Steer the next turn"] if content == "steering" else []
    command, argument = app._lookup("/compact")
    assert command is not None
    commands = [(command, argument, "/compact")] if content == "queued-command" else []
    app.composer.set_text(text)
    app._follow_ups.extend(follow_ups)
    app._steering.extend(steering)
    draft.queued_commands.extend(commands)
    if not active:
        app._switch_active_view(primary)
    base = app.app.screens.top

    app._workbench_close_session(draft.key)
    dialog = _draft_dialog(app)
    assert dialog.current_action is not None and dialog.current_action.label == "Keep"
    app.app.dispatch(KeyEvent(key="enter"))

    assert app.app.screens.top is base
    assert workbench.sessions[draft.key] is draft
    assert workbench.active_session() is (draft if active else primary)
    assert (app.composer.text if active else draft.draft) == text
    assert (app._follow_ups if active else draft.follow_ups) == follow_ups
    assert (app._steering if active else draft.steering) == steering
    assert draft.queued_commands == commands

    app._workbench_close_session(draft.key)
    dialog = _draft_dialog(app)
    app.app.dispatch(KeyEvent(key="left"))
    assert dialog.current_action is not None and dialog.current_action.label == "Discard"
    app.app.dispatch(KeyEvent(key="enter"))

    assert app.app.screens.top is base
    assert draft.key not in workbench.sessions
    assert workbench.active_session() is primary
    assert not app.composer.text and not app._follow_ups and not app._steering


async def test_detach_empty_secondary_draft_removes_it_without_a_confirmation(app: ZettCodeApp) -> None:
    workbench = app._ensure_workbench()
    primary = workbench.active_session()
    draft = _open_secondary_draft(app)
    base = app.app.screens.top

    app._workbench_close_session(draft.key)

    assert app.app.screens.top is base
    assert draft.key not in workbench.sessions
    assert workbench.active_session() is primary


async def test_load_more_workspace_sessions_skips_deleted_row_from_in_flight_scan(
    app: ZettCodeApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    workbench = app._ensure_workbench()
    workspace = app.client.workspace
    stale = DiscoveredSession(
        key=native_session_key("stale"),
        session_id="stale",
        workspace=workspace,
        runtime_kind="native",
        title="Deleted conversation",
        harness_id=None,
        model=None,
        effort=None,
        updated_at=2.0,
    )
    valid = replace(stale, key=native_session_key("valid"), session_id="valid", title="Valid conversation")
    workbench.add_session(TuiSessionState(stale.key, workspace, session_id=stale.session_id, status="unloaded"))
    delete = AsyncMock()
    monkeypatch.setattr(app.client.sessions, "delete", delete)
    loop = asyncio.get_running_loop()
    scan_started = asyncio.Event()
    resume_scan = Event()

    def discover(_workspace: Path, **_options: object) -> tuple[list[DiscoveredSession], bool]:
        loop.call_soon_threadsafe(scan_started.set)
        assert resume_scan.wait(timeout=5), "the test did not release the history scan"
        return [stale, valid], False

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_workspace_sessions", discover)
    app._load_more_workspace_sessions(workspace)
    try:
        await asyncio.wait_for(scan_started.wait(), timeout=5)
        await app._finish_delete_session(stale.key)
        delete.assert_awaited_once_with(stale.session_id, workspace=workspace)
        assert stale.key not in workbench.sessions
    finally:
        resume_scan.set()

    for _ in range(200):
        if valid.key in workbench.sessions:
            break
        await asyncio.sleep(0.01)
    assert valid.key in workbench.sessions, "the valid history row was not merged"
    assert workbench.sessions[valid.key].title == valid.title
    assert workbench.sessions[valid.key].status == "unloaded"
    assert stale.key not in workbench.sessions
