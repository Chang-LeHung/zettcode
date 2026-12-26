"""Render-cost tests: caching has to be observable, not just claimed."""

from __future__ import annotations

from pathlib import Path
from time import perf_counter

from zettcode.app import Transcript, TranscriptSource
from zettcode.plugin_api.entries import WaitEntry
from zettcode.presenters.presenters import DEFAULT_PRESENTERS
from zettcode.presenters.pulse import ANIMATION_SECONDS
from zettcode.tui import DARK, LIGHT, Canvas, KeyEvent, TextEvent
from zettcode.tui.testing import Harness
from zettcode.tui.widgets import markdown as markdown_module


def spy_on_entries(monkeypatch) -> list[int]:
    """Record which transcript entries get rendered.

    A render is a presenter's ``lines`` call: that is the work the look-keyed cache
    exists to avoid, so counting it is counting what the cache saved.
    """
    calls: list[int] = []
    for presenter in DEFAULT_PRESENTERS.presenters:
        owner = type(presenter)

        def spy(self, entry, width, theme, frame, _real=owner.lines):
            calls.append(entry.id)
            return _real(self, entry, width, theme, frame)

        monkeypatch.setattr(owner, "lines", spy)
    return calls


def test_only_new_entries_are_rendered_when_the_transcript_grows(monkeypatch):
    calls = spy_on_entries(monkeypatch)
    transcript = Transcript(clock=lambda: 0.0)
    transcript.begin_turn("one")
    transcript.notice("two")
    transcript.begin_turn("three")
    source = TranscriptSource(transcript, theme=DARK)

    source.count(40)
    assert calls == [entry.id for entry in transcript.entries]

    calls.clear()
    transcript.notice("four")
    source.count(40)

    # The notice lands above the pinned wait row, which shifts down one index.
    # Only the notice is rendered: the view asks for the row again, and its
    # unchanged block comes back from the cache.
    assert transcript.entries[-1].kind == "wait"
    assert calls == [transcript.entries[-2].id]

    calls.clear()
    source.count(40)
    source.line(0, 40)
    assert calls == []


def test_streaming_an_answer_never_re_renders_completed_entries(monkeypatch):
    calls = spy_on_entries(monkeypatch)
    transcript = Transcript(clock=lambda: 0.0)
    transcript.begin_turn("prompt")
    transcript.notice("note")
    source = TranscriptSource(transcript, theme=DARK)
    source.count(40)
    calls.clear()

    for index in range(40):
        transcript.append_answer(f"word{index} ")
        source.count(40)

    assert calls == []
    # The rows carry the composer's left margin, so stripping each line before
    # joining makes the check independent of where the text wrapped.
    rendered = "".join(source.line(index, 40).text.strip() for index in range(source.count(40)))
    assert "word39" in rendered


def test_streaming_markdown_only_reparses_the_open_block(monkeypatch):
    parsed: list[str] = []
    real = markdown_module._parse_markdown_blocks

    def spy(text, theme=DARK):
        parsed.append(text)
        return real(text, theme)

    monkeypatch.setattr(markdown_module, "_parse_markdown_blocks", spy)
    document = markdown_module.Markdown()
    document.append("first block\n\n")
    for index in range(20):
        document.append(f"open tail {index}\n")
        document.lines(40)

    closed = [text for text in parsed if "first block" in text]

    assert len(closed) == 1


def test_first_paint_of_a_large_transcript_stays_bounded():
    # Above the default display cap on purpose: this measures the cost of many
    # entries, and the cap would trim most of them away.
    transcript = Transcript(clock=lambda: 0.0, max_entries=4000)
    for index in range(2000):
        transcript.notice(f"line {index}")
    source = TranscriptSource(transcript, theme=DARK)

    start = perf_counter()
    total = source.count(80)
    for index in range(40):
        source.line(index, 80)
    first = perf_counter() - start

    assert total >= 4000
    assert first < 2.0


def test_painting_an_unchanged_frame_is_nearly_free():
    transcript = Transcript(clock=lambda: 0.0, max_entries=4000)
    for index in range(2000):
        transcript.notice(f"line {index}")
    source = TranscriptSource(transcript, theme=DARK)
    source.count(80)

    start = perf_counter()
    for _ in range(20):
        source.count(80)
        source.line(0, 80)
    elapsed = perf_counter() - start

    assert elapsed < 0.2


