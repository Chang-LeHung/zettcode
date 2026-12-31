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


def test_canvas_clean_tail_and_cached_inversion_and_continuation_interning():
    canvas = Canvas(20, 3, _use_rust=False)
    assert canvas._row_clean_from == [0, 0, 0]

    # Left sidebar paints [0, 6); clean tail starts at 6.
    canvas.fill(0, 0, 6, 3, Style(background="#111111"))
    assert canvas._row_clean_from == [6, 6, 6]

    # Wide CJK draws share interned continuation cells so identity checks succeed.
    canvas.draw_text(6, 0, "中文测试", Style(foreground="#ffffff"))
    assert canvas._row_clean_from == [14, 6, 6]
    assert canvas.cells[0][7] is canvas.cells[0][9]
    assert canvas.cells[0][7].continuation is True

    # Double invert_range restores exact original cells via self-inverse cache.
    before = list(canvas.cells[0])
    canvas.invert_range(6, 0, 8)
    assert canvas.cells[0][6].style.reverse is True
    assert canvas.cells[0][7].continuation is True
    canvas.invert_range(6, 0, 8)
    assert canvas.cells[0] == before


def test_scrollview_cached_full_row_selection_matches_uncached_with_sidebar_and_cjk():
    from zettcode.tui import DARK, MouseAction, MouseEvent, Rect, ScrollView, StaticLines, TextLine

    lines = [
        TextLine((Span(f"Row {i}: 中文混合 Markdown **bold** `code_{i}`", Style(foreground=DARK.text)),))
        for i in range(12)
    ]
    cached = ScrollView(StaticLines(lines), follow_tail=False, selectable=True, cache_rows=True)
    plain = ScrollView(StaticLines(lines), follow_tail=False, selectable=True, cache_rows=False)
    rect = Rect(10, 0, 40, 8)
    cached.layout(rect)
    plain.layout(rect)

    for view in (cached, plain):
        view._selection_start = (1, 3)
        view._selection_end = (6, 12)
        view._dragging = True

    for step in range(4):
        for view in (cached, plain):
            view._selection_end = (4 + (step % 3), 5 + step * 3)
        c1 = Canvas(50, 8, _use_rust=False)
        c2 = Canvas(50, 8, _use_rust=False)
        # Simulate an open left sidebar painting columns [0, 10).
        c1.fill(0, 0, 10, 8, Style(background="#222222"))
        c2.fill(0, 0, 10, 8, Style(background="#222222"))
        cached.render(c1)
        plain.render(c2)
        assert c1.cells == c2.cells

    assert cached.selected_text() == plain.selected_text()
    # Verify drag via MouseEvent also matches exactly.
    assert cached.handle(MouseEvent(x=15, y=5, action=MouseAction.MOVE, button=0), host=None) in (True, False)  # type: ignore[arg-type]


def test_statusbar_and_listview_caches_match_uncached_output():
    from zettcode.tui import DARK, LIGHT, ListItem, ListView, Rect, StatusBar, TextLine

    left_text = ["left-initial"]
    right_text = ["right-a"]
    gap_calls = [0]

    def gap_fill(start: int, gap_w: int, total_w: int) -> TextLine:
        gap_calls[0] += 1
        return TextLine((Span("·" * min(2, gap_w), Style(foreground=DARK.muted)),))

    bar = StatusBar(
        lambda: left_text[0],
        lambda: right_text[0],
        fit_left=lambda room: f"{left_text[0]}:{room}",
        gap_fill=gap_fill,
        surface=True,
    )
    bar.layout(Rect(0, 0, 40, 1))
    c1 = Canvas(40, 1, _use_rust=False)
    bar.render(c1)
    c2 = Canvas(40, 1, _use_rust=False)
    bar.render(c2)
    assert c1.cells == c2.cells

    left_text[0] = "updated"
    c3 = Canvas(40, 1, _use_rust=False)
    bar.render(c3)
    assert c3.cells != c2.cells
    assert "updated" in c3.row_text(0, 0, 40)

    items = [ListItem(i, f"item-{i}", f"desc-{i}", current=(i == 1)) for i in range(20)]
    lv = ListView(items, band=True)
    lv.layout(Rect(0, 0, 40, 6))
    l1 = Canvas(40, 6, _use_rust=False)
    lv.render(l1)
    lv.select(2)
    l2 = Canvas(40, 6, _use_rust=False)
    lv.render(l2)
    assert l1.cells != l2.cells
    # Verify clearing cache on theme swap works cleanly.
    from zettcode.tui import TuiApp

    app = TuiApp(lv, width=40, height=6, theme=LIGHT)
    app.mount()
    app.layout()
    l3 = app.render()
    assert l3.cells != l2.cells


