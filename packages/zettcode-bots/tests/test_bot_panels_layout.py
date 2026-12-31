"""Multi-width, CJK, and layout regression tests for BotTasksPanel, BotTaskDetailWidget, BotEditorPage, and BotToolsPresenter."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_bots_plugin import _context, _eventually, _make_coordinator

from zettcode.bots import BotTaskDetailWidget, BotTasksPanel, BotTasksWidget, BotToolsPresenter
from zettcode.bots.editor import BotEditorPage
from zettcode.bots.extension import BOT_DISPATCH_TASK_TOOL, BOT_GET_TASK_TOOL, BOT_LIST_TASKS_TOOL
from zettcode.bots.roles import BUILTIN_BOT_ROLES
from zettcode.plugin_api.entries import EntryStatus, ToolEntry
from zettcode.sdk.bot_runner import WorkerMessage, WorkerTranscript
from zettcode.sdk.bot_tasks import BotTask
from zettcode.sdk.types import DaemonInfo
from zettcode.tui import DARK, NERD_ICONS, Constraints, KeyEvent, MouseAction, MouseEvent, TextEvent
from zettcode.tui.render import display_width
from zettcode.tui.testing import Harness


def _rich_task(tmp_path: Path) -> tuple[BotTask, DaemonInfo, WorkerTranscript]:
    task = BotTask(
        task_id="t-2026-001",
        bot_id="rel-orch",
        title="Optimize TUI Bot & Task panels with adaptive layout and CJK 支持优化显示效果",
        prompt=(
            "Audit every panel and detail tab across narrow, medium, and wide terminals.\n"
            "Preserve indentation and JSON payloads:\n"
            '  {"task_id": "t-2026-001", "status": "running", "utilization": 0.96}\n'
            "Also verify CJK 测试文本 with long_unbroken_path/packages/zettcode-bots/src/zettcode/bots/panel.py."
        ),
        status="running",
        note="Auditing panel.py and editor.py; 正在修复长标题和窄屏截断问题, waiting for pytest.",
        branch="feat/tui-bot-task-panels-adaptive-layout-optimization",
        worktree_path=tmp_path / "worktrees" / "rel-orch" / "t-2026-001-long-worktree-dir",
        daemon_session_id="daemon-worker-2026-abcdef",
        model="gemini-3.5-pro-preview",
        effort="high",
        permission="full",
        base_ref="origin/main",
        created_at=1_800_000_000.0,
        updated_at=1_800_000_135.0,
    )
    daemon = DaemonInfo(
        session_id="daemon-worker-2026-abcdef",
        workspace=str(task.worktree_path),
        status="working",
        pid=48291,
        model="gemini-3.5-pro-preview",
        effort="high",
        permission="full",
        context_tokens=48210,
        context_window=200000,
        input_tokens=124500,
        output_tokens=18340,
        output_rate=68.4,
        requests=14,
    )
    log_lines = [
        "2026-12-26T01:10:01Z INFO  daemon.boot session=daemon-worker-2026-abcdef pid=48291",
        "2026-12-26T01:10:03Z WARN  render.check width=40 text='中文测试截断'",
        "2026-12-26T01:10:09Z ERROR pytest.fail AssertionError: full note must remain visible",
        "2026-12-26T01:10:15Z DEBUG trace.step    indented   spaces   preserved",
    ] * 8
    transcript = WorkerTranscript(
        daemon_session_id="daemon-worker-2026-abcdef",
        daemon_status="working",
        messages=(
            WorkerMessage(role="user", text="Initial task brief"),
            WorkerMessage(
                role="assistant",
                text="Completed pass 1 audit.\n  - Fixed 2-column metadata grid\n  - Added scrollbar and log line numbers",
            ),
        ),
        log_tail="\n".join(log_lines),
    )
    return task, daemon, transcript


@pytest.mark.parametrize(
    ("width", "height"),
    [(200, 60), (160, 40), (140, 32), (120, 28), (100, 24), (80, 24), (60, 24), (40, 24)],
)
def test_task_detail_overview_and_log_render_cleanly_across_all_sizes(tmp_path: Path, width: int, height: int):
    task, daemon, transcript = _rich_task(tmp_path)
    detail = BotTaskDetailWidget(
        task,
        on_close=lambda: None,
        on_cancel_task=lambda _t: None,
        on_delete_task=lambda _t: None,
        on_open_worker=lambda _t: None,
        transcript_loader=lambda _t: transcript,
        daemon_loader=lambda _t: daemon,
    )
    # measure() uses full available constraints rather than capping at a tiny fixed modal box.
    measured = detail.measure(Constraints(max_width=width, max_height=height))
    assert measured.width == width
    assert measured.height == height

    harness = Harness(detail, width=width, height=height)
    harness.focus(detail)
    overview = harness.text()
    lines = overview.splitlines()
    assert len(lines) == height
    assert all(display_width(line) <= width for line in lines)

    # Core header, tabs, and Esc close remain visible across every terminal width.
    assert "Task t-2026-001" in lines[0]
    assert "RUNNING" in lines[0]
    assert "1 Overview" in lines[1]
    assert "2 Log" in lines[1]
    assert "Esc close" in overview

    # Wide/medium screens pair metadata into 2 columns with aligned divider and use a single footer row.
    if width >= 100:
        assert "Status: running" in overview and "│ Bot: rel-orch" in overview
        assert "Permission: full" in overview
        assert "Base: origin/main" in overview
        assert "48210/200000 ctx (24%)" in overview
        assert "(+2m 15s)" in overview
        # The Last reply heading can sit below the fold on a 100x24 screen; G scrolls it into view.
        if "2 msgs · s worker" not in overview:
            harness.press("G")
        assert "2 msgs · s worker" in harness.text()
        assert "Tab/←→ tab" in lines[-1] and "Esc close" in lines[-1]

    # Preformatted JSON line in prompt preserves leading spaces when visible.
    if height >= 32 and width >= 120:
        assert '{"task_id": "t-2026-001", "status": "running", "utilization": 0.96}' in overview

    # Switch to Log tab and verify spacing preservation, line numbers (when >= 54), and scrolling.
    harness.press("2")
    assert detail.active_tab == "log"
    log_frame = harness.text()
    log_lines = log_frame.splitlines()
    assert len(log_lines) == height
    assert all(display_width(line) <= width for line in log_lines)
    assert "INFO  daemon.boo" in log_frame
    if width >= 54:
        assert "INFO  daemon.boot" in log_frame
        assert " 1 │ " in log_frame
        assert "pid 48291" in log_frame
    else:
        assert " 1 │ " not in log_frame

    # Ergonomic keyboard navigation (G / g / space / b) scrolls cleanly without errors.
    if detail._max_scroll() > 0:
        assert "┃" in log_frame
        harness.press("G")
        assert detail._scroll == detail._max_scroll()
        harness.press("g")
        assert detail._scroll == 0
        harness.press("space")
        assert detail._scroll > 0
        harness.press("b")
        assert detail._scroll == 0


def test_task_detail_handles_empty_optional_fields_and_scrollbar_drag():
    minimal = BotTask(
        task_id="t-empty",
        bot_id="min-bot",
        title="Minimal task",
        prompt="",
        status="cancelled",
        created_at=1_800_000_000.0,
        updated_at=1_800_000_000.2,
    )
    detail = BotTaskDetailWidget(
        minimal,
        on_close=lambda: None,
        transcript_loader=lambda _t: WorkerTranscript(daemon_session_id=None),
        daemon_loader=lambda _t: None,
    )
    h = Harness(detail, width=80, height=20)
    frame = h.text()
    assert "Title: Minimal task" in frame
    assert "Bot: min-bot" in frame
    assert "(+0s)" not in frame, "sub-second timestamp delta must not print (+0s)"
    assert "No reply yet." in frame
    h.press("2")
    assert "No daemon log output available yet." in h.text()

    # Long log supports mouse scrollbar click and drag.
    long_log = "\n".join(f"2026-12-26 line-{i:03d} payload" for i in range(80))
    scrollable = BotTaskDetailWidget(
        minimal,
        on_close=lambda: None,
        initial_tab="log",
        transcript_loader=lambda _t: WorkerTranscript(daemon_session_id="d1", daemon_status="idle", log_tail=long_log),
        daemon_loader=lambda _t: None,
    )
    sh = Harness(scrollable, width=64, height=16)
    sh.focus(scrollable)
    sh.render()
    assert scrollable._scrollbar_visible is True
    assert scrollable._scroll == 0
    sb_x = scrollable.rect.right - 1
    sb_bottom_y = scrollable._body_top + scrollable._body_h - 1
    sh.dispatch(MouseEvent(x=sb_x, y=sb_bottom_y, action=MouseAction.DOWN, button=0))
    sh.dispatch(MouseEvent(x=sb_x, y=sb_bottom_y, action=MouseAction.UP, button=0))
    assert scrollable._scroll > 0


async def test_bot_tasks_widget_wraps_titles_shows_notes_compact_summary_and_preview(tmp_path: Path):
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel")
    store = coordinator.tasks

    t1 = store.create_task(
        bot.bot_id,
        "Optimize TUI Bot & Task panels with full-width adaptive layout and CJK 支持优化",
        "Audit every detail tab and ensure zero wasted whitespace.",
        task_id="t-001",
        branch="bot/rel/secret-branch-name",
        model="gemini-3.5-pro-preview",
        effort="high",
        daemon_session_id="daemon-1",
    )
    store.update_task(bot.bot_id, t1.task_id, status="running", note="正在修复长标题和窄屏截断问题")
    t2 = store.create_task(bot.bot_id, "Fix race", "Fix it", task_id="t-002", model="claude", effort="medium")
    store.update_task(bot.bot_id, t2.task_id, status="completed", note="All tests pass")
    t3 = store.create_task(bot.bot_id, "Flaky ws", "Debug it", task_id="t-003")
    store.update_task(bot.bot_id, t3.task_id, status="failed", note="TimeoutError after 30s")
    t4 = store.create_task(bot.bot_id, "Old job", "Drop it", task_id="t-004")
    store.update_task(bot.bot_id, t4.task_id, status="cancelled", note="Superseded")

    modals: list[object] = []
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    widget = panel.build(_context(repo, bot.bot_id, open_modal=modals.append))
    assert isinstance(widget, BotTasksWidget)

    # Narrow 26x20: compact summary icon badges preserve all 4 status counts without ellipsis,
    # scrollbar renders, and Esc back remains visible.
    narrow_h = Harness(widget, width=26, height=20)
    narrow_h.focus(widget)
    assert await _eventually(lambda: "RUNNING (1)" in narrow_h.text())
    narrow = narrow_h.text()
    assert f"1{NERD_ICONS.task_running}" in narrow
    assert f"1{NERD_ICONS.task_completed}" in narrow
    assert f"1{NERD_ICONS.task_failed}" in narrow
    assert f"1{NERD_ICONS.task_cancelled}" in narrow
    assert "Esc back" in narrow
    assert "secret-branch-name" not in narrow
    assert all(display_width(line) <= 26 for line in narrow.splitlines())

    # Wide 54x32: full summary text, wrapped 2-line CJK title, inline notes, effort preserved,
    # and spare-space preview shows the selected task's prompt without leaking branch.
    wide_h = Harness(widget, width=54, height=32)
    wide_h.focus(widget)
    wide = wide_h.text()
    assert "1 running · 1 completed · 1 failed · 1 cancelled" in wide
    assert "CJK 支持优化" in wide
    assert "正在修复长标题和窄屏截断问题" in wide
    assert "TimeoutError after 30s" in wide
    assert "Prompt: Audit every detail tab" in wide
    assert "secret-branch-name" not in wide

    # Pressing Enter opens BotTaskDetailWidget with full details (including branch).
    wide_h.press("enter")
    assert len(modals) == 1
    assert isinstance(modals[0], BotTaskDetailWidget)
    modals[0].on_unmount()
    panel.on_unmount(widget)


@pytest.mark.parametrize(("width", "height"), [(160, 24), (100, 20), (60, 18), (40, 16)])
def test_bot_editor_page_responsive_layout_and_unfocused_preview(tmp_path: Path, width: int, height: int):
    repo = (tmp_path / "my-very-long-monorepo-workspace-name").resolve()
    repo.mkdir()
    coordinator, _stopped = _make_coordinator(tmp_path)
    existing = coordinator.create_bot("Release & Platform Orchestrator 自动化机器人", repo, bot_id="rel")
    editor = BotEditorPage(
        default_workspace=repo,
        roles=BUILTIN_BOT_ROLES,
        existing=existing,
        on_submit=lambda _d: None,
        on_cancel=lambda: None,
    )
    measured = editor.measure(Constraints(max_width=width, max_height=height))
    assert measured.width == width
    assert measured.height == height

    harness = Harness(editor, width=width, height=height)
    frame = harness.text()
    lines = frame.splitlines()
    assert len(lines) == height
    assert all(display_width(line) <= width for line in lines)
    # Name is never blank or reduced to a single trailing glyph even at narrow width 40.
    assert "Release & Platform" in frame
    # Workspace shows the meaningful tail of the repo name.
    assert "workspace-name" in frame or "my-very-long" in frame
    # Role description, permission, and save/cancel hints remain visible.
    assert "Breaks goals" in frame
    assert "Enter save" in frame
    assert "Esc cancel" in frame


@pytest.mark.parametrize("width", [160, 120, 80, 60, 40])
def test_bot_tools_presenter_adapts_columns_and_wraps_card_metadata(width: int):
    presenter = BotToolsPresenter()
    list_entry = ToolEntry(
        id=1,
        call_id="c1",
        tool=BOT_LIST_TASKS_TOOL,
        title="bot_list_tasks",
        status=EntryStatus.COMPLETED,
        text=json.dumps(
            {
                "bot_id": "rel-orch",
                "tasks": [
                    {
                        "task_id": "t-2026-001",
                        "title": "Optimize TUI Bot & Task panels 自动化",
                        "status": "running",
                        "branch": "feat/tui-bot-task-panels-adaptive-layout",
                        "note": "Auditing detail view",
                    }
                ],
            }
        ),
    )
    list_lines = presenter.lines(list_entry, width, DARK, 0)
    list_text = "\n".join(line.text for line in list_lines)
    assert all(line.width <= width for line in list_lines)
    if width >= 120:
        assert "NOTE" in list_text
        assert "Auditing detail view" in list_text
        # Wide tables expand BRANCH beyond the old 12-column cap.
        assert "tui-bot-task-panels-adaptive" in list_text

    detail_entry = ToolEntry(
        id=2,
        call_id="c2",
        tool=BOT_GET_TASK_TOOL,
        title="bot_get_task",
        status=EntryStatus.COMPLETED,
        text=json.dumps(
            {
                "task_id": "t-2026-001",
                "title": "Optimize panels",
                "status": "running",
                "branch": "feat/tui-bot-task-panels-adaptive-layout",
                "base_ref": "origin/main",
                "permission": "full",
                "daemon_session_id": "daemon-worker-2026-abcdef",
                "model": "gemini-3.5-pro",
                "effort": "high",
                "worktree_path": "/Users/dev/worktrees/rel-orch/t-2026-001-very-long-worktree-path",
            }
        ),
    )
    detail_lines = presenter.lines(detail_entry, width, DARK, 0)
    detail_text = "\n".join(line.text for line in detail_lines)
    assert all(line.width <= width for line in detail_lines)
    # Wrapping preserves fields that single-line truncation used to clip at width 60/80.
    assert "origin/main" in detail_text
    assert "gemini-3.5-pro" in detail_text
    assert "perm: full" in detail_text

    dispatch_entry = ToolEntry(
        id=3,
        call_id="c3",
        tool=BOT_DISPATCH_TASK_TOOL,
        title="bot_dispatch_task",
        status=EntryStatus.COMPLETED,
        text=json.dumps(
            {
                "task_id": "t-2026-001",
                "title": "Optimize panels",
                "status": "running",
                "branch": "feat/tui-bot-task-panels-adaptive-layout",
                "daemon_session_id": "daemon-worker-2026-abcdef",
                "permission": "full",
            }
        ),
    )
    dispatch_lines = presenter.lines(dispatch_entry, width, DARK, 0)
    assert all(line.width <= width for line in dispatch_lines)
    assert "Permission: full" in "\n".join(line.text for line in dispatch_lines)


def test_task_detail_sanitizes_ansi_and_cr_logs_aligns_kv_grid_and_shows_delete_banner(tmp_path: Path):
    task, daemon, _ = _rich_task(tmp_path)
    ansi_transcript = WorkerTranscript(
        daemon_session_id=task.daemon_session_id,
        daemon_status="working",
        messages=(WorkerMessage(role="assistant", text="Done."),),
        log_tail="\x1b[32m2026-12-26 INFO\x1b[0m  boot ok\r\n10%\r50%\r100% done\n\x1b[31mERROR\x1b[0m boom\n",
    )
    detail = BotTaskDetailWidget(
        task,
        on_close=lambda: None,
        on_delete_task=lambda _t: None,
        transcript_loader=lambda _t: ansi_transcript,
        daemon_loader=lambda _t: daemon,
    )

    # Wide 220x24: all paired KV dividers align in one column hugging the left content instead of drifting to col 110.
    wide_h = Harness(detail, width=220, height=24)
    wide_h.focus(detail)
    wide_lines = wide_h.render().lines
    divider_cols = {line.index("│") for line in wide_lines[2:10] if "│" in line}
    assert len(divider_cols) == 1
    assert next(iter(divider_cols)) < 80

    # Shift+L / TextEvent("L") jumps directly to the Log tab (never captured by lowercase "l" cycle).
    wide_h.dispatch(TextEvent(text="L"))
    assert detail.active_tab == "log"
    # Pressing Shift+L again stays on the Log tab instead of toggling back to Overview.
    wide_h.dispatch(KeyEvent(key="l", shift=True))
    assert detail.active_tab == "log"

    log_text = wide_h.text()
    assert "\x1b" not in log_text and "\ufffd" not in log_text and "[32m" not in log_text
    assert "2026-12-26 INFO  boot ok" in log_text
    assert "100% done" in log_text and "10%" not in log_text
    assert "ERROR boom" in log_text

    # Delete confirmation renders an explicit error-toned prompt in the footer.
    wide_h.press("d")
    confirm_text = wide_h.text()
    assert "confirm delete" in confirm_text
    assert f"Delete {task.task_id}?" in confirm_text


def test_task_detail_metadata_dividers_stay_in_one_column_without_clipping_values(tmp_path: Path):
    task, daemon, transcript = _rich_task(tmp_path)
    for width in (96, 100, 104, 112, 120, 124, 128, 140, 160, 220):
        detail = BotTaskDetailWidget(
            task,
            on_close=lambda: None,
            transcript_loader=lambda _t: transcript,
            daemon_loader=lambda _t: daemon,
        )
        h = Harness(detail, width=width, height=40)
        h.focus(detail)
        frame = h.text()
        # Every paired metadata row shares one divider column at every width; no crooked fallback columns.
        divider_cols = {line.index("│") for line in h.render().lines[2:] if "│" in line}
        assert len(divider_cols) <= 1, f"width {width}: diverging divider columns {sorted(divider_cols)}"
        # Values that no longer fit beside a partner wrap onto their own full-width row instead of clipping.
        assert "feat/tui-bot-task-panels-adaptive-layout-optimization" in frame
        assert "Worker: working · pid 48291 · gemini-3.5-pro-preview · high" in frame
        assert "Base: origin/main" in frame
        assert "Permission: full" in frame


def test_escape_cancels_pending_delete_before_closing_detail_or_leaving_list(tmp_path: Path):
    task, daemon, transcript = _rich_task(tmp_path)
    closed: list[bool] = []
    deleted: list[BotTask] = []
    detail = BotTaskDetailWidget(
        task,
        on_close=lambda: closed.append(True),
        on_delete_task=deleted.append,
        transcript_loader=lambda _t: transcript,
        daemon_loader=lambda _t: daemon,
    )
    h = Harness(detail, width=80, height=20)
    h.focus(detail)
    h.press("d")
    assert f"Delete {task.task_id}?" in h.text()
    # Esc is advertised as the way out of the confirmation, so it cancels the delete and keeps the detail open.
    assert h.dispatch(KeyEvent(key="escape")) is True
    assert closed == [] and deleted == []
    assert f"Delete {task.task_id}?" not in h.text()
    h.press("escape")
    assert closed == [True] and deleted == []


async def test_bot_tasks_widget_escape_consumes_pending_delete_without_leaving_panel(tmp_path: Path):
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel")
    coordinator.tasks.create_task(bot.bot_id, "Task one", "Prompt", task_id="t-01", daemon_session_id="d-01")
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    widget = panel.build(_context(repo, bot.bot_id))
    assert isinstance(widget, BotTasksWidget)
    h = Harness(widget, width=40, height=16)
    h.focus(widget)
    assert await _eventually(lambda: "Task one" in h.text())

    h.press("d")
    assert "Delete t-01?" in h.text()
    # Esc cancels the pending delete and is consumed so the shell does not also leave/unfocus the panel.
    assert h.dispatch(KeyEvent(key="escape")) is True
    assert widget._pending_delete_id is None
    assert "Delete t-01?" not in h.text()
    # With nothing pending, Esc falls through to the shell again.
    assert h.dispatch(KeyEvent(key="escape")) is False
    panel.on_unmount(widget)


async def test_bot_tasks_widget_shift_l_paging_cjk_clamping_and_delete_banner(tmp_path: Path):
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel")
    cjk_title = "优化任务详情面板自适应宽窄屏布局支持中文长标题自动换行显示效果验证测试"
    for index in range(10):
        coordinator.tasks.create_task(
            bot.bot_id,
            cjk_title if index == 9 else f"Task {index:02d}",
            "Prompt",
            task_id=f"t-{index:02d}",
            daemon_session_id=f"d-{index:02d}",
        )

    modals: list[object] = []
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    widget = panel.build(_context(repo, bot.bot_id, open_modal=modals.append))
    assert isinstance(widget, BotTasksWidget)
    h = Harness(widget, width=28, height=16)
    h.focus(widget)
    assert await _eventually(lambda: "RUNNING (10)" in h.text())

    # Clamped pure-CJK title does not inject spurious ASCII spaces between CJK characters.
    frame = h.text()
    cjk_lines = [line for line in frame.splitlines() if "优化任务" in line or "…" in line]
    assert cjk_lines
    assert "布局支持中 " not in frame and "显示效 " not in frame

    # Shift+L opens BotTaskDetailWidget directly on the Log tab instead of Overview.
    h.dispatch(TextEvent(text="L"))
    assert len(modals) == 1
    assert isinstance(modals[0], BotTaskDetailWidget)
    assert modals[0].active_tab == "log"
    modals[0].on_unmount()

    # End/G, Home/g, PageDown, and PageUp navigate a long task list cleanly.
    h.press("end")
    assert widget._selected_task_id == "t-00"
    h.press("g")
    assert widget._selected_section == "running"
    h.press("page_down")
    assert widget._selected_task_id is not None
    h.press("page_up")
    assert widget._selected_section == "running"

    # Pending delete surfaces a clear confirmation banner in the focused footer.
    h.press("down")
    assert widget._selected_task_id == "t-09"
    h.press("d")
    del_frame = h.text()
    assert "Delete t-09?" in del_frame and "d confirm" in del_frame
    h.press("escape")
    assert "Delete t-09?" not in h.text()
    panel.on_unmount(widget)


def test_bot_editor_cjk_workspace_tail_and_tall_prompt_fill(tmp_path: Path):
    repo = (tmp_path / "工作区项目-monorepo-very-long-name").resolve()
    repo.mkdir()
    editor = BotEditorPage(
        default_workspace=repo,
        roles=BUILTIN_BOT_ROLES,
        on_submit=lambda _d: None,
        on_cancel=lambda: None,
    )
    # Narrow 40x12 keeps the exact final filename of a long CJK path without clipping the last character.
    narrow_h = Harness(editor, width=40, height=12)
    narrow_text = narrow_h.text()
    assert "-monorepo-very-long-name" in narrow_text
    assert all(display_width(line) <= 40 for line in narrow_h.render().lines)

    # Tall 120x22 modal expands Prompt beyond the old 6-row cap instead of leaving empty bottom rows.
    tall_h = Harness(editor, width=120, height=22)
    tall_h.render()
    assert editor._prompt.rect.height >= 9


async def test_task_final_display_ui_uses_clean_inset_cards_outcome_first_and_no_left_bars(tmp_path: Path):
    task, daemon, transcript = _rich_task(tmp_path)
    completed = BotTask(
        task_id=task.task_id,
        bot_id=task.bot_id,
        title=task.title,
        prompt=task.prompt,
        status="completed",
        note="Shipped clean Apple-style task cards.",
        branch=task.branch,
        worktree_path=task.worktree_path,
        daemon_session_id=task.daemon_session_id,
        model=task.model,
        effort=task.effort,
        permission=task.permission,
        base_ref=task.base_ref,
        created_at=task.created_at,
        updated_at=task.updated_at,
    )
    detail = BotTaskDetailWidget(
        completed,
        on_close=lambda: None,
        on_open_worker=lambda _t: None,
        transcript_loader=lambda _t: transcript,
        daemon_loader=lambda _t: daemon,
    )
    h = Harness(detail, width=100, height=34)
    h.focus(detail)
    frame = h.text()
    assert "▌" not in frame, "detail headings must not draw thick left vertical bars"
    # Terminal tasks surface final outcome (Note + Last reply) ahead of the original Prompt.
    assert frame.index("Note") < frame.index("Last reply") < frame.index("Prompt")
    assert "COMPLETED" in frame.splitlines()[0]

    # BotTasksWidget uses clean inset selection pills without vertical pipe/block bars and shows empty-state copy.
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel")
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    widget = panel.build(_context(repo, bot.bot_id))
    assert isinstance(widget, BotTasksWidget)
    empty_h = Harness(widget, width=38, height=16)
    empty_h.focus(widget)
    assert await _eventually(lambda: "Tasks dispatched by this Bot" in empty_h.text())
    assert "│" not in empty_h.text() and "▌" not in empty_h.text()

    coordinator.tasks.create_task(
        bot.bot_id, "Ship release", "Build and publish", task_id="t-1", model="M", effort="high"
    )
    coordinator.tasks.update_task(bot.bot_id, "t-1", status="completed", note="Published v1.0")
    assert await _eventually(lambda: "Ship release" in empty_h.text())
    list_text = empty_h.text()
    assert "▌" not in list_text
    assert "│" not in list_text
    assert "✓ Published v1.0" in list_text
    panel.on_unmount(widget)

    # BotToolsPresenter uses clean inset rows (no ASCII tree hooks) and batch count pills in list headings.
    presenter = BotToolsPresenter()
    list_entry = ToolEntry(
        id=10,
        call_id="c10",
        tool=BOT_LIST_TASKS_TOOL,
        title="bot_list_tasks",
        status=EntryStatus.COMPLETED,
        text=json.dumps(
            {
                "bot_id": "rel",
                "tasks": [
                    {"task_id": "t-1", "title": "Ship release", "status": "completed", "note": "Published v1.0"},
                    {"task_id": "t-2", "title": "Check logs", "status": "failed", "note": "Timeout"},
                ],
            }
        ),
    )
    rendered = "\n".join(line.text for line in presenter.lines(list_entry, 100, DARK, 0))
    assert "1 done" in rendered and "1 failed" in rendered
    assert "│ " not in rendered and "└ " not in rendered


def test_selected_preview_appends_ellipsis_even_when_last_visible_line_is_short(tmp_path: Path):
    """Truncated selected-task preview cards always append ``…`` even when the last visible line is short."""
    from zettcode.tui import ELLIPSIS, Canvas, Rect

    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel")
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    widget = panel.build(_context(repo, bot.bot_id))
    assert isinstance(widget, BotTasksWidget)

    task = BotTask(
        task_id="t-short",
        bot_id=bot.bot_id,
        title="Short title",
        prompt="Prompt line one with enough words to wrap onto multiple preview body lines inside the card.",
        status="running",
        note="ok",
    )
    canvas = Canvas(40, 10, _use_rust=False)
    widget.layout(Rect(0, 0, 40, 10))
    # spare_h=4 -> pad_top=0, avail_card_h=4, max_body=3; line 0 is "Note: ok" (short), lines 1-2+ are prompt.
    # Use note_clipped=True and spare_h=4 with a short second line via a 2-line budget test (spare_h=4,
    # inner_w=36): force a short last visible line by having title_clipped=True with short title + note + prompt.
    short_task = BotTask(
        task_id="t-short",
        bot_id=bot.bot_id,
        title="Hi",
        prompt="First prompt line and enough extra words so there are definitely more than three lines total.",
        status="completed",
        note="Short note",
    )
    # spare_h=4 -> max_body=3; lines: ["Hi", "Note: Short note", "Prompt: ..."] with prompt wrapping to >=2 lines.
    # Better: make line idx=2 ("Note: Short note" -> width 16 << inner_w=36) the last visible line!
    # With title wrapping to 2 lines (lines 0,1) and note="ok" (line 2, width 8 << inner_w=36), plus prompt (line 3):
    two_line_title = "Alpha " * 7 + "end"  # wraps to 2 lines at inner_w=36
    target_task = BotTask(
        task_id="t-short",
        bot_id=bot.bot_id,
        title=two_line_title,
        prompt="Extra prompt content that gets truncated past max_body.",
        status="completed",
        note="ok",
    )
    del task, short_task
    widget._paint_selected_preview(
        canvas,
        0,
        0,
        40,
        4,
        target_task,
        title_clipped=True,
        note_clipped=True,
    )
    last_body_row = "".join(cell.character for cell in canvas.cells[3] if not cell.continuation).rstrip()
    assert "Note: ok" in last_body_row
    assert last_body_row.endswith(ELLIPSIS)
    panel.on_unmount(widget)


@pytest.mark.parametrize("width", [1, 2, 3])
async def test_bot_widgets_never_bleed_past_rect_right_at_narrow_widths(tmp_path: Path, width: int):
    """Neither ``BotTaskDetailWidget`` nor ``BotTasksWidget`` paints past ``rect.right`` at ``w <= 3``."""
    from zettcode.tui import Canvas, Rect, Style

    sentinel_bg = "#123456"
    sentinel_style = Style(foreground="#abcdef", background=sentinel_bg)
    x0 = 2
    canvas_w = 18
    canvas_h = 18

    def _fresh_canvas() -> Canvas:
        c = Canvas(canvas_w, canvas_h, _use_rust=False)
        for row in range(canvas_h):
            c.draw_text(0, row, "#" * canvas_w, sentinel_style)
        return c

    def _assert_no_bleed(c: Canvas) -> None:
        for row in range(canvas_h):
            for col in range(canvas_w):
                if x0 <= col < x0 + width:
                    continue
                cell = c.cells[row][col]
                assert cell.character == "#", f"bleed at ({col}, {row}) for width={width}: {cell!r}"
                assert cell.style.background == sentinel_bg, f"bg bleed at ({col}, {row}) for width={width}"

    task, daemon, transcript = _rich_task(tmp_path)
    multiline_task = BotTask(
        task_id=task.task_id,
        bot_id=task.bot_id,
        title="Line one\nLine two",
        prompt=task.prompt,
        status=task.status,
        note=task.note,
        branch=task.branch,
        worktree_path=task.worktree_path,
        daemon_session_id=task.daemon_session_id,
        model=task.model,
        effort=task.effort,
        permission=task.permission,
        base_ref=task.base_ref,
        created_at=task.created_at,
        updated_at=task.updated_at,
    )

    # 1. BotTaskDetailWidget (overview, log tab, and confirm-delete footer).
    detail = BotTaskDetailWidget(
        multiline_task,
        on_close=lambda: None,
        on_cancel_task=lambda _t: None,
        on_delete_task=lambda _t: None,
        on_open_worker=lambda _t: None,
        transcript_loader=lambda _t: transcript,
        daemon_loader=lambda _t: daemon,
    )
    detail.layout(Rect(x0, 0, width, canvas_h))
    for tab in ("overview", "log"):
        detail._tab = tab
        for confirm in (False, True):
            detail._confirm_delete = confirm
            c = _fresh_canvas()
            detail.render(c)
            _assert_no_bleed(c)

    # 2. BotTasksWidget (empty state, populated tasks, confirm-delete footer, channels strip).
    coordinator, _stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel")
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    widget = panel.build(_context(repo, bot.bot_id))
    assert isinstance(widget, BotTasksWidget)
    widget._loading = False
    widget._bot = bot
    widget.layout(Rect(x0, 0, width, canvas_h))

    # Empty state
    c_empty = _fresh_canvas()
    widget.render(c_empty)
    _assert_no_bleed(c_empty)

    # Populated task with multiline title + confirm delete
    t1 = coordinator.tasks.create_task(
        bot.bot_id, "Alpha\nBeta", "Prompt body", task_id="t-1", model="M", effort="high"
    )
    coordinator.tasks.update_task(bot.bot_id, t1.task_id, note="A note")
    widget._tasks = coordinator.list_tasks(bot.bot_id)
    widget._selected_id = t1.task_id
    for pending_del in (None, t1.task_id):
        widget._pending_delete_id = pending_del
        c_pop = _fresh_canvas()
        widget.render(c_pop)
        _assert_no_bleed(c_pop)
    panel.on_unmount(widget)
