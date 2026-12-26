"""Multi-width, CJK, and responsive layout regressions for shared zettcode-tui widgets."""

from __future__ import annotations

import pytest

from zettcode.tui import (
    DARK,
    Canvas,
    Collapsible,
    Column,
    CompletionItem,
    CompletionPopup,
    ConfirmAction,
    ConfirmDialog,
    Constraints,
    Dialog,
    DialogAction,
    DiffLine,
    DiffView,
    KeyEvent,
    ListItem,
    ListPage,
    ListView,
    MouseAction,
    MouseEvent,
    ProgressBar,
    Rect,
    RichText,
    Screen,
    Size,
    Span,
    Style,
    Table,
    Text,
    TextLine,
    Toast,
    TuiApp,
    centered,
)
from zettcode.tui.render import display_width
from zettcode.tui.testing import Harness
from zettcode.tui.widgets.chrome import draw_key_footer
from zettcode.tui.widgets.list import draw_parts


def _assert_wide_cells_clean(canvas: Canvas) -> None:
    """Verify no orphan continuation cells or broken wide glyphs exist on the canvas."""
    for y, row in enumerate(canvas.cells):
        x = 0
        while x < len(row):
            cell = row[x]
            assert not cell.continuation, f"orphan continuation cell at ({x}, {y})"
            span = 0
            while x + span + 1 < len(row) and row[x + span + 1].continuation:
                span += 1
            width = display_width(cell.character)
            assert span == (width - 1 if width > 1 else 0), f"broken wide glyph {cell.character!r} at ({x}, {y})"
            x += span + 1


@pytest.mark.parametrize("width", [200, 160, 140, 120, 100, 80, 60, 40])
def test_table_fills_available_width_and_keeps_all_columns_without_60_char_cap(width: int):
    columns = [
        Column("Name"),
        Column("Workspace Path"),
        Column("Model / Description"),
        Column("Status", align="right"),
    ]
    rows = [
        [
            "alpha-worker",
            "/Users/dev/projects/zettcode/packages/zettcode-tui/src/zettcode/tui/widgets",
            "Implement responsive full-width layout and CJK alignment across all TUI tables",
            "running",
        ],
        [
            "中文任务-01",
            "/Users/dev/worktrees/feature-branch-demo",
            "优化命令面板与表格列宽分配，避免大量留白和重要列被截断",
            "done",
        ],
    ]
    table = Table(columns, rows)
    harness = Harness(table, width=width, height=20)
    canvas = harness.app.render()
    _assert_wide_cells_clean(canvas)

    lines = harness.render().text.splitlines()
    used_width = max((display_width(line.rstrip()) for line in lines), default=0)
    assert used_width == width
    # All 4 column titles survive across widths 40..200; none are dropped.
    header_block = "\n".join(lines[:3])
    assert "Name" in header_block and "Status" in header_block
    # Right-aligned Status stays flush at the right edge on the first header row.
    assert lines[0].rstrip().endswith("Status")

    if width >= 185:
        # Wide terminals show long paths and descriptions unwrapped instead of capping at 60 cols.
        assert "/Users/dev/projects/zettcode/packages/zettcode-tui/src/zettcode/tui/widgets" in "\n".join(lines)
        assert "Implement responsive full-width layout and CJK alignment across all TUI tables" in "\n".join(lines)


def test_table_measure_reflects_cell_content_and_wrapped_height():
    table = Table(
        [Column("Key"), Column("Description")],
        [["alpha", "A detailed description that wraps across multiple rows when narrow"]],
    )
    wide = table.measure(Constraints.loose(Size(120, 40)))
    narrow = table.measure(Constraints.loose(Size(30, 40)))

    assert wide.width > 50
    assert narrow.width == 30
    assert narrow.height > wide.height


def test_table_overflow_preserves_last_kept_column_and_appends_ellipsis():
    columns = [Column(f"Col{i}") for i in range(8)]
    rows = [[f"val{i}" for i in range(8)]]
    table = Table(columns, rows)
    harness = Harness(table, width=28, height=6)
    text = harness.render().text
    _assert_wide_cells_clean(harness.app.render())

    assert "Col0" in text and "val0" in text
    assert "…" in text