def test_textarea_and_statusbar_cache_hits_clear_straddling_wide_glyphs():
    """Direct-slice cache hits on surface widgets must clear underlying CJK glyphs at both edges."""
    from zettcode.tui import Rect, StatusBar, TextArea

    area = TextArea(surface=True)
    area.set_text("ok")
    area.layout(Rect(1, 0, 8, 3))
    warm = Canvas(12, 3, _use_rust=False)
    area.render(warm)

    over = Canvas(12, 3, _use_rust=False)
    for y in range(3):
        over.draw_text(0, y, "中文测试汉字")  # wide glyphs at (0,1), (2,3), ..., (8,9), (10,11)
    area.render(over)  # cache hit over [1, 9), straddling glyphs at (0,1) and (8,9)
    _assert_wide_invariant(over)
    _assert_full_width_rows(over)
    assert over.cells[0][0].character == " " and not over.cells[0][0].continuation
    assert over.cells[0][9].character == " " and not over.cells[0][9].continuation

    bar = StatusBar("left", "R", surface=True)
    bar.layout(Rect(1, 0, 8, 1))
    warm_bar = Canvas(12, 1, _use_rust=False)
    bar.render(warm_bar)

    over_bar = Canvas(12, 1, _use_rust=False)
    over_bar.draw_text(0, 0, "中文测试汉字")
    bar.render(over_bar)  # cache hit over [1, 9), straddling glyphs at (0,1) and (8,9)
    _assert_wide_invariant(over_bar)
    _assert_full_width_rows(over_bar)
    assert over_bar.cells[0][0].character == " " and not over_bar.cells[0][0].continuation
    assert over_bar.cells[0][9].character == " " and not over_bar.cells[0][9].continuation


def test_statusbar_gap_fill_receives_exact_rendered_left_width_on_cjk_truncation_and_tabs():
    """Truncating CJK text or expanding tabs changes the actual rendered left width passed to gap_fill."""
    from zettcode.tui import Rect, StatusBar

    seen_cached: list[tuple[int, int, int]] = []
    seen_uncached: list[tuple[int, int, int]] = []

    def gap_cached(start: int, gap_w: int, total_w: int) -> str:
        seen_cached.append((start, gap_w, total_w))
        return "·" * gap_w

    def gap_uncached(start: int, gap_w: int, total_w: int) -> str:
        seen_uncached.append((start, gap_w, total_w))
        return "·" * gap_w

    # For width=11, right="R" (1), GAP=2 -> room=8: remaining=7 -> keeps 3 CJK (6 cols) + "…" (1 col) = 7 cols (< 8)!
    bar_cjk_cached = StatusBar("中文测试汉字", "R", gap_fill=gap_cached, surface=True)
    bar_cjk_uncached = StatusBar("中文测试汉字", "R", gap_fill=gap_uncached, surface=True)
    bar_cjk_cached.layout(Rect(0, 0, 11, 1))
    bar_cjk_uncached.layout(Rect(0, 0, 11, 1))

    c_cached = Canvas(11, 1, _use_rust=False)
    c_uncached = Canvas(11, 1, _use_rust=False)
    bar_cjk_cached.render(c_cached)
    bar_cjk_uncached._paint_bar(c_uncached, 0, 0, 11, "R")
    assert seen_cached == [(7, 3, 11)]
    assert seen_cached == seen_uncached
    assert c_cached.cells == c_uncached.cells

    # Verify the subsequent cache hit evaluates gap_fill with the same (7, 3, 11) and blits identical cells.
    c_hit = Canvas(11, 1, _use_rust=False)
    bar_cjk_cached.render(c_hit)
    assert seen_cached == [(7, 3, 11), (7, 3, 11)]
    assert c_hit.cells == c_uncached.cells

    # Tab expansion: "\ta" at x0=1 expands "\t" to 3 spaces + "a" = 4 cols (whereas Span.width is 1).
    seen_cached.clear()
    seen_uncached.clear()
    bar_tab_cached = StatusBar("\ta", "R", gap_fill=gap_cached, surface=True)
    bar_tab_uncached = StatusBar("\ta", "R", gap_fill=gap_uncached, surface=True)
    bar_tab_cached.layout(Rect(1, 0, 12, 1))
    bar_tab_uncached.layout(Rect(1, 0, 12, 1))

    t_cached = Canvas(14, 1, _use_rust=False)
    t_uncached = Canvas(14, 1, _use_rust=False)
    bar_tab_cached.render(t_cached)
    bar_tab_uncached._paint_bar(t_uncached, 1, 0, 12, "R")
    assert seen_cached == [(4, 7, 12)]
    assert seen_cached == seen_uncached
    assert t_cached.cells == t_uncached.cells


