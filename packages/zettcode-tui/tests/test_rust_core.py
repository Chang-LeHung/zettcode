"""Differential tests verifying Rust TUI core parity with Python fallback, plus scheduler & cache tests."""

from __future__ import annotations

import random
import sys
from dataclasses import replace
from io import StringIO

import pytest

from zettcode.tui import ColorDepth, DifferentialRenderer, Span, StaticLines, Style, TextLine
from zettcode.tui.core.geometry import Rect
from zettcode.tui.core.scheduler import DEFAULT_CPU_BUDGET, DEFAULT_MAX_FPS, Scheduler
from zettcode.tui.layout.scroll import ScrollView
from zettcode.tui.render import display_width
from zettcode.tui.render.canvas import RUST_CORE_AVAILABLE, Canvas

PALETTE = [
    Style(),
    Style(foreground="#ff0000"),
    Style(foreground="#00ff88", bold=True),
    Style(background="#1e1e2e"),
    Style(foreground="#cdd6f4", background="#313244", italic=True),
    Style(foreground="#f38ba8", dim=True, strike=True),
    Style(foreground="#89b4fa", reverse=True),
    Style(foreground="#ffffff", background="#000000", bold=True, italic=True, dim=True, strike=True, reverse=True),
    Style(foreground="bogus", background="#abcdef"),
]

SAMPLES = [
    "hello world",
    "中文测试abc",
    "a\tb\tc",
    "line1\nignored",
    "e\u0301 combining",
    "ctrl\x01\x07end",
    "🚀 wide",
    "   spaces   ",
    "",
]


def _apply_random_ops(rng: random.Random, canvases: tuple[Canvas, Canvas], ops: int = 80) -> None:
    """Apply identical random drawing operations to a pair of canvases."""
    width, height = canvases[0].width, canvases[0].height
    for _ in range(ops):
        op = rng.choice(("fill", "draw_text", "draw_spans", "set_cell", "invert", "restyle"))
        style = rng.choice(PALETTE)
        if op == "fill":
            x = rng.randint(-3, width + 1)
            y = rng.randint(-2, height + 1)
            w = rng.randint(0, 10)
            h = rng.randint(0, 5)
            ch = rng.choice((" ", "#", ".", "X"))
            for canvas in canvases:
                canvas.fill(x, y, w, h, style, ch)
        elif op == "draw_text":
            x = rng.randint(-3, width + 1)
            y = rng.randint(-1, height)
            text = rng.choice(SAMPLES)
            mw = rng.choice((None, 0, 3, 7, 15))
            ts = rng.choice((2, 4, 8))
            r0 = canvases[0].draw_text(x, y, text, style, max_width=mw, tab_size=ts)
            r1 = canvases[1].draw_text(x, y, text, style, max_width=mw, tab_size=ts)
            assert r0 == r1
        elif op == "draw_spans":
            x = rng.randint(-2, width)
            y = rng.randint(0, height - 1)
            spans = tuple(Span(rng.choice(SAMPLES), rng.choice(PALETTE)) for _ in range(rng.randint(1, 4)))
            mw = rng.choice((None, 4, 12, 24))
            r0 = canvases[0].draw_spans(x, y, spans, max_width=mw)
            r1 = canvases[1].draw_spans(x, y, spans, max_width=mw)
            assert r0 == r1
        elif op == "set_cell":
            x = rng.randint(-2, width + 1)
            y = rng.randint(-1, height)
            ch = rng.choice(("a", "中", " ", "\x02", "\u0301", "Z"))
            r0 = canvases[0].set_cell(x, y, ch, style)
            r1 = canvases[1].set_cell(x, y, ch, style)
            assert r0 == r1
        elif op == "invert":
            x = rng.randint(-2, width)
            y = rng.randint(-1, height)
            w = rng.randint(0, 12)
            for canvas in canvases:
                canvas.invert_range(x, y, w)
        else:
            x = rng.randint(-1, width)
            y = rng.randint(0, height - 1)
            w = rng.randint(0, 8)
            for canvas in canvases:
                canvas.restyle(x, y, w, lambda s: replace(s, bold=not s.bold))


