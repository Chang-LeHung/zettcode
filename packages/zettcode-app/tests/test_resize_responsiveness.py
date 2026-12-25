"""Resizing the sidebars must stay responsive without losing the final wrap or the saved widths.

Resizing with `[`/`]` or dragging a divider changes the transcript width every step, and a full
rewrap of a long conversation costs far more than a frame. While a live runner is painting, the
view keeps serving its settled width and rebuilds once after the steps stop; headless renders stay
immediate. The preferences write is coalesced the same way and flushed on drag end, focus loss and
shutdown.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

from test_zettcode_app import build_app

from zettcode.app.agent import workbench as workbench_module
from zettcode.app.agent.workbench import WorkbenchState, load_workbench_prefs
from zettcode.app.ui import workbench_mixin
from zettcode.app.ui.widgets import transcript as transcript_module
from zettcode.app.ui.widgets.transcript import TranscriptSource
from zettcode.plugin_api.right_panel import RightPanelContext, RightPanelProvider
from zettcode.session_mode import MODE_GENERAL
from zettcode.tui import FocusEvent, Text
from zettcode.tui.testing import Harness


class _Panel(RightPanelProvider):
    """Minimal enabled right panel so the right sidebar resolves a width."""

    name = "test-panel"
    title = "Test Panel"
    modes = (MODE_GENERAL,)
    auto_open = True
    priority = 50

    def build(self, context: RightPanelContext) -> Text:
        del context
        return Text("panel body")


async def _wait_until(predicate, *, timeout: float = 2.0) -> None:
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.002)

    await asyncio.wait_for(poll(), timeout)


def _seeded_app(tmp_path):
    """Build an app with a sidebar and a transcript whose rows visibly rewrap at another width."""
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(140, 40)
    app._toggle_sidebar()
    for index in range(20):
        if index % 2:
            app.transcript.notice(f"note {index}: " + "info " * 12)
        else:
            app.transcript.begin_turn(f"question {index}")
            app.transcript.append_answer(f"answer {index}: " + "word " * 30)
    app.transcript.notice("MARKERZZ " + "tail " * 12)
    drive = Harness(app=app.app)
    drive.render()
    return app, drive


def _track_rewraps(monkeypatch) -> list[tuple[int, int]]:
    """Record every width change that makes ``TranscriptSource`` rebuild its layout."""
    rewraps: list[tuple[int, int]] = []
    original = TranscriptSource._sync

    def spy(self, width: int) -> None:
        before = self._width
        original(self, width)
        if self._width != before:
            rewraps.append((before, width))

    monkeypatch.setattr(TranscriptSource, "_sync", spy)
    return rewraps


def _saved_widths(app) -> tuple[int, int]:
    loaded = WorkbenchState(app.client.workspace, now=1.0)
    load_workbench_prefs(loaded, app._workspaces_file)
    return loaded.sidebar_width, loaded.right_panel_width


def _install_right_panel(app) -> None:
    app.agent.runtime.plugins = replace(app.agent.runtime.plugins, right_panels=(_Panel(),))
    app._sync_right_panel(reset_override=True)


async def test_rapid_sidebar_steps_paint_immediately_and_rewrap_once_at_the_final_width(tmp_path, monkeypatch):
    monkeypatch.setattr(transcript_module, "RESIZE_SETTLE_SECONDS", 0.01)
    app, drive = _seeded_app(tmp_path)
    settled = app.view.line_width
    rewraps = _track_rewraps(monkeypatch)
    app.app.begin_painting()

    sidebar_widths: list[int] = []
    viewport_widths: list[int] = []
    for _ in range(4):
        app._workbench_adjust_sidebar(2)
        drive.render()  # one painted frame per keypress, as the runner does
        sidebar_widths.append(app._sidebar.rect.width)
        viewport_widths.append(app.view.rect.width)
        # The sidebar and main pane move right away; the transcript keeps its settled layout.
        assert app.view.line_width == settled

    assert len(set(sidebar_widths)) == 4 and sidebar_widths == sorted(sidebar_widths)
    assert len(set(viewport_widths)) == 4 and viewport_widths == sorted(viewport_widths, reverse=True)
    final_width = viewport_widths[-1]
    assert final_width < settled
    assert rewraps == []

    await _wait_until(lambda: app.view._pending_width is None)
    frame = drive.render()
    assert rewraps == [(settled, final_width)]
    assert app.view.line_width == app.view.rect.width == app.view.transcript_source._width == final_width
    assert app.view._resize_timer is None
    assert "MARKERZZ" in frame.text
    # The settled layout is stable for later frames.
    drive.render()
    assert rewraps == [(settled, final_width)]


async def test_moving_the_divider_back_to_the_settled_width_cancels_the_pending_rewrap(tmp_path, monkeypatch):
    monkeypatch.setattr(transcript_module, "RESIZE_SETTLE_SECONDS", 0.01)
    app, drive = _seeded_app(tmp_path)
    settled = app.view.line_width
    rewraps = _track_rewraps(monkeypatch)
    app.app.begin_painting()

    app._workbench_adjust_sidebar(2)
    drive.render()
    assert app.view._pending_width is not None and app.view._resize_timer is not None

    app._workbench_adjust_sidebar(-2)
    drive.render()
    assert app.view.rect.width == settled
    assert app.view._pending_width is None and app.view._resize_timer is None
    await asyncio.sleep(0.03)
    drive.render()
    assert rewraps == []


def test_headless_resize_rewraps_immediately(tmp_path, monkeypatch):
    app, drive = _seeded_app(tmp_path)
    settled = app.view.line_width
    rewraps = _track_rewraps(monkeypatch)

    app._workbench_adjust_sidebar(2)
    drive.render()
    new_width = app.view.rect.width
    assert new_width < settled
    assert rewraps == [(settled, new_width)]
    assert app.view.line_width == new_width
    assert app.view._pending_width is None and app.view._resize_timer is None


async def test_first_layout_and_height_only_resizes_settle_immediately(tmp_path, monkeypatch):
    monkeypatch.setattr(transcript_module, "RESIZE_SETTLE_SECONDS", 0.01)
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.begin_painting()
    drive = Harness(app=app.app)
    rewraps = _track_rewraps(monkeypatch)

    drive.render()  # the first layout has no settled width to keep, so it settles at once
    first_width = app.view.rect.width
    assert app.view.line_width == first_width
    assert app.view._pending_width is None and app.view._resize_timer is None
    assert rewraps == [(0, first_width)]

    # A height-only terminal resize keeps the width and never schedules a rewrap.
    drive.resize(120, 34)
    drive.render()
    assert app.view._pending_width is None and app.view._resize_timer is None
    assert app.view.line_width == first_width
    assert rewraps == [(0, first_width)]


async def test_leaving_painting_mode_settles_the_deferred_width_immediately(tmp_path, monkeypatch):
    monkeypatch.setattr(transcript_module, "RESIZE_SETTLE_SECONDS", 0.01)
    app, drive = _seeded_app(tmp_path)
    settled = app.view.line_width
    rewraps = _track_rewraps(monkeypatch)
    app.app.begin_painting()

    app._workbench_adjust_sidebar(2)
    drive.render()
    final_width = app.view.rect.width
    assert app.view._pending_width is not None
    assert rewraps == []

    app.app.end_painting()
    drive.render()
    assert rewraps == [(settled, final_width)]
    assert app.view.line_width == final_width
    assert app.view._pending_width is None and app.view._resize_timer is None

    await asyncio.sleep(0.03)
    drive.render()
    assert rewraps == [(settled, final_width)]


async def test_unmount_cancels_the_pending_rewrap(tmp_path, monkeypatch):
    monkeypatch.setattr(transcript_module, "RESIZE_SETTLE_SECONDS", 0.01)
    app, drive = _seeded_app(tmp_path)
    rewraps = _track_rewraps(monkeypatch)
    app.app.begin_painting()

    app._workbench_adjust_sidebar(2)
    drive.render()
    assert app.view._pending_width is not None and app.view._resize_timer is not None

    app.app.close()
    assert app.view._pending_width is None
    assert app.view._resize_timer is None
    await asyncio.sleep(0.03)
    assert rewraps == []


async def test_interaction_and_streaming_while_a_resize_is_pending_stay_consistent(tmp_path, monkeypatch):
    monkeypatch.setattr(transcript_module, "RESIZE_SETTLE_SECONDS", 0.01)
    app, drive = _seeded_app(tmp_path)
    settled = app.view.line_width
    app.app.begin_painting()

    app._workbench_adjust_sidebar(2)
    drive.render()
    assert app.view._pending_width is not None and app.view.line_width == settled

    # Scrolling, hit testing and selection all read the settled layout while the viewport is transient.
    app.view.scroll_to(0)
    drive.render()
    rect = app.view.rect
    drive.mouse_down(rect.x + 2, rect.y + 1)
    drive.mouse_up(rect.x + 2, rect.y + 1)
    assert isinstance(app.view.selected_text(), str)
    app.view.scroll_end()
    drive.render()

    # A streamed answer arriving during the pending resize is kept and wrapped on settle.
    app.transcript.begin_turn("question during resize")
    app.transcript.append_answer("STREAMED-DURING-RESIZE " + "word " * 20)
    drive.render()
    assert app.view.line_width == settled

    await _wait_until(lambda: app.view._pending_width is None)
    frame = drive.render()
    final_width = app.view.rect.width
    assert app.view.line_width == final_width == app.view.transcript_source._width
    assert "STREAMED-DURING-RESIZE" in frame.text


async def test_sidebar_resize_preferences_are_coalesced_and_flushed(tmp_path, monkeypatch):
    monkeypatch.setattr(workbench_mixin, "RESIZE_SAVE_SECONDS", 0.01)
    saves: list[tuple[int, int]] = []
    real_save = workbench_module.save_workbench_prefs

    def spy(workbench, path):
        saves.append((workbench.sidebar_width, workbench.right_panel_width))
        return real_save(workbench, path)

    monkeypatch.setattr(workbench_module, "save_workbench_prefs", spy)

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(180, 40)
    app._toggle_sidebar()
    workbench = app._ensure_workbench()
    start = workbench.sidebar_width

    for _ in range(4):
        app._workbench_adjust_sidebar(2)
    assert workbench.sidebar_width == start + 8
    assert saves == []

    await _wait_until(lambda: not app._resize_save_pending)
    assert saves == [(start + 8, workbench.right_panel_width)]
    assert _saved_widths(app)[0] == start + 8

    # Drag end (`on_drag_end=_save_workbench`) flushes at once and cancels the pending timer.
    for _ in range(3):
        app._workbench_adjust_sidebar(2)
    assert len(saves) == 1
    app._save_workbench()
    assert len(saves) == 2 and saves[-1][0] == start + 14
    await asyncio.sleep(0.03)
    assert len(saves) == 2
    assert _saved_widths(app)[0] == start + 14


async def test_right_panel_resize_is_coalesced_and_flushes_on_blur_and_shutdown(tmp_path, monkeypatch):
    monkeypatch.setattr(workbench_mixin, "RESIZE_SAVE_SECONDS", 0.01)
    monkeypatch.setattr(transcript_module, "RESIZE_SETTLE_SECONDS", 0.01)
    saves: list[tuple[int, int]] = []
    real_save = workbench_module.save_workbench_prefs

    def spy(workbench, path):
        saves.append((workbench.sidebar_width, workbench.right_panel_width))
        return real_save(workbench, path)

    monkeypatch.setattr(workbench_module, "save_workbench_prefs", spy)

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(180, 40)
    app._toggle_sidebar()
    _install_right_panel(app)
    assert app._right_panel_container is not None
    drive = Harness(app=app.app)
    drive.render()

    settled = app.view.line_width
    rewraps = _track_rewraps(monkeypatch)
    app.app.begin_painting()
    initial = app._right_panel_width
    for _ in range(3):
        app._workbench_adjust_right_panel(2)
        drive.render()
        assert app.view.line_width == settled
    assert app._right_panel_width == initial + 6
    assert rewraps == []
    assert saves == []

    # Losing window focus flushes the pending write at once.
    app.app.dispatch(FocusEvent(focused=False))
    assert saves == [(app._ensure_workbench().sidebar_width, initial + 6)]
    assert _saved_widths(app)[1] == initial + 6

    await _wait_until(lambda: app.view._pending_width is None)
    drive.render()
    assert rewraps == [(settled, app.view.rect.width)]
    assert app.view.line_width == app.view.rect.width == app.view.transcript_source._width

    # Workbench shutdown flushes the last widths even when the save timer has not fired.
    for _ in range(2):
        app._workbench_adjust_right_panel(2)
    assert app._right_panel_width == initial + 10
    assert len(saves) == 1
    sidebar_width = app._ensure_workbench().sidebar_width
    await app._stop_workbench()
    assert saves[-1] == (sidebar_width, initial + 10)
    assert _saved_widths(app)[1] == initial + 10
    count = len(saves)
    await asyncio.sleep(0.03)
    assert len(saves) == count


async def test_a_dual_split_does_not_drop_the_last_valid_pending_save(tmp_path, monkeypatch):
    monkeypatch.setattr(workbench_mixin, "RESIZE_SAVE_SECONDS", 0.01)
    saves: list[tuple[int, int]] = []
    real_save = workbench_module.save_workbench_prefs

    def spy(workbench, path):
        saves.append((workbench.sidebar_width, workbench.right_panel_width))
        return real_save(workbench, path)

    monkeypatch.setattr(workbench_module, "save_workbench_prefs", spy)

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 40)
    app._toggle_sidebar()
    _install_right_panel(app)
    workbench = app._ensure_workbench()
    workbench.sidebar_width = 37
    workbench.right_panel_width = 34
    assert app._resolved_sidebar_widths() == (37, 34)

    # The first step fits and schedules a debounced save of the last valid width (39).
    app._workbench_adjust_sidebar(2)
    assert app._dual_split_widths is None and app._resize_save_pending
    assert workbench.sidebar_width == 39 and saves == []

    # The second step exceeds the available width and enters a transient dual split, which stores no
    # preference of its own; the pending save of the last valid width must still reach the file.
    app._workbench_adjust_sidebar(2)
    assert app._dual_split_widths is not None
    assert workbench.sidebar_width == 39 and workbench.right_panel_width == 34
    await _wait_until(lambda: not app._resize_save_pending)
    assert saves == [(39, 34)]
    assert _saved_widths(app) == (39, 34)
    await asyncio.sleep(0.03)
    assert saves == [(39, 34)]
