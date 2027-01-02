"""Tests for the M4 widget library."""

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
    KeyEvent,
    ListItem,
    ListPage,
    ListView,
    MouseAction,
    MouseEvent,
    Point,
    ProgressBar,
    Rect,
    RichText,
    Screen,
    Size,
    Span,
    Spinner,
    StatusBar,
    Style,
    Table,
    TaskPanel,
    Text,
    TextArea,
    TextLine,
    Toast,
    TuiApp,
    Widget,
    centered,
)
from zettcode.tui.render import display_width
from zettcode.tui.testing import Harness
from zettcode.tui.widgets.progress import DEFAULT_FRAMES
from zettcode.tui.widgets.status import GAP
from zettcode.tui.widgets.textarea import layout_input


class Label(Widget):
    """Widget with a measurable intrinsic size."""

    def __init__(self, text: str = "") -> None:
        super().__init__()
        self.text = text

    def measure(self, constraints: Constraints) -> Size:
        return constraints.constrain(Size(display_width(self.text), 1))

    def render(self, canvas: Canvas) -> None:
        canvas.draw_text(self.rect.x, self.rect.y, self.text, max_width=self.rect.width)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def row_text(canvas: Canvas, y: int) -> str:
    return "".join(cell.character for cell in canvas.cells[y] if not cell.continuation)


def test_list_view_navigates_wraps_and_activates():
    chosen: list[object] = []
    highlighted: list[object] = []
    items = [ListItem(f"item-{index}", label=f"item-{index}") for index in range(4)]
    view = ListView(
        items, on_select=lambda item: chosen.append(item.value), on_highlight=lambda i: highlighted.append(i.value)
    )
    harness = Harness(view, width=20, height=2)

    assert harness.focused_widget() is view
    harness.press("down")
    harness.press("down")
    harness.press("down")

    assert view.selected == 3
    assert highlighted == ["item-1", "item-2", "item-3"]
    text = harness.render().text
    assert view.top == 2
    assert "item-2" in text and "item-3" in text

    harness.press("down")
    harness.press("enter")

    assert view.selected == 0
    assert chosen == ["item-0"]


def test_list_view_aligns_descriptions_by_display_width():
    """One column for every label, measured in cells rather than code points.

    A wide label is twice as wide as it is long, so counting code points would
    pull the column left; a shorter label in the same list has to line up with
    the longest one rather than starting right after its own text.
    """
    items = [ListItem("a", label="汉字", description="first"), ListItem("b", label="ascii", description="second")]
    rows = Harness(ListView(items, wrap=False), width=20, height=2).render().text.splitlines()

    def column_of(row: str, needle: str) -> int:
        return display_width(row[: row.index(needle)])

    assert column_of(rows[0], "first") == 2 + 5 + 2  # marker, widest label, gap
    assert column_of(rows[1], "second") == 2 + 5 + 2


def test_a_current_row_is_drawn_in_the_accent_colour():
    """A row marked current reads in the accent colour even when another row has the selection."""
    items = [ListItem("a", label="alpha"), ListItem("b", label="beta", current=True)]
    styled = Harness(ListView(items, wrap=False), width=20, height=2).render().styled

    assert styled[1][0].style.foreground == DARK.accent


def test_a_banned_row_is_drawn_in_the_error_colour():
    """A row marked danger reads in the theme's error colour."""
    styled = (
        Harness(ListView([ListItem("a", label="delete", danger=True)], wrap=False), width=20, height=1).render().styled
    )

    assert styled[0][0].style.foreground == DARK.error


def test_list_view_tucks_a_description_behind_its_label_when_space_runs_out():
    """A row too narrow for a column of its own keeps the description inline."""
    items = [ListItem("a", label="abcdef", description="note")]
    rows = Harness(ListView(items, wrap=False), width=13, height=1).render().text.splitlines()

    assert rows[0].startswith("\u25b8 abcdef note")


def test_task_panel_measures_wide_labels_by_display_width():
    panel = TaskPanel()
    panel.set_tasks([("in_progress", "汉字")])

    # Inset card accounts for display width of wide characters and header room.
    assert panel.measure(Constraints.loose(Size(40, 10))).width == max(4 + TaskPanel.FRAME_COLUMNS, len("Plan") + 10)
    # A separator row above the card, the header bar, and one row per task.
    assert panel.preferred_height() == 3


def test_task_panel_renders_borderless_inset_card_with_progress_and_keeps_a_row_above_it():
    panel = TaskPanel()
    panel.set_tasks(
        [("completed", "read the renderer"), ("in_progress", "preview widgets"), ("pending", "run make check")]
    )
    snap = Harness(panel, width=40, height=panel.preferred_height()).render()
    rows = snap.text.splitlines()

    assert rows[0].strip() == ""  # a blank row separates it from the transcript
    assert "Plan" in rows[1]
    assert "1/3" in rows[1]
    assert "\u2713 read the renderer" in rows[2]
    assert "\u25b8 preview widgets" in rows[3]
    assert "\u00b7 run make check" in rows[4]
    # Borderless Apple-style inset card: no clunky box-drawing frame around the rows.
    for glyph in ("\u256d", "\u256e", "\u2570", "\u256f", "\u2502"):
        assert glyph not in snap.text