@pytest.mark.skipif(not RUST_CORE_AVAILABLE, reason="Rust _tui_core extension is not compiled")
def test_rust_and_python_canvas_match_cell_by_cell():
    rng = random.Random(20261215)
    for _ in range(15):
        w, h = rng.randint(8, 40), rng.randint(3, 12)
        py_canvas = Canvas(w, h, _use_rust=False)
        rs_canvas = Canvas(w, h, _use_rust=True)
        assert not py_canvas.uses_rust
        assert rs_canvas.uses_rust

        _apply_random_ops(rng, (py_canvas, rs_canvas), ops=100)

        assert rs_canvas.cells == py_canvas.cells
        for y in range(h):
            left = rng.randint(-2, w)
            right = rng.randint(-2, w + 2)
            assert rs_canvas.row_text(y, left, right) == py_canvas.row_text(y, left, right)


@pytest.mark.skipif(not RUST_CORE_AVAILABLE, reason="Rust _tui_core extension is not compiled")
def test_rust_and_python_unicode_widths_match_across_tricky_and_random_codepoints():
    """Verify Rust and Python agree on regional indicators, combining marks, controls, and random Unicode."""
    tricky = [
        "\u17c5",  # Khmer vowel sign (0-width in wcwidth)
        "\U0001f1fa",  # Regional indicator U
        "\u0891",  # Arabic combining mark
        "\u0f3f",  # Tibetan combining mark
        "\u1c69",  # Ol Chiki
        "\u200d",  # ZWJ
        "\u0301",  # Combining acute
        "\x00",
        "\x07",
        "\x7f",
        "中",
        "🚀",
    ]
    rng = random.Random(998877)
    pool = list(tricky)
    while len(pool) < 1200:
        cp = rng.randint(0x0000, 0x2FA1F)
        if 0xD800 <= cp <= 0xDFFF:
            continue
        pool.append(chr(cp))

    for i in range(0, len(pool), 20):
        chunk = "a" + "".join(pool[i : i + 20]) + "z"
        py_canvas = Canvas(48, 1, _use_rust=False)
        rs_canvas = Canvas(48, 1, _use_rust=True)
        py_used = py_canvas.draw_text(0, 0, chunk)
        rs_used = rs_canvas.draw_text(0, 0, chunk)
        assert rs_used == py_used
        assert rs_canvas.cells == py_canvas.cells

    # Also verify set_cell and draw_spans on tricky codepoints.
    py_c = Canvas(32, 2, _use_rust=False)
    rs_c = Canvas(32, 2, _use_rust=True)
    col = 0
    for ch in tricky:
        w_py = py_c.set_cell(col, 0, ch)
        w_rs = rs_c.set_cell(col, 0, ch)
        assert w_rs == w_py
        col += w_py
    spans = (Span("a\u17c5\U0001f1fa", Style(foreground="#ff0000")), Span("\u0891\u0f3f\x00中", Style(bold=True)))
    assert rs_c.draw_spans(0, 1, spans) == py_c.draw_spans(0, 1, spans)
    assert rs_c.cells == py_c.cells


@pytest.mark.skipif(not RUST_CORE_AVAILABLE, reason="Rust _tui_core extension is not compiled")
def test_cell_at_and_row_cells_do_not_materialize_full_grid():
    rs_canvas = Canvas(12, 4, _use_rust=True)
    py_canvas = Canvas(12, 4, _use_rust=False)
    style = Style(foreground="#89b4fa", background="#1e1e2e")
    for c in (rs_canvas, py_canvas):
        c.fill(0, 0, 12, 4, Style(background="#1e1e2e"))
        c.draw_text(2, 1, "hello中", style)

    assert rs_canvas._cells is None
    assert rs_canvas.cell_at(2, 1) == py_canvas.cell_at(2, 1)
    assert rs_canvas.row_cells(1) == py_canvas.row_cells(1)
    # Accessing cell_at/row_cells must not trigger full-grid materialization.
    assert rs_canvas._cells is None
    assert rs_canvas.row_text(1, 0, -1) == py_canvas.row_text(1, 0, -1) == ""