def test_ticks_within_one_animation_step_do_not_invalidate_the_transcript(monkeypatch):
    """A busy shell repaints far faster than the animation advances.

    Every version bump makes the view measure every entry again, so a frame
    that lands inside the step it already sits on must leave the version and
    the render cache untouched; otherwise the cost grows with the transcript.
    """
    calls = spy_on_entries(monkeypatch)
    now = [0.0]
    transcript = Transcript(clock=lambda: now[0])
    transcript.begin_turn("prompt")
    source = TranscriptSource(transcript, theme=DARK)
    source.count(40)

    calls.clear()
    version = transcript.version
    # Fifty ticks that together stay inside the step the transcript already sits on.
    for _ in range(50):
        now[0] += ANIMATION_SECONDS / 100
        transcript.advance_frame()
        source.count(40)

    assert transcript.version == version
    assert calls == []


def test_crossing_an_animation_step_repaints_only_the_running_row(monkeypatch):
    """One step forward updates the timer and re-renders just the live row."""
    calls = spy_on_entries(monkeypatch)
    now = [0.0]
    transcript = Transcript(clock=lambda: now[0])
    transcript.begin_turn("prompt")
    running = transcript.entries[-1]
    assert isinstance(running, WaitEntry)
    source = TranscriptSource(transcript, theme=DARK)
    source.count(40)

    calls.clear()
    now[0] = 2.5 * ANIMATION_SECONDS
    transcript.advance_frame()
    source.count(40)

    assert transcript.frame == 2
    assert running.duration == now[0]
    assert calls == [running.id]


def test_an_animation_step_without_a_running_row_leaves_the_version_alone():
    """A finished transcript has nothing to repaint, so a tick must not dirty it."""
    now = [0.0]
    transcript = Transcript(clock=lambda: now[0])
    transcript.begin_turn("prompt")
    transcript.append_answer("done")
    transcript.settle_wait("Processed for 0s \u00b7 09:41")
    version = transcript.version

    now[0] = 10.5 * ANIMATION_SECONDS
    transcript.advance_frame()

    assert transcript.frame == 10
    assert transcript.version == version


def test_a_trim_rebuilds_the_view_aligned_with_the_remaining_entries():
    """Dropping the oldest entries must not leave the block index off by the trim."""
    transcript = Transcript(clock=lambda: 0.0, max_entries=32)
    source = TranscriptSource(transcript, theme=DARK)

    for index in range(100):
        transcript.notice(f"line {index}")
        source.count(40)

    rendered = "\n".join(source.line(index, 40).text for index in range(source.count(40)))
    assert "line 0" not in rendered
    assert "line 99" in rendered
    assert source.entry_at(0, 40) is transcript.entries[0]


def _make_sidebar(workbench):
    from zettcode.app.ui.widgets.workspace_sidebar import WorkspaceSidebar

    return WorkspaceSidebar(
        workbench,
        on_activate=lambda _key: None,
        on_new_session=lambda _ws: None,
        on_toggle_collapse=lambda _ws: None,
        on_toggle_show_all=lambda _ws: None,
        on_toggle_pin_workspace=lambda _ws: None,
        on_toggle_pin_session=lambda _key: None,
        on_close_session=lambda _key: None,
        on_add_workspace=lambda: None,
        on_leave=lambda: None,
        on_collapse_history=lambda _ws: None,
        on_collapse_all=lambda: None,
        on_resize=lambda _delta: None,
    )


def _sidebar_fixture(tmp_path: Path, *, workspaces: int = 2, per_workspace: int = 3, working: bool = False):
    from zettcode.app.agent.workbench import TuiSessionState, WorkbenchState

    paths: list[Path] = []
    for index in range(workspaces):
        path = (tmp_path / f"workspace-{index}").resolve()
        path.mkdir()
        paths.append(path)
    workbench = WorkbenchState(paths[0], now=1_000.0, clock=lambda: 1_000.0)
    for index, path in enumerate(paths):
        workbench.ensure_workspace(path, added_at=900.0 - index)
        for slot in range(per_workspace):
            workbench.add_session(
                TuiSessionState(
                    f"s{index}-{slot}",
                    path,
                    title=f"Session {index}/{slot}",
                    status="working" if working and index == 0 and slot == 0 else "idle",
                    last_activity_at=990.0 - index * 10.0 - slot,
                )
            )
    sidebar = _make_sidebar(workbench)
    harness = Harness(sidebar, width=28, height=40)
    harness.render()
    return workbench, sidebar, harness, paths