@pytest.mark.parametrize("width", [160, 120, 80, 60, 40])
def test_list_view_balances_outlier_label_against_descriptions_and_keeps_alignment(width: int):
    items = [
        ListItem(
            "1",
            "Tool approval · Run pytest packages/zettcode-tui/tests/test_widgets.py -k responsive",
            "Session: worker-1 (abc12345) · Model: claude-opus-4 · Harness: claude",
        ),
        ListItem(
            "2",
            "Pending · Review",
            "Session: worker-2 (def67890) · Title: Refactor TUI · Model: gpt-5",
        ),
        ListItem(
            "3",
            "Live choice · 中文审批任务确认",
            "2026-12-26 01:36:16 UTC · Session: cn-session-01",
        ),
    ]
    view = ListView(items, band=True)
    harness = Harness(view, width=width, height=5)
    canvas = harness.app.render()
    _assert_wide_cells_clean(canvas)

    lines = harness.render().text.splitlines()[:3]
    # Every row keeps both its label prefix and its description visible and aligned in the same column.
    col_0 = display_width(lines[0][: lines[0].index("Session:")])
    col_1 = display_width(lines[1][: lines[1].index("Session:")])
    col_2 = display_width(lines[2][: lines[2].index("2026-")])
    assert col_0 == col_1 == col_2
    # Selected row band fills full width across the viewport.
    assert {cell.style.background for cell in canvas.cells[0]} == {DARK.selection}


def test_draw_parts_truncates_cleanly_with_single_ellipsis_and_cjk():
    canvas = Canvas(12, 1)
    used = draw_parts(
        canvas,
        0,
        0,
        (("中文前缀 ", DARK.accent), ("很长的描述内容", DARK.text)),
        Style(foreground=DARK.text),
        max_width=12,
    )
    rendered = "".join(cell.character for cell in canvas.cells[0] if not cell.continuation).rstrip()
    _assert_wide_cells_clean(canvas)
    assert used <= 12
    assert rendered.endswith("…")
    assert rendered.count("…") == 1


def test_list_page_truncates_chrome_shows_scroll_counter_and_survives_short_height():
    items = [ListItem(i, f"row-{i:02d}", f"detail-{i:02d}") for i in range(25)]
    page = ListPage(
        items,
        title="A very long picker title that needs clean ellipsis truncation",
        subtitle="~/.zettcode/sessions/workspace/very-long-subtitle-path/data.jsonl",
        footer="enter select · page_up/page_down scroll · esc back",
    )
    narrow = Harness(page, width=40, height=12)
    text = narrow.render().text
    assert "1/25" in text.splitlines()[1]
    assert "…" in text.splitlines()[1]
    assert "…" in text.splitlines()[2]

    short = Harness(page, width=40, height=5)
    short.render()
    assert page.list.rect.height >= 1
    assert "row-00" in short.render().text


def test_dialog_measures_action_row_width_and_handles_mouse_click():
    calls: list[str] = []
    dialog = Dialog(
        Text("OK?"),
        title="Confirm",
        actions=(
            DialogAction("Proceed", lambda: calls.append("proceed")),
            DialogAction("Always allow", lambda: calls.append("always")),
            DialogAction("Cancel", lambda: calls.append("cancel")),
        ),
    )
    measured = dialog.measure(Constraints.loose(Size(80, 10)))
    assert measured.width >= display_width(" Proceed  Always allow  Cancel ") + 2

    harness = Harness(dialog, width=40, height=7)
    harness.render()
    by, bx0, _bx1, idx = dialog._action_row.hitboxes[1]
    assert idx == 1
    harness.app.dispatch(MouseEvent(action=MouseAction.DOWN, x=bx0 + 1, y=by, button=0))
    assert calls == ["always"]


def test_dialog_clicking_non_runnable_action_consumes_moves_highlight_and_invalidates():
    calls: list[str] = []
    cancelled: list[bool] = []
    dialog = Dialog(
        Text("OK?"),
        title="Confirm",
        actions=(
            DialogAction("Proceed", lambda: calls.append("proceed")),
            DialogAction("Disabled"),
            DialogAction("Cancel", lambda: calls.append("cancel")),
        ),
        on_cancel=lambda: cancelled.append(True),
    )
    app = TuiApp(Text("bg"), width=40, height=10)
    app.mount()
    app.push_screen(Screen(centered(dialog), name="dialog", modal=True))
    app.render()
    app.scheduler.poll()
    assert app.scheduler.pending is False

    by, bx0, _bx1, idx = dialog._action_row.hitboxes[1]
    assert idx == 1
    assert dialog.action_index == 0

    handled = app.dispatch(MouseEvent(action=MouseAction.DOWN, x=bx0 + 1, y=by, button=0))

    assert handled is True
    assert dialog.action_index == 1
    assert app.scheduler.pending is True
    assert calls == [] and cancelled == []
    assert len(app.screens) == 2

    canvas = app.render()
    assert canvas.cell_at(bx0 + 1, by).style.background == DARK.accent


