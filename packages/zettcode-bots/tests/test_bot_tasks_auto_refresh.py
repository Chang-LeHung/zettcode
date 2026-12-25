"""Bot Tasks panel auto-refresh across processes: polling the shared ledger, sidebar sync, and unmount cleanup."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_bots_plugin import _context, _eventually, _make_coordinator

import zettcode.bots.panel as panel_module
from zettcode.bots import BotTaskDetailWidget, BotTasksPanel, BotTasksWidget
from zettcode.bots.tui_plugin import BotsTuiPlugin
from zettcode.sdk.bot_tasks import BotTaskStore
from zettcode.tui.testing import Harness


@pytest.fixture
def fast_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shorten the ledger poll so a cross-process refresh settles within a test's wait budget."""
    monkeypatch.setattr(panel_module, "TASKS_LEDGER_POLL_INTERVAL", 0.01)


async def test_panel_auto_refreshes_when_another_process_writes_the_ledger(tmp_path: Path, fast_poll: None):
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id="sess-rel")
    existing = coordinator.tasks.create_task(
        bot.bot_id, "First task", "Do it", task_id="t1", daemon_session_id="daemon-1"
    )

    changed: list[str] = []
    refreshes: list[bool] = []
    ctx = _context(repo, bot.bot_id, refresh=lambda: refreshes.append(True))
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator, on_tasks_changed=changed.append)
    widget = panel.build(ctx)
    assert isinstance(widget, BotTasksWidget)
    harness = Harness(widget, width=44, height=16)
    harness.focus(widget)
    assert await _eventually(lambda: "First task" in harness.text() and not widget._loading)
    assert changed == []
    refreshes.clear()

    # Another process (the workspace server hosting the Bot session) writes the same shared ledger.
    other = BotTaskStore(tmp_path / "tasks")
    other.create_task(bot.bot_id, "Server task", "Written elsewhere", task_id="t2", daemon_session_id="daemon-2")
    assert await _eventually(lambda: "Server task" in harness.text())
    assert await _eventually(lambda: "RUNNING (2)" in harness.text())
    assert changed and set(changed) == {"rel"}, "the panel reports the background refresh to the host"

    other.update_task(bot.bot_id, existing.task_id, status="completed", note="finished elsewhere")
    assert await _eventually(lambda: "COMPLETED (1)" in harness.text())
    assert await _eventually(lambda: "RUNNING (1)" in harness.text())
    assert await _eventually(
        lambda: any(
            task.task_id == "t1" and task.status == "completed" and task.note == "finished elsewhere"
            for task in widget._tasks
        )
    )
    assert refreshes, "the shell was asked to repaint after the background reload"
    panel.on_unmount(widget)


async def test_panel_does_not_reload_or_repaint_when_the_ledger_is_unchanged(tmp_path: Path, fast_poll: None):
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id="sess-rel")
    coordinator.tasks.create_task(bot.bot_id, "Steady task", "Do it", task_id="t1")

    refreshes: list[bool] = []
    changes: list[str] = []
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator, on_tasks_changed=changes.append)
    widget = panel.build(_context(repo, bot.bot_id, refresh=lambda: refreshes.append(True)))
    assert isinstance(widget, BotTasksWidget)
    loads: list[str | None] = []
    original_load = widget._load_snapshot

    def counting_load(bot_id: str | None) -> tuple[Any, Any]:
        loads.append(bot_id)
        return original_load(bot_id)

    widget._load_snapshot = counting_load  # type: ignore[method-assign]
    harness = Harness(widget, width=40, height=14)
    harness.focus(widget)
    assert await _eventually(lambda: "Steady task" in harness.text() and not widget._loading)
    assert await _eventually(lambda: widget._refresh_task is None)
    await asyncio.sleep(0.03)

    loads.clear()
    refreshes.clear()
    changes.clear()
    invalidations: list[bool] = []
    original_invalidate = widget.invalidate

    def counting_invalidate() -> None:
        invalidations.append(True)
        original_invalidate()

    widget.invalidate = counting_invalidate  # type: ignore[method-assign]
    await asyncio.sleep(0.1)  # Ten poll intervals with the ledger untouched.
    assert loads == []
    assert refreshes == []
    assert changes == []
    assert invalidations == []
    panel.on_unmount(widget)