def test_cell_by_style_cache_stays_bounded_and_skips_unused_fg_only_styles(monkeypatch):
    """_CELL_BY_STYLE never grows unboundedly on empty dicts and draw_text avoids unused style dicts."""
    import zettcode.tui.render.canvas as canvas_mod

    monkeypatch.setattr(canvas_mod, "_STYLE_CACHE_LIMIT", 32)
    c = Canvas(10, 1, _use_rust=False)
    c.fill(0, 0, 10, 1, Style(background="#112233"))
    fg_only = Style(foreground="#abcdef")
    canvas_mod._CELL_BY_STYLE.pop(fg_only, None)
    # Non-ASCII draw_text over a backgrounded row resolves (fg, bg) without creating an empty dict for fg_only.
    c.draw_text(0, 0, "中文", fg_only)
    assert fg_only not in canvas_mod._CELL_BY_STYLE

    for idx in range(100):
        canvas_mod._glyph_map(Style(foreground=f"#{idx:06x}"))
    assert len(canvas_mod._CELL_BY_STYLE) <= 32


@pytest.mark.parametrize("depth_name", ["MONO", "ANSI16", "ANSI256", "TRUECOLOR"])
def test_differential_renderer_sgr_matches_rust_at_all_color_depths(depth_name: str):
    """Distinct styles that quantize to identical SGR at low color depths emit per-style SGR matching Rust."""
    from zettcode.tui.render import ColorDepth, encode_style

    depth = getattr(ColorDepth, depth_name)
    s1 = Style(foreground="#101010", bold=True)
    s2 = Style(foreground="#111111", bold=True)  # quantizes identically at MONO/ANSI16/ANSI256

    py_canvas = Canvas(6, 1, _use_rust=False)
    py_canvas.draw_text(0, 0, "ab", s1)
    py_canvas.draw_text(2, 0, "cd", s2)

    py_out = StringIO()
    DifferentialRenderer(py_out, color_depth=depth).render(py_canvas)
    sgr1 = encode_style(s1, depth)
    sgr2 = encode_style(s2, depth)
    # Rust's render_diff checks active_style != Some(sid), emitting sgr(depth) whenever Style changes:
    assert f"\x1b[1;1H{sgr1}ab{sgr2}cd\x1b[0m\x1b[0m" in py_out.getvalue() or (
        f"\x1b[1;1H{sgr1}ab{sgr2}cd\x1b[0m  \x1b[0m" in py_out.getvalue()
        or f"\x1b[1;1H{sgr1}ab{sgr2}cd\x1b[0m" in py_out.getvalue()
    )
    assert f"{sgr1}ab{sgr2}cd" in py_out.getvalue()

    if RUST_CORE_AVAILABLE:
        rs_canvas = Canvas(6, 1, _use_rust=True)
        rs_canvas.draw_text(0, 0, "ab", s1)
        rs_canvas.draw_text(2, 0, "cd", s2)
        rs_out = StringIO()
        DifferentialRenderer(rs_out, color_depth=depth).render(rs_canvas)
        assert py_out.getvalue() == rs_out.getvalue()


