"""Clipped two-dimensional cell buffer with optional Rust acceleration."""

from __future__ import annotations

import importlib
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from wcwidth import wcwidth

from .style import BLANK_CELL, DEFAULT_STYLE, Cell, Span, Style
from .text import cell_glyph


def _load_rust_core() -> Any | None:
    try:
        mod = importlib.import_module("zettcode.tui.render._tui_core")
        mod.register_wcwidth(wcwidth)
    except (ImportError, AttributeError):  # pragma: no cover - pure-Python fallback when extension is absent or stale
        return None
    return mod


_rust_core: Any = _load_rust_core()

#: Whether the compiled Rust TUI core extension is loaded and available.
RUST_CORE_AVAILABLE: bool = _rust_core is not None

_STYLE_TO_ID: dict[Style, int] = {DEFAULT_STYLE: 0}
_ID_TO_STYLE: dict[int, Style] = {0: DEFAULT_STYLE}
_BG_CACHE: dict[tuple[Style, str], Style] = {}
_INVERT_CACHE: dict[Style, Style] = {}
_CELL_CACHE: dict[tuple[str, Style], Cell] = {(" ", DEFAULT_STYLE): BLANK_CELL}
_CELL_CACHE_LIMIT = 65536
_STYLE_CACHE_LIMIT = 16384


def _style_id(style: Style) -> int:
    """Return the interned Rust style identifier for ``style``."""
    sid = _STYLE_TO_ID.get(style)
    if sid is not None:
        return sid
    sid = int(
        _rust_core.register_style(
            style.foreground,
            style.background,
            bool(style.bold),
            bool(style.italic),
            bool(style.dim),
            bool(style.strike),
            bool(style.reverse),
        )
    )
    _STYLE_TO_ID[style] = sid
    _ID_TO_STYLE[sid] = style
    return sid


def _style_from_id(sid: int) -> Style:
    """Return the Python ``Style`` corresponding to an interned Rust ``style_id``."""
    style = _ID_TO_STYLE.get(sid)
    if style is not None:
        return style
    fg, bg, bold, italic, dim, strike, reverse = _rust_core.get_style(sid)
    style = Style(
        foreground=fg,
        background=bg,
        bold=bold,
        italic=italic,
        dim=dim,
        strike=strike,
        reverse=reverse,
    )
    _ID_TO_STYLE[sid] = style
    _STYLE_TO_ID[style] = sid
    return style


def _shared_cell(glyph: str, style: Style) -> Cell:
    """Return a shared immutable ``Cell`` for ``(glyph, style)``."""
    key = (glyph, style)
    cell = _CELL_CACHE.get(key)
    if cell is not None:
        return cell
    if len(_CELL_CACHE) >= _CELL_CACHE_LIMIT:
        _CELL_CACHE.clear()
        _CELL_CACHE[(" ", DEFAULT_STYLE)] = BLANK_CELL
    cell = Cell(glyph, style)
    _CELL_CACHE[key] = cell
    return cell


def _with_background(style: Style, background: str) -> Style:
    """Return ``style`` with ``background`` applied, cached by ``(style, background)``."""
    key = (style, background)
    derived = _BG_CACHE.get(key)
    if derived is not None:
        return derived
    if len(_BG_CACHE) >= _STYLE_CACHE_LIMIT:
        _BG_CACHE.clear()
    derived = replace(style, background=background)
    _BG_CACHE[key] = derived
    return derived


def _inverted_style(style: Style) -> Style:
    """Return ``style`` with ``reverse`` toggled, cached."""
    inverted = _INVERT_CACHE.get(style)
    if inverted is not None:
        return inverted
    if len(_INVERT_CACHE) >= _STYLE_CACHE_LIMIT:
        _INVERT_CACHE.clear()
    inverted = replace(style, reverse=not style.reverse)
    _INVERT_CACHE[style] = inverted
    return inverted


