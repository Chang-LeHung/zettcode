"""A host that holds the Bot conversation binds dispatch to it, and lets go on cleanup."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_bots_plugin import _init_git_repo, _StubCommandHost

from zettcode.bots import BotTasksPanel
from zettcode.bots.tui_plugin import BotsTuiPlugin
from zettcode.plugin_api.right_panel import RightPanelContext
from zettcode.sdk.bot_runner import BotCoordinator
from zettcode.sdk.bot_tasks import BotTaskStore
from zettcode.sdk.bots import BotRegistry
from zettcode.sdk.errors import SendError
from zettcode.sdk.types import DaemonInfo
from zettcode.sdk.worktrees import WorktreeManager
from zettcode.session_mode import MODE_BOT


class _FakeClient:
    def __init__(self, session_id: str) -> None:
        self.session = SimpleNamespace(id=session_id)
        self.sent: list[tuple[str, str, bool, str]] = []

    async def send(
        self,
        to: str,
        text: str,
        *,
        direct: bool = False,
        mode: str = "steer",
        images: Any = (),
    ) -> Any:
        del images
        self.sent.append((to, text, direct, mode))
        return SimpleNamespace(direct=True)


def _coordinator(tmp_path: Path) -> BotCoordinator:
    counter = 0

    async def fake_spawn(workspace: Path, **kwargs: Any) -> DaemonInfo:
        nonlocal counter
        counter += 1
        return DaemonInfo(
            session_id=f"daemon-{counter}",
            workspace=str(workspace),
            status="working",
            name=str(kwargs.get("name", "")),
            permission=str(kwargs.get("permission", "full")),
        )

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del sid, force, keep
        return "stopped"

    return BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: [],
    )


async def test_a_host_that_holds_the_bot_conversation_binds_dispatch(tmp_path: Path):
    coordinator = _coordinator(tmp_path)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id="sess-1")
    assert coordinator.hosted(bot) is False, "without a host the Bot session is not this process's to dispatch from"
    with pytest.raises(SendError, match="not open in this process"):
        await coordinator.dispatch_task("rel", "Build", "Build it")

    plugin = BotsTuiPlugin(coordinator_provider=lambda: coordinator)
    cleanups: list[Callable[[], None]] = []
    client = _FakeClient("sess-1")
    host = _StubCommandHost(
        bot_client=lambda bot_id: client if bot_id == "rel" else None,
        on_cleanup=cleanups.append,
    )

    plugin._attach_shell(host)
    assert coordinator.hosted(bot) is True
    task = await coordinator.dispatch_task("rel", "Build", "Build it")
    assert task.daemon_session_id is not None
    assert len(client.sent) == 1
    assert client.sent[0][0] == task.daemon_session_id
    assert client.sent[0][2] is True, "the execution brief is delivered as a direct prompt"
    assert "Build it" in client.sent[0][1]

    for cleanup in cleanups:
        cleanup()
    assert coordinator.hosted(bot) is False


def test_a_host_without_the_bot_client_hook_does_not_bind_dispatch(tmp_path: Path):
    coordinator = _coordinator(tmp_path)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id="sess-1")
    plugin = BotsTuiPlugin(coordinator_provider=lambda: coordinator)
    cleanups: list[Callable[[], None]] = []
    plugin._attach_shell(_StubCommandHost(on_cleanup=cleanups.append))
    assert coordinator.hosted(bot) is False
    for cleanup in cleanups:
        cleanup()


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


def test_bots_tui_plugin_registers_sidebar_section_and_has_no_host_getattr_backdoors(tmp_path: Path):
    import inspect

    import zettcode.bots.tui_plugin as tui_mod
    from zettcode.app.plugins.loader import terminal_context
    from zettcode.bots.tui_plugin import BotsSidebarSectionProvider
    from zettcode.config import ZettCodeConfig
    from zettcode.plugin_api import require_tui

    source = inspect.getsource(tui_mod)
    assert "getattr(host" not in source
    assert "_agent.runtime.persistence" not in source

    ctx = terminal_context(ZettCodeConfig(models=(), workspace=tmp_path), name="bots-ui")
    BotsTuiPlugin(coordinator_provider=lambda: _coordinator(tmp_path)).activate(ctx)
    sections = require_tui(ctx).sidebar_sections
    assert len(sections) == 1
    assert isinstance(sections[0], BotsSidebarSectionProvider)
    assert sections[0].id == "bots"
    assert sections[0].title == "BOTS"
