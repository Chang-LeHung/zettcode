"""Wide-glyph invariants: every Canvas write leaves whole wide glyphs and no orphan continuation cells."""

from __future__ import annotations

import random
import re
from dataclasses import replace
from io import StringIO

import pytest

from zettcode.tui import Canvas, DifferentialRenderer, Span, Style
from zettcode.tui.render import display_width
from zettcode.tui.render.canvas import RUST_CORE_AVAILABLE, _style_id

#: Canvas mutations run on the pure-Python fallback and, when it is built, the Rust core.
BACKENDS = [False, True] if RUST_CORE_AVAILABLE else [False]
BACKEND_IDS = ["rust" if use_rust else "python" for use_rust in BACKENDS]

CUP = re.compile(r"\x1b\[(\d+);(\d+)H")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _canvas(width: int, height: int, use_rust: bool) -> Canvas:
    return Canvas(width, height, _use_rust=use_rust)


def _shape(canvas: Canvas, y: int = 0) -> list[tuple[str, bool]]:
    return [(cell.character, cell.continuation) for cell in canvas.cells[y]]


def _visible(canvas: Canvas, y: int = 0) -> str:
    """What the terminal shows on one row: leaders' glyphs, continuation cells skipped."""
    return "".join(cell.character or " " for cell in canvas.cells[y] if not cell.continuation)


def _assert_wide_invariant(canvas: Canvas) -> None:
    """Every continuation belongs to a wide leader in front of it, and every wide glyph has its span."""
    for y, row in enumerate(canvas.cells):
        column = 0
        while column < len(row):
            cell = row[column]
            assert not cell.continuation, f"orphan continuation cell at ({column}, {y})"
            span = 0
            while column + span + 1 < len(row) and row[column + span + 1].continuation:
                span += 1
            width = display_width(cell.character)
            if width > 1:
                assert span == width - 1, f"wide glyph {cell.character!r} at ({column}, {y}) has {span} tails"
            else:
                assert span == 0, f"cell {cell.character!r} at ({column}, {y}) is followed by {span} continuation cells"
            column += span + 1


def _rendered_rows(canvas: Canvas) -> dict[int, str]:
    """Paint a fresh frame with the real renderer and return the text written for each row.

    A fresh renderer repaints the whole canvas, so every row is present, starting at column 1. What it
    writes for a row is the columns the terminal actually advances through.
    """
    output = StringIO()
    DifferentialRenderer(output).render(canvas)
    frame = output.getvalue()
    starts = list(CUP.finditer(frame))
    rows: dict[int, str] = {}
    for index, match in enumerate(starts):
        assert int(match.group(2)) == 1, "a full repaint starts each row at its first column"
        end = starts[index + 1].start() if index + 1 < len(starts) else len(frame)
        rows[int(match.group(1)) - 1] = ANSI.sub("", frame[match.end() : end])
    return rows


def _assert_full_width_rows(canvas: Canvas) -> None:
    """No row may paint fewer or more columns than the canvas has."""
    rows = _rendered_rows(canvas)
    assert sorted(rows) == list(range(canvas.height)), "a fresh frame paints every row"
    for y, text in rows.items():
        assert display_width(text) == canvas.width, f"row {y} paints {display_width(text)} columns, want {canvas.width}"


@pytest.mark.parametrize("use_rust", BACKENDS, ids=BACKEND_IDS)
def test_overwriting_a_wide_glyph_leader_clears_its_continuation_cell(use_rust: bool):
    """The pet's block glyph over the leading half of a Chinese glyph must not leave its tail behind."""
    canvas = _canvas(10, 1, use_rust)
    canvas.draw_text(0, 0, "中文测试")
    canvas.set_cell(0, 0, "█")

    cells = canvas.cells[0]
    assert (cells[0].character, cells[0].continuation) == ("█", False)
    assert (cells[1].character, cells[1].continuation) == (" ", False)
    assert cells[1].style == Style()
    _assert_wide_invariant(canvas)
    assert _visible(canvas) == "█ 文测试  "
    # The bug rendered "█文测试  ": eight columns for a ten-column canvas.
    assert display_width(_rendered_rows(canvas)[0]) == canvas.width
    assert _rendered_rows(canvas)[0] == "█ 文测试  "