def test_task_panel_drops_the_card_header_when_it_is_too_narrow():
    panel = TaskPanel()
    panel.set_tasks([("pending", "a label far too wide for this box")])
    rows = Harness(panel, width=8, height=panel.preferred_height()).render().text.splitlines()

    assert rows[0].strip() == ""
    assert rows[1].startswith("  \u00b7 a")
    assert "Plan" not in "".join(rows)


def test_task_panel_strikes_out_a_completed_row():
    panel = TaskPanel()
    panel.set_tasks([("completed", "read the renderer"), ("pending", "run make check")])

    styled = Harness(panel, width=40, height=panel.preferred_height()).render().styled
    done = next(span for span in styled[2] if "read the renderer" in span.text)
    todo = next(span for span in styled[3] if "run make check" in span.text)

    assert done.style.strike is True
    assert todo.style.strike is False


def test_rich_text_widget_paints_styled_spans_and_respects_height():
    first = TextLine((Span("汉字", Style(foreground="#ff0000")), Span(" + ok", Style(bold=True))))
    second = TextLine((Span("second"),))
    widget = RichText((first, second))
    harness = Harness(widget, width=9, height=1)

    snapshot = harness.render()

    assert snapshot.text == "汉字 + ok"
    assert snapshot.styled[0][0].style.foreground == "#ff0000"
    assert snapshot.styled[0][-1].style.bold is True
    assert widget.measure(Constraints.loose(Size(9, 5))) == Size(9, 2)


def test_rich_text_widget_supports_dynamic_text_alignment_and_truncation():
    content = ["short"]
    widget = RichText(lambda: content[0], align="right", wrap=False)
    harness = Harness(widget, width=10, height=1)

    assert harness.render().text == "     short"
    content[0] = "more than ten letters"
    assert harness.render().text == "more than…"
    assert widget.measure(Constraints.loose(Size(10, 4))) == Size(10, 1)


def test_rich_text_content_changes_request_layout_and_keep_styles():
    label = RichText((Span("before", Style(foreground="#ff0000")),))
    harness = Harness(label, width=12, height=2)
    harness.render()

    label.set_content((TextLine((Span("汉字", Style(bold=True)),)), TextLine((Span("after"),))))

    assert harness.app._layout_dirty
    snapshot = harness.render()
    assert snapshot.text.splitlines()[:2] == ["汉字", "after"]
    assert snapshot.styled[0][0].style.bold


def test_rich_text_accepts_one_span_or_one_text_line():
    span = Span("汉字", Style(bold=True))
    assert Harness(RichText(span), width=8, height=1).render().text == "汉字"
    assert Harness(RichText(TextLine((span,))), width=8, height=1).render().text == "汉字"


def test_list_view_skips_disabled_rows_and_selects_on_click():
    items = [ListItem("a", label="a"), ListItem("b", label="b", disabled=True), ListItem("c", label="c")]
    view = ListView(items, wrap=False)
    harness = Harness(view, width=10, height=3)

    harness.press("down")

    assert view.selected == 2
    harness.press("down")
    assert view.selected == 2

    harness.click(0, 0)

    assert view.selected == 0


def test_list_view_mouse_wheel_scrolls_viewport_without_wrapping():
    items = [ListItem(f"r{i}", label=f"row {i}") for i in range(12)]
    view = ListView(items, wrap=True)
    harness = Harness(view, width=16, height=4)
    harness.render()

    assert harness.scroll(2, 1, up=False)
    assert view.top == 3
    assert view.selected == 3

    for _ in range(10):
        assert harness.scroll(2, 1, up=False)
    assert view.top == 8
    assert view.selected == 11  # Clamped at the bottom, never wraps back to 0.

    assert harness.scroll(2, 1, up=True)
    assert view.top == 5
    assert view.selected == 8

    for _ in range(10):
        assert harness.scroll(2, 1, up=True)
    assert view.top == 0
    assert view.selected == 0  # Clamped at the top, never wraps to the end.

    short = ListView(
        [ListItem("a", label="a"), ListItem("b", label="b", disabled=True), ListItem("c", label="c")],
        wrap=True,
    )
    short_harness = Harness(short, width=10, height=5)
    short_harness.render()
    assert short_harness.scroll(1, 1, up=False)
    assert short.selected == 2
    assert short_harness.scroll(1, 1, up=False)
    assert short.selected == 2

    # When trailing rows are all disabled, scroll_by must not move top into a disabled-only window.
    tail_disabled = ListView(
        [
            ListItem("a", label="a"),
            ListItem("b", label="b"),
            *(ListItem(f"d{i}", label=f"d{i}", disabled=True) for i in range(6)),
        ],
        wrap=True,
    )
    tail_harness = Harness(tail_disabled, width=10, height=3)
    tail_harness.render()
    tail_disabled.select(1)
    assert not tail_disabled.scroll_by(3)
    assert tail_disabled.top == 0 and tail_disabled.selected == 1

    # Zero-height list refuses scroll mutations.
    zero = ListView([ListItem("a", label="a"), ListItem("b", label="b")])
    assert not zero.scroll_by(3)
    assert zero.selected == 0 and zero.top == 0