class Canvas:
    """Clipped two-dimensional cell buffer."""

    __slots__ = ("width", "height", "_rust", "_cells")

    def __init__(self, width: int, height: int, *, _use_rust: bool | None = None) -> None:
        """Allocate the full grid of blank cells."""
        self.width = width
        self.height = height
        use_rust = RUST_CORE_AVAILABLE if _use_rust is None else (_use_rust and RUST_CORE_AVAILABLE)
        if use_rust:
            self._rust: Any | None = _rust_core.RustCanvas(width, height)
            self._cells: list[list[Cell]] | None = None
        else:
            self._rust = None
            self._cells = [[BLANK_CELL] * width for _ in range(height)]
        self.__post_init__()

    def __post_init__(self) -> None:
        """Hook preserved for subclasses and tests that override dataclass initialisation."""

    @property
    def uses_rust(self) -> bool:
        """Return whether this canvas is backed by the compiled Rust core."""
        return self._rust is not None

    @property
    def cells(self) -> list[list[Cell]]:
        """Return the two-dimensional cell grid, materialising lazily for Rust canvases."""
        cells = self._cells
        if cells is not None:
            return cells
        assert self._rust is not None
        raw_rows = self._rust.dump()
        cells = [
            [
                Cell(glyph, _style_from_id(sid), True) if cont else _shared_cell(glyph, _style_from_id(sid))
                for glyph, sid, cont in row
            ]
            for row in raw_rows
        ]
        self._cells = cells
        return cells

    def set_cell(self, x: int, y: int, character: str, style: Style = DEFAULT_STYLE) -> int:
        """Draw one printable glyph and return its display width.

        A style that names no background keeps the one already in the cell, so a
        foreground-only span cannot punch a hole through the page fill or the
        panel band it is drawn on top of. ``Canvas.fill`` writes cells verbatim
        and stays the way to clear a region on purpose.
        """
        if self._rust is not None:
            self._cells = None
            return int(self._rust.set_cell(x, y, character, _style_id(style)))
        assert self._cells is not None
        glyph, width = cell_glyph(character)
        if not (0 <= y < self.height) or x >= self.width:
            return width
        if width == 0:
            if x > 0:
                previous = self._cells[y][x - 1]
                self._cells[y][x - 1] = Cell(previous.character + character, previous.style, previous.continuation)
            return 0
        if x < 0 or x + width > self.width:
            return width
        style = self._keep_background(x, y, style)
        self._cells[y][x] = _shared_cell(glyph, style)
        for offset in range(1, width):
            self._cells[y][x + offset] = Cell("", style, continuation=True)
        return width

    def _keep_background(self, x: int, y: int, style: Style) -> Style:
        """Return ``style`` with the cell's existing background when it names none."""
        if style.background is not None:
            return style
        assert self._cells is not None
        existing = self._cells[y][x].style.background
        return style if existing is None else _with_background(style, existing)

    def draw_text(
        self,
        x: int,
        y: int,
        text: str,
        style: Style = DEFAULT_STYLE,
        *,
        max_width: int | None = None,
        tab_size: int = 4,
    ) -> int:
        """Draw one unwrapped line and return consumed columns.

        Args:
            x: Left column; may be negative, in which case the text is clipped.
            y: Row; nothing is drawn when it falls outside the canvas.
            text: Single line; ``\\r``, ``\\n``, and anything past the budget stop
                the draw without raising.
            style: Style applied to every painted cell.
            max_width: Column budget counted from ``x``; the canvas edge always
                wins when it is nearer.
            tab_size: Cells between tab stops, used to expand ``\\t`` in place.

        Returns:
            Columns consumed, which is not the same as characters drawn.
        """
        if self._rust is not None:
            self._cells = None
            return int(self._rust.draw_text(x, y, text, _style_id(style), max_width, tab_size))
        assert self._cells is not None
        limit = self.width - x if max_width is None else min(max_width, self.width - x)
        if limit <= 0 or not text:
            return 0
        # Fast path: printable ASCII on a visible row starting inside the canvas.
        if 0 <= y < self.height and x >= 0 and text.isascii() and text.isprintable():
            chunk = text[:limit]
            row = self._cells[y]
            if style.background is not None:
                for offset, ch in enumerate(chunk):
                    row[x + offset] = _shared_cell(ch, style)
            else:
                last_bg: str | None = None
                resolved = style
                for offset, ch in enumerate(chunk):
                    existing_bg = row[x + offset].style.background
                    if existing_bg != last_bg:
                        last_bg = existing_bg
                        resolved = style if existing_bg is None else _with_background(style, existing_bg)
                    row[x + offset] = _shared_cell(ch, resolved)
            return len(chunk)

        used = 0
        for character in text:
            if character in "\r\n":
                break
            if character == "\t":
                spaces = tab_size - ((x + used) % tab_size)
                spaces = min(spaces, max(0, limit - used))
                self.fill(x + used, y, spaces, 1, style)
                used += spaces
                continue
            width = cell_glyph(character)[1]
            if used + width > limit:
                break
            self.set_cell(x + used, y, character, style)
            used += width
        return used

    def draw_spans(self, x: int, y: int, spans: tuple[Span, ...], *, max_width: int | None = None) -> int:
        """Draw styled fragments without crossing the requested width.

        Args:
            x: Left column.
            y: Row.
            spans: Fragments drawn left to right with their own styles.
            max_width: Column budget counted from ``x``; ``None`` uses the
                distance to the canvas edge.

        Returns:
            Columns consumed.
        """
        used = 0
        limit = self.width - x if max_width is None else min(max_width, self.width - x)
        if limit <= 0:
            return 0
        if self._rust is not None:
            self._cells = None
            rust = self._rust
            for span in spans:
                if used >= limit:
                    break
                if not span.text:
                    continue
                used += int(rust.draw_text(x + used, y, span.text, _style_id(span.style), limit - used, 4))
            return used
        for span in spans:
            if used >= limit:
                break
            used += self.draw_text(x + used, y, span.text, span.style, max_width=limit - used)
        return used

    def fill(self, x: int, y: int, width: int, height: int, style: Style, character: str = " ") -> None:
        """Fill one clipped rectangle.

        Args:
            x: Left column; parts outside the canvas are dropped.
            y: Top row.
            width: Cells to fill horizontally.
            height: Rows to fill vertically.
            style: Style applied to every cell written.
            character: Glyph written into each cell; wide glyphs are not widened.
        """
        if self._rust is not None:
            self._cells = None
            self._rust.fill(x, y, width, height, _style_id(style), character)
            return
        assert self._cells is not None
        y0 = max(0, y)
        y1 = min(self.height, y + height)
        x0 = max(0, x)
        x1 = min(self.width, x + width)
        count = x1 - x0
        if y0 >= y1 or count <= 0:
            return
        cell = _shared_cell(character, style)
        fill_slice = [cell] * count
        for row in range(y0, y1):
            self._cells[row][x0:x1] = fill_slice

    def invert_range(self, x: int, y: int, width: int) -> None:
        """Toggle ``reverse`` across one clipped column range, skipping continuations."""
        if not 0 <= y < self.height or width <= 0:
            return
        if self._rust is not None:
            self._cells = None
            self._rust.invert_range(x, y, width)
            return
        assert self._cells is not None
        row = self._cells[y]
        for column in range(max(0, x), min(self.width, x + width)):
            cell = row[column]
            if cell.continuation:
                continue
            row[column] = _shared_cell(cell.character, _inverted_style(cell.style))

    def cell_at(self, x: int, y: int) -> Cell:
        """Return one cell without materialising the full canvas grid."""
        if not (0 <= y < self.height and 0 <= x < self.width):
            raise IndexError(f"canvas coordinate ({x}, {y}) out of bounds for {self.width}x{self.height}")
        if self._rust is not None:
            raw = self._rust.get_cell_raw(x, y)
            assert raw is not None
            glyph, sid, cont = raw
            return Cell(glyph, _style_from_id(sid), True) if cont else _shared_cell(glyph, _style_from_id(sid))
        assert self._cells is not None
        return self._cells[y][x]

    def row_cells(self, y: int) -> list[Cell]:
        """Return one row of cells without materialising the rest of the canvas."""
        if not 0 <= y < self.height:
            raise IndexError(f"canvas row {y} out of bounds for height {self.height}")
        if self._rust is not None:
            return [
                Cell(glyph, _style_from_id(sid), True) if cont else _shared_cell(glyph, _style_from_id(sid))
                for glyph, sid, cont in self._rust.get_row_raw(y)
            ]
        assert self._cells is not None
        return list(self._cells[y])

    def row_text(self, y: int, left: int, right: int) -> str:
        """Return the concatenated characters in ``[max(0, left), max(0, right))`` on row ``y``."""
        if not 0 <= y < self.height:
            return ""
        if self._rust is not None:
            return str(self._rust.row_text(y, left, right))
        assert self._cells is not None
        x0 = max(0, left)
        x1 = max(0, min(self.width, right))
        if x0 >= x1:
            return ""
        return "".join(cell.character for cell in self._cells[y][x0:x1])

    def restyle(self, x: int, y: int, width: int, transform: Callable[[Style], Style]) -> None:
        """Rewrite the style of one clipped column range, leaving glyphs alone.

        Selection is a repaint of cells that were already drawn, so it must be
        able to change a style without disturbing the character underneath.

        Args:
            x: Left column of the range.
            y: Row to rewrite; out-of-range rows are ignored.
            width: Cells to visit, clipped to the canvas.
            transform: Applied to the current style of each cell; wide glyph
                continuation cells are skipped so only the leader is rewritten.
        """
        if not 0 <= y < self.height or width <= 0:
            return
        x0 = max(0, x)
        x1 = min(self.width, x + width)
        if x0 >= x1:
            return
        if self._rust is not None:
            self._cells = None
            raw_row = self._rust.get_row_raw(y)
            for column in range(x0, x1):
                glyph, sid, cont = raw_row[column]
                if cont:
                    continue
                new_style = transform(_style_from_id(sid))
                self._rust.set_cell_raw(column, y, glyph, _style_id(new_style), False)
            return
        assert self._cells is not None
        row = self._cells[y]
        for column in range(x0, x1):
            cell = row[column]
            if cell.continuation:
                continue
            row[column] = _shared_cell(cell.character, transform(cell.style))
