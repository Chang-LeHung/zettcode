"""Tests for the render layer: color depth, Unicode text, and canvases."""

from dataclasses import replace
from io import StringIO

import pytest

from zettcode.tui import Canvas, ColorDepth, DifferentialRenderer, Span, Style, TextLine
from zettcode.tui.capabilities import (
    detect_capabilities,
    detect_color_depth,
    detect_reduced_motion,
    detect_unicode,
)
from zettcode.tui.render import (
    SweepSpan,
    blend,
    cell_glyph,
    character_width,
    count_wrapped_rows,
    display_width,
    encode_style,
    expand_span_tabs,
    expand_tabs,
    inset_line,
    layout_rich_lines,
    parse_hex,
    rgb_to_ansi16,
    rgb_to_ansi256,
    slice_columns,
    sweep_spans,
    truncate,
    truncate_spans,
    wrap_columns,
    wrap_spans,
    wrap_styled_words,
)
from zettcode.tui.render.renderer import _changed_bounds


def test_rich_lines_wrap_styled_cjk_and_preserve_hanging_indents():
    lines = (TextLine((Span("  · ", Style(foreground="#abcdef")), Span("汉字abcd", Style(bold=True))), metadata=4),)

    rows = layout_rich_lines(lines, 8)

    assert [row.text for row in rows] == ["  · 汉字", "    abcd"]
    assert rows[0].spans[-1].style.bold
    assert rows[1].spans[-1].style.bold
    assert all(display_width(row.text) <= 8 for row in rows)


def test_rich_lines_align_and_truncate_without_losing_styles():
    red = Style(foreground="#ff0000")
    blue = Style(foreground="#0000ff")
    lines = (TextLine((Span("ab", red), Span("汉字", blue))),)

    assert layout_rich_lines(lines, 10, align="right")[0].text == "    ab汉字"
    clipped = layout_rich_lines(lines, 5, wrap=False)[0]
    assert clipped.text == "ab汉…"
    assert clipped.spans[0].style == red
    assert clipped.spans[-1].style == blue
    assert display_width(clipped.text) == 5
    assert inset_line(TextLine(), 2) == TextLine()


def test_span_and_text_line_own_display_width_and_single_line_layout():
    first = Span("汉字", Style(foreground="#ff0000"))
    second = Span("ok", Style(bold=True))
    line = TextLine((first, second))

    assert first.width == 4
    assert line.width == 6
    assert [row.text for row in line.layout(4)] == ["汉字", "ok"]
    assert line.layout(8, align="right")[0].text == "  汉字ok"


def test_rich_lines_clip_wide_characters_when_less_than_two_columns_remain():
    row = TextLine((Span("  · ", Style(foreground="#abcdef")), Span("中文字", Style(bold=True))), metadata=4)

    for width in (1, 2, 3):
        lines = layout_rich_lines((row,), width)
        assert all(display_width(line.text) <= width for line in lines)
        assert all(line.text for line in lines)


def test_color_depth_encodes_truecolor_256_16_and_mono():
    red = Style(foreground="#ff0000", bold=True)

    assert encode_style(red, ColorDepth.TRUECOLOR) == "\x1b[0;1;38;2;255;0;0m"
    assert encode_style(red, ColorDepth.ANSI256) == "\x1b[0;1;38;5;196m"
    assert encode_style(red, ColorDepth.ANSI16) == "\x1b[0;1;91m"
    assert encode_style(red, ColorDepth.MONO) == "\x1b[0;1m"
    assert encode_style(Style(background="#000000"), ColorDepth.ANSI16) == "\x1b[0;40m"
    assert encode_style(Style(foreground="#ffffff"), ColorDepth.ANSI16) == "\x1b[0;97m"


def test_attributes_are_encoded_with_their_own_codes():
    """Every attribute a Style carries has an SGR code, strike included."""
    styled = Style(foreground="#ff0000", bold=True, italic=True, dim=True, strike=True, reverse=True)

    assert encode_style(styled, ColorDepth.TRUECOLOR) == "\x1b[0;1;2;3;9;7;38;2;255;0;0m"
    assert encode_style(Style(strike=True), ColorDepth.MONO) == "\x1b[0;9m"


