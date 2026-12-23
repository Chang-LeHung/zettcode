"""Race regressions for detaching and deleting secondary workbench sessions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import AsyncMock, Mock

import pytest
from test_zettcode_app import FakeClient, FakeConfig, FakeRuntime, rows_and_commands

from zettcode.app.agent.agent import TerminalAgent
from zettcode.app.agent.workbench import TuiSessionState, native_session_key
from zettcode.app.ui.app import ZettCodeApp
from zettcode.engine.storage import SessionStore


@pytest.fixture
async def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ZettCodeApp]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = FakeConfig(workspace=workspace, store=tmp_path / "sessions")
    prefs = tmp_path / "workspaces.json"
    monkeypatch.setattr("zettcode.app.agent.workbench.DEFAULT_WORKSPACES_FILE", prefs)
    runtime = FakeRuntime(FakeClient(), config=config, plugins=rows_and_commands(config=config))
    runtime.persistence.root = config.store
    runtime.persistence.store = SessionStore(config.store, workspace)
    shell = ZettCodeApp(TerminalAgent(runtime))
    shell._workspaces_file = prefs
    monkeypatch.setattr(shell, "_start_workbench_discovery", lambda: None)
    monkeypatch.setattr(shell, "_warm_workspace_worker", lambda _workspace: None)
    monkeypatch.setattr(shell.client.sessions, "delete", AsyncMock())
    shell.app.resize(120, 28)
    shell.app.mount()
    try:
        yield shell
    finally:
        await shell._stop_workbench()


@pytest.fixture
def secondary(app: ZettCodeApp) -> TuiSessionState:
    session = TuiSessionState(
        native_session_key("saved-secondary"),
        app.client.workspace,
        session_id="saved-secondary",
        status="unloaded",
        transcript=app._new_secondary_transcript(),
    )
    app._ensure_workbench().add_session(session)
    return session


async def _teardown(app: ZettCodeApp, session: TuiSessionState, action: Literal["detach", "delete"]) -> None:
    if action == "detach":
        # The confirmed close handler reserves the row before launching this coroutine.
        app._pending_delete_keys.add(session.key)
        await app._detach_secondary_session(session)
        assert app._ensure_workbench().sessions.get(session.key) is session
        assert session.status == "unloaded"
    else:
        await app._finish_delete_session(session.key)
        assert session.key not in app._ensure_workbench().sessions
    assert session.key not in app._pending_delete_keys
    assert session.driver is None


async def _cancel_tasks(*tasks: asyncio.Task[Any] | None) -> None:
    pending = [task for task in tasks if task is not None]
    for task in pending:
        if not task.done():
            task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


@pytest.fixture
async def pending_activation(
    app: ZettCodeApp, secondary: TuiSessionState, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[asyncio.Task[None], asyncio.Task[None]]]:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def load(session: TuiSessionState) -> None:
        assert session is secondary
        entered.set()
        await release.wait()

    monkeypatch.setattr(app, "_load_unloaded_session", load)
    activation = asyncio.create_task(app._workbench_activate(secondary.key))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        load_task = secondary.load_task
        assert load_task is not None and not load_task.done()
        assert not activation.done()
        yield activation, load_task
    finally:
        await _cancel_tasks(activation, secondary.load_task)


@pytest.mark.parametrize("action", ["detach", "delete"])
async def test_teardown_cancels_pending_load_without_cancelling_activation(
    app: ZettCodeApp,
    secondary: TuiSessionState,
    pending_activation: tuple[asyncio.Task[None], asyncio.Task[None]],
    action: Literal["detach", "delete"],
) -> None:
    activation, load = pending_activation
    workbench = app._ensure_workbench()
    primary = workbench.active_session()
    assert primary is not None and primary.is_primary_local

    await _teardown(app, secondary, action)

    assert load.cancelled()
    assert secondary.load_task is None
    assert await asyncio.wait_for(asyncio.shield(activation), timeout=2) is None
    assert workbench.active_session() is primary


async def test_cancelling_activation_cancels_its_load(
    pending_activation: tuple[asyncio.Task[None], asyncio.Task[None]],
) -> None:
    activation, load = pending_activation
    activation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await activation
    # Waiting on the shield cannot cancel the load on the test's behalf.
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(asyncio.shield(load), timeout=2)
    assert load.cancelled()


async def test_load_skips_a_removed_secondary(
    app: ZettCodeApp, secondary: TuiSessionState, monkeypatch: pytest.MonkeyPatch
) -> None:
    workbench = app._ensure_workbench()
    assert workbench.remove_session(secondary.key, hide_only=False) is secondary
    read_snapshot = Mock(side_effect=AssertionError("a removed session must not be reopened"))
    monkeypatch.setattr("zettcode.app.agent.workbench.load_native_session_snapshot", read_snapshot)

    await app._load_unloaded_session(secondary)

    read_snapshot.assert_not_called()
    assert secondary.status == "unloaded" and secondary.driver is None


async def test_cleanup_sweeps_task_spawned_during_cancellation(app: ZettCodeApp, secondary: TuiSessionState) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def run() -> None:
        entered.set()
        try:
            await release.wait()
        finally:
            # The next task doesn't exist when cleanup takes its first snapshot.
            secondary.command_task = asyncio.create_task(release.wait())

    secondary.run_task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert secondary.command_task is None

        await app._cleanup_removed_session(secondary)

        assert secondary.run_task.cancelled()
        assert secondary.command_task is not None and secondary.command_task.cancelled()
    finally:
        await _cancel_tasks(secondary.run_task, secondary.command_task)


@pytest.mark.parametrize("action", ["detach", "delete"])
async def test_cancelled_driver_finish_does_not_drain_queue_or_restart_title(
    app: ZettCodeApp, secondary: TuiSessionState, monkeypatch: pytest.MonkeyPatch, action: Literal["detach", "delete"]
) -> None:
    secondary.status = "idle"
    driver = app._build_native_driver(secondary)
    secondary.driver = driver
    entered = asyncio.Event()
    release = asyncio.Event()

    async def run_prompt(*args: Any, **kwargs: Any) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        entered.set()
        await release.wait()
        yield "result", {}

    # Keep the real driver's cancellation/finally path and the real workbench sink; replace only the transport.
    worker = SimpleNamespace(run_prompt=run_prompt)
    monkeypatch.setattr(driver, "_ensure_worker_and_session", AsyncMock(return_value=(worker, secondary.session_id)))
    finished = Mock(wraps=app._on_driver_finished)
    monkeypatch.setattr(app, "_on_driver_finished", finished)
    execute = AsyncMock()
    name = AsyncMock()
    monkeypatch.setattr(app, "_execute_workbench_command", execute)
    monkeypatch.setattr(app, "_workbench_name_secondary", name)
    queued = (object(), "", "/queued")
    secondary.queued_commands.append(queued)
    secondary.auto_title_pending = True
    secondary.auto_title_question = "First prompt"
    secondary.auto_title_attempts = 1
    secondary.run_task = asyncio.create_task(driver.send_prompt("First prompt"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)

        await _teardown(app, secondary, action)

        assert secondary.run_task.cancelled()
        finished.assert_called_once_with(secondary.key, False, "stopped", None)
        assert secondary.outcome is None
        assert secondary.queued_commands == [queued] and secondary.command_task is None
        assert secondary.auto_title_attempts == 1 and secondary.title_task is None
        execute.assert_not_called()
        name.assert_not_called()
    finally:
        await _cancel_tasks(secondary.run_task, secondary.command_task, secondary.title_task)


@pytest.mark.parametrize("state", ["closing", "unloaded", "removed"])
async def test_late_background_callbacks_do_not_start_secondary_work(
    app: ZettCodeApp, secondary: TuiSessionState, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    secondary.status = "unloaded" if state == "unloaded" else "idle"
    if state == "closing":
        app._pending_delete_keys.add(secondary.key)
    elif state == "removed":
        app._ensure_workbench().remove_session(secondary.key, hide_only=False)
    execute = AsyncMock()
    name = AsyncMock()
    monkeypatch.setattr(app, "_execute_workbench_command", execute)
    monkeypatch.setattr(app, "_workbench_name_secondary", name)
    queued = (object(), "", "/queued")
    secondary.queued_commands.append(queued)
    try:
        # These entry points can be called independently of the driver's finish callback.
        app._drain_secondary_after_work(secondary)
        app._schedule_secondary_title(secondary, "First prompt")

        assert secondary.queued_commands == [queued] and secondary.command_task is None
        assert not secondary.auto_title_pending and secondary.title_task is None
        execute.assert_not_called()
        name.assert_not_called()
    finally:
        app._pending_delete_keys.discard(secondary.key)
        await _cancel_tasks(secondary.command_task, secondary.title_task)