def test_sidebar_render_reuses_its_row_model_until_a_mutation_moves_the_revision(tmp_path: Path, monkeypatch):
    from zettcode.app.agent.workbench import BotEntry, TuiSessionState

    wb, sidebar, _harness, paths = _sidebar_fixture(tmp_path)
    model_builds: list[int] = []
    row_builds: list[int] = []
    real_model = wb.sidebar_rows
    real_rows = sidebar._build_rows_from

    def build_model(**kwargs):
        model_builds.append(1)
        return real_model(**kwargs)

    def build_rows(model):
        row_builds.append(1)
        return real_rows(model)

    monkeypatch.setattr(wb, "sidebar_rows", build_model)
    monkeypatch.setattr(sidebar, "_build_rows_from", build_rows)

    def render() -> None:
        sidebar.render(Canvas(28, 40))

    for _ in range(4):
        render()
    # The fixture's first render built the model and rows; these frames reuse both.
    assert (len(model_builds), len(row_builds)) == (0, 0)

    # Scrolling the list and moving the highlight are view state: the cached rows stay.
    sidebar._follow_selection = False
    sidebar._scroll_top = 3
    sidebar._selected = ("workspace", paths[0], None)
    for _ in range(4):
        render()
    assert (len(model_builds), len(row_builds)) == (0, 0)
    sidebar._scroll_top = 0
    sidebar._follow_selection = True

    def expect_rebuild() -> None:
        before = (len(model_builds), len(row_builds))
        render()
        assert (len(model_builds), len(row_builds)) == (before[0] + 1, before[1] + 1)

    wb.sessions["s0-0"].title = "Renamed"
    expect_rebuild()
    assert any(row.session_key == "s0-0" for row in sidebar.build_rows() if row.kind == "session")
    wb.sessions["s0-1"].status = "waiting_approval"
    expect_rebuild()
    wb.sessions["s0-1"].unread = True
    expect_rebuild()
    wb.sessions["s0-1"].pinned = True
    expect_rebuild()
    wb.sessions["s0-1"].last_activity_at = 1_234.0
    expect_rebuild()
    wb.workspaces[paths[0]].collapsed = True
    expect_rebuild()
    wb.workspaces[paths[0]].collapsed = False
    expect_rebuild()
    wb.workspaces[paths[0]].pinned = True
    expect_rebuild()
    wb.ensure_workspace(paths[0], show_all_history=True)
    expect_rebuild()
    wb.expand_workspace_history(paths[0])
    expect_rebuild()
    wb.add_session(TuiSessionState("s-new", paths[1], title="Fresh", last_activity_at=1_000.0))
    expect_rebuild()
    assert "s-new" in {row.session_key for row in sidebar.build_rows() if row.kind == "session"}
    wb.remove_session("s-new", hide_only=True)
    expect_rebuild()
    assert "s-new" not in {row.session_key for row in sidebar.build_rows() if row.kind == "session"}
    wb.rekey_session("s0-0", "native:renamed", session_id="renamed")
    expect_rebuild()
    wb.upsert_bot(BotEntry(bot_id="b1", name="Bot One", workspace=paths[1]))
    expect_rebuild()
    assert any(row.kind == "bot" and row.session_key == "b1" for row in sidebar.build_rows())
    wb.remove_bot("b1")
    expect_rebuild()
    assert not any(row.kind == "bot" for row in sidebar.build_rows())
    wb.bots_section_collapsed = True
    expect_rebuild()
    wb.workspaces_section_collapsed = True
    expect_rebuild()
    wb.workspaces_section_collapsed = False
    expect_rebuild()
    wb.set_sort_anchor(paths[1])
    expect_rebuild()
    wb.clear_sort_anchor()
    expect_rebuild()
    wb.hidden_keys.add("s1-2")
    expect_rebuild()
    session_keys = {row.session_key for row in sidebar.build_rows() if row.kind == "session"}
    assert "native:renamed" in session_keys and "s1-2" not in session_keys


