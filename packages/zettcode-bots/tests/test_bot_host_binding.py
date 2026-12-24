"""A host that holds the Bot conversation binds dispatch and wakeup delivery to it, and lets go on cleanup."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from test_bots_plugin import _eventually, _init_git_repo

from zettcode.bots import BotTasksPanel
from zettcode.bots.tui_plugin import BotsTuiPlugin
from zettcode.plugin_api.right_panel import RightPanelContext
from zettcode.sdk.bot_runner import BotCoordinator
from zettcode.sdk.bot_tasks import BotTaskStore
from zettcode.sdk.bots import BotRegistry
from zettcode.sdk.worktrees import WorktreeManager
from zettcode.session_mode import MODE_BOT


def _coordinator(tmp_path: Path) -> BotCoordinator:
    return BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
    )


async def test_a_host_that_holds_the_bot_conversation_binds_dispatch_and_wakeups(tmp_path: Path):
    coordinator = _coordinator(tmp_path)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id="sess-1")
    assert coordinator.hosted(bot) is False, "without a host the Bot session is not this process's to dispatch from"

    plugin = BotsTuiPlugin(coordinator_provider=lambda: coordinator)
    cleanups: list[Callable[[], None]] = []
    delivered: list[tuple[str, str]] = []
    client = SimpleNamespace(session=SimpleNamespace(id="sess-1"))
    host = SimpleNamespace(
        bot_session_client=lambda bot_id: client if bot_id == "rel" else None,
        deliver_bot_wakeup=lambda bot_id, text: delivered.append((bot_id, text)) or True,
        add_workbench_cleanup=cleanups.append,
    )

    plugin._attach_shell(host)
    assert coordinator.hosted(bot) is True
    coordinator.tasks.add_pending_wakeup("rel", "wake")
    assert await coordinator.deliver_pending_wakeups("rel") == 1
    assert delivered == [("rel", "wake")]

    for cleanup in cleanups:
        cleanup()
    assert coordinator.hosted(bot) is False


def test_the_panel_reports_the_bot_it_was_mounted_for(tmp_path: Path):
    seen: list[str] = []
    panel = BotTasksPanel(coordinator_provider=lambda: _coordinator(tmp_path), on_mount=seen.append)
    context = RightPanelContext(
        session_id="sess-1",
        mode=MODE_BOT,
        bot_id="rel",
        workspace=tmp_path,
        open_modal=lambda _widget: None,
        notify=lambda _message: None,
        request_refresh=lambda: None,
    )
    panel.build(context)
    assert seen == ["rel"]


async def test_attaching_primes_the_worker_cache_from_the_ledger(tmp_path: Path):
    coordinator = _coordinator(tmp_path)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    coordinator.create_bot("Release", repo, bot_id="rel", session_id="sess-1")
    await coordinator.submit_task("rel", "Build", "Build it", task_id="t1", auto_start=False)
    (claimed,) = coordinator.tasks.claim_next_runnable("rel", max_concurrency=1)
    attached = coordinator.tasks.attach_running(
        "rel",
        "t1",
        claim_token=claimed.claim_token or "",
        worktree_path=tmp_path / "wt",
        branch="bot/rel/t1",
        daemon_session_id="daemon-1",
    )
    assert attached is not None

    fresh = _coordinator(tmp_path)
    assert fresh.is_known_active_worker("daemon-1") is False
    plugin = BotsTuiPlugin(coordinator_provider=lambda: fresh)
    cleanups: list[Callable[[], None]] = []
    host = SimpleNamespace(add_workbench_cleanup=cleanups.append)
    plugin._attach_shell(host)
    try:
        await _eventually(lambda: fresh.is_known_active_worker("daemon-1"))
    finally:
        for cleanup in cleanups:
            cleanup()
        await fresh.aclose()
        await coordinator.aclose()


async def test_startup_reconcile_waits_for_background_start_and_resumes_on_reconnect(tmp_path: Path, monkeypatch):
    from test_zettcode_app import FakeClient, FakeConfig, FakeRuntime, rows_and_commands

    from zettcode.app import ZettCodeApp
    from zettcode.app.agent.agent import TerminalAgent
    from zettcode.app.ui import updating as updating_module
    from zettcode.messaging.messenger import SESSION_LINK, Messenger
    from zettcode.plugin_api import HOST_LINK
    from zettcode.plugin_api.host import HostLink

    async def offline(path):
        del path
        return None

    monkeypatch.setattr(updating_module, "check_for_update", offline)
    monkeypatch.setattr("zettcode.app.agent.workbench.DEFAULT_WORKSPACES_FILE", tmp_path / "workspaces.json")
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])

    coordinator = _coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Restored", repo, bot_id="restored", session_id="session-0001")
    await coordinator.submit_task(bot.bot_id, "Queued", "Do it", task_id="t1", auto_start=False)
    coordinator.tasks.add_pending_wakeup(bot.bot_id, "wake")

    seen: list[bool] = []
    delivered: list[str] = []
    app: ZettCodeApp

    async def reconcile(bot_id: str):
        assert bot_id == "restored"
        seen.append(app.bot_session_client("restored") is app.client)
        return []

    async def deliver_pending(bot_id: str) -> int:
        delivered.append(bot_id)
        return 0

    monkeypatch.setattr(coordinator, "reconcile", reconcile)
    monkeypatch.setattr(coordinator, "deliver_pending_wakeups", deliver_pending)

    class _FakeMessenger(Messenger):
        """Starts with no line to the broker and comes up a moment after the shell does, as the real one does."""

        def __init__(self) -> None:
            self.receiver = None
            self.direct = False
            self.on_change = None
            self.on_conflict = None
            self.on_problem = None
            self.client = SimpleNamespace(session=SimpleNamespace(session_id="session-0001"))
            self.up = False

        @property
        def connected(self) -> bool:
            return self.up

        async def start(self) -> None:
            await asyncio.sleep(0.05)
            self.up = True
            if self.on_change is not None:
                self.on_change()

        async def close(self) -> None:
            return None

        def describe(self, session_id: str, title: str | None, **kwargs: object) -> None:
            del title, kwargs
            self.client.session = SimpleNamespace(session_id=session_id)

        def retire(self) -> None:
            self.client.session = None

    link = HostLink()
    plugin = BotsTuiPlugin(coordinator_provider=lambda: coordinator)
    link.on_attach(plugin._attach_shell)
    messenger = _FakeMessenger()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = FakeConfig(workspace=workspace, store=tmp_path / "sessions", update_file=tmp_path / "update.json")
    plugins = rows_and_commands(config=config)
    plugins = replace(plugins, services={**plugins.services, HOST_LINK: link, SESSION_LINK: messenger})
    runtime = FakeRuntime(FakeClient(), config=config, plugins=plugins)
    app = ZettCodeApp(TerminalAgent(runtime))
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(100, 24)
    app.app.mount()
    app.client.session.set_mode(MODE_BOT, bot_id="restored", remember=False)

    # The app was built inside a running loop; nothing may reconcile until start_background makes messaging live.
    await asyncio.sleep(0.05)
    assert seen == []
    assert delivered == []

    app.start_background()
    try:
        # Startup hooks run before the connection exists, so the resume waits for the roster that says it is up.
        await _eventually(lambda: seen == [True] and delivered == ["restored"])
        assert app.bot_session_client("restored") is app.client

        # A drop and reconnect that never reports a problem resumes the hosted Bot again.
        messenger.up = False
        app._peers_changed()
        messenger.up = True
        app._peers_changed()
        await _eventually(lambda: len(seen) == 2)
        assert seen == [True, True]
        assert delivered == ["restored", "restored"]
    finally:
        await app.stop_background()
        await coordinator.aclose()