def test_status_bar_aligns_both_segments_and_clips_on_narrow_widths():
    wide = Canvas(20, 1)
    bar = StatusBar("left", "right")
    bar.layout(Rect(0, 0, 20, 1))
    bar.render(wide)

    assert row_text(wide, 0).startswith("left")
    assert row_text(wide, 0).endswith("right")

    narrow = Canvas(6, 1)
    small = StatusBar("left", "right")
    small.layout(Rect(0, 0, 6, 1))
    small.render(narrow)

    assert row_text(narrow, 0) == " right", "no room beside the gap: the left segment is dropped whole"


def test_status_bar_leaves_a_gap_between_the_sides_however_long_the_left_one_is():
    canvas = Canvas(20, 1)
    bar = StatusBar("a" * 30, "right")
    bar.layout(Rect(0, 0, 20, 1))
    bar.render(canvas)

    assert row_text(canvas, 0) == "a" * 12 + "\u2026" + " " * GAP + "right", "the left side gives way, never the gap"


def test_status_bar_keeps_the_gap_on_a_row_that_exactly_fits():
    canvas = Canvas(10, 1)
    bar = StatusBar("left", "right")
    bar.layout(Rect(0, 0, 10, 1))
    bar.render(canvas)

    assert row_text(canvas, 0) == "le" + "\u2026" + " " * GAP + "right"


def test_table_renders_header_rule_and_aligned_cells():
    table = Table([Column("Name"), Column("Count", align="right")], [["alpha", "12"]])
    table.layout(Rect(0, 0, 20, 4))
    canvas = Canvas(20, 4)

    table.render(canvas)

    assert "Name" in row_text(canvas, 0)
    assert set(row_text(canvas, 1).strip()) == {"\u2500", " "}
    assert "\u2502" not in row_text(canvas, 1)
    assert "alpha" in row_text(canvas, 2)
    assert row_text(canvas, 2).rstrip().endswith("12")


def test_table_shrinks_columns_to_fit_the_rectangle():
    table = Table([Column("first"), Column("second"), Column("third")], [["a very long value", "another", "third"]])
    table.layout(Rect(0, 0, 14, 3))
    canvas = Canvas(14, 3)

    table.render(canvas)

    rendered = [row_text(canvas, row) for row in range(3)]
    assert all(display_width(row) <= 14 for row in rendered)
    assert "a very" in "\n".join(rendered)


def test_collapsible_toggles_body_and_reveals_it_to_the_tree():
    body = Label("body")
    block = Collapsible("title", body)
    harness = Harness(block, width=20, height=3)

    assert block.children == ()
    assert harness.render().text.startswith("\u25b8 title")

    harness.press("enter")

    assert block.expanded is True
    assert block.children == (body,)
    assert "body" in harness.render().text
    assert Rect(0, 1, 20, 2) == body.rect


def test_completion_popup_bands_the_selection_and_scrolls():
    items = [CompletionItem(f"/cmd{index}", description=f"about {index}") for index in range(4)]
    popup = CompletionPopup(items, max_height=3)
    popup.layout(Rect(0, 0, 24, 3))
    canvas = Canvas(24, 3)

    popup.render(canvas)

    # No frame: the menu is a list, and the selection is a band across the row
    # rather than a border drawn around the text.
    # The band pads the row to the full width, so compare the visible text.
    assert row_text(canvas, 0).rstrip() == "\u258e/cmd0  about 0"
    assert popup.preferred_size().height == 3
    assert {cell.style.background for cell in canvas.cells[0]} == {DARK.selection}
    assert canvas.cells[1][1].style.background == DARK.surface

    popup.move(3)

    assert popup.current.value == "/cmd3"
    popup.render(canvas)
    assert "/cmd3" in row_text(canvas, 2)
    assert popup.top == 1


def test_completion_popup_renders_current_mark_and_light_theme_tools_stay_legible():
    from zettcode.tui import LIGHT
    from zettcode.tui.render import contrast

    items = [CompletionItem("/model", description="choose model", current=True)]
    popup = CompletionPopup(items, max_height=3)
    popup.layout(Rect(0, 0, 32, 1))
    canvas = Canvas(32, 1)
    popup.render(canvas)
    assert "\u2713" in row_text(canvas, 0)

    # Light theme web_search and ask_user must maintain strong contrast on light surfaces.
    assert contrast(LIGHT.tools.web_search, LIGHT.surface) >= 4.5
    assert contrast(LIGHT.tools.ask_user, LIGHT.surface) >= 4.0
    assert LIGHT.surface != "#ffffff" and LIGHT.surface_alt != LIGHT.surface