def test_confirm_dialog_expands_on_wide_screens_and_scrolls_long_body_on_short_screens():
    message = "\n".join(f"Line {i:02d}: detailed confirmation context for /very/long/path/{i}" for i in range(14))
    dialog = ConfirmDialog(
        message,
        title="Delete session",
        tone="danger",
        actions=(
            ConfirmAction("Cancel runs & delete", lambda: None, tone="danger"),
            ConfirmAction("Keep", lambda: None, tone="primary"),
        ),
    )
    wide_app = TuiApp(Text("bg"), width=160, height=40)
    wide_app.mount()
    wide_app.push_screen(Screen(centered(dialog, scrim=True), modal=True))
    wide_app.render()
    assert 60 < dialog.rect.width <= 78
    assert dialog.rect.x > 0 and dialog.rect.right < 160

    short_app = TuiApp(Text("bg"), width=60, height=13)
    short_app.mount()
    short_app.push_screen(Screen(centered(dialog, scrim=True), modal=True))
    frame1 = short_app.render()
    _assert_wide_cells_clean(frame1)
    assert dialog._body_total > dialog._body_visible > 0
    assert "Line 00" in "\n".join("".join(c.character for c in r) for r in frame1.cells)
    assert "Line 13" not in "\n".join("".join(c.character for c in r) for r in frame1.cells)

    for _ in range(10):
        short_app.dispatch(KeyEvent(key="page_down"))
    frame2 = short_app.render()
    assert "Line 13" in "\n".join("".join(c.character for c in r) for r in frame2.cells)


def test_completion_popup_balances_long_command_against_description_and_type():
    popup = CompletionPopup(
        [
            CompletionItem(
                "/very-long-slash-command-name-for-plugin",
                description="Configure advanced plugin workspace settings",
                type="plugin",
            ),
            CompletionItem("/help", description="Show available commands and shortcuts", type="core"),
        ]
    )
    popup.layout(Rect(0, 0, 60, 2))
    canvas = Canvas(60, 2)
    popup.render(canvas)
    row0 = "".join(cell.character for cell in canvas.cells[0] if not cell.continuation)
    row1 = "".join(cell.character for cell in canvas.cells[1] if not cell.continuation)
    assert "[plugin]" in row0 and "Configure advanced" in row0
    assert "[core]" in row1 and "Show available commands" in row1


def test_rich_text_word_wrap_keeps_hanging_indent_and_word_breaks():
    rt = RichText([TextLine((Span("prefix alpha beta gamma delta"),), metadata=4)], word_wrap=True)
    lines = [row for row in Harness(rt, width=14, height=4).render().text.splitlines() if row.strip()]
    assert [row.strip() for row in lines] == ["prefix alpha", "beta gamma", "delta"]
    assert lines[1].startswith("    ") and lines[2].startswith("    ")

    # Overlong tokens hard-wrap without gaining a space at their row break.
    rt = RichText([TextLine((Span("x 0123456789abcdef"),), metadata=4)], word_wrap=True)
    lines = [row for row in Harness(rt, width=14, height=4).render().text.splitlines() if row.strip()]
    assert [row.strip() for row in lines] == ["x", "0123456789", "abcdef"]
    assert lines[1].startswith("    ") and lines[2].startswith("    ")


def test_misc_shared_widget_polish_cjk_narrow_and_large_diff_numbers():
    # RichText word_wrap breaks at word boundaries.
    rt = RichText("alpha beta gamma delta", word_wrap=True)
    lines = Harness(rt, width=12, height=4).render().text.splitlines()
    assert lines[0].strip() == "alpha beta"
    assert lines[1].strip() == "gamma delta"

    # Collapsible measures CJK display width accurately.
    col = Collapsible("中文标题")
    assert col.measure(Constraints.loose(Size(40, 5))).width == 10

    # ProgressBar keeps a space before bar when label truncates.
    bar = ProgressBar(0.5, label="very-long-build-label")
    bar.layout(Rect(0, 0, 14, 1))
    canvas = Canvas(14, 1)
    bar.render(canvas)
    row = "".join(cell.character for cell in canvas.cells[0] if not cell.continuation)
    assert "… " in row

    # Toast handles ultra-narrow widths safely without overlapping border glyphs.
    toast = Toast("hello world")
    toast.layout(Rect(0, 0, 3, 2))
    tcanvas = Canvas(3, 2)
    toast.render(tcanvas)
    assert "".join(cell.character for cell in tcanvas.cells[0]).startswith("he")

    # DiffView adapts gutter width for >= 10000 line numbers.
    big_diff = DiffView([DiffLine("add", "x = 1", new_number=12345)])
    assert big_diff.gutter == 13

    # draw_key_footer truncates cleanly with ellipsis when even narrowest candidate overflows.
    fcanvas = Canvas(8, 1)
    draw_key_footer(fcanvas, DARK, 0, 0, 8, [(("Enter", "confirm"),)])
    frow = "".join(cell.character for cell in fcanvas.cells[0] if not cell.continuation).rstrip()
    assert frow.endswith("…") and display_width(frow) <= 8