@pytest.mark.parametrize("use_rust", BACKENDS, ids=BACKEND_IDS)
def test_overwriting_a_continuation_cell_clears_its_leader(use_rust: bool):
    canvas = _canvas(8, 1, use_rust)
    canvas.draw_text(0, 0, "中文测试")
    canvas.set_cell(1, 0, "X")

    assert _shape(canvas) == [
        (" ", False),
        ("X", False),
        ("文", False),
        ("", True),
        ("测", False),
        ("", True),
        ("试", False),
        ("", True),
    ]
    _assert_wide_invariant(canvas)
    assert _visible(canvas) == " X文测试"
    _assert_full_width_rows(canvas)


@pytest.mark.parametrize("use_rust", BACKENDS, ids=BACKEND_IDS)
def test_writing_a_wide_glyph_clears_every_wide_glyph_it_overlaps(use_rust: bool):
    # Over the leader of an existing wide glyph: it keeps its span, same columns.
    canvas = _canvas(6, 1, use_rust)
    canvas.draw_text(0, 0, "中文")
    canvas.set_cell(0, 0, "测")
    assert _shape(canvas) == [("测", False), ("", True), ("文", False), ("", True), (" ", False), (" ", False)]
    _assert_wide_invariant(canvas)

    # Over the tail of one wide glyph and the leader of the next: both are cleared whole.
    canvas = _canvas(6, 1, use_rust)
    canvas.draw_text(0, 0, "中文")
    canvas.set_cell(1, 0, "测")
    assert _shape(canvas) == [(" ", False), ("测", False), ("", True), (" ", False), (" ", False), (" ", False)]
    _assert_wide_invariant(canvas)
    _assert_full_width_rows(canvas)

    # Starting on a narrow cell and running into the leader of an existing wide glyph.
    canvas = _canvas(6, 1, use_rust)
    canvas.draw_text(1, 0, "中")
    canvas.set_cell(0, 0, "文")
    assert _shape(canvas) == [("文", False), ("", True), (" ", False), (" ", False), (" ", False), (" ", False)]
    _assert_wide_invariant(canvas)

    # Narrow glyphs over a wide leader and over a continuation cell.
    canvas = _canvas(6, 1, use_rust)
    canvas.draw_text(0, 0, "中文")
    canvas.set_cell(0, 0, "a")
    canvas.set_cell(3, 0, "b")
    assert _shape(canvas) == [("a", False), (" ", False), (" ", False), ("b", False), (" ", False), (" ", False)]
    _assert_wide_invariant(canvas)
    _assert_full_width_rows(canvas)


@pytest.mark.parametrize("use_rust", BACKENDS, ids=BACKEND_IDS)
def test_draw_text_clears_wide_glyphs_it_cuts(use_rust: bool):
    # The ASCII fast path rewrites a whole run of one-column cells; wide glyphs wholly inside
    # the run are overwritten while those cut at its right edge lose their tail.
    canvas = _canvas(8, 1, use_rust)
    canvas.draw_text(0, 0, "中文测试")
    canvas.draw_text(0, 0, "abcdef", max_width=3)
    assert _shape(canvas) == [
        ("a", False),
        ("b", False),
        ("c", False),
        (" ", False),
        ("测", False),
        ("", True),
        ("试", False),
        ("", True),
    ]
    _assert_wide_invariant(canvas)
    _assert_full_width_rows(canvas)

    # One ASCII cell over the continuation half clears the leader...
    canvas = _canvas(8, 1, use_rust)
    canvas.draw_text(0, 0, "中文测试")
    canvas.draw_text(1, 0, "x")
    assert _shape(canvas) == [
        (" ", False),
        ("x", False),
        ("文", False),
        ("", True),
        ("测", False),
        ("", True),
        ("试", False),
        ("", True),
    ]
    _assert_wide_invariant(canvas)

    # ... and one over a leader clears its continuation.
    canvas = _canvas(8, 1, use_rust)
    canvas.draw_text(0, 0, "中文测试")
    canvas.draw_text(0, 0, "y")
    assert _shape(canvas) == [
        ("y", False),
        (" ", False),
        ("文", False),
        ("", True),
        ("测", False),
        ("", True),
        ("试", False),
        ("", True),
    ]
    _assert_wide_invariant(canvas)

    # The general path (non-ASCII text) keeps the invariant too, including astral glyphs.
    canvas = _canvas(6, 1, use_rust)
    canvas.draw_text(0, 0, "中文")
    canvas.draw_text(0, 0, "x🚀")
    assert _shape(canvas) == [("x", False), ("🚀", False), ("", True), (" ", False), (" ", False), (" ", False)]
    _assert_wide_invariant(canvas)
    _assert_full_width_rows(canvas)