async def test_unmount_cancels_the_ledger_watcher(tmp_path: Path, fast_poll: None):
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id="sess-rel")
    coordinator.tasks.create_task(bot.bot_id, "Task", "Do it", task_id="t1")

    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    widget = panel.build(_context(repo, bot.bot_id))
    assert isinstance(widget, BotTasksWidget)
    harness = Harness(widget, width=40, height=14)
    harness.focus(widget)
    assert await _eventually(lambda: "Task" in harness.text() and not widget._loading)
    watcher = widget._ledger_watch_task
    assert watcher is not None and not watcher.done()

    loads: list[str | None] = []
    original_load = widget._load_snapshot
    widget._load_snapshot = lambda bot_id: (loads.append(bot_id), original_load(bot_id))[1]  # type: ignore[method-assign]

    panel.on_unmount(widget)
    assert widget._ledger_watch_task is None
    assert await _eventually(lambda: watcher.done())
    assert watcher.cancelled()

    # Writing the ledger after unmount must not schedule work or touch the dead widget.
    BotTaskStore(tmp_path / "tasks").create_task(bot.bot_id, "Late task", "After unmount", task_id="t2")
    await asyncio.sleep(0.05)
    assert loads == []


async def test_same_process_coordinator_change_refreshes_without_the_poller(tmp_path: Path, monkeypatch):
    # A poll interval far beyond the test's wait budget: only the coordinator listener can refresh the panel.
    monkeypatch.setattr(panel_module, "TASKS_LEDGER_POLL_INTERVAL", 30.0)
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id="sess-rel")
    task = coordinator.tasks.create_task(bot.bot_id, "In-process task", "Do it", task_id="t1")

    changes: list[str] = []
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator, on_tasks_changed=changes.append)
    widget = panel.build(_context(repo, bot.bot_id))
    assert isinstance(widget, BotTasksWidget)
    harness = Harness(widget, width=44, height=14)
    harness.focus(widget)
    assert await _eventually(lambda: "RUNNING (1)" in harness.text() and not widget._loading)

    await coordinator.update_task(bot.bot_id, task.task_id, status="failed", note="boom")
    assert await _eventually(lambda: "FAILED (1)" in harness.text())
    assert changes == [], "the same-process listener path needs no cross-process notification"
    panel.on_unmount(widget)


async def test_watcher_handles_a_missing_then_corrupt_ledger_without_crashing(tmp_path: Path, fast_poll: None):
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id="sess-rel")

    notes: list[str] = []
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    widget = panel.build(_context(repo, bot.bot_id, notify=notes.append))
    assert isinstance(widget, BotTasksWidget)
    harness = Harness(widget, width=44, height=14)
    harness.focus(widget)
    assert await _eventually(lambda: "No tasks yet" in harness.text())
    await asyncio.sleep(0.04)  # Polls with no ledger file: no error, no toast, no spinning refresh.
    assert notes == []

    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir(exist_ok=True)
    ledger = tasks_dir / "rel.json"
    ledger.write_text("{not json", encoding="utf-8")
    # The store backs a corrupt ledger up instead of failing; the panel keeps rendering quietly.
    assert await _eventually(lambda: not ledger.exists())
    assert notes == []
    assert "No tasks yet" in harness.text()

    BotTaskStore(tasks_dir).create_task(bot.bot_id, "Recovered", "After corrupt ledger", task_id="t1")
    assert await _eventually(lambda: "Recovered" in harness.text())
    assert notes == []
    panel.on_unmount(widget)