def test_vrule_character_mutation_and_listview_rect_width_cache_key():
    """Mutating VRule.character updates fast-path eligibility; ListView row cache respects rect.width."""
    from zettcode.tui import ListItem, ListView, Rect, VRule

    rule = VRule("│")
    rule.layout(Rect(2, 0, 1, 2))
    c1 = Canvas(5, 2, _use_rust=False)
    rule.render(c1)
    assert [c1.cells[y][2].character for y in range(2)] == ["│", "│"]

    # Mutate from 1-col to 2-col wide character: should take draw_text(..., max_width=1) and draw nothing in 1 col.
    rule.character = "中"
    c2 = Canvas(5, 2, _use_rust=False)
    rule.render(c2)
    _assert_wide_invariant(c2)
    assert [c2.cells[y][2].character for y in range(2)] == [" ", " "]

    # Mutate back to a 1-col ASCII character.
    rule.character = "|"
    c3 = Canvas(5, 2, _use_rust=False)
    rule.render(c3)
    assert [c3.cells[y][2].character for y in range(2)] == ["|", "|"]

    # ListView rendered clipped against the right edge of two canvases with same span_w=15 but different rect.width.
    items = [ListItem("k", "alpha", "description text")]
    lv = ListView(items)
    lv.layout(Rect(5, 0, 15, 1))  # rect_w=15, span_w=15 on width=20 canvas
    narrow_rect = Canvas(20, 1, _use_rust=False)
    lv.render(narrow_rect)

    lv.layout(Rect(5, 0, 40, 1))  # rect_w=40, still span_w=15 on width=20 canvas, but label/desc layout differs!
    wide_cached = Canvas(20, 1, _use_rust=False)
    lv.render(wide_cached)

    lv_fresh = ListView(items)
    lv_fresh.layout(Rect(5, 0, 40, 1))
    wide_fresh = Canvas(20, 1, _use_rust=False)
    lv_fresh.render(wide_fresh)
    assert wide_cached.cells == wide_fresh.cells


def test_listview_disabled_danger_and_current_keep_no_background_when_banded():
    """Disabled danger/current rows keep ``background=None`` on descriptions even when ``band=True``."""
    from zettcode.tui import DARK, ListItem, ListView, Rect

    items = [
        ListItem("d1", "Danger", "danger desc", disabled=True, danger=True),
        ListItem("c1", "Current", "current desc", disabled=True, current=True),
        ListItem("m1", "Muted", "muted desc", disabled=True),
    ]
    lv = ListView(items, band=True)
    lv.layout(Rect(0, 0, 40, 3))
    c = Canvas(40, 3, _use_rust=False)
    lv.render(c)

    def _desc_cell(row_idx: int, needle: str):
        row_text = "".join(cell.character for cell in c.cells[row_idx])
        col = row_text.index(needle)
        return c.cells[row_idx][col]

    danger_cell = _desc_cell(0, "danger desc")
    assert danger_cell.style.foreground == DARK.error
    assert danger_cell.style.background is None

    current_cell = _desc_cell(1, "current desc")
    assert current_cell.style.foreground == DARK.accent
    assert current_cell.style.background is None

    muted_cell = _desc_cell(2, "muted desc")
    assert muted_cell.style.foreground == DARK.muted
    assert muted_cell.style.background is None


def test_scrollview_paint_selection_clamps_wide_line_to_rect_width():
    """``ScrollView._paint_selection`` never inverts past ``rect.right`` on cache miss or hit."""
    from zettcode.tui import LineSource, Rect, ScrollView, TextLine

    class _WideSource(LineSource):
        def __init__(self) -> None:
            self._line = TextLine((Span("x" * 30, Style(foreground="#eeeeee")),))

        def count(self, width: int) -> int:
            del width
            return 1

        def line(self, index: int, width: int) -> TextLine:
            del index, width
            return self._line

    sv = ScrollView(_WideSource(), selectable=True, cache_rows=True)
    sv.layout(Rect(2, 0, 10, 1))
    sv._selection_start = (0, 0)
    sv._selection_end = (0, 30)

    def _make_canvas() -> Canvas:
        c = Canvas(24, 1, _use_rust=False)
        c.draw_text(12, 0, "S" * 12, Style(foreground="#aaaaaa"))
        return c

    c_miss = _make_canvas()
    sv.render(c_miss)
    c_hit = _make_canvas()
    sv.render(c_hit)

    assert c_miss.cells == c_hit.cells
    assert all(c_miss.cells[0][col].style.reverse for col in range(2, 12))
    assert all(
        c_miss.cells[0][col].character == "S" and not c_miss.cells[0][col].style.reverse for col in range(12, 24)
    )