@pytest.mark.parametrize("use_rust", BACKENDS, ids=BACKEND_IDS)
def test_astral_wide_glyphs_and_consecutive_wide_glyphs_keep_the_invariant(use_rust: bool):
    canvas = _canvas(10, 1, use_rust)
    canvas.draw_text(0, 0, "🚀🌟中文")
    assert _visible(canvas) == "🚀🌟中文  "
    _assert_wide_invariant(canvas)
    _assert_full_width_rows(canvas)

    # Over a continuation cell of the emoji: its leader is cleared too.
    canvas.set_cell(3, 0, "X")
    assert _visible(canvas) == "🚀 X中文  "
    assert _shape(canvas) == [
        ("🚀", False),
        ("", True),
        (" ", False),
        ("X", False),
        ("中", False),
        ("", True),
        ("文", False),
        ("", True),
        (" ", False),
        (" ", False),
    ]
    _assert_wide_invariant(canvas)
    _assert_full_width_rows(canvas)

    # A wide glyph straddling two adjacent wide glyphs clears both and writes its own span.
    canvas = _canvas(10, 1, use_rust)
    canvas.draw_text(0, 0, "🚀🌟中文")
    canvas.set_cell(1, 0, "测")
    assert _shape(canvas) == [
        (" ", False),
        ("测", False),
        ("", True),
        (" ", False),
        ("中", False),
        ("", True),
        ("文", False),
        ("", True),
        (" ", False),
        (" ", False),
    ]
    _assert_wide_invariant(canvas)
    _assert_full_width_rows(canvas)


@pytest.mark.parametrize("use_rust", BACKENDS, ids=BACKEND_IDS)
def test_fill_clears_wide_glyphs_it_cuts_at_the_rectangle_edges(use_rust: bool):
    # The rectangle starts on a continuation cell and ends on the leader of the next glyph.
    canvas = _canvas(8, 1, use_rust)
    canvas.draw_text(0, 0, "中文测试")
    canvas.fill(1, 0, 2, 1, Style())
    assert _shape(canvas) == [
        (" ", False),
        (" ", False),
        (" ", False),
        (" ", False),
        ("测", False),
        ("", True),
        ("试", False),
        ("", True),
    ]
    _assert_wide_invariant(canvas)
    _assert_full_width_rows(canvas)

    # A one-column fill over a leader leaves its continuation blank, with the old background, not the fill's.
    canvas = _canvas(8, 1, use_rust)
    canvas.draw_text(0, 0, "中文测试")
    canvas.fill(0, 0, 1, 1, Style(background="#123456"))
    assert _shape(canvas) == [
        (" ", False),
        (" ", False),
        ("文", False),
        ("", True),
        ("测", False),
        ("", True),
        ("试", False),
        ("", True),
    ]
    assert canvas.cells[0][0].style == Style(background="#123456")
    assert canvas.cells[0][1].style == Style()
    _assert_wide_invariant(canvas)

    # A one-column fill over a continuation clears the leader outside the rectangle.
    canvas = _canvas(8, 1, use_rust)
    canvas.draw_text(0, 0, "中文测试")
    canvas.fill(1, 0, 1, 1, Style())
    assert _shape(canvas) == [
        (" ", False),
        (" ", False),
        ("文", False),
        ("", True),
        ("测", False),
        ("", True),
        ("试", False),
        ("", True),
    ]
    _assert_wide_invariant(canvas)