def test_style_equality_accepts_truthy_bool_values():
    truthy = Style(bold=1, italic=1, dim=0)  # type: ignore[arg-type]
    expected = Style(bold=True, italic=True, dim=False)
    assert truthy == expected
    assert hash(truthy) == hash(expected)
    if RUST_CORE_AVAILABLE:
        rs = Canvas(4, 1, _use_rust=True)
        py = Canvas(4, 1, _use_rust=False)
        rs.draw_text(0, 0, "ok", truthy)
        py.draw_text(0, 0, "ok", expected)
        assert rs.cells == py.cells


@pytest.mark.skipif(not RUST_CORE_AVAILABLE, reason="Rust _tui_core extension is not compiled")
@pytest.mark.parametrize(
    "depth",
    [ColorDepth.TRUECOLOR, ColorDepth.ANSI256, ColorDepth.ANSI16, ColorDepth.MONO],
)
def test_rust_and_python_differential_renderer_emit_identical_ansi(depth: ColorDepth):
    rng = random.Random(42 + int(depth))
    py_out, rs_out = StringIO(), StringIO()
    py_renderer = DifferentialRenderer(py_out, color_depth=depth)
    rs_renderer = DifferentialRenderer(rs_out, color_depth=depth)

    for frame in range(12):
        # Occasionally resize to exercise full-repaint transitions.
        w, h = (24, 6) if frame < 6 else (30, 8)
        py_canvas = Canvas(w, h, _use_rust=False)
        rs_canvas = Canvas(w, h, _use_rust=True)
        _apply_random_ops(rng, (py_canvas, rs_canvas), ops=60)
        cursor = rng.choice((None, (0, 0), (w - 1, h - 1), (frame % w, frame % h)))

        py_out.seek(0)
        py_out.truncate()
        rs_out.seek(0)
        rs_out.truncate()

        py_renderer.render(py_canvas, cursor=cursor)
        rs_renderer.render(rs_canvas, cursor=cursor)
        assert rs_out.getvalue() == py_out.getvalue()


def test_scheduler_coalesces_repaints_and_applies_adaptive_cpu_budget():
    now = [0.0]
    wakeups: list[int] = []
    scheduler = Scheduler(clock=lambda: now[0])
    scheduler.on_request = lambda: wakeups.append(1)

    assert scheduler.max_fps == DEFAULT_MAX_FPS
    assert scheduler.cpu_budget == DEFAULT_CPU_BUDGET
    assert scheduler.poll() is True  # initial frame at t=0

    # Burst of token deltas within one frame interval coalesces into one paint.
    now[0] = 0.005
    scheduler.request_repaint()
    scheduler.request_repaint()
    scheduler.request_repaint()
    assert len(wakeups) == 3
    assert scheduler.pending is True
    assert scheduler.poll() is False
    delay = scheduler.delay()
    assert delay is not None and delay == pytest.approx(scheduler.interval - 0.005)

    now[0] = scheduler.interval
    assert scheduler.poll() is True
    assert scheduler.requested is True
    assert scheduler.pending is False

    # Slow requested paint widens the requested budget via EMA (with adaptive lag boost), capped at max_budget.
    scheduler.record_paint(0.05)  # 50 ms on a lagged frame boosts effective budget from 0.50 toward 0.80
    assert scheduler.budget == pytest.approx(0.05 / scheduler.effective_cpu_budget)
    assert scheduler.budget > scheduler.interval
    scheduler.record_paint(4.0)  # extreme spike still capped at max_budget
    assert scheduler.budget == pytest.approx(scheduler.max_budget)
    scheduler.request_repaint()
    now[0] = scheduler.interval + 0.10
    assert scheduler.poll() is False
    now[0] = scheduler.interval + scheduler.max_budget
    assert scheduler.poll() is True
    # Subsequent fast paints decay the budget back toward the frame interval.
    for _ in range(40):
        scheduler.record_paint(0.001)
    assert scheduler.budget == pytest.approx(scheduler.interval)