def test_palette_lookup_picks_the_nearest_index():
    assert parse_hex("#ff0000") == (255, 0, 0)
    assert parse_hex("bogus") is None
    assert parse_hex("#fff") is None
    assert rgb_to_ansi16(255, 0, 0) == 9
    # The first sixteen entries alias the terminal's theme, so 256-colour output
    # is always drawn from the fixed cube and grey ramp above them.
    assert rgb_to_ansi256(255, 255, 255) == 231
    assert rgb_to_ansi256(230, 233, 231) == 254
    assert rgb_to_ansi256(95, 95, 95) == 59
    assert rgb_to_ansi256(128, 128, 128) == 244


def test_blend_walks_between_two_colours_and_survives_a_bad_palette():
    assert blend("#000000", "#ffffff", 0) == "#000000"
    assert blend("#000000", "#ffffff", 1) == "#ffffff"
    assert blend("#000000", "#ffffff", 0.5) == "#808080"
    # Clamped, and unusable input falls back to the first colour rather than
    # failing a repaint.
    assert blend("#000000", "#ffffff", 2) == "#ffffff"
    assert blend("#123456", "#ffffff", -1) == "#123456"
    assert blend("not-a-colour", "#ffffff", 0.5) == "not-a-colour"


def test_sweep_spans_moves_the_bright_end_left_to_right():
    label = SweepSpan("abcdef", Style(foreground="#111111"), peak=Style(foreground="#999999"), ramp=2)

    def peak_column(step: int) -> int:
        column = 0
        for span in sweep_spans(label, step):
            if span.style.foreground == "#999999":
                return column
            column += display_width(span.text)
        return -1

    # Off the text at first, then one column per step, then off the right end.
    assert peak_column(0) == -1
    assert [peak_column(step) for step in (2, 3, 4)] == [0, 1, 2]
    assert peak_column(label.travel - 1) == -1
    assert peak_column(label.travel + 2) == 0


def test_sweep_spans_keeps_the_text_and_merges_equal_runs():
    label = SweepSpan("wide 字符", Style(foreground="#111111"), peak=Style(foreground="#999999"), ramp=3)
    ramp_colours = {blend("#111111", "#999999", amount) for amount in (0, 0.25, 0.5, 0.75, 1)}

    for step in range(label.travel):
        spans = sweep_spans(label, step)

        assert "".join(span.text for span in spans) == label.text
        assert all(spans[index].style != spans[index + 1].style for index in range(len(spans) - 1))
        # The ramp never darkens the text: every run sits between the resting
        # colour and the peak, never below the resting one.
        assert {span.style.foreground for span in spans} <= ramp_colours
    assert all(rgb_to_ansi256(*rgb) >= 16 for rgb in [(0, 0, 0), (255, 0, 0), (205, 205, 205)])


def test_capability_detection_reads_the_environment():
    assert detect_color_depth({}) is ColorDepth.ANSI16
    assert detect_color_depth({"TERM": "xterm-256color"}) is ColorDepth.ANSI256
    assert detect_color_depth({"COLORTERM": "truecolor"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"TERM": "xterm-direct"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"TERM": "dumb"}) is ColorDepth.MONO
    assert detect_color_depth({"NO_COLOR": "1", "COLORTERM": "truecolor"}) is ColorDepth.MONO
    assert detect_unicode({"LANG": "en_US.UTF-8"}) is True
    assert detect_unicode({"LANG": "C"}) is False
    assert detect_capabilities({"COLORTERM": "truecolor", "LANG": "en_US.UTF-8"}).truecolor is True
    assert detect_reduced_motion({}) is False
    assert detect_reduced_motion({"ZETTCODE_REDUCED_MOTION": "1"}) is True
    assert detect_reduced_motion({"NO_MOTION": "1"}) is True


