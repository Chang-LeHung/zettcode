"""Regressions for Bot conversation handoffs in the terminal workbench."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest
from test_zettcode_app import FakeClient, FakeConfig, FakeRuntime, rows_and_commands
from zett_agent.messages import UserMessage

from zettcode.app.agent.agent import TerminalAgent
from zettcode.app.agent.session_driver import NativeServerDriver
from zettcode.app.agent.workbench import BotEntry, SessionStatus, TuiSessionState, native_session_key
from zettcode.app.ui.app import ZettCodeApp
from zettcode.app.ui.followups import FollowUp
from zettcode.engine.storage import SessionStore
from zettcode.plugin_api.right_panel import RightPanelContext, RightPanelProvider
from zettcode.session_mode import MODE_BOT, MODE_GENERAL
from zettcode.tui import Text


@pytest.fixture
async def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ZettCodeApp]:
    workspace = tmp_path / "primary"
    workspace.mkdir()
    config = FakeConfig(workspace=workspace, store=tmp_path / "sessions")
    prefs = tmp_path / "workspaces.json"
    monkeypatch.setattr("zettcode.app.agent.workbench.DEFAULT_WORKSPACES_FILE", prefs)
    runtime = FakeRuntime(
        FakeClient(),
        config=config,
        plugins=rows_and_commands(config=config),
    )
    runtime.persistence.root = config.store
    runtime.persistence.store = SessionStore(config.store, workspace)
    shell = ZettCodeApp(TerminalAgent(runtime))
    shell.app.resize(140, 24)
    shell.app.mount()
    shell._workspaces_file = prefs
    # Exercise view and driver state without starting any stdio server.
    monkeypatch.setattr(shell, "_warm_workspace_worker", lambda _workspace: None)
    try:
        yield shell
    finally:
        await shell._stop_workbench()


def _secondary(app: ZettCodeApp, workspace: Path, session_id: str, *, bot_id: str | None = None) -> TuiSessionState:
    session = TuiSessionState(
        native_session_key(session_id),
        workspace,
        session_id=session_id,
        mode=MODE_BOT if bot_id else MODE_GENERAL,
        bot_id=bot_id,
        transcript=app._new_secondary_transcript(),
    )
    workbench = app._ensure_workbench()
    workbench.add_session(session)
    if bot_id is not None:
        workbench.upsert_bot(BotEntry(bot_id=bot_id, name="Planner", workspace=workspace, session_key=session.key))
    return session


async def test_open_bot_session_marks_resumed_primary_behind_unrelated_secondary(
    app: ZettCodeApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = app.client.workspace
    secondary = _secondary(app, workspace, "unrelated")
    secondary.driver = app._build_native_driver(secondary)
    app._switch_active_view(secondary)
    workbench = app._ensure_workbench()
    workbench.upsert_bot(BotEntry(bot_id="planner", name="Planner", workspace=workspace))

    async def resume(session_id: str, *, allow_foreground: bool = False) -> None:
        assert session_id == "resumed" and allow_foreground
        # Resume changed the SDK's session, but the reader stayed on another conversation.
        app.agent.runtime.use_session(session_id)
        app._sync_primary_workbench()

    monkeypatch.setattr(app, "resume_session", resume)

    assert await app.open_bot_session("planner", session_id="resumed") == "resumed"

    assert app.client.session.id == "resumed"
    assert (app.client.session.mode, app.client.session.bot_id) == (MODE_BOT, "planner")
    primary = workbench.sessions[native_session_key("resumed")]
    assert primary.is_primary_local
    assert workbench.session_for_bot("planner") is primary
    assert workbench.active_session() is secondary
    assert (secondary.mode, secondary.bot_id) == (MODE_GENERAL, None)
    assert isinstance(secondary.driver, NativeServerDriver)
    assert (secondary.driver.mode, secondary.driver.bot_id) == (MODE_GENERAL, None)


async def test_release_visible_primary_keeps_draft_attachments_and_queues_in_detached_row(
    app: ZettCodeApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = app.client.session.id
    runtime = app.agent.runtime
    store = runtime.persistence.store
    await store.append(sid, "run", UserMessage(content="Saved conversation"))
    monkeypatch.setattr(runtime.persistence, "session_dir", store.session_dir, raising=False)
    workbench = app._ensure_workbench()
    primary = workbench.active_session()
    assert primary is not None and primary.is_primary_local

    pasted = "First pasted line\nSecond pasted line"
    paste_label = f"[pasted text {len(pasted)} chars]"
    draft = f"Draft with [image #1] and {paste_label}"
    images = {"[image #1]": (b"image data", "image/png")}
    pastes = {paste_label: pasted}
    app.composer.restore_draft(draft, images=images, pastes=pastes)
    follow_up = FollowUp("Next question", ("Next question",))
    app._follow_ups.append(follow_up)
    app._follow_up_selected = 0
    app._follow_ups_held = True
    app._editing_slot = 1
    steering = "Use the alternate plan"
    steering_meta = ("steering-key", FollowUp(steering, (steering,)))
    app._steering.append(steering)
    app._steering_meta.append(steering_meta)
    app._steering_sent = 1

    await app._release_primary_session(primary.key)

    detached = workbench.sessions[primary.key]
    assert detached.session_id == sid and not detached.is_primary_local and detached.status == "unloaded"
    assert detached.draft == draft
    assert detached.draft_images == images
    assert detached.draft_pastes == pastes
    assert detached.follow_ups == [follow_up]
    assert (detached.follow_up_selected, detached.follow_ups_held, detached.editing_slot) == (0, True, 1)
    assert detached.steering == [steering]
    assert detached.steering_meta == [steering_meta]
    assert detached.steering_sent == 1
    assert app.client.session.id != sid
    assert app.composer.text == ""
    assert not app.composer.images and not app.composer.pastes
    assert not app._follow_ups and not app._steering


async def test_open_bot_session_in_new_workspace_clears_old_driver_bot_settings(
    app: ZettCodeApp, tmp_path: Path
) -> None:
    old_workspace = tmp_path / "old"
    new_workspace = tmp_path / "new"
    old_workspace.mkdir()
    new_workspace.mkdir()
    old = _secondary(app, old_workspace, "old-session", bot_id="planner")
    driver = app._build_native_driver(old)
    old.driver = driver
    assert isinstance(driver, NativeServerDriver)
    assert (driver.mode, driver.bot_id) == (MODE_BOT, "planner")
    driver._synced_settings = (1, "old-session", driver.permission, driver.model, driver.effort)

    new_key = await app.open_bot_session("planner", workspace=new_workspace)

    workbench = app._ensure_workbench()
    assert workbench.sessions[old.key] is old and old.driver is driver
    assert (old.mode, old.bot_id) == (MODE_GENERAL, None)
    assert (driver.mode, driver.bot_id) == (MODE_GENERAL, None)
    assert driver._synced_settings is None
    new = workbench.sessions[new_key]
    assert new.workspace == new_workspace.resolve()
    assert (new.mode, new.bot_id) == (MODE_BOT, "planner")
    assert workbench.bots["planner"].session_key == new.key
    assert workbench.active_session() is new


@pytest.mark.parametrize(
    ("status", "task_slot"),
    [("working", None), ("idle", "run_task"), ("idle", "side_task"), ("idle", "command_task")],
)
async def test_leave_deleted_bot_session_preserves_busy_loaded_secondary(
    app: ZettCodeApp, tmp_path: Path, status: SessionStatus, task_slot: str | None
) -> None:
    workspace = tmp_path / "secondary"
    workspace.mkdir()
    sid = "working-session"
    secondary = _secondary(app, workspace, sid, bot_id="planner")
    secondary.status = status
    driver = app._build_native_driver(secondary)
    secondary.driver = driver
    app._switch_active_view(secondary)
    workbench = app._ensure_workbench()
    store = SessionStore(app._workbench_store(), workspace)
    await store.append(sid, "run", UserMessage(content="Saved conversation"))
    store.set_mode(sid, MODE_BOT, bot_id="planner")
    history = store.session_path(sid)
    saved = history.read_bytes()
    release = asyncio.Event()
    task = asyncio.create_task(release.wait()) if task_slot is not None else None
    if task_slot is not None:
        setattr(secondary, task_slot, task)
    try:
        error = await app.leave_deleted_bot_session("planner", session_id=sid, workspace=workspace)

        assert error == "Bot session is busy; finish or cancel its turn to delete it"
        assert workbench.active_session() is secondary
        assert workbench.session_for_bot("planner") is secondary
        assert secondary.status == status and secondary.driver is driver
        assert history.read_bytes() == saved
        if task_slot is not None:
            assert getattr(secondary, task_slot) is task
            assert task is not None and not task.done()
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)


class _AutoOpenPanel(RightPanelProvider):
    name = "test-bot-panel"
    modes = (MODE_BOT,)

    def build(self, context: RightPanelContext) -> Text:
        return Text(f"Tasks for {context.bot_id}")


async def test_reset_hidden_primary_keeps_secondary_right_panel_closed(app: ZettCodeApp) -> None:
    runtime = app.agent.runtime
    runtime.plugins = replace(runtime.plugins, right_panels=(_AutoOpenPanel(),))
    secondary = _secondary(app, app.client.workspace, "panel-session", bot_id="planner")
    app._switch_active_view(secondary)
    assert app._right_panel_visible
    app._close_right_panel()
    assert not app._right_panel_visible
    primary_id = app.client.session.id

    await app._reset_primary_to_new_session(switch_to_primary=False)

    assert app.client.session.id != primary_id
    assert app._ensure_workbench().active_session() is secondary
    assert app._right_panel_user_override is False
    assert not app._right_panel_visible and app._right_panel_container is None


@pytest.mark.parametrize("not_found", [True, False], ids=["missing", "retryable"])
async def test_activate_bot_uses_callback_only_for_linked_not_found_error(
    app: ZettCodeApp, monkeypatch: pytest.MonkeyPatch, not_found: bool
) -> None:
    secondary = _secondary(app, app.client.workspace, "linked-session", bot_id="planner")
    secondary.status = "error"
    secondary.load_not_found = not_found
    assert app._ensure_workbench().session_for_bot("planner") is secondary
    requested: list[str] = []
    activated: list[str] = []
    monkeypatch.setattr(app, "_request_activate", requested.append)
    app.set_on_activate_bot(activated.append)

    app._workbench_activate_bot("planner")

    assert activated == (["planner"] if not_found else [])
    assert requested == ([] if not_found else [secondary.key])


async def test_secondary_bot_session_is_opened_and_pinned_on_worker_for_broker_routing(
    app: ZettCodeApp, tmp_path: Path
) -> None:
    other_ws = tmp_path / "other-repo"
    other_ws.mkdir()
    secondary = _secondary(app, other_ws, "bot-sec-1", bot_id="planner")

    opened: list[tuple[str, bool]] = []
    closed: list[str] = []
    modes: list[tuple[str, str, str | None]] = []

    class _FakeWorker:
        usable = True

        async def open_session(self, session_id: str, *, pin: bool = False) -> dict[str, object]:
            opened.append((session_id, pin))
            return {"id": session_id}

        async def close_session(self, session_id: str) -> bool:
            closed.append(session_id)
            return True

        async def set_session_mode(self, session_id: str, mode: str, *, bot_id: str | None = None) -> dict[str, object]:
            modes.append((session_id, mode, bot_id))
            return {"id": session_id, "mode": mode, "bot_id": bot_id}

    worker = _FakeWorker()

    class _FakePool:
        def get(self, _ws: Path) -> _FakeWorker:
            return worker

        async def acquire(self, ws: Path) -> _FakeWorker:
            assert ws.resolve() == other_ws.resolve()
            return worker

        async def close_all(self) -> None:
            return None

    app._worker_pool = _FakePool()  # type: ignore[assignment]
    secondary.driver = app._build_native_driver(secondary)
    await app._ensure_secondary_bot_hosted(secondary)

    assert opened == [("bot-sec-1", True)]
    assert modes == [("bot-sec-1", MODE_BOT, "planner")]
    assert secondary.driver._opened is True
    # Detaching later releases the server slot and OS lock cleanly via driver.close().
    await secondary.driver.close()
    assert closed == ["bot-sec-1"]


async def test_load_unloaded_secondary_bot_schedules_hosting_after_idle_transition(
    app: ZettCodeApp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from types import SimpleNamespace

    from zettcode.app.agent.conversation.transcript import Transcript

    other_ws = tmp_path / "other-repo-2"
    other_ws.mkdir()
    secondary = _secondary(app, other_ws, "bot-sec-load", bot_id="planner")
    secondary.status = "unloaded"

    opened: list[tuple[str, bool]] = []
    modes: list[tuple[str, str, str | None]] = []

    class _FakeWorker:
        usable = True

        async def open_session(self, session_id: str, *, pin: bool = False) -> dict[str, object]:
            opened.append((session_id, pin))
            return {"id": session_id}

        async def set_session_mode(self, session_id: str, mode: str, *, bot_id: str | None = None) -> dict[str, object]:
            modes.append((session_id, mode, bot_id))
            return {"id": session_id, "mode": mode, "bot_id": bot_id}

    worker = _FakeWorker()

    class _FakePool:
        def get(self, _ws: Path) -> _FakeWorker:
            return worker

        async def acquire(self, _ws: Path) -> _FakeWorker:
            return worker

        async def close_all(self) -> None:
            return None

    app._worker_pool = _FakePool()  # type: ignore[assignment]
    monkeypatch.setattr(
        "zettcode.app.agent.workbench.load_native_session_snapshot",
        lambda *_a, **_kw: SimpleNamespace(
            transcript=Transcript(),
            usage=None,
            title="Planner",
            model=None,
            effort=None,
            mode=MODE_BOT,
            bot_id="planner",
            conversation_bytes=0,
            updated_at=1.0,
        ),
    )

    async def _no_lock(_s: TuiSessionState) -> None:
        return None

    monkeypatch.setattr(app, "_sync_secondary_lock", _no_lock)

    await app._load_unloaded_session(secondary)
    task = app._bot_host_tasks.get(secondary.key)
    assert task is not None
    await asyncio.wait_for(task, timeout=2.0)

    assert secondary.status == "idle"
    assert opened == [("bot-sec-load", True)]
    assert modes == [("bot-sec-load", MODE_BOT, "planner")]
    assert secondary.driver is not None and secondary.driver._opened is True