def test_scroll_view_row_cache_matches_uncached_python_canvas():
    lines = [
        TextLine((Span("hello ", Style(foreground="#ff0000")), Span("world", Style(bold=True)))),
        TextLine((Span("中文行", Style(foreground="#00ff00")),)),
    ]
    source = StaticLines(lines)
    cached_view = ScrollView(source, cache_rows=True)
    plain_view = ScrollView(source, cache_rows=False)
    rect = Rect(0, 0, 20, 4)
    cached_view.layout(rect)
    plain_view.layout(rect)

    for bg in (None, "#1e1e2e", "#313244", "#1e1e2e"):
        c1 = Canvas(20, 4, _use_rust=False)
        c2 = Canvas(20, 4, _use_rust=False)
        if bg is not None:
            c1.fill(0, 0, 20, 4, Style(background=bg))
            c2.fill(0, 0, 20, 4, Style(background=bg))
        cached_view.render(c1)
        plain_view.render(c2)
        assert c1.cells == c2.cells

    # Offscreen rect must not raise IndexError.
    offscreen = ScrollView(source, cache_rows=True)
    offscreen.layout(Rect(20, 0, 10, 2))
    c_off = Canvas(20, 2, _use_rust=False)
    offscreen.render(c_off)

    # Pre-painted mid-row content must not be clobbered by a stale cache hit.
    short = ScrollView(StaticLines([TextLine((Span("hi", Style()),))]), cache_rows=True)
    short.layout(Rect(0, 0, 12, 1))
    for marker in ("XXX", "YYY"):
        c1 = Canvas(12, 1, _use_rust=False)
        c2 = Canvas(12, 1, _use_rust=False)
        c1.draw_text(4, 0, marker)
        c2.draw_text(4, 0, marker)
        short.render(c1)
        plain = ScrollView(StaticLines([TextLine((Span("hi", Style()),))]), cache_rows=False)
        plain.layout(Rect(0, 0, 12, 1))
        plain.render(c2)
        assert c1.cells == c2.cells


def _blit_source(use_rust: bool) -> Canvas:
    source = Canvas(10, 3, _use_rust=use_rust)
    source.draw_text(0, 0, "hello", Style(foreground="#ff0000"))
    source.draw_text(0, 1, "a中文b", Style(bold=True))
    source.draw_spans(0, 2, (Span("xyz", Style(foreground="#00ff00")), Span("123", Style(italic=True))))
    return source


def _filled(width: int, height: int, use_rust: bool) -> Canvas:
    canvas = Canvas(width, height, _use_rust=use_rust)
    canvas.fill(0, 0, width, height, Style(background="#222222"), "X")
    return canvas


