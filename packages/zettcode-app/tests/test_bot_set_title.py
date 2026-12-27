"""Tests for Issue #520: Bot conversation title editing across TUI primary, server-hosted secondary, and broker."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from test_zettcode_app import build_app

from zettcode.app.agent.conversation.transcript import Transcript
from zettcode.app.agent.session_driver import NativeServerDriver, SessionSink
from zettcode.app.agent.workbench import TuiSessionState
from zettcode.sdk.bot_runner import BotCoordinator
from zettcode.sdk.bot_tasks import BotTaskStore
from zettcode.sdk.bots import BotRegistry
from zettcode.sdk.worktrees import WorktreeManager
from zettcode.session_mode import MODE_BOT


async def test_tui_primary_bot_session_title_updates_live_and_cancels_auto_title(tmp_path: Path):
    """When a primary Bot session calls bot_set_title (or coordinator notifies), header & sidebar update immediately."""
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 28)
    app._toggle_sidebar()
    primary_sid = app.client.session.id
    primary = app._primary_session_state()
    assert primary is not None

    # Simulate an in-flight background auto-title task on the primary session.
    started = asyncio.Event()

    async def _slow_auto_title() -> None:
        started.set()
        await asyncio.sleep(30)

    auto_task = asyncio.create_task(_slow_auto_title())
    await started.wait()
    app._title_tasks[primary_sid] = auto_task
    app._title_task = auto_task

    app.notify_session_title(primary_sid, "Payment retry investigation")
    await asyncio.sleep(0)

    assert auto_task.cancelled()
    assert app._session_title == "Payment retry investigation"
    assert primary.title == "Payment retry investigation"
    assert primary.auto_title_pending is False
    assert app._sidebar is not None
    from zettcode.tui.testing import Harness

    rendered = Harness(app._sidebar, width=40, height=18).render().text
    assert "Payment retry investigation" in rendered


async def test_secondary_server_hosted_bot_session_updates_title_live_from_tool_finished(tmp_path: Path):
    """When a server-hosted secondary Bot runs bot_set_title, NativeServerDriver pushes on_title live to the TUI."""
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 28)
    app._toggle_sidebar()

    sec_ws = (tmp_path / "other-repo").resolve()
    sec_ws.mkdir()
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:bot-sec-1",
        workspace=sec_ws,
        session_id="bot-sec-1",
        title="New session",
        mode=MODE_BOT,
        bot_id="planner",
        auto_title_pending=True,
    )
    wb.add_session(sec)
    app._switch_active_view(sec)

    # Simulate an in-flight secondary auto-title task.
    async def _slow_sec_title() -> None:
        await asyncio.sleep(30)

    sec.title_task = asyncio.create_task(_slow_sec_title())

    seen_titles: list[tuple[str, str]] = []

    class _BridgeSink(SessionSink):
        def on_changed(self, session_key: str) -> None:
            pass

        def on_status(self, session_key: str, status: str) -> None:
            pass

        def on_session_id(self, session_key: str, session_id: str) -> None:
            pass

        def on_session_bound(self, session_key: str, session_id: str) -> None:
            pass

        def on_approval(self, session_key: str, pending: object) -> None:
            pass

        def on_question(self, session_key: str, pending: object) -> None:
            pass

        def on_usage(self, session_key: str, usage: object) -> None:
            pass

        def on_title(self, session_key: str, title: str) -> None:
            seen_titles.append((session_key, title))
            app._on_driver_title(session_key, title)

        def on_finished(self, session_key: str, completed: bool, outcome: str, turn: object) -> None:
            pass

        def on_commands(self, harness_id: str, commands: object, *, workspace: Path | None = None) -> None:
            pass

        def on_steered(self, session_key: str, text: str) -> None:
            pass

        def on_steering_interrupted(self, session_key: str, text: str) -> None:
            pass

    driver = NativeServerDriver(
        session_key=sec.key,
        workspace=sec_ws,
        transcript=Transcript(),
        pool=SimpleNamespace(),  # type: ignore[arg-type]
        sink=_BridgeSink(),
        session_id="bot-sec-1",
    )

    class _FakeWorker:
        async def prompt_stream(self, sid: str, text: str, **kwargs: object):
            del sid, text, kwargs
            yield (
                "event",
                {
                    "type": "tool_started",
                    "call_id": "t1",
                    "name": "bot_set_title",
                    "arguments": {"title": "Checkout fix"},
                },
            )
            yield (
                "event",
                {
                    "type": "tool_finished",
                    "call_id": "t1",
                    "name": "bot_set_title",
                    "ok": True,
                    "skipped": False,
                    "output": json.dumps(
                        {
                            "bot_id": "planner",
                            "session_id": "bot-sec-1",
                            "previous_title": None,
                            "title": "Checkout fix",
                        }
                    ),
                },
            )
            yield ("result", {"text": "Renamed.", "usage": {}, "tools": [{"name": "bot_set_title", "ok": True}]})

    fake_worker = _FakeWorker()

    async def _ensure() -> tuple[object, str]:
        return fake_worker, "bot-sec-1"

    driver._ensure_worker_and_session = _ensure  # type: ignore[method-assign]
    await driver._execute_stream(lambda w, sid: w.prompt_stream(sid, "rename this"), record_turn_context=False)
    await asyncio.sleep(0)

    assert seen_titles == [(sec.key, "Checkout fix")]
    assert sec.title == "Checkout fix"
    assert sec.auto_title_pending is False
    assert sec.title_task is None
    assert app._session_title == "Checkout fix"


async def test_session_rename_notifies_broker_and_coordinator_title_subscriber(tmp_path: Path):
    """Session.rename() updates the live broker description and BotCoordinator notifies title subscribers."""
    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.sdk.client import Client

    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = ZettCodeConfig(
        workspace=ws,
        models=(ModelConfig(model="m", token="t"),),
        store=tmp_path / "store",
        plugins_file=tmp_path / "plugins.json",
        plugins_dir=tmp_path / "plugins",
        harness_dir=tmp_path / "harness",
        update_file=tmp_path / "update.json",
        themes_dir=tmp_path / "themes",
        sessions_enabled=False,
        update_enabled=False,
    )
    described: list[bool] = []
    async with Client(
        workspace=ws,
        models=cfg.models,
        store=cfg.store,
        plugins_file=cfg.plugins_file,
        plugins_dir=cfg.plugins_dir,
        harness_dir=cfg.harness_dir,
        update_file=cfg.update_file,
        themes_dir=cfg.themes_dir,
        sessions_enabled=False,
        update_enabled=False,
    ) as client:
        sid = client.session.id
        client._agent.runtime.use_mode(MODE_BOT, bot_id="planner")

        async def _noop_close() -> None:
            return None

        client._messenger = SimpleNamespace(started=True, close=_noop_close)  # type: ignore[assignment]
        client._describe = lambda *, busy=False: described.append(busy)  # type: ignore[method-assign]

        coordinator = BotCoordinator(
            registry=BotRegistry(tmp_path / "bots.json"),
            tasks=BotTaskStore(tmp_path / "tasks"),
            worktrees=WorktreeManager(tmp_path / "worktrees"),
        )
        coordinator.create_bot("Planner", ws, bot_id="planner", session_id=sid)
        coordinator.bind_host(bot_client=lambda bot: client if bot.bot_id == "planner" else None)

        seen: list[tuple[str, str, str]] = []
        coordinator.subscribe_title(lambda b, s, t: seen.append((b, s, t)))

        prev, stored = await coordinator.set_bot_session_title(
            "planner", "API rate-limit audit", expected_session_id=sid
        )
        assert prev is None
        assert stored == "API rate-limit audit"
        assert client.session.title == "API rate-limit audit"
        assert described == [False]
        assert seen == [("planner", sid, "API rate-limit audit")]

        # Auto-title must not overwrite the Bot-set manual title.
        assert await client._agent.title_session(sid, question="Something else") is None
        assert client.session.title == "API rate-limit audit"


async def test_primary_title_sync_does_not_leak_secondary_title_to_broker(tmp_path: Path):
    """When viewing a secondary session, syncing messaging advertises the primary session's own title, not the secondary's."""
    from zettcode.engine.storage.store import SessionPersistenceMixin

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.agent.runtime.persistence.store = SessionPersistenceMixin(
        workspace=app.client.workspace, root=tmp_path / "store", move=False
    )
    app.app.resize(120, 28)
    primary_sid = app.client.session.id
    await app.client.session.rename("Primary Bot title")

    sec_ws = (tmp_path / "other-repo").resolve()
    sec_ws.mkdir()
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:sec-view",
        workspace=sec_ws,
        session_id="sec-view",
        title="Secondary viewport title",
    )
    wb.add_session(sec)
    app._switch_active_view(sec)
    assert app._session_title == "Secondary viewport title"
    assert not app._visible_is_primary()

    described: list[tuple[str, str | None]] = []

    class _FakeMessenger:
        started = True

        def describe(self, session: str, title: str | None, **kwargs: object) -> None:
            del kwargs
            described.append((session, title))

        def retire(self) -> None:
            pass

    app.messenger = _FakeMessenger()  # type: ignore[assignment]
    app._messaging_live = True
    app.notify_session_title(primary_sid, "Primary Bot title")
    assert described == [(primary_sid, "Primary Bot title")]