@pytest.mark.parametrize("use_rust", BACKENDS, ids=BACKEND_IDS)
def test_fill_tiles_wide_glyphs_whole(use_rust: bool):
    canvas = _canvas(7, 1, use_rust)
    canvas.fill(0, 0, 5, 1, Style(foreground="#ff0000"), "中")
    assert _shape(canvas) == [
        ("中", False),
        ("", True),
        ("中", False),
        ("", True),
        (" ", False),
        (" ", False),
        (" ", False),
    ]
    _assert_wide_invariant(canvas)
    assert _rendered_rows(canvas)[0] == "中中   "

    # Tiling over existing wide text clears the glyphs its edges cut.
    canvas = _canvas(7, 1, use_rust)
    canvas.draw_text(0, 0, "中文测试")
    canvas.fill(1, 0, 4, 1, Style(), "🚀")
    assert _shape(canvas) == [
        (" ", False),
        ("🚀", False),
        ("", True),
        ("🚀", False),
        ("", True),
        (" ", False),
        (" ", False),
    ]
    _assert_wide_invariant(canvas)
    assert _rendered_rows(canvas)[0] == " 🚀🚀  "


@pytest.mark.parametrize("use_rust", BACKENDS, ids=BACKEND_IDS)
def test_clipped_wide_glyphs_leave_no_orphan_continuation_cells(use_rust: bool):
    # A wide glyph that does not fit is not placed at all.
    canvas = _canvas(4, 1, use_rust)
    assert canvas.set_cell(3, 0, "中") == 2
    assert _shape(canvas) == [(" ", False)] * 4

    # Writing a clipped wide glyph over an existing glyph leaves the old glyph intact.
    canvas = _canvas(4, 1, use_rust)
    canvas.draw_text(0, 0, "中文")
    canvas.set_cell(3, 0, "🚀")
    assert _shape(canvas) == [("中", False), ("", True), ("文", False), ("", True)]

    # A draw stops before a wide glyph that would be cut.
    canvas = _canvas(4, 1, use_rust)
    canvas.draw_text(0, 0, "a中文", max_width=4)
    assert _shape(canvas) == [("a", False), ("中", False), ("", True), (" ", False)]
    _assert_wide_invariant(canvas)
    _assert_full_width_rows(canvas)

    # Negative x clips the first glyph away and leaves the rest whole.
    canvas = _canvas(6, 1, use_rust)
    canvas.draw_text(-1, 0, "中文")
    assert _shape(canvas) == [(" ", False), ("文", False), ("", True), (" ", False), (" ", False), (" ", False)]
    _assert_wide_invariant(canvas)
    _assert_full_width_rows(canvas)

    # Negative x fully off-screen changes nothing.
    canvas = _canvas(6, 1, use_rust)
    canvas.draw_text(0, 0, "中文")
    before = _shape(canvas)
    canvas.draw_text(-2, 0, "a")
    assert _shape(canvas) == before
    _assert_wide_invariant(canvas)


@pytest.mark.parametrize("use_rust", BACKENDS, ids=BACKEND_IDS)
def test_clearing_a_wide_glyph_keeps_its_background_and_drops_the_rest_of_its_style(use_rust: bool):
    page = Style(background="#1e1e2e")
    text = Style(foreground="#ff0000", bold=True, reverse=True)
    canvas = _canvas(6, 1, use_rust)
    canvas.fill(0, 0, 6, 1, page)
    canvas.draw_text(0, 0, "中文", text)
    canvas.set_cell(0, 0, "█", Style(foreground="#ffffff"))

    cells = canvas.cells[0]
    assert (cells[0].character, cells[0].continuation) == ("█", False)
    assert cells[0].style == Style(foreground="#ffffff", background="#1e1e2e")
    assert (cells[1].character, cells[1].continuation) == (" ", False)
    assert cells[1].style == page, "only the background survives; foreground, bold and reverse are dropped"
    _assert_wide_invariant(canvas)

    # Overwriting the continuation clears the leader the same way.
    canvas = _canvas(6, 1, use_rust)
    canvas.fill(0, 0, 6, 1, page)
    canvas.draw_text(0, 0, "中文", text)
    canvas.set_cell(1, 0, "X", Style(foreground="#ffffff"))
    cells = canvas.cells[0]
    assert (cells[0].character, cells[0].continuation) == (" ", False)
    assert cells[0].style == page
    assert (cells[1].character, cells[1].continuation) == ("X", False)
    assert cells[1].style == Style(foreground="#ffffff", background="#1e1e2e")
    _assert_wide_invariant(canvas)


