"""Differential tests verifying Rust TUI core parity with Python fallback, plus scheduler & cache tests."""

from __future__ import annotations

import random
from dataclasses import replace
from io import StringIO

import pytest

from zettcode.tui import ColorDepth, DifferentialRenderer, Span, StaticLines, Style, TextLine
from zettcode.tui.core.geometry import Rect
from zettcode.tui.core.scheduler import DEFAULT_CPU_BUDGET, DEFAULT_MAX_FPS, Scheduler
from zettcode.tui.layout.scroll import ScrollView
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

    # Slow paint widens budget via EMA, capped at max_budget.
    scheduler.record_paint(0.05)  # 50 ms / 0.2 = 0.25 s
    assert scheduler.budget == pytest.approx(0.25)
    scheduler.record_paint(1.0)  # extreme spike still capped at max_budget
    assert scheduler.budget == pytest.approx(scheduler.max_budget)
    scheduler.request_repaint()
    now[0] = scheduler.interval + 0.10
    assert scheduler.poll() is False
    now[0] = scheduler.interval + scheduler.max_budget
    assert scheduler.poll() is True
    # Subsequent fast paints decay budget back toward interval.
    for _ in range(15):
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
