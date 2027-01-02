"""Tests for the render layer: color depth, Unicode text, and canvases."""

from dataclasses import replace
from io import StringIO

import pytest

from zettcode.tui import Canvas, ColorDepth, DifferentialRenderer, Span, Style, TextLine
from zettcode.tui.capabilities import (
    degraded_color_notice,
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


def test_color_depth_autodetects_modern_terminals_and_guards_multiplexers():
    # Explicit COLORTERM spellings and case insensitivity.
    assert detect_color_depth({"COLORTERM": "24bit"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"COLORTERM": "TrueColor"}) is ColorDepth.TRUECOLOR
    # Empty NO_COLOR must not disable color (per no-color.org).
    assert detect_color_depth({"NO_COLOR": "", "TERM_PROGRAM": "iTerm.app"}) is ColorDepth.TRUECOLOR
    # iTerm2 does not export COLORTERM by default and may report TERM=xterm.
    assert detect_color_depth({"TERM_PROGRAM": "iTerm.app", "TERM": "xterm"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"TERM_PROGRAM": "iTerm.app", "TERM": "xterm-256color"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"LC_TERMINAL": "iTerm2", "TERM": "xterm"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"ITERM_SESSION_ID": "w0t0p0:abc", "TERM": "xterm"}) is ColorDepth.TRUECOLOR
    # Other modern 24-bit terminals without COLORTERM.
    assert detect_color_depth({"TERM_PROGRAM": "vscode", "TERM": "xterm-256color"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"TERM_PROGRAM": "ghostty"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"TERM_PROGRAM": "WezTerm"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"TERM_PROGRAM": "WarpTerminal"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"TERMINAL_EMULATOR": "JetBrains-JediTerm", "TERM": "xterm"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"TERM": "xterm-kitty"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"TERM": "alacritty"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"TERM": "foot"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"WT_SESSION": "win-term-id"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"KITTY_WINDOW_ID": "1"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"GHOSTTY_RESOURCES_DIR": "/usr/share/ghostty"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"VTE_VERSION": "7600"}) is ColorDepth.TRUECOLOR
    assert detect_color_depth({"VTE_VERSION": "3400"}) is ColorDepth.ANSI16
    assert detect_color_depth({"VTE_VERSION": "invalid"}) is ColorDepth.ANSI16
    # Apple Terminal.app supports 256 colours, not 24-bit truecolor, and must ignore inherited parent env vars.
    assert detect_color_depth({"TERM_PROGRAM": "Apple_Terminal", "TERM": "xterm-256color"}) is ColorDepth.ANSI256
    assert (
        detect_color_depth({"TERM_PROGRAM": "Apple_Terminal", "TERM": "xterm", "KITTY_WINDOW_ID": "1"})
        is ColorDepth.ANSI256
    )
    # Bare TERM=xterm / putty / rxvt-unicode (e.g. Xshell or SSH with stripped env vars) default to 256 colours,
    # while explicit 16-color terminfo stays at ANSI16.
    assert detect_color_depth({"TERM": "xterm"}) is ColorDepth.ANSI256
    assert detect_color_depth({"TERM": "putty"}) is ColorDepth.ANSI256
    assert detect_color_depth({"TERM": "rxvt-unicode"}) is ColorDepth.ANSI256
    assert detect_color_depth({"TERM": "xterm-16color"}) is ColorDepth.ANSI16
    assert detect_color_depth({"TMUX": "/tmp/tmux-1000/default,1,0", "TERM": "xterm"}) is ColorDepth.ANSI16
    # Bare consoles must not trust inherited parent terminal flags or TERM_PROGRAM.
    assert detect_color_depth({"TERM": "linux", "KITTY_WINDOW_ID": "1"}) is ColorDepth.ANSI16
    assert detect_color_depth({"TERM": "linux", "TERM_PROGRAM": "iTerm.app"}) is ColorDepth.ANSI16
    assert detect_color_depth({"TERM": "vt100", "TERM_PROGRAM": "Apple_Terminal"}) is ColorDepth.ANSI16
    assert detect_color_depth({"TERM": "ansi", "TERM_PROGRAM": "ghostty"}) is ColorDepth.ANSI16
    # Inside tmux/screen (or over SSH from inside tmux/screen), inherited parent terminal vars cannot over-claim truecolor.
    assert (
        detect_color_depth({"TMUX": "/tmp/tmux-1000/default,1,0", "TERM": "screen", "TERM_PROGRAM": "iTerm.app"})
        is ColorDepth.ANSI16
    )
    assert (
        detect_color_depth({"STY": "1234.pts-0.host", "TERM": "screen", "TERM_PROGRAM": "iTerm.app"})
        is ColorDepth.ANSI16
    )
    assert detect_color_depth({"TERM": "screen", "LC_TERMINAL": "iTerm2"}) is ColorDepth.ANSI16
    assert detect_color_depth({"TERM": "tmux-256color", "LC_TERMINAL": "iTerm2"}) is ColorDepth.ANSI256
    assert (
        detect_color_depth({"TMUX": "/tmp/tmux-1000/default,1,0", "TERM": "tmux-256color", "LC_TERMINAL": "iTerm2"})
        is ColorDepth.ANSI256
    )
    assert (
        detect_color_depth({"TMUX": "/tmp/tmux-1000/default,1,0", "TERM": "tmux-256color", "COLORTERM": "truecolor"})
        is ColorDepth.TRUECOLOR
    )
    assert detect_color_depth({"TMUX": "/tmp/tmux-1000/default,1,0", "TERM": "tmux-direct"}) is ColorDepth.TRUECOLOR
    # Explicit opt-outs always win.
    assert detect_color_depth({"NO_COLOR": "1", "TERM_PROGRAM": "iTerm.app"}) is ColorDepth.MONO
    assert detect_color_depth({"TERM": "dumb", "TERM_PROGRAM": "iTerm.app"}) is ColorDepth.MONO
    assert detect_color_depth({"TERM": "dumb", "COLORTERM": "truecolor"}) is ColorDepth.MONO


def test_degraded_color_notice_warns_only_below_256_colors():
    assert degraded_color_notice(ColorDepth.TRUECOLOR, {}) is None
    assert degraded_color_notice(ColorDepth.ANSI256, {}) is None

    ansi16 = degraded_color_notice(ColorDepth.ANSI16, {"TERM": "xterm"})
    assert ansi16 is not None
    assert "16 colors" in ansi16 and "COLORTERM=truecolor" in ansi16

    tmux_ansi16 = degraded_color_notice(ColorDepth.ANSI16, {"TMUX": "/tmp/tmux,1,0", "TERM": "screen"})
    assert tmux_ansi16 is not None
    assert "inside tmux" in tmux_ansi16 and "TERM=tmux-256color" in tmux_ansi16

    screen_ansi16 = degraded_color_notice(ColorDepth.ANSI16, {"STY": "1234.pts-0.host", "TERM": "screen"})
    assert screen_ansi16 is not None
    assert "inside screen" in screen_ansi16 and "TERM=screen-256color" in screen_ansi16
    assert "tmux-256color" not in screen_ansi16

    no_color = degraded_color_notice(ColorDepth.MONO, {"NO_COLOR": "1"})
    assert no_color is not None
    assert "NO_COLOR" in no_color

    dumb = degraded_color_notice(ColorDepth.MONO, {"TERM": "dumb", "COLORTERM": "truecolor"})
    assert dumb is not None
    assert "TERM=dumb" in dumb and "set TERM=xterm-256color" in dumb
    assert "set COLORTERM=truecolor or" not in dumb

    both = degraded_color_notice(ColorDepth.MONO, {"NO_COLOR": "1", "TERM": "dumb"})
    assert both is not None
    assert "NO_COLOR" in both and "TERM=dumb" in both

    generic_mono = degraded_color_notice(ColorDepth.MONO, {})
    assert generic_mono is not None
    assert "monochrome" in generic_mono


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


def test_style_underline_and_osc8_hyperlink_sanitization():
    from io import StringIO

    from zettcode.tui.render import DifferentialRenderer, encode_style

    linked = Style(foreground="#83c092", underline=True, link="https://example.com/\x1b[31mpath")
    assert ";4;" in encode_style(linked) or encode_style(linked).endswith(";4m")
    canvas = Canvas(12, 1, _use_rust=False)
    canvas.draw_text(0, 0, "docs", linked)
    out = StringIO()
    DifferentialRenderer(out, image_protocol="none").render(canvas)
    written = out.getvalue()
    assert "\x1b]8;;https://example.com/[31mpath\x1b\\" in written
    assert "\x1b]8;;\x1b\\" in written
    assert "\x1b[31m" not in written


def test_highlight_distinguishes_json_keys_and_python_decorators():
    from zettcode.tui.render import DEFAULT_CODE_THEME, highlight

    json_spans = highlight('{"name": "value"}', "json", DEFAULT_CODE_THEME)
    key_span = next(span for span in json_spans if '"name"' in span.text)
    val_span = next(span for span in json_spans if '"value"' in span.text)
    assert key_span.style.foreground == DEFAULT_CODE_THEME.function
    assert val_span.style.foreground == DEFAULT_CODE_THEME.string

    # JSONC keys work and string values followed by colons do not trigger false positives.
    jsonc_spans = highlight('{"host": "a:b"}', "jsonc", DEFAULT_CODE_THEME)
    assert next(s for s in jsonc_spans if '"host"' in s.text).style.foreground == DEFAULT_CODE_THEME.function
    assert next(s for s in jsonc_spans if '"a:b"' in s.text).style.foreground == DEFAULT_CODE_THEME.string

    py_spans = highlight("@dataclass", "python", DEFAULT_CODE_THEME)
    dec_span = next(span for span in py_spans if "dataclass" in span.text)
    assert dec_span.style.foreground == DEFAULT_CODE_THEME.builtin

    # Matrix multiplication ``a @ b`` must not highlight ``b`` as a decorator.
    matmul_spans = highlight("c = a @ b", "python", DEFAULT_CODE_THEME)
    b_span = next(span for span in matmul_spans if "b" in span.text)
    assert b_span.style.foreground != DEFAULT_CODE_THEME.builtin

    # YAML URL values must not be miscoloured as keys, while flow-mapping keys are highlighted.
    yaml_spans = highlight("url: https://example.com", "yaml", DEFAULT_CODE_THEME)
    url_key = next(span for span in yaml_spans if "url" in span.text)
    https_val = next(span for span in yaml_spans if "https" in span.text)
    assert url_key.style.foreground == DEFAULT_CODE_THEME.function
    assert https_val.style.foreground != DEFAULT_CODE_THEME.function

    yaml_flow = highlight("cfg: {a: 1, b: 2}", "yaml", DEFAULT_CODE_THEME)
    assert next(s for s in yaml_flow if s.text == "cfg").style.foreground == DEFAULT_CODE_THEME.function
    assert next(s for s in yaml_flow if s.text == "a").style.foreground == DEFAULT_CODE_THEME.function
    assert next(s for s in yaml_flow if s.text == "b").style.foreground == DEFAULT_CODE_THEME.function

    yaml_prose = highlight("msg: hello, world: x", "yaml", DEFAULT_CODE_THEME)
    assert next(s for s in yaml_prose if "world" in s.text).style.foreground != DEFAULT_CODE_THEME.function

    # TOML/INI keys vs values.
    toml_spans = highlight("a = b = c", "toml", DEFAULT_CODE_THEME)
    assert next(s for s in toml_spans if "a" in s.text).style.foreground == DEFAULT_CODE_THEME.function
    assert next(s for s in toml_spans if "b" in s.text).style.foreground != DEFAULT_CODE_THEME.function


def test_repaint_rect_emits_and_closes_osc8_links():
    from io import StringIO

    from zettcode.tui.render import DifferentialRenderer

    linked = Style(foreground="#83c092", link="https://example.com/\x07ok")
    canvas = Canvas(10, 2, _use_rust=False)
    canvas.draw_text(0, 0, "link", linked)
    renderer = DifferentialRenderer(StringIO(), image_protocol="none")
    seq = renderer._repaint_rect(canvas, 0, 0, 10, 1)
    assert "\x1b]8;;https://example.com/ok\x1b\\" in seq
    assert "\x1b]8;;\x1b\\" in seq
    assert "\x07" not in seq


def test_canvas_draw_shadow_darkens_right_and_bottom_edges():
    canvas = Canvas(10, 5, _use_rust=False)
    canvas.fill(0, 0, 10, 5, Style(foreground="#cccccc", background="#404040"), "a")
    canvas.draw_shadow(1, 1, 4, 2, page_bg="#404040", amount=0.5)
    assert canvas.cell_at(5, 2).style.background == "#202020"
    assert canvas.cell_at(2, 3).style.background == "#202020"
    assert canvas.cell_at(1, 1).style.background == "#404040"