def test_completion_popup_renders_immediately_when_scrolled_list_shrinks():
    pop = CompletionPopup([CompletionItem(f"/cmd{i}", description=f"d{i}") for i in range(10)], max_height=3)
    pop.layout(Rect(0, 0, 40, 3))
    pop.move(9)
    pop.render(Canvas(40, 3))
    assert pop.top == 7

    pop.set_items([CompletionItem("/a"), CompletionItem("/b")])
    canvas = Canvas(40, 3)
    pop.render(canvas)
    assert pop.top == 0
    assert "/a" in row_text(canvas, 0)
    assert "/b" in row_text(canvas, 1)


def test_completion_popup_budgets_and_renders_current_mark_at_preferred_size():
    cases = [
        ([CompletionItem("/a", current=True)], ("\u2713",)),
        ([CompletionItem("/a", current=True, type="cmd")], ("\u2713", "[cmd]")),
        ([CompletionItem("/a", current=True, description="hello")], ("hello", "\u2713")),
    ]
    for items, expected in cases:
        pop = CompletionPopup(items)
        size = pop.preferred_size()
        pop.layout(Rect(0, 0, size.width, size.height))
        canvas = Canvas(size.width, size.height)
        pop.render(canvas)
        rendered = row_text(canvas, 0)
        for token in expected:
            assert token in rendered, (items, size, rendered)


def test_list_page_draws_a_subtitle_and_gives_it_a_row_of_its_own():
    """A page with a second fact to name spends one row on it, and the list moves down.

    The context report is the caller: it names the file the session is stored in
    under its title, which must not push the rows off the page or overlap them.
    """
    plain = ListPage([ListItem(f"item-{index}", f"row {index}") for index in range(4)], title="Title")
    Harness(plain, width=44, height=12).render()
    page = ListPage(
        [ListItem(f"item-{index}", f"row {index}") for index in range(4)],
        title="Title",
        subtitle="~/.zettcode/sessions/api/0192/data.jsonl",
    )
    lines = Harness(page, width=44, height=12).render().text.splitlines()

    assert page.subtitle in [line.strip() for line in lines]
    assert lines.index(next(line for line in lines if "~/.zettcode" in line)) < lines.index(
        next(line for line in lines if "row 0" in line)
    )
    assert page.list.rect.y == plain.list.rect.y + 1
    assert page.list.rect.height == plain.list.rect.height - 1


def test_a_label_honours_the_alignment_it_is_given():
    """`Text` forwards the alignment the layout implements instead of narrowing it.

    Every value but ``"right"`` used to fall back to left, so ``"center"`` — which
    `layout_rich_lines` has always supported — was silently a left-aligned label.
    A value the layout does not know raises, so a misspelling is not a surprise at
    paint time either.
    """
    centring = Text("middle", align="center")
    harness = Harness(centring, width=20, height=1)

    line = harness.render().text.splitlines()[0]

    assert line.strip() == "middle"
    assert line.index("middle") == (20 - len("middle")) // 2, "centred by its left padding"

    with pytest.raises(ValueError, match="alignment"):
        Text("middle", align="middle")


def test_list_page_shows_a_title_scrolls_and_keeps_a_bounded_list():
    page = ListPage(
        [ListItem(f"item-{index}", f"row {index}") for index in range(10)],
        title="Select Item",
        visible_rows=4,
    )
    harness = Harness(page, width=30, height=12)
    text = harness.render().text

    assert "Select Item" in text
    assert "row 0" in text
    assert "esc back" in text
    assert page.list.rect.height == 4

    for _ in range(6):
        harness.press("down")

    assert page.list.selected == 6
    text = harness.render().text
    assert page.list.top > 0
    assert "row 6" in text
    assert "row 0" not in text


def test_list_page_rows_wrap_so_a_key_always_moves_something():
    """Down on the last row reaches the first, and Up on the first reaches the last.

    A picker whose end refuses Down reads as one that ignores the key: the reader
    cannot tell "nothing is below" from "the key did nothing". The slash menu's own
    list has wrapped from the start, and one arrow press is also how a reader gets
    from the first row to the last.
    """
    page = ListPage([ListItem(f"item-{index}", f"row {index}") for index in range(4)], title="Pick")
    harness = Harness(page, width=30, height=12)
    harness.render()

    harness.press("end")
    assert page.list.selected == 3

    harness.press("down")
    assert page.list.selected == 0, "past the last row comes the first"

    harness.press("up")
    assert page.list.selected == 3, "and above the first comes the last"