async def test_switching_bots_does_not_refresh_with_the_previous_bots_ledger(tmp_path: Path, fast_poll: None):
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    first = coordinator.create_bot("First", repo, bot_id="first", session_id="sess-first")
    second = coordinator.create_bot("Second", repo, bot_id="second", session_id="sess-second")
    coordinator.tasks.create_task(first.bot_id, "First task", "Do first", task_id="t1")

    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    widget = panel.build(_context(repo, first.bot_id))
    assert isinstance(widget, BotTasksWidget)
    harness = Harness(widget, width=44, height=14)
    harness.focus(widget)
    assert await _eventually(lambda: "First task" in harness.text() and not widget._loading)

    widget.update_context(_context(repo, second.bot_id))
    other = BotTaskStore(tmp_path / "tasks")
    other.create_task(first.bot_id, "First external", "Still the first Bot", task_id="t2")
    assert await _eventually(
        lambda: widget._bot is not None and widget._bot.bot_id == second.bot_id and not widget._loading
    )
    await asyncio.sleep(0.05)  # Several polls: the old Bot's ledger change must not leak into the new one.
    text = harness.text()
    assert "First external" not in text
    assert "First task" not in text
    assert "No tasks yet" in text

    other.create_task(second.bot_id, "Second external", "Now the second Bot", task_id="t3")
    assert await _eventually(lambda: "Second external" in harness.text())
    panel.on_unmount(widget)


async def test_open_task_detail_refreshes_when_the_ledger_changes_elsewhere(tmp_path: Path, fast_poll: None):
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id="sess-rel")
    task = coordinator.tasks.create_task(
        bot.bot_id, "Build wheel", "Build it", task_id="t1", daemon_session_id="daemon-1"
    )

    modals: list[Any] = []
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    widget = panel.build(_context(repo, bot.bot_id, open_modal=modals.append))
    assert isinstance(widget, BotTasksWidget)
    harness = Harness(widget, width=44, height=14)
    harness.focus(widget)
    assert await _eventually(lambda: "Build wheel" in harness.text() and not widget._loading)

    widget._selected_task_id = task.task_id
    widget._open_details(task)
    assert len(modals) == 1
    detail = modals[0]
    assert isinstance(detail, BotTaskDetailWidget)
    if detail._load_task is not None:
        await asyncio.wait_for(detail._load_task, 5.0)
    assert "running" in Harness(detail, width=64, height=20).text()

    BotTaskStore(tmp_path / "tasks").update_task(
        bot.bot_id, task.task_id, status="completed", note="built in the worker"
    )
    assert await _eventually(lambda: detail._task.status == "completed" and detail._task.note == "built in the worker")
    detail_text = Harness(detail, width=64, height=20).text()
    assert "completed" in detail_text
    assert "built in the worker" in detail_text

    detail.on_unmount()
    panel.on_unmount(widget)


async def test_plugin_refreshes_left_sidebar_bot_counts_on_a_cross_process_ledger_change(
    tmp_path: Path, fast_poll: None
):
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id="sess-rel")
    coordinator.tasks.create_task(bot.bot_id, "Initial task", "Do it", task_id="t0")

    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    plugin = BotsTuiPlugin(coordinator_provider=lambda: coordinator)
    plugin._panel = panel
    synced: list[list[tuple[Any, ...]]] = []
    cleanups: list[Callable[[], None]] = []
    host = SimpleNamespace(add_workbench_cleanup=cleanups.append, sync_bot_entries=synced.append)
    plugin._attach_shell(host)
    widget: BotTasksWidget | None = None
    try:
        built = panel.build(_context(repo, bot.bot_id))
        assert isinstance(built, BotTasksWidget)
        widget = built
        harness = Harness(widget, width=44, height=14)
        harness.focus(widget)
        assert await _eventually(lambda: "RUNNING (1)" in harness.text() and not widget._loading)
        assert await _eventually(lambda: bool(synced) and synced[-1][0][5] == 1)

        # Another process records a second running task: the panel reload also re-syncs the BOTS row count.
        BotTaskStore(tmp_path / "tasks").create_task(bot.bot_id, "Server work", "Run on server", task_id="t1")
        assert await _eventually(lambda: "Server work" in harness.text())
        assert await _eventually(lambda: bool(synced) and synced[-1][0][5] == 2)
    finally:
        if widget is not None:
            panel.on_unmount(widget)
        for cleanup in cleanups:
            cleanup()
