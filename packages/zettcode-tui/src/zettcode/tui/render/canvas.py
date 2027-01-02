"""Clipped two-dimensional cell buffer with optional Rust acceleration."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from wcwidth import wcwidth

from .image import CanvasImage
from .style import BLANK_CELL, DEFAULT_STYLE, Cell, Span, Style
from .text import cell_glyph, display_width

#: Bounds of the ``isize`` coordinates the Rust core accepts; larger Python ints take the Python path.
_ISIZE_MIN = -sys.maxsize - 1
_ISIZE_MAX = sys.maxsize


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
if RUST_CORE_AVAILABLE:
    object.__setattr__(DEFAULT_STYLE, "_rust_id", 0)
_BG_CACHE: dict[tuple[Style, str], Style] = {}
_INVERT_CACHE: dict[Style, Style] = {}
_CELL_BY_STYLE: dict[Style, dict[str, Cell]] = {DEFAULT_STYLE: {" ": BLANK_CELL}}
_CELL_TOTAL = 1
_CONT_CELL_CACHE: dict[Style, Cell] = {}
_CELL_CACHE_LIMIT = 65536
_STYLE_CACHE_LIMIT = 16384


def _style_id(style: Style) -> int:
    """Return the interned Rust style identifier for ``style``."""
    sid = style._rust_id
    if sid is not None:
        return sid
    sid = _STYLE_TO_ID.get(style)
    if sid is None:
        sid = int(
            _rust_core.register_style(
                style.foreground,
                style.background,
                bool(style.bold),
                bool(style.italic),
                bool(style.dim),
                bool(style.strike),
                bool(style.reverse),
                bool(style.underline),
                style.link,
            )
        )
        _STYLE_TO_ID[style] = sid
        _ID_TO_STYLE[sid] = style
    object.__setattr__(style, "_rust_id", sid)
    return sid


def _style_from_id(sid: int) -> Style:
    """Return the Python ``Style`` corresponding to an interned Rust ``style_id``."""
    style = _ID_TO_STYLE.get(sid)
    if style is not None:
        return style
    fg, bg, bold, italic, dim, strike, reverse, underline, link = _rust_core.get_style(sid)
    style = Style(
        foreground=fg,
        background=bg,
        bold=bold,
        italic=italic,
        dim=dim,
        strike=strike,
        reverse=reverse,
        underline=underline,
        link=link,
    )
    object.__setattr__(style, "_rust_id", sid)
    _ID_TO_STYLE[sid] = style
    _STYLE_TO_ID[style] = sid
    return style


def _glyph_map(style: Style) -> dict[str, Cell]:
    """Return the per-style ``glyph -> Cell`` map, creating one when needed."""
    global _CELL_TOTAL
    gmap = _CELL_BY_STYLE.get(style)
    if gmap is not None:
        return gmap
    if _CELL_TOTAL >= _CELL_CACHE_LIMIT or len(_CELL_BY_STYLE) >= _STYLE_CACHE_LIMIT:
        _CELL_BY_STYLE.clear()
        _CELL_BY_STYLE[DEFAULT_STYLE] = {" ": BLANK_CELL}
        _CELL_TOTAL = 1
        gmap = _CELL_BY_STYLE.get(style)
        if gmap is not None:
            return gmap
    gmap = {}
    _CELL_BY_STYLE[style] = gmap
    return gmap


def _shared_cell(glyph: str, style: Style) -> Cell:
    """Return a shared immutable ``Cell`` for ``(glyph, style)``."""
    global _CELL_TOTAL
    gmap = _glyph_map(style)
    cell = gmap.get(glyph)
    if cell is not None:
        return cell
    if _CELL_TOTAL >= _CELL_CACHE_LIMIT or len(_CELL_BY_STYLE) >= _STYLE_CACHE_LIMIT:
        _CELL_BY_STYLE.clear()
        _CELL_BY_STYLE[DEFAULT_STYLE] = {" ": BLANK_CELL}
        _CELL_TOTAL = 1
        gmap = _glyph_map(style)
    cell = Cell(glyph, style)
    gmap[glyph] = cell
    _CELL_TOTAL += 1
    return cell


def _continuation_cell(style: Style) -> Cell:
    """Return a shared immutable wide-glyph continuation ``Cell`` for ``style``."""
    cell = _CONT_CELL_CACHE.get(style)
    if cell is not None:
        return cell
    if len(_CONT_CELL_CACHE) >= _STYLE_CACHE_LIMIT:
        _CONT_CELL_CACHE.clear()
    cell = Cell("", style, continuation=True)
    _CONT_CELL_CACHE[style] = cell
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


def _blank_style(style: Style) -> Style:
    """Return the style a cell takes when a wide glyph is cleared out from under it.

    Only the background survives: a blank cell must stay a blank cell, so a
    foreground, ``reverse`` from a selection or any other attribute of the glyph
    that used to be there is dropped, while the page fill or panel band under it
    stays whole.
    """
    background = style.background
    if background is None:
        return DEFAULT_STYLE
    return _with_background(DEFAULT_STYLE, background)


def _fill_width(character: str) -> int:
    """Return the columns a fill glyph occupies, never less than one cell."""
    width = display_width(character)
    return width if width > 1 else 1


def _glyph_span(row: list[Cell], column: int) -> tuple[int, int] | None:
    """Return the inclusive ``(lead, end)`` of the wide glyph touching ``column``.

    ``None`` when the cell is an ordinary one-column cell. A continuation cell
    walks left to the cell that leads it; a leader with continuation cells to its
    right ends at the last of them. A stray run of continuation cells with no
    leader in front of it (which no Canvas write leaves) is still reported so a
    caller can clear it.
    """
    length = len(row)
    if row[column].continuation:
        lead = column
        while lead > 0 and row[lead].continuation:
            lead -= 1
    elif column + 1 < length and row[column + 1].continuation:
        lead = column
    else:
        return None
    end = column
    while end + 1 < length and row[end + 1].continuation:
        end += 1
    return lead, end


class Canvas:
    """Clipped two-dimensional cell buffer."""

    __slots__ = ("width", "height", "_rust", "_cells", "_row_uniform", "_row_clean_from", "_images")

    def __init__(self, width: int, height: int, *, _use_rust: bool | None = None) -> None:
        """Allocate the full grid of blank cells."""
        self.width = width
        self.height = height
        use_rust = RUST_CORE_AVAILABLE if _use_rust is None else (_use_rust and RUST_CORE_AVAILABLE)
        if use_rust:
            self._rust: Any | None = _rust_core.RustCanvas(width, height)
            self._cells: list[list[Cell]] | None = None
            self._row_uniform: list[bool] | None = None
            self._row_clean_from: list[int] | None = None
        else:
            self._rust = None
            self._cells = [[BLANK_CELL] * width for _ in range(height)]
            self._row_uniform = [True] * height
            self._row_clean_from = [0] * height
        self._images: list[CanvasImage] = []
        self.__post_init__()

    @property
    def images(self) -> tuple[CanvasImage, ...]:
        """Return native terminal image placements scheduled for this frame."""
        return tuple(self._images)

    def add_image(self, image: CanvasImage) -> None:
        """Register one native terminal image placement on this frame."""
        if (
            image.cols > 0
            and image.rows > 0
            and 0 <= image.x
            and 0 <= image.y
            and image.x + image.cols <= self.width
            and image.y + image.rows <= self.height
        ):
            self._images.append(image)

    def clear_images(self) -> None:
        """Drop all scheduled native terminal image placements on this frame."""
        self._images.clear()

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

        A wide glyph owns its leading cell plus one continuation cell per extra
        column; overwriting any cell of one clears the rest of it to blank
        spaces, so the row never keeps a torn half of a glyph.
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
                if self._row_uniform is not None:
                    self._row_uniform[y] = False
                if self._row_clean_from is not None and x > self._row_clean_from[y]:
                    self._row_clean_from[y] = x
            return 0
        if x < 0 or x + width > self.width:
            return width
        row = self._cells[y]
        if style.background is None:
            existing = row[x].style.background
            if existing is not None:
                style = _with_background(style, existing)
        clean_from = self._row_clean_from
        if clean_from is None or x < clean_from[y]:
            if width == 1:
                if row[x].continuation:
                    self._clear_glyph_at(row, x)
                elif x + 1 < self.width and row[x + 1].continuation:
                    self._clear_glyph_at(row, x)
            else:
                self._clear_overlapping_glyphs(row, x, width)
        row[x] = _shared_cell(glyph, style)
        if width > 1:
            cont = _continuation_cell(style)
            for offset in range(1, width):
                row[x + offset] = cont
        if self._row_uniform is not None:
            self._row_uniform[y] = False
        if clean_from is not None and x + width > clean_from[y]:
            clean_from[y] = x + width
        return width

    def _clear_glyph_at(self, row: list[Cell], column: int) -> None:
        """Blank the whole wide glyph touching ``column``, including the half outside a rectangle."""
        span = _glyph_span(row, column)
        if span is None:
            return
        lead, end = span
        for col in range(lead, end + 1):
            row[col] = _shared_cell(" ", _blank_style(row[col].style))

    def _clear_overlapping_glyphs(self, row: list[Cell], x: int, width: int) -> None:
        """Blank every wide glyph whose leading or continuation cell overlaps ``[x, x + width)``."""
        for column in range(x, x + width):
            if _glyph_span(row, column) is not None:
                self._clear_glyph_at(row, column)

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
            size = len(chunk)
            clean_from = self._row_clean_from
            in_clean_tail = clean_from is not None and x >= clean_from[y]
            # Every cell of the chunk is rewritten as a one-column cell, so only a
            # wide glyph cut by either edge of the chunk can be left half-written.
            if not in_clean_tail:
                if row[x].continuation:
                    self._clear_glyph_at(row, x)
                if x + size < self.width and row[x + size].continuation:
                    self._clear_glyph_at(row, x + size)
            if style.background is not None or in_clean_tail:
                resolved = style
                if style.background is None:
                    existing_bg = row[x].style.background
                    if existing_bg is not None:
                        resolved = _with_background(style, existing_bg)
                gmap = _glyph_map(resolved)
                gget = gmap.get
                col = x
                for ch in chunk:
                    cell = gget(ch)
                    if cell is None:
                        cell = _shared_cell(ch, resolved)
                        gmap = _glyph_map(resolved)
                        gget = gmap.get
                    row[col] = cell
                    col += 1
            else:
                last_bg = row[x].style.background
                resolved = style if last_bg is None else _with_background(style, last_bg)
                gmap = _glyph_map(resolved)
                gget = gmap.get
                col = x
                for ch in chunk:
                    existing_bg = row[col].style.background
                    if existing_bg != last_bg:
                        last_bg = existing_bg
                        resolved = style if existing_bg is None else _with_background(style, existing_bg)
                        gmap = _glyph_map(resolved)
                        gget = gmap.get
                    cell = gget(ch)
                    if cell is None:
                        cell = _shared_cell(ch, resolved)
                        gmap = _glyph_map(resolved)
                        gget = gmap.get
                    row[col] = cell
                    col += 1
            if self._row_uniform is not None:
                self._row_uniform[y] = False
            if clean_from is not None and x + size > clean_from[y]:
                clean_from[y] = x + size
            return size

        used = 0
        on_row = 0 <= y < self.height
        row_cells = self._cells[y] if on_row else None
        clean_from = self._row_clean_from if on_row else None
        clean_col = clean_from[y] if clean_from is not None else self.width
        has_bg = style.background is not None
        last_ch = ""
        last_glyph = ""
        last_w = 0
        last_row_bg: str | None = None
        resolved_style = style
        cur_gmap: dict[str, Cell] | None = _glyph_map(style) if has_bg else None
        cur_gget = cur_gmap.get if cur_gmap is not None else None
        max_col_written = -1
        for character in text:
            if character in "\r\n":
                break
            if character == "\t":
                spaces = tab_size - ((x + used) % tab_size)
                spaces = min(spaces, max(0, limit - used))
                self.fill(x + used, y, spaces, 1, style)
                if clean_from is not None:
                    clean_col = clean_from[y]
                used += spaces
                continue
            if character == last_ch:
                glyph, width = last_glyph, last_w
            else:
                glyph, width = cell_glyph(character)
                last_ch, last_glyph, last_w = character, glyph, width
            if used + width > limit:
                break
            col = x + used
            if row_cells is not None and col >= 0 and width > 0 and col + width <= self.width:
                if has_bg:
                    cell_style = style
                else:
                    existing_bg = row_cells[col].style.background
                    if cur_gget is None or existing_bg != last_row_bg:
                        last_row_bg = existing_bg
                        resolved_style = style if existing_bg is None else _with_background(style, existing_bg)
                        cur_gmap = _glyph_map(resolved_style)
                        cur_gget = cur_gmap.get
                    cell_style = resolved_style
                if col < clean_col:
                    if width == 1:
                        if row_cells[col].continuation or (col + 1 < self.width and row_cells[col + 1].continuation):
                            self._clear_glyph_at(row_cells, col)
                    else:
                        self._clear_overlapping_glyphs(row_cells, col, width)
                assert cur_gget is not None
                cell = cur_gget(glyph)
                if cell is None:
                    cell = _shared_cell(glyph, cell_style)
                    cur_gmap = _glyph_map(cell_style)
                    cur_gget = cur_gmap.get
                row_cells[col] = cell
                if width > 1:
                    cont = _continuation_cell(cell_style)
                    for offset in range(1, width):
                        row_cells[col + offset] = cont
                if col + width > max_col_written:
                    max_col_written = col + width
            else:
                self.set_cell(col, y, character, style)
                if clean_from is not None:
                    clean_col = clean_from[y]
            used += width
        if max_col_written >= 0:
            if self._row_uniform is not None:
                self._row_uniform[y] = False
            if clean_from is not None and max_col_written > clean_from[y]:
                clean_from[y] = max_col_written
        return used

    def clear(self, style: Style = DEFAULT_STYLE) -> None:
        """Reset every cell in this canvas to a blank space in ``style``."""
        self._images.clear()
        if self._rust is not None:
            self._cells = None
            self._rust.clear(_style_id(style))
            return
        blank = BLANK_CELL if style is DEFAULT_STYLE or style == DEFAULT_STYLE else _shared_cell(" ", style)
        width = self.width
        self._cells = [[blank] * width for _ in range(self.height)]
        self._row_uniform = [True] * self.height
        self._row_clean_from = [0] * self.height

    def copy_from(self, source: Canvas) -> None:
        """Overwrite every cell of this canvas from a same-sized ``source`` canvas."""
        if not isinstance(source, Canvas):
            raise TypeError(f"copy_from source must be a Canvas, not {type(source).__name__}")
        if self.width != source.width or self.height != source.height:
            raise ValueError(f"canvas size mismatch: {self.width}x{self.height} != {source.width}x{source.height}")
        if source is self:
            return
        self._images = list(source._images)
        if self._rust is not None and source._rust is not None:
            self._cells = None
            self._rust.copy_from(source._rust)
            return
        if self._rust is None and source._rust is None:
            assert source._cells is not None
            self._cells = [list(row) for row in source._cells]
            self._row_uniform = list(source._row_uniform) if source._row_uniform is not None else [False] * self.height
            self._row_clean_from = (
                list(source._row_clean_from) if source._row_clean_from is not None else [self.width] * self.height
            )
            return
        self.blit_rect(source, 0, 0, 0, 0, self.width, self.height)

    def blit_rect(
        self,
        source: Canvas,
        x: int,
        y: int,
        source_x: int = 0,
        source_y: int = 0,
        width: int | None = None,
        height: int | None = None,
    ) -> None:
        """Copy one clipped rectangle from ``source`` into this canvas, keeping wide glyphs whole."""
        if not isinstance(source, Canvas):
            raise TypeError(f"blit_rect source must be a Canvas, not {type(source).__name__}")
        if (
            self._rust is not None
            and source._rust is not None
            and _ISIZE_MIN <= x <= _ISIZE_MAX
            and _ISIZE_MIN <= y <= _ISIZE_MAX
            and _ISIZE_MIN <= source_x <= _ISIZE_MAX
            and _ISIZE_MIN <= source_y <= _ISIZE_MAX
            and (width is None or _ISIZE_MIN <= width <= _ISIZE_MAX)
            and (height is None or _ISIZE_MIN <= height <= _ISIZE_MAX)
        ):
            self._cells = None
            if source is self:
                self._rust.blit_rect_self(x, y, source_x, source_y, width, height)
            else:
                self._rust.blit_rect(source._rust, x, y, source_x, source_y, width, height)
            return
        row_count = source.height - source_y if height is None else height
        if row_count <= 0:
            return
        sy = source_y
        dy = y
        if sy < 0:
            cut = min(-sy, row_count)
            dy += cut
            sy += cut
            row_count -= cut
        if dy < 0:
            cut = min(-dy, row_count)
            sy += cut
            dy += cut
            row_count -= cut
        if row_count <= 0 or dy >= self.height or sy >= source.height:
            return
        rows = min(row_count, self.height - dy, source.height - sy)
        if rows <= 0:
            return
        # Fast path: full-width non-self Python blit copies whole rows in C when no
        # source row starts with a stray continuation cell that ``blit_row`` would strip.
        if (
            source is not self
            and self._rust is None
            and source._rust is None
            and type(self).blit_row is _CANVAS_BLIT_ROW
            and x == 0
            and source_x == 0
            and self.width == source.width
            and (width is None or width >= self.width)
            and self._cells is not None
            and source._cells is not None
            and (self.width == 0 or not any(source._cells[sy + o][0].continuation for o in range(rows)))
        ):
            dst_cells = self._cells
            src_cells = source._cells
            dst_uniform = self._row_uniform
            src_uniform = source._row_uniform
            dst_clean = self._row_clean_from
            src_clean = source._row_clean_from
            w = self.width
            for offset in range(rows):
                dst_y = dy + offset
                src_y = sy + offset
                dst_cells[dst_y] = list(src_cells[src_y])
                if dst_uniform is not None:
                    dst_uniform[dst_y] = src_uniform[src_y] if src_uniform is not None else False
                if dst_clean is not None:
                    dst_clean[dst_y] = src_clean[src_y] if src_clean is not None else w
            return
        if source is self and dy > sy:
            for offset in range(rows - 1, -1, -1):
                self.blit_row(source, x, dy + offset, source_x, sy + offset, width)
        else:
            for offset in range(rows):
                self.blit_row(source, x, dy + offset, source_x, sy + offset, width)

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
        if limit <= 0 or not spans:
            return 0
        if self._rust is not None:
            self._cells = None
            rust = self._rust
            if len(spans) == 1:
                span = spans[0]
                if not span.text:
                    return 0
                return int(rust.draw_text(x, y, span.text, _style_id(span.style), limit, 4))
            if _ISIZE_MIN <= x <= _ISIZE_MAX and _ISIZE_MIN <= y <= _ISIZE_MAX and _ISIZE_MIN <= limit <= _ISIZE_MAX:
                return int(
                    rust.draw_spans(
                        x,
                        y,
                        [
                            (
                                span.text,
                                sid if (sid := span.style._rust_id) is not None else _style_id(span.style),
                            )
                            for span in spans
                            if span.text
                        ],
                        limit,
                    )
                )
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

    def blit_row(
        self,
        source: Canvas,
        x: int,
        y: int,
        source_x: int = 0,
        source_y: int = 0,
        width: int | None = None,
    ) -> None:
        """Copy one horizontal span of ``source`` into row ``y`` starting at column ``x``.

        This is a raw cell copy, continuation cells included, so a cached off-screen
        row can be blitted back without re-drawing its glyphs.

        A wide glyph is never torn: a source span that starts or ends inside one
        drops the partial glyph, and an existing wide glyph whose leading or
        continuation cell overlaps the destination span is cleared to blank cells
        (keeping only their background) before the copy is written.

        Args:
            source: Canvas to copy from.
            x: Destination column; a negative value crops the left of the span.
            y: Destination row; outside the canvas nothing is copied.
            source_x: First source column.
            source_y: Source row; outside the source canvas nothing is copied.
            width: Columns to copy; ``None`` copies to the end of the source row.
        """
        if not isinstance(source, Canvas):
            raise TypeError(f"blit_row source must be a Canvas, not {type(source).__name__}")
        if y < 0 or y >= self.height:
            return
        if source_y < 0 or source_y >= source.height:
            return
        if (
            self._rust is not None
            and source._rust is not None
            and _ISIZE_MIN <= x <= _ISIZE_MAX
            and _ISIZE_MIN <= y <= _ISIZE_MAX
            and _ISIZE_MIN <= source_x <= _ISIZE_MAX
            and _ISIZE_MIN <= source_y <= _ISIZE_MAX
            and (width is None or _ISIZE_MIN <= width <= _ISIZE_MAX)
        ):
            self._cells = None
            if source is self:
                self._rust.blit_row_self(x, y, source_x, source_y, width)
            else:
                self._rust.blit_row(source._rust, x, y, source_x, source_y, width)
            return
        count = source.width - source_x if width is None else width
        if count <= 0:
            return
        src_x = source_x
        dst_x = x
        length = count
        if src_x < 0:
            cut = min(-src_x, length)
            dst_x += cut
            src_x += cut
            length -= cut
        if dst_x < 0:
            cut = min(-dst_x, length)
            src_x += cut
            dst_x += cut
            length -= cut
        if length <= 0 or dst_x >= self.width or src_x >= source.width:
            return
        length = min(length, self.width - dst_x, source.width - src_x)
        if length <= 0:
            return

        # Fast path: pure-Python full-row blit from a distinct canvas (the common row/panel cache path).
        if self._rust is None and source._rust is None and source is not self and src_x == 0 and length == source.width:
            assert self._cells is not None and source._cells is not None
            source_row = source._cells[source_y]
            if not source_row[0].continuation:
                row = self._cells[y]
                dst_end = dst_x + length
                clean_from = self._row_clean_from
                if clean_from is None or dst_x < clean_from[y]:
                    if row[dst_x].continuation:
                        self._clear_glyph_at(row, dst_x)
                    if dst_end < self.width and row[dst_end].continuation:
                        self._clear_glyph_at(row, dst_end)
                row[dst_x:dst_end] = source_row
                if self._row_uniform is not None:
                    self._row_uniform[y] = False
                if clean_from is not None and dst_end > clean_from[y]:
                    clean_from[y] = dst_end
                return

        # Snapshot the source row, so a canvas blitted onto itself still reads the
        # cells it had before the copy.
        source_row = source.row_cells(source_y)
        # A span that starts inside a wide glyph drops the glyph's trailing continuation cells.
        trim = 0
        while trim < length and source_row[src_x + trim].continuation:
            trim += 1
        if trim:
            src_x += trim
            dst_x += trim
            length -= trim
            if length <= 0:
                return
        # A span that stops inside a wide glyph drops its leader as well.
        end = src_x + length
        if end < source.width and source_row[end].continuation:
            while end > src_x and source_row[end - 1].continuation:
                end -= 1
            length = end - src_x - 1
            if length <= 0:
                return
        copied = source_row[src_x : src_x + length]
        dst_end = dst_x + length

        if self._rust is not None:
            self._cells = None
            dest_row = self.row_cells(y)
            cleared: list[int] = []
            for column in (dst_x, dst_end):
                if column < self.width and dest_row[column].continuation:
                    span = _glyph_span(dest_row, column)
                    if span is not None:
                        self._clear_glyph_at(dest_row, column)
                        lead, last = span
                        cleared.extend(range(lead, last + 1))
            for column in cleared:
                cell = dest_row[column]
                self._rust.set_cell_raw(column, y, cell.character, _style_id(cell.style), cell.continuation)
            for offset, cell in enumerate(copied):
                self._rust.set_cell_raw(dst_x + offset, y, cell.character, _style_id(cell.style), cell.continuation)
            return
        assert self._cells is not None
        row = self._cells[y]
        for column in (dst_x, dst_end):
            if column < self.width and row[column].continuation:
                self._clear_glyph_at(row, column)
        row[dst_x:dst_end] = copied
        if self._row_uniform is not None:
            self._row_uniform[y] = False
        if self._row_clean_from is not None and dst_end > self._row_clean_from[y]:
            self._row_clean_from[y] = dst_end

    def blit_cells(self, y: int, x0: int, cells: list[Cell]) -> None:
        """Write a pre-rendered whole-glyph cell slice at ``(x0, y)`` while preserving wide-glyph invariants.

        Requires ``self._cells is not None``, ``0 <= y < self.height``, ``0 <= x0``, and
        ``x0 + len(cells) <= self.width`` with whole glyphs inside ``cells``. Any existing wide
        glyph straddling ``x0`` or ``x0 + len(cells)`` is cleared before replacing the slice.
        """
        length = len(cells)
        if length <= 0 or not (0 <= y < self.height):
            return
        x1 = x0 + length
        if x0 < 0 or x1 > self.width:
            return
        if self._rust is not None:
            self._cells = None
            dest_row = self.row_cells(y)
            cleared: list[int] = []
            for column in (x0, x1):
                if column < self.width and dest_row[column].continuation:
                    span = _glyph_span(dest_row, column)
                    if span is not None:
                        self._clear_glyph_at(dest_row, column)
                        lead, last = span
                        cleared.extend(range(lead, last + 1))
            for column in cleared:
                c = dest_row[column]
                self._rust.set_cell_raw(column, y, c.character, _style_id(c.style), c.continuation)
            for offset, c in enumerate(cells):
                self._rust.set_cell_raw(x0 + offset, y, c.character, _style_id(c.style), c.continuation)
            return
        assert self._cells is not None
        row = self._cells[y]
        clean_from = self._row_clean_from
        if clean_from is None or x0 < clean_from[y]:
            if row[x0].continuation:
                self._clear_glyph_at(row, x0)
            if x1 < self.width and row[x1].continuation:
                self._clear_glyph_at(row, x1)
        row[x0:x1] = cells
        if self._row_uniform is not None:
            self._row_uniform[y] = False
        if clean_from is not None and x1 > clean_from[y]:
            clean_from[y] = x1

    def fill(self, x: int, y: int, width: int, height: int, style: Style, character: str = " ") -> None:
        """Fill one clipped rectangle.

        Args:
            x: Left column; parts outside the canvas are dropped.
            y: Top row.
            width: Cells to fill horizontally.
            height: Rows to fill vertically.
            style: Style applied to every cell written.
            character: Glyph written into each cell. A wide glyph is placed whole,
                with its continuation cells, tiling the row from the rectangle's
                left edge; a trailing column too narrow for it becomes a blank
                cell of ``style``.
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
        glyph_width = _fill_width(character)
        cell = _shared_cell(character, style)
        blank = _shared_cell(" ", style)
        full_uniform_row = x0 == 0 and x1 == self.width and glyph_width <= 1
        clean_from = self._row_clean_from
        for row_index in range(y0, y1):
            row = self._cells[row_index]
            # A wide glyph cut by either edge of the rectangle is cleared whole,
            # including the half that lies outside the rectangle.
            if clean_from is None or x0 < clean_from[row_index]:
                if row[x0].continuation:
                    self._clear_glyph_at(row, x0)
                if x1 < self.width and row[x1].continuation:
                    self._clear_glyph_at(row, x1)
            if glyph_width <= 1:
                row[x0:x1] = [cell] * count
                if self._row_uniform is not None:
                    self._row_uniform[row_index] = full_uniform_row
                if clean_from is not None:
                    if x1 == self.width:
                        clean_from[row_index] = x0
                    elif x1 > clean_from[row_index]:
                        clean_from[row_index] = x1
                continue
            if self._row_uniform is not None:
                self._row_uniform[row_index] = False
            if clean_from is not None and x1 > clean_from[row_index]:
                clean_from[row_index] = x1
            cont = _continuation_cell(style)
            column = x0
            while column + glyph_width <= x1:
                row[column] = cell
                for offset in range(1, glyph_width):
                    row[column + offset] = cont
                column += glyph_width
            if column < x1:
                row[column:x1] = [blank] * (x1 - column)

    def invert_range(self, x: int, y: int, width: int) -> None:
        """Toggle ``reverse`` across one clipped column range, skipping continuations."""
        if not 0 <= y < self.height or width <= 0:
            return
        if self._rust is not None:
            self._cells = None
            self._rust.invert_range(x, y, width)
            return
        assert self._cells is not None
        x0 = 0 if x < 0 else x
        x1 = x + width
        if x1 > self.width:
            x1 = self.width
        if x0 >= x1:
            return
        row = self._cells[y]
        for column in range(x0, x1):
            cell = row[column]
            if cell.continuation:
                continue
            inv = cell._inverted
            if inv is None:
                inv = _shared_cell(cell.character, _inverted_style(cell.style))
                object.__setattr__(cell, "_inverted", inv)
                object.__setattr__(inv, "_inverted", cell)
            row[column] = inv
        if self._row_uniform is not None:
            self._row_uniform[y] = False
        if self._row_clean_from is not None and x1 > self._row_clean_from[y]:
            self._row_clean_from[y] = x1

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
            if x1 - x0 == 1:
                raw = self._rust.get_cell_raw(x0, y)
                if raw is not None:
                    glyph, sid, cont = raw
                    if not cont:
                        new_style = transform(_style_from_id(sid))
                        self._rust.set_cell_raw(x0, y, glyph, _style_id(new_style), False)
                return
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
        if self._row_uniform is not None:
            self._row_uniform[y] = False
        if self._row_clean_from is not None and x1 > self._row_clean_from[y]:
            self._row_clean_from[y] = x1

    def draw_shadow(
        self,
        x: int,
        y: int,
        width: int,
        height: int,
        *,
        backdrop: str = "#000000",
        page_bg: str = "#1a1d24",
        amount: float = 0.35,
    ) -> None:
        """Softly darken a 1-cell right and bottom drop shadow around ``(x, y, width, height)``."""
        if width <= 0 or height <= 0:
            return
        from .color import blend

        cache: dict[Style, Style] = {}

        def darken(style: Style) -> Style:
            cached = cache.get(style)
            if cached is not None:
                return cached
            bg = blend(style.background or page_bg, backdrop, amount)
            fg = blend(style.foreground, backdrop, amount) if style.foreground is not None else None
            # Deliberately omit ``link`` so drop-shadow cells never remain clickable hyperlinks.
            shaded = Style(
                foreground=fg,
                background=bg,
                bold=False,
                italic=style.italic,
                dim=True,
                strike=style.strike,
                reverse=style.reverse,
                underline=style.underline,
            )
            cache[style] = shaded
            return shaded

        # Right 1-column shadow starting one row down.
        right_x = x + width
        if 0 <= right_x < self.width:
            for row_y in range(y + 1, y + height + 1):
                self.restyle(right_x, row_y, 1, darken)
        # Bottom 1-row shadow shifted one column right.
        bottom_y = y + height
        if 0 <= bottom_y < self.height and width > 1:
            self.restyle(x + 1, bottom_y, width - 1, darken)


#: Original ``Canvas.blit_row`` method, compared by identity so monkeypatched tests still run ``blit_row``.
_CANVAS_BLIT_ROW = Canvas.blit_row