def test_a_wrapped_move_lands_on_a_row_that_can_be_selected():
    """Wrapping skips a disabled row, as any other move does.

    The context report's list opens on such a row — its heading — so a wrap that
    stopped there would leave the selection nowhere to be.
    """
    page = ListPage(
        [ListItem(None, "heading", disabled=True), *[ListItem(index, f"row {index}") for index in range(3)]],
        title="Pick",
    )
    harness = Harness(page, width=30, height=12)
    harness.render()
    harness.press("end")
    assert page.list.selected == 3

    harness.press("down")

    assert page.list.selected == 1, "the disabled heading is stepped over"
    assert page.list.current.disabled is False


def test_list_page_commits_a_row_and_cancels_on_escape():
    chosen: list[ListItem] = []
    cancelled: list[bool] = []
    page = ListPage(
        [ListItem("a", "alpha"), ListItem("b", "beta")],
        title="Pick",
        on_select=chosen.append,
        on_cancel=lambda: cancelled.append(True),
    )
    harness = Harness(page, width=30, height=12)

    harness.press("enter")

    assert [item.value for item in chosen] == ["a"]

    harness.press("escape")

    assert cancelled == [True]


def test_list_page_without_a_cancel_handler_ignores_escape():
    page = ListPage([ListItem("a", "alpha")], title="Pick")
    harness = Harness(page, width=30, height=12)

    assert harness.press("escape") is False


def test_spinner_advances_with_the_clock_and_holds_a_frame_budget():
    clock = FakeClock()
    spinner = Spinner("working", clock=clock)
    app = TuiApp(spinner, width=20, height=1, clock=clock)
    app.mount()

    spinner.start()

    assert app.scheduler.animating is True
    assert spinner.frame == DEFAULT_FRAMES[0]
    clock.now = 0.12
    assert spinner.frame == DEFAULT_FRAMES[1]

    spinner.stop()

    assert app.scheduler.animating is False
    assert spinner.frame == DEFAULT_FRAMES[0]


def test_reduced_motion_suppresses_decorative_animation():
    clock = FakeClock()
    spinner = Spinner("working", clock=clock)
    app = TuiApp(spinner, width=20, height=1, clock=clock, reduced_motion=True)
    app.mount()

    spinner.start()

    assert app.scheduler.animating is False
    clock.now = 5.0
    assert spinner.frame == DEFAULT_FRAMES[0]


def test_progress_bar_fills_proportionally():
    bar = ProgressBar(0.5, label="")
    bar.layout(Rect(0, 0, 10, 1))
    canvas = Canvas(10, 1)

    bar.render(canvas)

    assert row_text(canvas, 0) == "\u2588" * 5 + "\u2591" * 5


def test_toast_expires_on_the_clock_and_dismisses_its_screen():
    clock = FakeClock()
    calls: list[str] = []
    app = TuiApp(Label("base"), width=20, height=5, clock=clock)
    app.mount()
    toast = Toast("saved", duration=2.0, clock=clock)
    app.push_screen(Screen(centered(toast, vertical="end"), name="toast", modal=True))

    assert toast.expired is False
    clock.now = 1.0
    assert toast.expired is False
    assert toast.remaining == 1.0
    app.tick()
    assert len(app.screens) == 2
    clock.now = 2.0
    assert toast.expired is True
    app.tick()

    assert len(app.screens) == 1

    handled = Toast("again", duration=0.0, clock=clock, on_expire=lambda: calls.append("expired"))
    app.push_screen(Screen(centered(handled), modal=True))
    app.tick()

    assert calls == ["expired"]
    assert len(app.screens) == 2


def test_toast_respects_injected_clock_in_live_event_loop_and_cancels_timer_on_unmount():
    import asyncio

    async def scenario() -> None:
        now = [0.0]
        calls: list[str] = []
        app = TuiApp(Label("base"), width=20, height=5, clock=lambda: now[0])
        app.mount()
        toast = Toast("saved", duration=0.02, clock=lambda: now[0], on_expire=lambda: calls.append("expired"))
        app.push_screen(Screen(centered(toast, vertical="end"), modal=True))
        await asyncio.sleep(0.06)
        assert toast.expired is False
        assert calls == []

        wall = Toast("wall", duration=5.0, on_expire=lambda: calls.append("wall"))
        app.push_screen(Screen(centered(wall, vertical="end"), modal=True))
        assert wall._timer is not None
        app.pop_screen()
        assert wall._timer is None

        # A toast that expires while covered by another screen must dismiss once uncovered.
        covered = Toast("covered", duration=0.02, on_expire=None)
        app.push_screen(Screen(centered(covered, vertical="end"), name="toast", modal=True))
        app.push_screen(Screen(centered(Label("page"), vertical="end"), name="page", modal=True))
        await asyncio.sleep(0.06)
        assert covered.expired is True
        assert covered._dismissed is False
        app.pop_screen()
        app.tick()
        assert all(screen.name != "toast" for screen in app.screens)

    asyncio.run(scenario())