@pytest.mark.parametrize("use_rust", BACKENDS, ids=BACKEND_IDS)
def test_invert_range_and_restyle_preserve_continuation_markers(use_rust: bool):
    canvas = _canvas(8, 1, use_rust)
    canvas.draw_text(0, 0, "a中b🚀")
    before = list(canvas.cells[0])

    canvas.invert_range(0, 0, 8)
    cells = canvas.cells[0]
    assert [cell.continuation for cell in cells] == [cell.continuation for cell in before]
    assert [cell.character for cell in cells] == [cell.character for cell in before]
    assert cells[1].style.reverse and not cells[2].style.reverse, "the leader is rewritten, its continuation is not"
    assert cells[2] == before[2] and cells[5] == before[5]
    _assert_wide_invariant(canvas)
    _assert_full_width_rows(canvas)

    canvas.restyle(0, 0, 8, lambda style: replace(style, bold=not style.bold))
    cells = canvas.cells[0]
    assert [cell.continuation for cell in cells] == [cell.continuation for cell in before]
    assert [cell.character for cell in cells] == [cell.character for cell in before]
    assert cells[2] == before[2] and cells[5] == before[5]
    _assert_wide_invariant(canvas)
    _assert_full_width_rows(canvas)


@pytest.mark.skipif(not RUST_CORE_AVAILABLE, reason="Rust _tui_core extension is not compiled")
def test_rust_raw_cell_writes_keep_the_wide_cell_invariant():
    canvas = _canvas(6, 1, True)
    canvas.draw_text(0, 0, "中文")

    # Style-only rewrite of a leader with the same glyph keeps its continuation span.
    canvas._rust.set_cell_raw(0, 0, "中", _style_id(Style(foreground="#ff0000")), False)
    cells = canvas.row_cells(0)
    assert cells[0].style.foreground == "#ff0000"
    assert [cell.continuation for cell in cells[:4]] == [False, True, False, True]

    # A raw continuation write over an ordinary column may not orphan itself.
    canvas._rust.set_cell_raw(5, 0, "", _style_id(Style(background="#123456")), True)
    cells = canvas.row_cells(0)
    assert not cells[5].continuation
    _assert_wide_invariant(canvas)

    # A raw continuation write over an existing continuation is a style update on that tail.
    canvas._rust.set_cell_raw(1, 0, "", _style_id(Style(background="#123456")), True)
    cells = canvas.row_cells(0)
    assert cells[1].continuation and cells[1].style.background == "#123456"
    assert cells[0].style.background is None, "the leader is untouched"
    _assert_wide_invariant(canvas)

    # A raw continuation write carrying a wide glyph, with no wide leader covering the
    # column, cannot leave that glyph behind as a leader with no continuation cells.
    canvas._rust.set_cell_raw(4, 0, "中", _style_id(Style(foreground="#ff0000")), True)
    cells = canvas.row_cells(0)
    assert not cells[4].continuation and cells[4].character == ""
    _assert_wide_invariant(canvas)


@pytest.mark.skipif(not RUST_CORE_AVAILABLE, reason="Rust _tui_core extension is not compiled")
def test_python_and_rust_canvases_agree_on_wide_glyph_overwrites():
    def script(canvas: Canvas) -> None:
        canvas.draw_text(0, 0, "中文测试🚀")
        canvas.set_cell(0, 0, "█")
        canvas.set_cell(1, 0, "X")
        canvas.draw_text(2, 0, "abcdef", max_width=3)
        canvas.fill(5, 0, 3, 1, Style(background="#123456"))
        canvas.set_cell(6, 0, "中")
        canvas.fill(0, 1, 8, 1, Style(foreground="#ff0000"), "🚀")
        canvas.invert_range(0, 0, 4)
        canvas.restyle(2, 1, 4, lambda style: replace(style, bold=not style.bold))
        canvas.draw_text(0, 1, "测", Style(background="#00ff00"))

    py_canvas = _canvas(10, 2, False)
    rs_canvas = _canvas(10, 2, True)
    script(py_canvas)
    script(rs_canvas)

    assert rs_canvas.cells == py_canvas.cells
    _assert_wide_invariant(py_canvas)
    _assert_wide_invariant(rs_canvas)
    for y in range(2):
        assert rs_canvas.row_text(y, 0, 10) == py_canvas.row_text(y, 0, 10)
    py_out, rs_out = StringIO(), StringIO()
    DifferentialRenderer(py_out).render(py_canvas)
    DifferentialRenderer(rs_out).render(rs_canvas)
    assert rs_out.getvalue() == py_out.getvalue()
    _assert_full_width_rows(py_canvas)