def _wide_row(width: int, use_rust: bool) -> Canvas:
    """Return one row of wide glyphs painted over a filled background."""
    canvas = _filled(width, 1, use_rust)
    canvas.draw_text(0, 0, "中文中文中文"[: width // 2], Style(foreground="#ff0000"))
    return canvas


def _assert_wide_glyphs_intact(canvas: Canvas) -> None:
    """Fail when a row has an orphan continuation or a torn wide glyph."""
    for y, row in enumerate(canvas.cells):
        column = 0
        while column < len(row):
            cell = row[column]
            assert not cell.continuation, f"row {y} column {column} is an orphan continuation cell"
            width = display_width(cell.character)
            if width > 1:
                assert column + width <= len(row), f"wide glyph at ({column}, {y}) is cut by the row end"
                for offset in range(1, width):
                    tail = row[column + offset]
                    assert tail.continuation and tail.character == "", f"missing tail at ({column + offset}, {y})"
                column += width
            else:
                assert column + 1 >= len(row) or not row[column + 1].continuation, (
                    f"one-column glyph at ({column}, {y}) owns a continuation cell"
                )
                column += 1


def test_canvas_blit_row_copies_crops_and_keeps_wide_glyph_continuations():
    source = _blit_source(False)

    copied = _filled(14, 3, False)
    copied.blit_row(source, 2, 1, source_y=1)
    assert copied.cells[1][2] == source.cells[1][0]
    assert copied.cells[1][3] == source.cells[1][1]
    assert copied.cells[1][4] == source.cells[1][2]
    assert copied.cells[1][4].continuation is True
    assert copied.cells[1][5] == source.cells[1][3]
    assert copied.cells[1][13].character == "X", "cells past the copied row are untouched"
    assert copied.cells[0] == _filled(14, 3, False).cells[0], "other rows are untouched"
    _assert_wide_glyphs_intact(copied)

    cropped = _filled(12, 1, False)
    cropped.blit_row(source, -2, 0, width=5)
    assert "".join(cell.character for cell in cropped.cells[0][:4]) == "lloX"
    assert cropped.cells[0][4].character == "X"

    clipped = _filled(12, 1, False)
    clipped.blit_row(source, 10, 0, source_x=1, width=5)
    assert "".join(cell.character for cell in clipped.cells[0][10:]) == "el"

    # source_x=2 is a continuation cell: that partial glyph is dropped and only the
    # complete glyph 文 (columns 3-4) is copied, at destination columns 4-5.
    shifted = _filled(12, 1, False)
    shifted.blit_row(source, 3, 0, source_x=2, source_y=1, width=3)
    assert [cell for cell in shifted.cells[0][4:6]] == list(source.cells[1][3:5])
    assert shifted.cells[0][3].character == "X" and shifted.cells[0][6].character == "X"
    _assert_wide_glyphs_intact(shifted)

    untouched = _filled(12, 2, False)
    untouched.blit_row(source, 0, 99)
    untouched.blit_row(source, 0, 0, source_y=99)
    untouched.blit_row(source, 0, 0, width=0)
    untouched.blit_row(source, 0, 0, source_x=99)
    assert untouched.cells == _filled(12, 2, False).cells

    with pytest.raises(TypeError, match="source must be a Canvas"):
        untouched.blit_row(object(), 0, 0)  # type: ignore[arg-type]


def test_canvas_blit_row_drops_partial_source_wide_glyphs_and_leaves_the_gap_untouched():
    source = Canvas(8, 1, _use_rust=False)
    source.draw_text(0, 0, "a中b文c", Style(bold=True))  # columns: a 中(1-2) b(3) 文(4-5) c(6)

    trailing = _filled(8, 1, False)
    trailing.blit_row(source, 0, 0, width=2)  # a + the leader of 中, whose tail is cut
    assert trailing.cells[0][0].character == "a"
    assert trailing.cells[0][1].character == "X", "the torn wide glyph is not copied"
    _assert_wide_glyphs_intact(trailing)

    leading = _filled(8, 1, False)
    leading.blit_row(source, 0, 0, source_x=2, width=3)  # tail of 中 + b + leader of 文
    assert leading.cells[0][0].character == "X"
    assert leading.cells[0][1].character == "b"
    assert leading.cells[0][2].character == "X"
    _assert_wide_glyphs_intact(leading)

    empty = _filled(8, 1, False)
    empty.blit_row(source, 0, 0, source_x=1, width=1)  # only the leader of 中
    empty.blit_row(source, 0, 0, source_x=2, width=1)  # only its tail
    assert empty.cells == _filled(8, 1, False).cells, "a span with no complete glyph changes nothing"

    narrow = Canvas(2, 1, _use_rust=False)
    narrow.fill(0, 0, 2, 1, Style(background="#222222"), "X")
    narrow.blit_row(source, 0, 0, width=None)  # destination edge cuts 中 after its leader
    assert narrow.cells[0][0].character == "a"
    assert narrow.cells[0][1].character == "X", "the wide glyph cut by the destination edge is dropped"
    _assert_wide_glyphs_intact(narrow)


def test_canvas_blit_row_clears_wide_glyphs_cut_by_the_destination_edges():
    for use_rust in (False, True):
        dest = _wide_row(12, use_rust)  # 中(0-1) 文(2-3) 中(4-5) 文(6-7) 中(8-9) 文(10-11)
        ascii_source = Canvas(6, 1, _use_rust=use_rust)
        ascii_source.draw_text(0, 0, "hello", Style(foreground="#00ff00"))

        left_cut = dest
        left_cut.blit_row(ascii_source, 1, 0, width=5)  # begins on 中's continuation
        assert left_cut.cells[0][0].character == " "
        assert left_cut.cells[0][0].continuation is False
        assert left_cut.cells[0][0].style == Style(background="#222222")
        assert "".join(cell.character for cell in left_cut.cells[0][1:6]) == "hello"
        assert left_cut.cells[0][6].character == "文"
        _assert_wide_glyphs_intact(left_cut)

        right_cut = _wide_row(12, use_rust)
        right_cut.blit_row(ascii_source, 2, 0, width=5)  # ends on 文's continuation at column 7
        assert "".join(cell.character for cell in right_cut.cells[0][2:7]) == "hello"
        assert right_cut.cells[0][7].character == " " and not right_cut.cells[0][7].continuation
        assert right_cut.cells[0][7].style == Style(background="#222222")
        _assert_wide_glyphs_intact(right_cut)

        inside = _wide_row(4, use_rust)  # 中(0-1) 文(2-3)
        one = Canvas(1, 1, _use_rust=use_rust)
        one.draw_text(0, 0, "Z", Style(bold=True))
        inside.blit_row(one, 1, 0)
        assert inside.cells[0][0].character == " " and inside.cells[0][1].character == "Z"
        assert inside.cells[0][2].character == "文" and inside.cells[0][3].continuation
        _assert_wide_glyphs_intact(inside)


def test_canvas_blit_row_handles_self_blit_on_both_backends():
    for use_rust in (False, True):
        moving = Canvas(8, 1, _use_rust=use_rust)
        moving.draw_text(0, 0, "a中b文c", Style(bold=True))
        moving.blit_row(moving, 3, 0, source_x=1, width=4)
        assert [cell.character for cell in moving.cells[0]] == ["a", "中", "", "中", "", "b", "c", " "]
        _assert_wide_glyphs_intact(moving)

        cutting = Canvas(4, 1, _use_rust=use_rust)
        cutting.draw_text(0, 0, "中文", Style(bold=True))
        cutting.blit_row(cutting, 1, 0, source_x=0, width=2)
        assert [cell.character for cell in cutting.cells[0]] == [" ", "中", "", " "]
        assert cutting.cells[0][2].continuation is True
        _assert_wide_glyphs_intact(cutting)


@pytest.mark.skipif(not RUST_CORE_AVAILABLE, reason="Rust _tui_core extension is not compiled")
def test_rust_and_python_self_blit_row_match_across_clipping_cases():
    cases = [
        (0, 0, 0, 0, None),
        (3, 0, 1, 0, 4),
        (-2, 0, 0, 0, 6),
        (8, 0, 1, 0, 5),
        (0, 2, 0, 1, None),
        (2, 2, 2, 1, 3),
        (-3, 1, 1, 2, 4),
        (0, 1, 0, 1, 3),
        (0, 0, 9, 2, 5),
        (0, 0, 0, 0, 0),
        (0, 0, 0, 0, 100),
        (-5, 0, 2**63 - 1, 0, 10),
        (-(2**63), 0, -(2**63), 0, None),
        (2**100, 0, 0, 0, None),
        (0, 0, -(2**100), 0, None),
        (0, 0, 0, 0, 2**63),
    ]
    for x, y, source_x, source_y, width in cases:
        py = _blit_source(False)
        rs = _blit_source(True)
        py.blit_row(py, x, y, source_x, source_y, width)
        rs.blit_row(rs, x, y, source_x, source_y, width)
        assert rs.cells == py.cells, (x, y, source_x, source_y, width)
        _assert_wide_glyphs_intact(py)
        _assert_wide_glyphs_intact(rs)


@pytest.mark.skipif(not RUST_CORE_AVAILABLE, reason="Rust _tui_core extension is not compiled")
def test_rust_and_python_canvas_blit_row_match_including_mixed_backends():
    cases = [
        (0, 0, 0, 0, None),
        (2, 1, 0, 1, None),
        (-2, 1, 0, 1, 6),
        (8, 0, 0, 0, 5),
        (0, 1, 2, 1, 3),
        (-3, 1, 1, 1, 4),
        (0, 1, 0, 1, 3),
        (0, 2, 9, 2, 5),
        (0, 0, 0, 99, None),
        (0, 99, 0, 0, None),
        (0, 0, 0, 0, 0),
        (0, 0, 0, 0, 100),
        (0, 0, 0, 0, -3),
        (-(2**63), 0, 0, 0, None),
        (0, 0, -(2**63), 0, None),
        (-5, 0, 2**63 - 1, 0, 10),
        (0, 0, -(2**63), 0, 2**63 - 1),
        # Both coordinates near isize::MIN with width None: the uncapped count
        # exceeds isize::MAX, so clipping must not saturate at it.
        (-(2**63), 0, -(2**63), 0, None),
        (-(2**63), 0, -(2**63) + 1, 0, None),
        (-(2**63), 0, -(2**63) + 5, 0, None),
        (-(2**63) + 1, 0, -(2**63), 0, None),
        (-(2**63) + 2, 0, -(2**63), 0, None),
        # Python ints beyond isize take the Python path instead of raising OverflowError.
        (2**63, 0, 0, 0, None),
        (-(2**63) - 1, 0, 0, 0, None),
        (0, 0, 2**63, 0, 10),
        (2**100, 0, 0, 0, None),
        (0, 0, -(2**100), 0, None),
        (-(2**100), 0, -(2**100), 0, None),
        (0, 0, 0, 0, 2**100),
        (0, 0, 0, 0, 2**63),
    ]
    destinations = {
        "filled": lambda use_rust: _filled(12, 3, use_rust),
        "wide": lambda use_rust: _wide_row(12, use_rust),
    }
    for destination_name, destination in destinations.items():
        for x, y, source_x, source_y, width in cases:
            if destination_name == "wide":
                y = 0
            py_dst = destination(False)
            py_src = _blit_source(False)
            py_dst.blit_row(py_src, x, y, source_x, source_y, width)

            rs_dst = destination(True)
            rs_src = _blit_source(True)
            rs_dst.blit_row(rs_src, x, y, source_x, source_y, width)
            assert rs_dst.cells == py_dst.cells, (destination_name, x, y, source_x, source_y, width)
            _assert_wide_glyphs_intact(rs_dst)

            mixed_dst = destination(True)
            mixed_dst.blit_row(py_src, x, y, source_x, source_y, width)
            assert mixed_dst.cells == py_dst.cells
            _assert_wide_glyphs_intact(mixed_dst)

            mixed_src = destination(False)
            mixed_src.blit_row(rs_src, x, y, source_x, source_y, width)
            assert mixed_src.cells == py_dst.cells
            _assert_wide_glyphs_intact(mixed_src)
            _assert_wide_glyphs_intact(py_dst)


@pytest.mark.skipif(not RUST_CORE_AVAILABLE, reason="Rust _tui_core extension is not compiled")
def test_canvas_blit_row_clips_rows_beyond_isize_instead_of_overflowing():
    # A zero-width Rust canvas can still own a height no isize holds; such a row is a valid
    # index of it and must clip to nothing on the Python path rather than raise OverflowError.
    tall = Canvas(0, sys.maxsize + 2, _use_rust=True)
    source = Canvas(2, 1, _use_rust=True)
    tall.blit_row(source, 0, sys.maxsize + 1)
    tall.blit_row(source, 0, sys.maxsize)
    tall.blit_row(tall, 0, sys.maxsize + 1)
    tall.blit_row(tall, 0, sys.maxsize)
    tall.blit_row(tall, 0, 0, 0, sys.maxsize + 1)
    tall.blit_row(tall, 0, 0, 0, sys.maxsize)

    destination = Canvas(2, 1, _use_rust=True)
    destination.blit_row(tall, 0, 0, 0, sys.maxsize + 1)
    destination.blit_row(tall, 0, 0, 0, sys.maxsize)
    assert destination.cells == Canvas(2, 1, _use_rust=False).cells


@pytest.mark.skipif(not RUST_CORE_AVAILABLE, reason="Rust _tui_core extension is not compiled")
def test_canvas_clear_copy_from_blit_rect_and_batched_draw_spans_match_python():
    bg = Style(background="#1e1e2e")
    spans = (
        Span("def ", Style(foreground="#e58fa8", bold=True)),
        Span("测试", Style(foreground="#7fb7d8")),
        Span("(x):", Style(foreground="#a3ada6")),
    )
    py_src = Canvas(16, 4, _use_rust=False)
    rs_src = Canvas(16, 4, _use_rust=True)
    py_src.clear(bg)
    rs_src.clear(bg)
    py_src.draw_spans(1, 1, spans, max_width=12)
    rs_src.draw_spans(1, 1, spans, max_width=12)
    assert rs_src.cells == py_src.cells

    py_copy = Canvas(16, 4, _use_rust=False)
    rs_copy = Canvas(16, 4, _use_rust=True)
    py_copy.copy_from(py_src)
    rs_copy.copy_from(rs_src)
    assert rs_copy.cells == py_copy.cells

    # Self-copy must be a safe no-op on both backends (no PyO3 borrow error).
    py_copy.copy_from(py_copy)
    rs_copy.copy_from(rs_copy)
    assert rs_copy.cells == py_copy.cells

    py_dst = Canvas(20, 6, _use_rust=False)
    rs_dst = Canvas(20, 6, _use_rust=True)
    py_dst.blit_rect(py_src, 2, 1, 0, 0, 14, 3)
    rs_dst.blit_rect(rs_src, 2, 1, 0, 0, 14, 3)
    assert rs_dst.cells == py_dst.cells
    _assert_wide_glyphs_intact(rs_dst)


def test_tui_app_double_buffer_does_not_alias_returned_frames():
    from zettcode.tui import Text, TuiApp

    state = ["first"]
    app = TuiApp(Text(lambda: state[0]), width=12, height=2)
    app.mount()
    frame1 = app.render()
    snap1 = [list(row) for row in frame1.cells]

    state[0] = "second"
    app.invalidate()
    frame2 = app.render()
    assert frame1 is not frame2
    assert frame1.cells == snap1
    assert "".join(c.character for c in frame2.cells[0]).startswith("second")


def test_code_highlighter_compiles_language_scanners_lazily():
    import subprocess

    script = (
        "from zettcode.tui.render import code; "
        "before = len(code._SPECS); "
        "spans = code.highlight('def f(): pass', 'python'); "
        "after = len(code._SPECS); "
        "print(before, after, ''.join(s.text for s in spans))"
    )
    out = subprocess.check_output([sys.executable, "-c", script], text=True).strip()
    assert out == "0 1 def f(): pass"