def test_dialog_moves_between_actions_and_cancels():
    calls: list[str] = []
    dialog = Dialog(
        Label("body"),
        title="Confirm",
        actions=(DialogAction("Yes", lambda: calls.append("yes")), DialogAction("No", lambda: calls.append("no"))),
        on_cancel=lambda: calls.append("cancel"),
    )
    harness = Harness(dialog, width=30, height=8)
    app = harness.app
    app.push_screen(Screen(centered(dialog), name="dialog", modal=True))

    harness.press("right")
    harness.press("enter")

    assert calls == ["no"]
    assert dialog.action_index == 1

    harness.press("escape")

    assert calls == ["no", "cancel"]


def test_confirm_dialog_centers_with_scrim_and_handles_keys_and_mouse():
    calls: list[str] = []
    controls: list[str] = []
    dialog = ConfirmDialog(
        "2 active session(s) running. Cancel them and exit?",
        title="Exit ZettCode",
        tone="warning",
        default_index=1,
        actions=(
            ConfirmAction("Cancel runs & exit", lambda: calls.append("exit"), tone="danger"),
            ConfirmAction("Stay", lambda: calls.append("stay"), tone="primary"),
        ),
        on_cancel=lambda: calls.append("cancel"),
    )
    app = TuiApp(Label("base background text"), width=100, height=28)
    app.set_control_handler(controls.append)
    app.mount()
    app.push_screen(Screen(centered(dialog, scrim=True), name="confirm", modal=True))

    canvas = app.render()
    # Card is strictly centered inside the 100x28 terminal, never stretched full-screen.
    assert dialog.rect.x > 0
    assert dialog.rect.y > 0
    assert dialog.rect.x + dialog.rect.width < 100
    assert dialog.rect.y + dialog.rect.height < 28
    assert canvas.cell_at(dialog.rect.x, dialog.rect.y).character == "╭"
    assert canvas.cell_at(dialog.rect.x, dialog.rect.y + dialog.rect.height - 1).character == "╰"
    # Backdrop cells outside the card are dimmed; cells inside the card remain crisp.
    assert canvas.cell_at(0, 0).style.dim is True
    assert canvas.cell_at(dialog.rect.x + 2, dialog.rect.y + 1).style.dim is False
    assert app.focused_widget() is dialog
    assert dialog.action_index == 1

    # Keyboard navigation & confirmation.
    app.dispatch(KeyEvent(key="left"))
    assert dialog.action_index == 0
    app.dispatch(KeyEvent(key="enter"))
    assert calls == ["exit"]

    # Escape cancels.
    app.dispatch(KeyEvent(key="escape"))
    assert calls == ["exit", "cancel"]

    # Mouse hover sets pointer cursor and leaving onto overlay scrim clears hover & cursor.
    by, bx0, bx1, idx = dialog._button_hitboxes[1]
    assert idx == 1
    app.dispatch(MouseEvent(action=MouseAction.MOVE, x=bx0 + 1, y=by, button=3))
    assert dialog._hovered_index == 1
    assert any("pointer" in seq for seq in controls)

    app.dispatch(MouseEvent(action=MouseAction.MOVE, x=0, y=0, button=3))
    assert dialog._hovered_index is None
    assert controls[-1] == "\x1b]22;\x1b\\"

    # Default index auto-selects the first non-danger action, and tiny unreadable screens refuse danger confirms.
    danger_calls: list[str] = []
    guarded = ConfirmDialog(
        "Delete everything?",
        title="Delete",
        tone="danger",
        actions=(
            ConfirmAction("Delete", lambda: danger_calls.append("delete"), tone="danger"),
            ConfirmAction("Cancel", lambda: danger_calls.append("cancel")),
        ),
    )
    assert guarded.action_index == 1  # Safe Cancel selected by default
    tiny_app = TuiApp(Label("bg"), width=30, height=4)
    tiny_app.mount()
    tiny_app.push_screen(Screen(centered(guarded, scrim=True), name="confirm", modal=True))
    tiny_app.render()
    guarded.action_index = 0
    tiny_app.dispatch(KeyEvent(key="enter"))
    assert danger_calls == []

    # Mouse click activates the clicked pill button directly.
    app.dispatch(MouseEvent(action=MouseAction.DOWN, x=bx0 + 1, y=by, button=0))
    assert dialog.action_index == 1
    assert calls == ["exit", "cancel", "stay"]