def test_character_width_counts_wide_combining_and_unsafe_glyphs():
    assert character_width("a") == 1
    assert character_width("中") == 2
    assert character_width("\u0301") == 0
    assert character_width("\x1b") == 1
    assert cell_glyph("\x1b") == ("\ufffd", 1)
    assert display_width("a中") == 3


def test_text_clamping_and_wrapping_respect_columns():
    assert slice_columns("abcdef", 1, 3) == "bc"
    # A wide glyph that overlaps the range is kept whole rather than split.
    assert slice_columns("中ab", 0, 2) == "中"
    assert slice_columns("a中b", 1, 3) == "中"
    assert truncate("abc", 5) == "abc"
    assert truncate("abcdef", 4) == "abc\u2026"
    assert truncate("abcdef", 0) == ""
    assert wrap_columns("abcdef", 2) == ["ab", "cd", "ef"]
    assert wrap_columns("a中b", 2) == ["a", "中", "b"]


def test_tab_expansion_aligns_to_stops_and_keeps_styles():
    assert expand_tabs("a\tb") == "a   b"
    assert expand_tabs("\tx", start_column=2) == "  x"
    assert expand_span_tabs((Span("a"), Span("\tb"))) == (Span("a"), Span("   b"))


def test_wrap_spans_breaks_rows_without_splitting_styles():
    rows = wrap_spans((Span("abcdef"),), 2)

    assert [[span.text for span in row] for row in rows] == [["ab"], ["cd"], ["ef"]]

    styled = wrap_spans((Span("ab", Style(bold=True)), Span("cd", Style(italic=True))), 10)

    assert [(span.text, span.style.bold, span.style.italic) for span in styled[0]] == [
        ("ab", True, False),
        ("cd", False, True),
    ]
    assert wrap_spans((), 10) == [()]


def test_wrap_styled_words_honors_continuation_width_without_splitting_tokens():
    def texts(rows: list[tuple[Span, ...]]) -> list[str]:
        return ["".join(span.text for span in row) for row in rows]

    # By default every row wraps at the same budget.
    assert texts(wrap_styled_words((Span("alpha beta gamma delta"),), 12)) == ["alpha beta", "gamma delta"]
    # Continuation rows take the narrower hanging-indent budget and keep word breaks.
    assert texts(wrap_styled_words((Span("prefix alpha beta gamma delta"),), 14, continuation_width=10)) == [
        "prefix alpha",
        "beta gamma",
        "delta",
    ]
    # An overlong token is hard-wrapped without gaining a space at the break.
    assert texts(wrap_styled_words((Span("x 0123456789abcdef"),), 14, continuation_width=10)) == [
        "x",
        "0123456789",
        "abcdef",
    ]
    # A token starting the first row claims the wider first-row budget only.
    assert texts(wrap_styled_words((Span("0123456789abcdefghij"),), 14, continuation_width=10)) == [
        "0123456789abcd",
        "efghij",
    ]


def test_canvas_tracks_wide_glyph_continuation_cells():
    canvas = Canvas(4, 1)

    consumed = canvas.draw_text(0, 0, "中a")

    assert consumed == 3
    assert canvas.cells[0][0].character == "中"
    assert canvas.cells[0][1].continuation is True
    assert canvas.cells[0][2].character == "a"


def test_canvas_restyle_changes_styles_without_touching_glyphs():
    canvas = Canvas(5, 1)
    canvas.draw_text(0, 0, "abcde")

    canvas.restyle(1, 0, 3, lambda style: replace(style, reverse=True))

    assert "".join(cell.character for cell in canvas.cells[0]) == "abcde"
    assert [cell.style.reverse for cell in canvas.cells[0]] == [False, True, True, True, False]


def test_renderer_downgrades_color_to_the_terminal_depth():
    output = StringIO()
    renderer = DifferentialRenderer(output, color_depth=ColorDepth.ANSI256)
    canvas = Canvas(8, 1)
    canvas.draw_text(0, 0, "red", Style(foreground="#ff0000"))

    renderer.render(canvas)

    frame = output.getvalue()
    assert "38;5;196" in frame
    assert "38;2;" not in frame

    output.seek(0)
    output.truncate()
    mono = DifferentialRenderer(output, color_depth=ColorDepth.MONO)
    mono.render(canvas)

    assert "38;2;" not in output.getvalue()
    assert "38;5;" not in output.getvalue()