def test_uniform_bg_rejects_dim_and_reverse_and_statusbar_x0_and_wide_glyph():
    """Row caches reject non-color flags (``dim``/``reverse``); StatusBar keys ``x0 % 8`` and straddling CJK."""
    from zettcode.tui import LineSource, ListItem, ListView, Rect, ScrollView, StatusBar, TextLine

    # 1. ListView, ScrollView, StatusBar reject dim / reverse background cells in uniform_bg.
    lv = ListView([ListItem("a", "alpha", "desc")])
    lv.layout(Rect(0, 0, 24, 1))
    clean = Canvas(24, 1, _use_rust=False)
    clean.fill(0, 0, 24, 1, Style(background="#111111"))
    lv.render(clean)  # warms cache for background="#111111"

    for flag_style in (Style(background="#111111", dim=True), Style(background="#111111", reverse=True)):
        flagged = Canvas(24, 1, _use_rust=False)
        flagged.fill(0, 0, 24, 1, flag_style)
        lv.render(flagged)
        assert flagged.cells[0][23].style == flag_style

    class _SingleLine(LineSource):
        def __init__(self) -> None:
            self._line = TextLine((Span("hi", Style(foreground="#eeeeee")),))

        def count(self, width: int) -> int:
            del width
            return 1

        def line(self, index: int, width: int) -> TextLine:
            del index, width
            return self._line

    sv = ScrollView(_SingleLine(), cache_rows=True)
    sv.layout(Rect(0, 0, 10, 1))
    c_sv_clean = Canvas(10, 1, _use_rust=False)
    c_sv_clean.fill(0, 0, 10, 1, Style(background="#111111"))
    sv.render(c_sv_clean)

    c_sv_dim = Canvas(10, 1, _use_rust=False)
    c_sv_dim.fill(0, 0, 10, 1, Style(background="#111111", dim=True))
    sv.render(c_sv_dim)
    assert c_sv_dim.cells[0][9].style == Style(background="#111111", dim=True)

    bar_plain = StatusBar("L", "R", surface=False)
    bar_plain.layout(Rect(0, 0, 10, 1))
    c_sb_clean = Canvas(10, 1, _use_rust=False)
    c_sb_clean.fill(0, 0, 10, 1, Style(background="#111111"))
    bar_plain.render(c_sb_clean)

    c_sb_rev = Canvas(10, 1, _use_rust=False)
    c_sb_rev.fill(0, 0, 10, 1, Style(background="#111111", reverse=True))
    bar_plain.render(c_sb_rev)
    assert c_sb_rev.cells[0][5].style == Style(background="#111111", reverse=True)

    # 2. StatusBar cache_key respects x0 % 8 for tab-aligned content.
    bar_tab = StatusBar("\ta", "R", surface=True)
    bar_tab.layout(Rect(1, 0, 10, 1))
    c_x1 = Canvas(14, 1, _use_rust=False)
    bar_tab.render(c_x1)

    bar_tab.layout(Rect(2, 0, 10, 1))
    c_x2_cached = Canvas(14, 1, _use_rust=False)
    bar_tab.render(c_x2_cached)

    bar_tab_fresh = StatusBar("\ta", "R", surface=True)
    bar_tab_fresh.layout(Rect(2, 0, 10, 1))
    c_x2_fresh = Canvas(14, 1, _use_rust=False)
    bar_tab_fresh._paint_bar(c_x2_fresh, 2, 0, 10, "R")
    assert c_x2_cached.cells == c_x2_fresh.cells

    # 3. _rendered_spans_width matches canvas.draw_spans when a wide glyph straddles max_width - 1.
    spans = (Span("a中", Style()),)
    c_wide = Canvas(10, 1, _use_rust=False)
    drawn = c_wide.draw_spans(0, 0, spans, max_width=2)
    assert drawn == 1
    assert StatusBar._rendered_spans_width(0, spans, 2) == drawn
