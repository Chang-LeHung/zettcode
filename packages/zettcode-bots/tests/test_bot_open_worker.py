"""The task panel hands a task's worker session to the shell instead of drawing its own message list."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from test_bots_plugin import _eventually, _make_coordinator

from zettcode.bots import BotTaskDetailWidget, BotTasksPanel, BotTasksWidget
from zettcode.plugin_api.right_panel import RightPanelContext
from zettcode.sdk.bot_runner import WorkerTranscript
from zettcode.sdk.bot_tasks import BotTask
from zettcode.session_mode import MODE_BOT
from zettcode.tui.testing import Harness


def _context(
    repo: Path,
    bot_id: str,
    opened: list[str],
    notes: list[str],
    *,
    available: bool = True,
    accept: bool = True,
    closed: list[bool] | None = None,
) -> RightPanelContext:
    def _open(session_id: str) -> bool:
        opened.append(session_id)
        if accept and closed is not None:
            closed.append(True)  # a host that accepts closes the panel's overlays itself
        return accept

    return RightPanelContext(
        session_id=f"sess-{bot_id}",
        mode=MODE_BOT,
        bot_id=bot_id,
        workspace=repo,
        open_modal=lambda _widget: None,
        notify=notes.append,
        request_refresh=lambda: None,
        close_modal=(lambda: closed.append(True)) if closed is not None else (lambda: None),
        open_session=_open if available else None,
    )


async def test_pressing_s_opens_the_running_tasks_worker_session(tmp_path: Path):
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id="sess-rel")
    task = coordinator.tasks.create_task(
        bot.bot_id,
        "Build wheel",
        "Build it",
        task_id="t1",
        branch="bot/rel/t1",
        daemon_session_id="daemon-1",
    )
    assert task.daemon_session_id is not None

    opened: list[str] = []
    notes: list[str] = []
    closed: list[bool] = []
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    widget = panel.build(_context(repo, bot.bot_id, opened, notes, closed=closed))
    assert isinstance(widget, BotTasksWidget)
    harness = Harness(widget, width=36, height=16)
    harness.focus(widget)
    assert await _eventually(lambda: "Build wheel" in harness.text())

    harness.press("s")
    assert opened == [task.daemon_session_id]
    assert closed == [True], "the host closes the overlay once; the panel does not close it again"
    assert notes == []
    panel.on_unmount(widget)


async def test_a_task_without_a_worker_says_so_instead_of_opening_anything(tmp_path: Path):
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id="sess-rel")
    workerless = coordinator.tasks.create_task(bot.bot_id, "Later", "Do it later", task_id="t1", branch="bot/rel/t1")
    assert workerless.daemon_session_id is None

    opened: list[str] = []
    notes: list[str] = []
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    widget = panel.build(_context(repo, bot.bot_id, opened, notes))
    harness = Harness(widget, width=36, height=16)
    harness.focus(widget)
    assert await _eventually(lambda: "Later" in harness.text())

    harness.press("s")
    assert opened == []
    assert notes == ["This task has no worker session yet."]
    panel.on_unmount(widget)


def test_the_detail_widget_opens_its_worker_only_when_one_exists():
    opened: list[BotTask] = []
    running = BotTask(
        task_id="t1", bot_id="b", title="Build", prompt="p", status="running", daemon_session_id="daemon-9"
    )
    detail = BotTaskDetailWidget(
        running,
        on_close=lambda: None,
        on_open_worker=opened.append,
        transcript_loader=lambda _task: WorkerTranscript(daemon_session_id="daemon-9"),
        daemon_loader=lambda _task: None,
    )
    harness = Harness(detail, width=64, height=18)
    harness.focus(detail)
    harness.press("s")
    assert opened == [running]

    cancelled = replace(running, status="cancelled", daemon_session_id=None)
    other = BotTaskDetailWidget(
        cancelled,
        on_close=lambda: None,
        on_open_worker=opened.append,
        transcript_loader=lambda _task: WorkerTranscript(daemon_session_id=None),
        daemon_loader=lambda _task: None,
    )
    other_harness = Harness(other, width=64, height=18)
    other_harness.focus(other)
    other_harness.press("s")
    assert opened == [running]


async def test_a_host_that_cannot_open_sessions_says_so_when_a_worker_exists(tmp_path: Path):
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id="sess-rel")
    task = coordinator.tasks.create_task(
        bot.bot_id,
        "Build wheel",
        "Build it",
        task_id="t1",
        branch="bot/rel/t1",
        daemon_session_id="daemon-1",
    )
    assert task.daemon_session_id is not None

    opened: list[str] = []
    notes: list[str] = []
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    widget = panel.build(_context(repo, bot.bot_id, opened, notes, available=False))
    harness = Harness(widget, width=36, height=16)
    harness.focus(widget)
    assert await _eventually(lambda: "Build wheel" in harness.text())

    harness.press("s")
    assert opened == []
    assert notes == ["This host cannot open worker sessions."]
    panel.on_unmount(widget)


async def test_a_refused_worker_switch_keeps_the_detail_overlay_open(tmp_path: Path):
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id="sess-rel")
    task = coordinator.tasks.create_task(
        bot.bot_id,
        "Build wheel",
        "Build it",
        task_id="t1",
        branch="bot/rel/t1",
        daemon_session_id="daemon-1",
    )
    assert task.daemon_session_id is not None

    opened: list[str] = []
    notes: list[str] = []
    closed: list[bool] = []
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    widget = panel.build(_context(repo, bot.bot_id, opened, notes, accept=False, closed=closed))
    harness = Harness(widget, width=36, height=16)
    harness.focus(widget)
    assert await _eventually(lambda: "Build wheel" in harness.text())

    harness.press("s")
    assert opened == [task.daemon_session_id]
    assert closed == []
    assert notes == []
    panel.on_unmount(widget)
