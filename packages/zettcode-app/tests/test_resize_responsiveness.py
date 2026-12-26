"""Resizing the sidebars must stay responsive without losing the final wrap or the saved widths.

Resizing with `[`/`]` or dragging a divider changes the transcript width every step, and a full
rewrap of a long conversation costs far more than a frame. While a live runner is painting, the
view wraps the visible viewport at the new width immediately (resolving only the entries on screen
plus a small buffer) and finishes offscreen entries in tiny background slices; headless renders and
leaving painting resolve eagerly. The preferences write is coalesced and flushed on drag end, focus
loss and shutdown.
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
from zettcode.presenters.presenters import DEFAULT_PRESENTERS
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


def _seeded_app(tmp_path, *, turns: int = 40):
    """Build an app with a sidebar and a transcript large enough to exercise lazy offscreen reflow."""
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(140, 40)
    app._toggle_sidebar()
    for index in range(turns):
        if index % 2:
            app.transcript.notice(f"note {index}: " + "info " * 12)
        else:
            app.transcript.begin_turn(f"question {index}")
            app.transcript.append_answer(f"answer {index}: " + "word " * 30)
    app.transcript.notice("MARKERZZ " + "tail " * 12)
    drive = Harness(app=app.app)
    drive.render()
    return app, drive


def _spy_presenter_calls(monkeypatch) -> list[int]:
    """Count presenter ``lines`` calls so tests verify offscreen entries stay deferred."""
    calls: list[int] = []
    for presenter in DEFAULT_PRESENTERS.presenters:
        owner = type(presenter)

        def spy(self, entry, width, theme, frame, _real=owner.lines):
            calls.append(entry.id)
            return _real(self, entry, width, theme, frame)

        monkeypatch.setattr(owner, "lines", spy)
    return calls


def _saved_widths(app) -> tuple[int, int]:
    loaded = WorkbenchState(app.client.workspace, now=1.0)
    load_workbench_prefs(loaded, app._workspaces_file)
    return loaded.sidebar_width, loaded.right_panel_width


def _install_right_panel(app) -> None:
    app.agent.runtime.plugins = replace(app.agent.runtime.plugins, right_panels=(_Panel(),))
    app._sync_right_panel(reset_override=True)


async def test_rapid_sidebar_steps_rewrap_viewport_immediately_and_defer_offscreen_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(transcript_module, "REFLOW_SLICE_DELAY", 0.002)
    app, drive = _seeded_app(tmp_path, turns=60)
    total_entries = len(app.transcript.entries)
    assert total_entries > TranscriptSource._LAZY_THRESHOLD
    app.app.begin_painting()
    calls = _spy_presenter_calls(monkeypatch)

    sidebar_widths: list[int] = []
    viewport_widths: list[int] = []
    for _ in range(4):
        calls.clear()
        app._workbench_adjust_sidebar(2)
        frame = drive.render()  # one painted frame per keypress, as the runner does
        sidebar_widths.append(app._sidebar.rect.width)
        viewport_widths.append(app.view.rect.width)
        # Every step paints immediately at the new width without eagerly rewrapping offscreen history.
        assert app.view.line_width == app.view.rect.width == app.view.transcript_source._width
        assert app.view.transcript_source.has_unresolved
        assert len(calls) < total_entries // 2
        assert "MARKERZZ" in frame.text

    assert len(set(sidebar_widths)) == 4 and sidebar_widths == sorted(sidebar_widths)
    assert len(set(viewport_widths)) == 4 and viewport_widths == sorted(viewport_widths, reverse=True)
    final_width = viewport_widths[-1]

    # Background slices finish resolving offscreen blocks cleanly.
    await _wait_until(lambda: not app.view.transcript_source.has_unresolved)
    assert app.view._reflow_timer is None
    frame = drive.render()
    assert "MARKERZZ" in frame.text
    fresh = TranscriptSource(app.transcript, theme=app.app.theme)
    assert app.view.transcript_source.count(final_width) == fresh.count(final_width)


async def test_scrolled_up_resize_preserves_reading_anchor_through_background_reflow(tmp_path, monkeypatch):
    monkeypatch.setattr(transcript_module, "REFLOW_SLICE_DELAY", 0.002)
    app, drive = _seeded_app(tmp_path, turns=60)
    app.app.begin_painting()

    mid_line = app.view.line_count() // 2
    app.view.scroll_to(mid_line)
    drive.render()
    assert not app.view.follow_tail
    anchor_before = app.view.transcript_source.entry_at(app.view.top, app.view.line_width)
    assert anchor_before is not None

    app._workbench_adjust_sidebar(4)
    drive.render()
    assert app.view.transcript_source.has_unresolved
    assert app.view.transcript_source.entry_at(app.view.top, app.view.line_width) is anchor_before

    await _wait_until(lambda: not app.view.transcript_source.has_unresolved)
    drive.render()
    assert app.view.transcript_source.entry_at(app.view.top, app.view.line_width) is anchor_before


def test_headless_resize_rewraps_immediately_and_completely(tmp_path):
    app, drive = _seeded_app(tmp_path, turns=60)
    settled = app.view.line_width

    app._workbench_adjust_sidebar(2)
    drive.render()
    new_width = app.view.rect.width
    assert new_width < settled
    assert app.view.line_width == new_width == app.view.transcript_source._width
    assert not app.view.transcript_source.has_unresolved
    assert app.view._reflow_timer is None


async def test_height_only_resizes_never_invalidate_or_schedule_reflow(tmp_path, monkeypatch):
    app, drive = _seeded_app(tmp_path, turns=60)
    app.app.begin_painting()
    drive.render()
    first_width = app.view.rect.width
    calls = _spy_presenter_calls(monkeypatch)

    drive.resize(140, 44)
    drive.render()
    assert app.view.line_width == first_width
    assert not app.view.transcript_source.has_unresolved
    assert app.view._reflow_timer is None
    assert calls == []

    # Height-only resize while a background reflow is pending keeps the timer and triggers no extra work.
    monkeypatch.setattr(transcript_module, "REFLOW_SLICE_DELAY", 0.5)
    app._workbench_adjust_sidebar(2)
    drive.render()
    assert app.view.transcript_source.has_unresolved
    pending_timer = app.view._reflow_timer
    assert pending_timer is not None
    unresolved_before = app.view.transcript_source._unresolved_count
    drive.resize(140, 42)
    drive.render()
    assert app.view._reflow_timer is pending_timer
    assert app.view.transcript_source._unresolved_count == unresolved_before
    app.app.close()


async def test_leaving_painting_mode_resolves_offscreen_entries_immediately(tmp_path, monkeypatch):
    monkeypatch.setattr(transcript_module, "REFLOW_SLICE_DELAY", 0.5)
    app, drive = _seeded_app(tmp_path, turns=60)
    app.app.begin_painting()

    app._workbench_adjust_sidebar(2)
    drive.render()
    assert app.view.transcript_source.has_unresolved
    assert app.view._reflow_timer is not None

    app.app.end_painting()
    drive.render()
    assert not app.view.transcript_source.has_unresolved
    assert app.view._reflow_timer is None


async def test_unmount_cancels_the_pending_background_reflow(tmp_path, monkeypatch):
    monkeypatch.setattr(transcript_module, "REFLOW_SLICE_DELAY", 0.5)
    app, drive = _seeded_app(tmp_path, turns=60)
    app.app.begin_painting()

    app._workbench_adjust_sidebar(2)
    drive.render()
    assert app.view._reflow_timer is not None

    app.app.close()
    assert app.view._reflow_timer is None


async def test_interaction_and_streaming_while_offscreen_reflow_is_pending_stay_consistent(tmp_path, monkeypatch):
    monkeypatch.setattr(transcript_module, "REFLOW_SLICE_DELAY", 0.002)
    app, drive = _seeded_app(tmp_path, turns=60)
    app.app.begin_painting()

    app._workbench_adjust_sidebar(2)
    drive.render()
    assert app.view.transcript_source.has_unresolved

    # Scrolling, hit testing and selection all work seamlessly while offscreen blocks refine.
    app.view.scroll_to(0)
    drive.render()
    rect = app.view.rect
    drive.mouse_down(rect.x + 2, rect.y + 1)
    drive.mouse_up(rect.x + 2, rect.y + 1)
    assert isinstance(app.view.selected_text(), str)
    app.view.scroll_end()
    drive.render()

    # A streamed answer arriving while offscreen blocks are still unresolved is visible immediately.
    app.transcript.begin_turn("question during resize")
    app.transcript.append_answer("STREAMED-DURING-RESIZE " + "word " * 20)
    frame = drive.render()
    assert "STREAMED-DURING-RESIZE" in frame.text

    await _wait_until(lambda: not app.view.transcript_source.has_unresolved)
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
    monkeypatch.setattr(transcript_module, "REFLOW_SLICE_DELAY", 0.002)
    saves: list[tuple[int, int]] = []
    real_save = workbench_module.save_workbench_prefs

    def spy(workbench, path):
        saves.append((workbench.sidebar_width, workbench.right_panel_width))
        return real_save(workbench, path)

    monkeypatch.setattr(workbench_module, "save_workbench_prefs", spy)

    app, drive = _seeded_app(tmp_path, turns=60)
    app.app.resize(180, 40)
    _install_right_panel(app)
    assert app._right_panel_container is not None
    drive.render()

    app.app.begin_painting()
    initial = app._right_panel_width
    for _ in range(3):
        app._workbench_adjust_right_panel(2)
        drive.render()
        assert app.view.line_width == app.view.rect.width
        assert app.view.transcript_source.has_unresolved
    assert app._right_panel_width == initial + 6
    assert saves == []

    # Losing window focus flushes the pending write at once.
    app.app.dispatch(FocusEvent(focused=False))
    assert saves == [(app._ensure_workbench().sidebar_width, initial + 6)]
    assert _saved_widths(app)[1] == initial + 6

    await _wait_until(lambda: not app.view.transcript_source.has_unresolved)
    drive.render()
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


def test_selection_is_cleared_on_width_change_and_preserved_on_height_only_resize(tmp_path):
    app, drive = _seeded_app(tmp_path, turns=40)
    app.app.begin_painting()
    drive.render()

    rect = app.view.rect
    drive.mouse_down(rect.x + 2, rect.y + 1)
    drive.mouse_move(rect.x + 12, rect.y + 3)
    drive.mouse_up(rect.x + 12, rect.y + 3)
    selected_before = app.view.selected_text()
    assert selected_before

    # Height-only resize keeps the same width and preserves the selection.
    app.app.resize(140, 34)
    drive.render()
    assert app.view.selected_text() == selected_before

    # Changing width invalidates wrapped row indices and clears the stale selection.
    app._workbench_adjust_sidebar(2)
    drive.render()
    assert app.view.selected_text() == ""