def test_sidebar_unhandled_keys_return_before_building_rows(tmp_path: Path, monkeypatch):
    _wb, sidebar, harness, _paths = _sidebar_fixture(tmp_path)
    harness.focus(sidebar)
    builds: list[int] = []
    real_build_rows = sidebar.build_rows

    def counting_build_rows():
        builds.append(1)
        return real_build_rows()

    monkeypatch.setattr(sidebar, "build_rows", counting_build_rows)
    selected_before = sidebar._selected
    for event in (
        KeyEvent(key="page_down"),
        KeyEvent(key="page_up"),
        KeyEvent(key="home"),
        KeyEvent(key="end"),
        TextEvent(text="ab"),
    ):
        assert harness.dispatch(event) is False
    assert builds == []
    assert sidebar._selected == selected_before

    # The keys the sidebar owns still act, and build the rows they need.
    assert harness.dispatch(KeyEvent(key="down")) is True
    assert len(builds) >= 1
    assert sidebar._selected != selected_before


def test_sidebar_spinner_only_ticks_when_a_painted_row_spins(tmp_path: Path, monkeypatch):
    wb, sidebar, _harness, paths = _sidebar_fixture(tmp_path, working=True)
    builds: list[int] = []
    real_model = wb.sidebar_rows

    def build_model(**kwargs):
        builds.append(1)
        return real_model(**kwargs)

    monkeypatch.setattr(wb, "sidebar_rows", build_model)
    sidebar._last_spinner_at = 0.0
    assert sidebar.advance_spinner() is True

    # The throttle is checked before the workbench is read: a mutation inside the interval still
    # returns without rebuilding the row model.
    wb.sessions["s0-0"].title = "Changed while spinning"
    builds.clear()
    assert sidebar.advance_spinner() is False
    assert builds == []

    # A working session whose workspace is collapsed is not painted: no spinner frame is asked for.
    wb.workspaces[paths[0]].collapsed = True
    sidebar._last_spinner_at = 0.0
    builds.clear()
    assert sidebar.advance_spinner() is False
    assert len(builds) == 1
    assert sidebar._rows_model().spinning is False

    # Expanded again, the spinner is painted and the tick advances the frame.
    wb.workspaces[paths[0]].collapsed = False
    sidebar._last_spinner_at = 0.0
    assert sidebar.advance_spinner() is True

    # An unmounted/hidden sidebar has an empty rect and never asks to paint.
    hidden = _make_sidebar(wb)
    hidden._last_spinner_at = 0.0
    builds.clear()
    assert hidden.advance_spinner() is False
    assert builds == []


def _transcript_fixture() -> Transcript:
    transcript = Transcript(clock=lambda: 0.0)
    for index in range(12):
        transcript.user_message(f"Question {index}: " + "word " * 6)
        transcript.append_answer(
            f"Answer {index}.\n\n- first point\n- second point with **bold** text\n\n" + "prose " * 12
        )
        transcript.notice(f"Notice {index}")
    return transcript


def _all_lines(source: TranscriptSource, width: int) -> list[str]:
    return [source.line(index, width).text for index in range(source.count(width))]


def test_toggling_transcript_width_reuses_the_previous_width_layout(monkeypatch):
    calls = spy_on_entries(monkeypatch)
    transcript = _transcript_fixture()
    source = TranscriptSource(transcript, theme=DARK)
    source.count(140)
    assert calls
    lines_140 = _all_lines(source, 140)

    calls.clear()
    source.count(108)
    assert calls, "the first layout at the new width is built"
    lines_108 = _all_lines(source, 108)

    calls.clear()
    assert _all_lines(source, 140) == lines_140
    assert calls == [], "toggling back restores the cached 140-column layout without re-rendering"
    calls.clear()
    assert _all_lines(source, 108) == lines_108
    assert calls == [], "toggling forward restores the cached 108-column layout without re-rendering"

    # A fresh source at either width agrees, so the cached layouts are not stale copies.
    assert lines_140 == _all_lines(TranscriptSource(transcript, theme=DARK), 140)
    assert lines_108 == _all_lines(TranscriptSource(transcript, theme=DARK), 108)


def test_transcript_edits_invalidate_every_cached_width(monkeypatch):
    calls = spy_on_entries(monkeypatch)
    transcript = _transcript_fixture()
    source = TranscriptSource(transcript, theme=DARK)
    source.count(140)
    source.count(108)
    calls.clear()

    transcript.notice("brand new notice")
    lines_108 = _all_lines(source, 108)
    assert any("brand new notice" in line for line in lines_108)
    assert calls, "the current width rebuilds from the changed entry on"

    calls.clear()
    lines_140 = _all_lines(source, 140)
    assert any("brand new notice" in line for line in lines_140)
    assert calls, "the other width's cached layout is stale after an edit and is not restored"
    assert lines_140 == _all_lines(TranscriptSource(transcript, theme=DARK), 140)
    assert lines_108 == _all_lines(TranscriptSource(transcript, theme=DARK), 108)