@pytest.mark.skipif(not RUST_CORE_AVAILABLE, reason="Rust _tui_core extension is not compiled")
def test_random_wide_overwrites_keep_the_invariant_and_match_across_backends():
    palette = [
        Style(),
        Style(foreground="#ff0000"),
        Style(foreground="#00ff88", bold=True),
        Style(background="#1e1e2e"),
        Style(foreground="#cdd6f4", background="#313244", italic=True),
        Style(foreground="#f38ba8", dim=True, strike=True),
        Style(foreground="#89b4fa", reverse=True),
    ]
    texts = [
        "hello",
        "中文测试abc",
        "a\tb",
        "e\u0301 combining",
        "ctrl\x01end",
        "🚀 wide",
        "",
        "中\u0301x",
        "a中b🚀c",
    ]
    glyphs = ["a", "中", " ", "\x02", "\u0301", "Z", "🚀", "█", "🌟"]
    rng = random.Random(20261225)

    for _ in range(6):
        width, height = rng.randint(5, 18), rng.randint(1, 4)
        py_canvas = _canvas(width, height, False)
        rs_canvas = _canvas(width, height, True)
        for _ in range(40):
            op = rng.choice(("fill", "draw_text", "draw_spans", "set_cell", "invert", "restyle"))
            style = rng.choice(palette)
            if op == "fill":
                x, y = rng.randint(-2, width + 1), rng.randint(-1, height + 1)
                w, h = rng.randint(0, 6), rng.randint(0, 3)
                character = rng.choice((" ", "#", "X", "中", "🚀"))
                for canvas in (py_canvas, rs_canvas):
                    canvas.fill(x, y, w, h, style, character)
            elif op == "draw_text":
                x, y = rng.randint(-2, width + 1), rng.randint(-1, height)
                text = rng.choice(texts)
                max_width = rng.choice((None, 0, 3, 7, 15))
                tab_size = rng.choice((2, 4))
                assert py_canvas.draw_text(
                    x, y, text, style, max_width=max_width, tab_size=tab_size
                ) == rs_canvas.draw_text(x, y, text, style, max_width=max_width, tab_size=tab_size)
            elif op == "draw_spans":
                x, y = rng.randint(-1, width), rng.randint(0, height - 1)
                spans = tuple(Span(rng.choice(texts), rng.choice(palette)) for _ in range(rng.randint(1, 3)))
                max_width = rng.choice((None, 4, 12))
                assert py_canvas.draw_spans(x, y, spans, max_width=max_width) == rs_canvas.draw_spans(
                    x, y, spans, max_width=max_width
                )
            elif op == "set_cell":
                x, y = rng.randint(-2, width + 1), rng.randint(-1, height)
                character = rng.choice(glyphs)
                assert py_canvas.set_cell(x, y, character, style) == rs_canvas.set_cell(x, y, character, style)
            elif op == "invert":
                x, y, w = rng.randint(-1, width), rng.randint(-1, height), rng.randint(0, 10)
                for canvas in (py_canvas, rs_canvas):
                    canvas.invert_range(x, y, w)
            else:
                x, y, w = rng.randint(-1, width), rng.randint(0, height - 1), rng.randint(0, 6)
                for canvas in (py_canvas, rs_canvas):
                    canvas.restyle(x, y, w, lambda s: replace(s, bold=not s.bold))
            _assert_wide_invariant(py_canvas)
            _assert_wide_invariant(rs_canvas)
            assert rs_canvas.cells == py_canvas.cells
        py_out, rs_out = StringIO(), StringIO()
        DifferentialRenderer(py_out).render(py_canvas)
        DifferentialRenderer(rs_out).render(rs_canvas)
        assert rs_out.getvalue() == py_out.getvalue()
        _assert_full_width_rows(py_canvas)