def test_table_keeps_tiny_columns_compact_on_220_and_tight_at_40_and_scrolls_overflow():
    columns = [
        Column("ID"),
        Column("Session"),
        Column("Harness"),
        Column("Model"),
        Column("Workspace"),
        Column("Cost", align="right"),
    ]
    rows = [
        [
            "01",
            "worker-alpha",
            "claude",
            "claude-opus-4-6",
            "/Users/dev/projects/zettcode/packages/zettcode-tui",
            "$1.42",
        ],
        ["02", "中文代理-02", "codex", "gpt-5.4-codex-max", "/Users/测试/工作区/核心模块", "$0.18"],
    ]
    table = Table(columns, rows)
    # On ultra-wide 220 cols, tiny 2-char ID column does not bloat into empty space while total uses 220/220.
    widths_220, _gap_220, _dropped_220 = table.column_widths(220)
    assert widths_220[0] <= 5
    wide_lines = Harness(table, width=220, height=10).render().text.splitlines()
    assert max(display_width(line.rstrip()) for line in wide_lines) == 220

    # At 40 cols, ID tightens to 2 cols so Session, Harness, and Model headers stay intact.
    narrow_header = Harness(table, width=40, height=12).render().text.splitlines()[0]
    assert "ID" in narrow_header and "Session" in narrow_header and "Harness" in narrow_header

    # Vertically overflowing table pins header, shows overflow line count, and scrolls on wheel.
    many = Table([Column("Idx"), Column("Task")], [[str(i), f"Task {i:02d}"] for i in range(20)])
    drv = Harness(many, width=40, height=10)
    before = drv.render().text
    assert "Idx" in before.splitlines()[0]
    assert "20 rows" in before.splitlines()[-1]
    assert drv.scroll(4, 4, up=False)
    after = drv.render().text
    assert "Idx" in after.splitlines()[0]
    assert many.scroll_offset > 0 and "Task 04" in after


def test_draw_tab_bar_compact_mode_keeps_short_title_count_and_tab_position():
    from zettcode.tui import Span
    from zettcode.tui.widgets.chrome import TabItem, draw_tab_bar

    tabs = (TabItem("Overview", 12), TabItem("Sessions", 48), TabItem("Daemons", 6), TabItem("History", 100))
    for width in (32, 24):
        canvas = Canvas(width, 1)
        hits: list[tuple[int, int, int]] = []
        full = draw_tab_bar(
            canvas,
            DARK,
            0,
            0,
            width,
            title="Workspace Hub",
            short_title="Hub",
            tabs=tabs,
            active=2,
            right_spans=(Span("live", Style(foreground=DARK.muted)),),
            hitboxes=hits,
        )
        row = "".join(cell.character for cell in canvas.cells[0] if not cell.continuation).rstrip()
        assert full is False
        assert len(hits) == 1
        assert "Hub" in row and "Daemons 6" in row and "3/4" in row


def test_confirm_dialog_scroll_badge_reserves_space_instead_of_overwriting_title():
    dialog = ConfirmDialog(
        "\n".join(f"Line {i:02d}: detailed confirmation context" for i in range(14)),
        title="Delete session with a fairly long title that keeps going on and on forever",
        tone="danger",
        actions=(ConfirmAction("Keep", lambda: None, tone="primary"),),
    )
    app = TuiApp(Text("bg"), width=60, height=13)
    app.mount()
    app.push_screen(Screen(centered(dialog, scrim=True), modal=True))
    frame = app.render()

    assert dialog._body_total > dialog._body_visible > 0
    row = frame.cells[dialog.rect.y + 1][dialog.rect.x + 1 : dialog.rect.right - 1]
    header = "".join(cell.character for cell in row if not cell.continuation)
    badge = f"1-{dialog._body_visible}/{dialog._body_total}"
    badge_start = header.index(badge)
    assert header[badge_start - 1] == " ", "the scroll badge never touches the title"
    assert "…" in header[:badge_start], "the title is ellipsized to make room for the badge"
    assert header[badge_start + len(badge) :].strip() == ""


def test_table_clamps_wide_glyph_inside_one_column_budget():
    table = Table([Column("列", align="right")], [["中文"]])
    lines = table.rendered_lines(1)
    assert lines and all(line.width <= 1 for line in lines)

    table.layout(Rect(0, 0, 1, len(lines)))
    canvas = Canvas(1, len(lines))
    table.render(canvas)
    _assert_wide_cells_clean(canvas)