def test_a_theme_change_does_not_restore_a_cached_width_layout(monkeypatch):
    calls = spy_on_entries(monkeypatch)
    transcript = _transcript_fixture()
    source = TranscriptSource(transcript, theme=DARK)
    source.count(140)
    source.count(108)
    source.theme = LIGHT
    calls.clear()
    _all_lines(source, 140)
    assert calls, "a layout rendered with another palette is not restored"


def test_a_scrolling_frame_over_a_many_session_sidebar_stays_bounded(tmp_path: Path, monkeypatch):
    """A 29-workspace / 348-session sidebar, the shape the scroll profiling measured.

    The frames that only scroll the list must reuse the row model, and a frame must stay far
    below the 16 ms 60 FPS budget the uncached O(W*S) pass blew through (7-9 ms measured then).
    """
    from zettcode.app.agent.workbench import TuiSessionState, WorkbenchState

    paths: list[Path] = []
    for index in range(29):
        path = (tmp_path / f"workspace-{index:02d}").resolve()
        path.mkdir()
        paths.append(path)
    wb = WorkbenchState(paths[0], now=1_000.0, clock=lambda: 1_000.0)
    for index, path in enumerate(paths):
        wb.ensure_workspace(path, added_at=900.0 - index)
        for slot in range(12):
            session_id = f"s{index:02d}-{slot:02d}"
            wb.add_session(
                TuiSessionState(
                    f"native:{session_id}",
                    path,
                    session_id=session_id,
                    title=f"Session {index}/{slot}",
                    status="unloaded",
                    last_activity_at=1_000.0 - index * 10.0 - slot,
                    conversation_bytes=30 * 1024,
                )
            )
    sidebar = _make_sidebar(wb)
    harness = Harness(sidebar, width=28, height=40)
    harness.render()
    builds: list[int] = []
    real_model = wb.sidebar_rows
    monkeypatch.setattr(wb, "sidebar_rows", lambda **kwargs: (builds.append(1), real_model(**kwargs))[1])

    start = perf_counter()
    for _ in range(60):
        sidebar.render(Canvas(28, 40))
    elapsed = perf_counter() - start

    assert builds == [], "scrolling frames reuse the row model instead of rebuilding it"
    assert elapsed < 0.35, f"60 sidebar frames over 348 sessions took {elapsed:.3f}s"


def test_one_sidebar_pass_reads_each_workspace_once_and_resolves_no_paths(tmp_path: Path, monkeypatch):
    """A rebuilding sidebar frame resolves no path and scans no workspace list more than once."""
    wb, sidebar, _harness, _paths = _sidebar_fixture(tmp_path, workspaces=3, per_workspace=5)
    resolve_calls: list[str] = []
    real_resolve = Path.resolve

    def counting_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        resolve_calls.append(str(self))
        return real_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    workspace_reads: list[Path] = []
    real_sessions = wb._workspace_sessions

    def counting_sessions(norm: Path):
        workspace_reads.append(norm)
        return real_sessions(norm)

    builds: list[int] = []
    real_model = wb.sidebar_rows
    monkeypatch.setattr(Path, "resolve", counting_resolve)
    monkeypatch.setattr(wb, "_workspace_sessions", counting_sessions)
    monkeypatch.setattr(wb, "sidebar_rows", lambda **kwargs: (builds.append(1), real_model(**kwargs))[1])

    # A mutation forces exactly one new row-model pass; that pass reads each workspace list once.
    wb.sessions["s0-0"].title = "One pass"
    for _ in range(3):
        sidebar.render(Canvas(28, 40))

    assert builds == [1]
    assert sorted(workspace_reads) == sorted(wb.workspaces)
    assert resolve_calls == [], "a sidebar frame resolves no workspace path"


