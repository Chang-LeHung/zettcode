"""Focused multi-width layout regression tests for BOTS rows in WorkspaceSidebar and RightSidebarContainer."""

from __future__ import annotations

from pathlib import Path

import pytest

from zettcode.app.agent.workbench import BotEntry, TuiSessionState, WorkbenchState
from zettcode.app.ui.widgets.right_sidebar import RightPanelModalHost, RightSidebarContainer
from zettcode.app.ui.widgets.workspace_sidebar import WorkspaceSidebar
from zettcode.session_mode import MODE_BOT
from zettcode.tui import NERD_ICONS, Text
from zettcode.tui.render import display_width
from zettcode.tui.testing import Harness


@pytest.mark.parametrize("width", [56, 42, 32, 28, 20, 18])
def test_workspace_sidebar_bots_rows_adapt_across_widths(tmp_path: Path, width: int):
    repo = (tmp_path / "my-very-long-monorepo-workspace-name").resolve()
    repo.mkdir()
    wb = WorkbenchState(repo, now=100.0)
    bot_sess = TuiSessionState(
        "native:bot-1",
        repo,
        session_id="bot-1",
        mode=MODE_BOT,
        bot_id="rel-orch",
        title="Release Orchestrator",
        status="idle",
        last_activity_at=100.0,
    )
    wb.add_session(bot_sess)
    wb.upsert_bot(
        BotEntry(
            bot_id="rel-orch",
            name="Release & Platform Orchestrator 自动化",
            workspace=repo,
            role="orchestrator",
            session_key=bot_sess.key,
            running_tasks=3,
            pending_tasks=1,
            pinned=True,
        )
    )
    wb.upsert_bot(
        BotEntry(
            bot_id="rev-bot",
            name="Security Code Reviewer",
            workspace=repo,
            role="reviewer",
        )
    )
    wb.activate_session(bot_sess.key)

    sidebar = WorkspaceSidebar(
        wb,
        on_activate=lambda _k: None,
        on_new_session=lambda _ws: None,
        on_toggle_collapse=lambda _ws: None,
        on_toggle_show_all=lambda _ws: None,
        on_toggle_pin_workspace=lambda _ws: None,
        on_toggle_pin_session=lambda _k: None,
        on_close_session=lambda _k: None,
        on_add_workspace=lambda: None,
        on_leave=lambda: None,
        on_new_bot=lambda: None,
        on_edit_bot=lambda _b: None,
        on_delete_bot=lambda _b: None,
    )
    harness = Harness(sidebar, width=width, height=16)
    harness.focus(sidebar)
    frame = harness.text()
    lines = frame.splitlines()
    assert len(lines) == 16
    assert all(display_width(line) <= width for line in lines)
    assert "BOTS" in frame
    # High-priority running badge stays visible down to MIN_SIDEBAR_WIDTH (18); pending also fits at >= 20.
    assert f"3{NERD_ICONS.task_running}" in frame
    if width >= 20:
        assert f"1{NERD_ICONS.task_pending}" in frame

    # At width >= 42, a medium bot name with a very long workspace name keeps the FULL bot name
    # and displays a truncated workspace badge on the right instead of leaving dead empty columns.
    if width >= 42:
        rev_line = next(line for line in lines if "Security Code Reviewer" in line)
        assert NERD_ICONS.folder in rev_line
        assert "my-very" in rev_line


@pytest.mark.parametrize("width", [64, 34, 22, 12])
def test_right_sidebar_container_and_modal_host_use_full_rect(width: int):
    body = Text("Task body content across full width")
    container = RightSidebarContainer(
        "Release Orchestrator 自动化 · Tasks",
        body,
        on_close=lambda: None,
        on_leave=lambda: None,
    )
    h = Harness(container, width=width, height=12)
    lines = h.render().lines
    assert len(lines) == 12
    assert all(display_width(line) <= width for line in lines)
    assert body.rect.width == width
    assert body.rect.height == 11

    modal_body = Text("Modal content")
    modal = RightPanelModalHost(modal_body, on_close=lambda: None)
    mh = Harness(modal, width=width, height=12)
    mh.render()
    assert modal_body.rect.width == width
    assert modal_body.rect.height == 12