def test_changed_bounds_covers_the_whole_row_without_a_previous_frame():
    canvas = Canvas(4, 1)

    assert _changed_bounds(canvas.cells[0], None) == (0, 3)


def test_changed_bounds_reports_an_empty_range_for_identical_rows():
    """The repaint window is a pure function, so its edges are tested directly."""
    canvas = Canvas(4, 1)
    canvas.set_cell(1, 0, "\u4f60")

    start, end = _changed_bounds(canvas.cells[0], list(canvas.cells[0]))

    assert end < start


def test_changed_bounds_reaches_back_to_the_leader_of_a_wide_glyph():
    before = Canvas(4, 1)
    before.set_cell(1, 0, "\u4f60")
    after = Canvas(4, 1)
    after.set_cell(1, 0, "\u4f60")
    after.set_cell(2, 0, "X")  # an overlay painting over the glyph's tail

    # Column 2 alone changed, but starting there would leave half a glyph.
    assert _changed_bounds(after.cells[0], before.cells[0]) == (1, 2)


def test_changed_bounds_reaches_forward_to_the_tail_of_a_wide_glyph():
    before = Canvas(4, 1)
    before.set_cell(1, 0, "\u4f60")
    after = Canvas(4, 1)
    after.set_cell(1, 0, "\u4f60")
    # Restyling skips continuation cells, so only the leader differs.
    after.restyle(1, 0, 1, lambda style: replace(style, reverse=True))

    assert _changed_bounds(after.cells[0], before.cells[0]) == (1, 2)


def test_an_aligned_line_keeps_its_margin_unstyled_so_a_filled_run_stays_a_pill():
    """The margin of a centred or right-aligned line is empty, not a copy of the first run.

    A continuation row wants the indent in its own style (it belongs to the list item), so
    ``inset_line`` gives it that. Alignment is not that: a run with a background would drag the
    fill across the whole margin and turn a pill into a stripe from the screen's edge.
    """
    from zettcode.tui.render import Span, Style, TextLine
    from zettcode.tui.render.rich_text import layout_rich_lines

    filled = Style(foreground="#ffffff", background="#4a5f52")
    line = TextLine((Span(" ok ", filled),))

    for align, margin in (("center", 8), ("right", 16)):
        (row,) = layout_rich_lines([line], 20, align=align)
        assert [span.text for span in row.spans] == [" " * margin, " ok "]
        assert row.spans[0].style.background is None, f"the {align} margin has no fill"
        assert row.spans[1].style == filled, "the run keeps its own"


def test_a_continuation_row_still_takes_its_indent_in_the_style_of_its_run():
    """What ``inset_line`` is for, and why alignment does not share it."""
    from zettcode.tui.render import Span, Style, TextLine
    from zettcode.tui.render.rich_text import inset_line

    styled = Style(foreground="#aaaaaa", bold=True)

    row = inset_line(TextLine((Span("item", styled),)), 2)

    assert row.spans[0] == Span("  item", styled)


def test_truncation_never_spends_a_column_the_budget_does_not_have():
    """A wide glyph that would straddle the cut is left out, not kept whole at one column over.

    One column over is not cosmetic: the ellipsis is appended after the cut, so the line ends up
    wider than the column it was cut for and every column after it on that row shifts right.
    """
    title = "档位切换滑动动画代码"

    for width in range(1, 13):
        cut = truncate(title, width)
        assert display_width(cut) <= width, (width, cut)
    assert truncate(title, 11) == "档位切换滑\u2026"
    assert truncate("abcdef", 4) == "abc\u2026"