def test_sidebar_row_model_refreshes_as_the_clock_moves(tmp_path: Path, monkeypatch):
    """Time decay can cool a workspace across the score floor and reorder rows without any mutation."""
    from zettcode.app.agent.workbench import TuiSessionState, WorkbenchState
    from zettcode.app.ui.widgets.workspace_sidebar import _ROWS_MODEL_TTL

    day = 86_400.0
    start = 10_000_000.0
    clock = [start]
    older = (tmp_path / "older").resolve()
    newer = (tmp_path / "newer").resolve()
    older.mkdir()
    newer.mkdir()
    wb = WorkbenchState(older, now=1.0, clock=lambda: clock[0])
    wb.ensure_workspace(newer, added_at=start - day)
    wb.workspaces[older].added_at = start - 100.0 * day
    session = TuiSessionState("sa", older, title="Aged", last_activity_at=start - 7.8 * day)
    session.transcript.user_message("work")
    wb.add_session(session)

    sidebar = _make_sidebar(wb)
    harness = Harness(sidebar, width=28, height=20)
    # An unfocused sidebar keeps no sort anchor, so the test observes the live order moving.
    harness.focus(None)
    harness.render()
    model = sidebar._rows_model()
    assert [row.path for row in model.workspaces] == [older, newer]
    assert model.scores[older] > 0

    builds: list[int] = []
    real_model = wb.sidebar_rows
    monkeypatch.setattr(wb, "sidebar_rows", lambda **kwargs: (builds.append(1), real_model(**kwargs))[1])
    clock[0] += _ROWS_MODEL_TTL / 2.0
    harness.render()
    assert builds == [], "a frame inside the refresh interval reuses the cached score clock"
    assert [row.path for row in sidebar._rows_model().workspaces] == [older, newer]

    # Past the interval the cooled workspace must reorder and lose its warm score even though no
    # mutation moved the revision.
    clock[0] = start + 3.0 * day
    harness.render()
    assert builds == [1]
    model = sidebar._rows_model()
    assert [row.path for row in model.workspaces] == wb.ordered_workspaces(now=clock[0]) == [newer, older]
    assert model.scores[older] == 0.0
    assert [row.workspace for row in sidebar.build_rows() if row.kind == "workspace"] == [newer, older]


def test_compact_mode_streaming_only_rebuilds_the_trailing_slot(monkeypatch):
    from zettcode.plugin_api.presenters import ToolDisplayMode

    transcript = Transcript(clock=lambda: 0.0)
    transcript.set_tool_display(ToolDisplayMode.COMPACT)
    for index in range(15):
        transcript.begin_turn(f"prompt {index}")
        transcript.start_tool(f"c{index}a", "read", {"path": f"a_{index}.py"})
        transcript.complete_tool(f"c{index}a", "content a")
        transcript.start_tool(f"c{index}b", "read", {"path": f"b_{index}.py"})
        transcript.complete_tool(f"c{index}b", "content b")
        transcript.append_answer(f"answer {index}")
    transcript.begin_turn("live prompt")
    source = TranscriptSource(transcript, theme=DARK)
    source.count(80)

    calls = spy_on_entries(monkeypatch)
    for index in range(25):
        transcript.append_answer(f"tok{index} ")
        source.count(80)

    # Streaming answer tokens in compact mode must not re-render earlier entries.
    assert calls == []
    fresh = TranscriptSource(transcript, theme=DARK)
    assert _all_lines(source, 80) == _all_lines(fresh, 80)


def test_toggling_top_entry_in_detailed_mode_only_rerenders_that_entry(monkeypatch):
    transcript = Transcript(clock=lambda: 0.0)
    for index in range(30):
        transcript.begin_turn(f"prompt {index}")
        transcript.start_tool(f"c{index}", "read", {"path": f"file_{index}.py"})
        transcript.complete_tool(f"c{index}", "line 1\nline 2\nline 3\nline 4\nline 5\nline 6\nline 7")
        transcript.append_answer(f"reply {index}")
    source = TranscriptSource(transcript, theme=DARK)
    source.count(80)

    first_tool = next(entry for entry in transcript.entries if entry.kind == "tool")
    calls = spy_on_entries(monkeypatch)
    assert transcript.toggle(first_tool.id) is True
    source.count(80)

    assert set(calls) == {first_tool.id}
    fresh = TranscriptSource(transcript, theme=DARK)
    assert _all_lines(source, 80) == _all_lines(fresh, 80)