def test_a_narrow_confirm_dialog_moves_only_over_the_buttons_it_drew():
    calls: list[str] = []
    names = ("first", "second", "third")
    dialog = ConfirmDialog(
        "Permanently delete session 'Pagination for /users' and its saved history?",
        title="Delete session",
        actions=(
            ConfirmAction("Cancel run & delete", lambda: calls.append(names[0])),
            ConfirmAction("Delete", lambda: calls.append(names[1])),
            ConfirmAction("Keep", lambda: calls.append(names[2])),
        ),
        on_cancel=lambda: calls.append("cancel"),
    )
    app = TuiApp(Label("bg"), width=40, height=14)
    app.mount()
    app.push_screen(Screen(centered(dialog, scrim=True), name="confirm", modal=True))
    app.render()
    drawn = sorted(dialog._rendered_action_indices)
    assert 0 < len(drawn) < len(dialog.actions), "the narrow screen must clip at least one button"

    for _ in range(len(dialog.actions) + 2):
        app.dispatch(KeyEvent(key="right"))
        assert dialog.action_index in drawn
    for _ in range(len(dialog.actions) + 2):
        app.dispatch(KeyEvent(key="left"))
        assert dialog.action_index in drawn

    # Enter runs the button the reader can see, never one that was clipped.
    app.dispatch(KeyEvent(key="enter"))
    assert calls == [names[dialog.action_index]]


def test_text_area_edits_wraps_and_reports_the_cursor():
    area = TextArea(prompt="\u203a ")
    harness = Harness(area, width=20, height=3)

    assert harness.focused_widget() is area
    harness.write("hi")

    assert area.text == "hi"
    assert harness.render().cursor == Point(4, 0)

    harness.press("alt_enter")
    harness.write("there")

    assert area.text == "hi\nthere"
    assert area.preferred_height(20) == 2


def test_text_area_surface_paints_a_band_with_its_prompt_flush_left():
    area = TextArea(prompt="\u203a ", placeholder="Ask anything", surface=True)
    harness = Harness(area, width=24, height=3)
    canvas = harness.app.render()

    assert area.preferred_height(24) == 3
    assert {cell.style.background for row in canvas.cells for cell in row} == {DARK.surface_alt}
    # The prompt sits in the band's first cell — the column a transcript's own
    # arrows are drawn in — so the draft starts one prompt further in.
    assert canvas.cells[1][0].character == "\u203a"
    assert area.cursor() == Point(2, 1)

    harness.write("hello")
    canvas = harness.app.render()
    assert "".join(cell.character for cell in canvas.cells[1]).strip() == "\u203a hello"


def test_text_area_keeps_word_editing_undo_and_yank():
    area = TextArea()
    harness = Harness(area, width=30, height=3)
    harness.write("alpha beta")

    harness.press("ctrl_w")
    assert area.text == "alpha "

    harness.press("ctrl_y")
    assert area.text == "alpha beta"

    harness.press("ctrl_z")
    assert area.text == "alpha "

    harness.press("ctrl_a")
    harness.press("ctrl_k")
    assert area.text == ""
    harness.press("ctrl_y")
    assert area.text == "alpha "

    harness.press("ctrl_end")
    harness.press("ctrl_left")
    assert area.position == 0


def test_text_area_submits_recalls_history_and_respects_rejection():
    submitted: list[str] = []
    area = TextArea(on_submit=lambda value: submitted.append(value))
    harness = Harness(area, width=30, height=3)

    harness.write("first task")
    harness.press("enter")

    assert submitted == ["first task"]
    assert area.text == ""
    assert area.history == ("first task",)

    harness.press("up")
    assert area.text == "first task"
    harness.press("down")
    assert area.text == ""

    rejecting = TextArea(on_submit=lambda value: False)
    rejecting_harness = Harness(rejecting, width=30, height=3)
    rejecting_harness.write("keep me")
    rejecting_harness.press("enter")

    assert rejecting.text == "keep me"
    assert rejecting.history == ()


def test_text_area_cycles_completions_and_layouts_wrapped_input():
    area = TextArea(completions=("/clear", "/close", "/quit"))
    harness = Harness(area, width=30, height=3)
    harness.write("/cl")

    assert len(area.completion_candidates()) == 2
    harness.press("tab")
    assert area.text == "/clear"
    harness.press("tab")
    assert area.text == "/close"
    harness.press("backtab")
    assert area.text == "/clear"

    assert layout_input("123", 3, 5, 2) == (["123", ""], (1, 0))


def test_a_plain_text_area_pastes_literally():
    """The editor itself has no opinion about where text came from."""
    area = TextArea()

    Harness(area, width=60, height=6).paste("x" * 5000)

    assert area.text == "x" * 5000
    assert area.value == area.text