def test_style_instances_are_interned_replaceable_copyable_and_bounded(monkeypatch):
    from copy import copy

    from zettcode.tui.render import style as style_module

    first = Style(foreground="#123456", bold=True)
    assert Style(foreground="#123456", bold=True) is first
    assert Style("#123456", None, True) is first, "positional construction still matches keyword construction"
    assert replace(first, bold=False) is Style(foreground="#123456", bold=False)
    assert copy(first) is first
    assert hash(first) == hash(Style(foreground="#123456", bold=True))

    class Tinted(Style):
        pass

    assert type(Style(foreground="#a1b2c3")) is Style
    tinted = Tinted(foreground="#a1b2c3")
    assert type(tinted) is Tinted, "a subclass never receives a cached base instance"
    assert type(Style(foreground="#a1b2c3")) is Style, "and a subclass never poisons the base cache"
    assert Tinted(foreground="#a1b2c3") is not tinted
    assert tinted == Style(foreground="#a1b2c3") and hash(tinted) == hash(Style(foreground="#a1b2c3"))

    monkeypatch.setattr(style_module, "_STYLE_CACHE_LIMIT", 2)
    style_module._STYLE_CACHE.clear()
    try:
        style_module.Style(foreground="#000001")
        style_module.Style(foreground="#000002")
        third = style_module.Style(foreground="#000003")
        assert len(style_module._STYLE_CACHE) <= 2
        assert style_module.Style(foreground="#000003") is third
    finally:
        style_module._STYLE_CACHE.clear()


def test_span_and_text_line_widths_are_cached_on_the_immutable_value():
    span = Span("汉a", Style(bold=True))
    line = TextLine((span, Span("bc")))

    assert span.width == 3
    assert span._width == 3
    assert line.width == 5
    assert line._width == 5
    assert line == TextLine((Span("汉a", Style(bold=True)), Span("bc")))
    assert hash(line) == hash(TextLine((Span("汉a", Style(bold=True)), Span("bc"))))
    assert Span("汉a", Style(bold=True))._width is None, "equality and hashing never depend on the cached width"

    changed = replace(span, text="ab")
    assert changed._width is None and changed.width == 2
    widened = replace(line, spans=(Span("汉a"), Span("bcd")))
    assert widened._width is None and widened.width == 6


def test_left_aligned_non_wrapping_layout_takes_the_fast_path_without_changing_rows():
    lines = (
        TextLine((Span("abcdef", Style(bold=True)),), metadata=4),
        TextLine((Span("汉字", Style(foreground="#ff0000")),)),
        TextLine(),
    )
    for width in (-1, 0, 1, 2, 3, 5, 10):
        rows = layout_rich_lines(lines, width, wrap=False)
        assert rows == (() if width <= 0 else tuple(TextLine(truncate_spans(line.spans, width)) for line in lines))
        assert all(display_width(row.text) <= max(0, width) for row in rows)
    assert layout_rich_lines((TextLine((Span("ab", Style()),)),), 6, wrap=False, align="right")[0].text == "    ab"
    with pytest.raises(ValueError, match="Unknown alignment"):
        layout_rich_lines(lines, 6, wrap=False, align="middle")  # type: ignore[arg-type]


def test_counting_wrapped_rows_for_non_ascii_matches_wrapping_all_rows():
    samples = (
        "",
        "a",
        "中",
        "中文",
        "a中文b",
        "e\u0301" * 5,
        "\U0001f680\U0001f680a",
        "a\x01b\nc",
        "a\x00b",
        "   ",
        "中" * 7,
        "\u0301\u0301中",
    )
    for text in samples:
        for width in (-2, 0, 1, 2, 3, 4, 5, 8):
            assert count_wrapped_rows(text, width) == len(wrap_columns(text, width)), (width, repr(text))


def test_blended_colours_are_cached_and_keep_their_missing_colour_behaviour():
    blend.cache_clear()
    assert blend("#000000", "#ffffff", 0.5) == "#808080"
    misses = blend.cache_info().misses
    assert blend("#000000", "#ffffff", 0.5) == "#808080"
    assert blend.cache_info().misses == misses and blend.cache_info().hits >= 1
    assert blend(None, "#ffffff", 0.5) is None  # type: ignore[arg-type]
    assert blend("bad", "#ffffff", 0.5) == "bad"