def test_switching_transcripts_reuses_cached_transcript_source(monkeypatch):
    from zettcode.app.ui.widgets.transcript import TranscriptView

    first = _transcript_fixture()
    second = _transcript_fixture()
    view = TranscriptView(first, theme=DARK)
    view.layout(view.rect.with_size(80, 20) if hasattr(view.rect, "with_size") else view.rect)
    first_source = view.transcript_source
    first_source.count(80)

    view.set_transcript(second)
    second_source = view.transcript_source
    second_source.count(80)
    assert second_source is not first_source

    calls = spy_on_entries(monkeypatch)
    view.set_transcript(first)
    assert view.transcript_source is first_source
    view.transcript_source.count(80)
    assert calls == []


def test_edit_diff_word_pairing_is_cached_across_width_changes(monkeypatch):
    from zettcode.plugin_api.entries import EditEntry, EntryStatus
    from zettcode.presenters import presenters as presenters_module

    pair_calls = 0
    real_paired = presenters_module.paired_rows

    def spy_paired(rows):
        nonlocal pair_calls
        pair_calls += 1
        return real_paired(rows)

    monkeypatch.setattr(presenters_module, "paired_rows", spy_paired)
    entry = EditEntry(
        id=1,
        tool="edit",
        call_id="c1",
        title="Edit app.py",
        status=EntryStatus.COMPLETED,
        started_at=0.0,
        duration=0.1,
        added=2,
        removed=2,
        diff=(("-", "alpha beta gamma"), ("+", "alpha delta gamma"), ("-", "one two"), ("+", "one three")),
    )
    DEFAULT_PRESENTERS.block(entry, 80, DARK, 0)
    assert pair_calls == 1
    DEFAULT_PRESENTERS.block(entry, 64, DARK, 0)
    DEFAULT_PRESENTERS.block(entry, 96, DARK, 0)
    assert pair_calls == 1, "word-level diff pairing is reused across width changes"


def test_expand_group_interleaved_with_streaming_is_never_dropped():
    from zettcode.plugin_api.presenters import ToolDisplayMode

    transcript = Transcript(clock=lambda: 0.0)
    transcript.set_tool_display(ToolDisplayMode.COMPACT)
    transcript.begin_turn("first")
    transcript.start_tool("c1", "read", {"path": "a.py"})
    transcript.complete_tool("c1", "alpha")
    transcript.start_tool("c2", "read", {"path": "b.py"})
    transcript.complete_tool("c2", "beta")
    group_id = next(entry.id for entry in transcript.entries if entry.kind == "tool")
    transcript.append_answer("done")
    transcript.settle_wait("Processed for 1s")
    transcript.begin_turn("second")
    transcript.append_answer("streaming ")

    source = TranscriptSource(transcript, theme=DARK)
    source.count(80)

    # Interleave a streaming token and an earlier group expansion before the next sync.
    transcript.append_answer("more ")
    assert transcript.expand_group(group_id) is True
    fresh = TranscriptSource(transcript, theme=DARK)
    assert _all_lines(source, 80) == _all_lines(fresh, 80)

    # Subsequent streaming deltas preserve the expanded group.
    transcript.append_answer("tokens")
    assert _all_lines(source, 80) == _all_lines(TranscriptSource(transcript, theme=DARK), 80)


def test_dropped_transcript_is_garbage_collected_after_switching_away():
    import gc
    import weakref

    from zettcode.app.ui.widgets.transcript import TranscriptView

    first = _transcript_fixture()
    second = _transcript_fixture()
    ref = weakref.ref(first)
    view = TranscriptView(first, theme=DARK)
    view.transcript_source.count(80)

    view.set_transcript(second)
    view.transcript_source.count(80)
    del first
    gc.collect()

    assert ref() is None, "switching away must not leak the previous transcript via cached sources"


def test_resolve_budget_clamps_anchor_offset_when_anchor_block_shrinks():
    transcript = Transcript(clock=lambda: 0.0)
    for index in range(40):
        transcript.notice(f"row {index}: " + "word " * 25)
    source = TranscriptSource(transcript, theme=DARK)
    source.count(30)
    source.lazy = True
    source.count(120)
    assert source.has_unresolved

    # Position at the last estimated line of a middle entry that will shrink drastically at width 120.
    anchor_pos = 20
    anchor_entry = transcript.entries[anchor_pos]
    anchor_line = source._starts[anchor_pos] + source._heights[anchor_pos] - 1
    assert source.entry_at(anchor_line, 120) is anchor_entry

    _more, delta = source.resolve_budget(120, budget_seconds=5.0, anchor_line=anchor_line, follow_tail=False)
    adjusted = max(0, anchor_line + delta)
    assert source.entry_at(adjusted, 120) is anchor_entry