def test_overlay_scrim_dims_both_halves_of_half_block_pixel_sprites():
    """Half-block sprites (like the companion pet) must dim fg and bg uniformly under a modal scrim."""
    from zettcode.tui.core.widget import Widget
    from zettcode.tui.render import Canvas, Style

    class _PixelBox(Widget):
        def render(self, canvas: Canvas) -> None:
            canvas.set_cell(0, 0, "▀", Style(foreground="#5098e8", background="#5098e8"))
            canvas.set_cell(1, 0, "▄", Style(foreground="#5098e8", background=None))

    app = TuiApp(_PixelBox(), width=60, height=20)
    app.mount()
    dialog = ConfirmDialog(
        "Cancel active runs and exit?",
        title="Exit ZettCode",
        actions=(ConfirmAction("Stay", lambda: None, tone="primary"),),
    )
    app.push_screen(Screen(centered(dialog, scrim=True), name="confirm", modal=True))
    canvas = app.render()
    pixel = canvas.cell_at(0, 0).style
    # Same colour in top and bottom halves must remain identical after dimming, without SGR dim mismatch.
    assert pixel.foreground is not None and pixel.background is not None
    assert pixel.foreground == pixel.background
    assert pixel.foreground != "#5098e8"
    assert pixel.dim is False
    # Single-half cell (no background) is also blended toward the backdrop rather than flattened to muted grey.
    edge = canvas.cell_at(1, 0).style
    assert edge.foreground is not None and edge.foreground != "#5098e8"
    assert edge.dim is True


def test_focus_next_skips_non_interactive_toast_layer():
    from zettcode.tui.layout import Slot, VBox

    first = TextArea(prompt="> ")
    second = TextArea(prompt="> ")
    app = TuiApp(VBox([Slot(first), Slot(second)]), width=40, height=10)
    app.mount()
    assert app.focused_widget() is first
    app.push_screen(Screen(Toast("Saved"), name="toast", modal=False, interactive=False))
    app.focus_next(1)
    assert app.focused_widget() is second
    # Popping the non-interactive toast must not yank focus back to ``first``.
    app.pop_screen()
    assert app.focused_widget() is second

    # Pushing a non-interactive screen that happens to contain a focusable widget must not steal focus.
    app.push_screen(Screen(TextArea(prompt="> "), name="passive", modal=False, interactive=False))
    assert app.focused_widget() is second
    app.pop_screen()
    assert app.focused_widget() is second

    # Removing a modal buried under a non-interactive toast restores focus to the base layer.
    modal_input = TextArea(prompt="> ")
    modal_screen = Screen(modal_input, name="modal", modal=True, interactive=True)
    app.push_screen(modal_screen)
    assert app.focused_widget() is modal_input
    app.push_screen(Screen(Toast("Notice"), name="toast", modal=False, interactive=False))
    assert app.remove_screen(modal_screen)
    assert app.focused_widget() is second


def test_textarea_click_places_cursor_and_completion_click_selects():
    area = TextArea(prompt="> ")
    area.set_text("hello world")
    area.layout(Rect(0, 0, 30, 3))
    app = TuiApp(area, width=30, height=3)
    app.mount()
    app.dispatch(MouseEvent(x=5, y=0, action=MouseAction.DOWN, button=0))
    assert area.position == 3

    # Surface padding bottom row clamps to the last visible row rather than jumping offscreen.
    surfaced = TextArea(prompt="> ", surface=True)
    surfaced.set_text("line0\nline1\nline2\nline3")
    surfaced.position = len("line0")
    surfaced.layout(Rect(0, 0, 30, 3))
    app_surf = TuiApp(surfaced, width=30, height=3)
    app_surf.mount()
    app_surf.dispatch(MouseEvent(x=2, y=2, action=MouseAction.DOWN, button=0))
    assert surfaced.position <= len("line0")

    picked: list[str] = []
    popup = CompletionPopup(
        [CompletionItem("/help"), CompletionItem("/model")],
        on_select=lambda item: picked.append(item.value),
    )
    popup.layout(Rect(0, 0, 20, 4))
    app2 = TuiApp(popup, width=20, height=4)
    app2.mount()
    assert app2.dispatch(MouseEvent(x=2, y=1, action=MouseAction.DOWN, button=0))
    assert picked == ["/model"]


def test_list_page_fuzzy_filter_and_click_activation():
    from zettcode.tui.widgets.list_page import ListPage

    picked: list[object] = []
    page = ListPage(
        [
            ListItem("hdr", "zett header", "", disabled=True),
            ListItem("ws1", "alpha workspace", "first"),
            ListItem("ws2", "zettcode repo", "second"),
        ],
        title="Switch",
        on_select=lambda item: picked.append(item.value),
        filterable=True,
        activate_on_click=True,
    )
    from zettcode.tui.core.events import TextEvent

    harness = Harness(page, width=40, height=10)
    # Control characters are stripped and disabled top matches are skipped when selecting.
    harness.dispatch(TextEvent(text="z\x00e"))
    assert page._filter_query == "ze"
    assert page.list.items[page.list.selected].value == "ws2"
    # Filtering to only disabled items clears selection to -1 instead of highlighting a disabled row.
    harness.dispatch(TextEvent(text="tt header"))
    assert [item.value for item in page.list.items] == ["hdr"]
    assert page.list.selected == -1
    harness.press("ctrl_u")
    harness.dispatch(TextEvent(text="zcr"))
    assert [item.value for item in page.list.items] == ["ws2"]
    harness.click(page.list.rect.x + 2, page.list.rect.y)
    assert picked == ["ws2"]
