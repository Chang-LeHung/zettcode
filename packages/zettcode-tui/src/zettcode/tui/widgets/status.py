"""One-line status bar with left and right segments."""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeAlias

from ..core.geometry import Constraints, Size
from ..core.widget import Widget
from ..render import DEFAULT_STYLE, Canvas, Cell, Span, Style, TextLine, cell_glyph, truncate_spans
from ..render.style import BLANK_CELL

Text: TypeAlias = str | TextLine | Callable[[], str | TextLine]


#: Columns kept empty between the two segments. Without it a long left segment runs into the right one and the
#: row reads as a single run of words; the gap is what says which part belongs to which side.
GAP = 2


class StatusBar(Widget):
    """Render a left-aligned and a right-aligned segment on one row.

    Shape::

        zettcode              openai/gpt-5 <- right segment, flush to the edge
        ^^^^^^^^^^^^^^^^^^^^^^                ^^^^^^^^^^^^^
        left segment                          never truncated

    The right segment wins when space runs out: it keeps its width and the left
    one is cut instead. A right segment wider than the whole row is drawn alone.
    Either segment may be a callable, read once per paint.

    At least :data:`GAP` columns are left empty between the two. A left segment
    with no room for even one character next to that gap is dropped rather than
    drawn as a stray ellipsis against the right segment, so a narrow row says
    what the row is about and nothing half-written.

    A segment can be a styled :class:`~zettcode.tui.render.TextLine`; its spans
    keep their own colours and attributes. A span that sets no style of its own
    is painted with the bar's muted style, so a plain ``str``, an unstyled line,
    and the golden default all look the same.
    """

    def __init__(
        self,
        left: Text = "",
        right: Text = "",
        *,
        fit_left: Callable[[int], str | TextLine] | None = None,
        gap_fill: Callable[[int, int, int], str | TextLine] | None = None,
        surface: bool = False,
    ) -> None:
        """Store both segments; either may be a callback evaluated at paint time.

        Args:
            left: Drawn at the left edge, truncated when the right segment wins.
            right: Drawn flush to the right edge; it is never truncated, so it
                keeps the width it asks for even at the left segment's expense.
            fit_left: If supplied, render the left segment with its actual column budget after reserving the right.
            gap_fill: Optional callback ``(start_col, gap_width, total_width)`` that paints the space between
                the left and right segments (e.g. a full-width header light sweep).
            surface: Fill the whole row with the theme's raised surface, so the bar reads as a component of its
                own rather than as plain text on the page.
        """
        super().__init__()
        self.left = left
        self.right = right
        self.fit_left = fit_left
        self.gap_fill = gap_fill
        self.surface = surface
        self._row_cache: tuple[tuple[object, ...], list[Cell]] | None = None
        self._rust_row_cache: tuple[tuple[object, ...], Canvas] | None = None
        self._fast_id_cache: tuple[tuple[object, ...], tuple[object, ...], list[Cell] | Canvas] | None = None
        self._gap_width_cache: tuple[tuple[object, ...], object, int] | None = None

    def measure(self, constraints: Constraints) -> Size:
        """Ask for one row and the combined width of both segments."""
        wanted = self._line(self.left).width + self._line(self.right).width
        return constraints.constrain(Size(wanted, 1))

    def render(self, canvas: Canvas) -> None:
        """Draw both segments, letting the right one win when space runs out."""
        if self.rect.empty:
            return
        width = min(self.rect.width, canvas.width - self.rect.x)
        if width <= 0:
            return
        y = self.rect.y
        x0 = self.rect.x
        x1 = x0 + width
        theme = self.theme
        bg = theme.surface if self.surface else None
        right_raw = self.right() if callable(self.right) else self.right
        if 0 <= y < canvas.height and x0 >= 0 and x1 <= canvas.width:
            if not canvas.uses_rust and canvas._cells is not None:
                target_row = canvas._cells[y]
                first_cell = target_row[x0]
                row_uniform = canvas._row_uniform
                clean_from = canvas._row_clean_from
                if self.surface:
                    uniform_dest = True
                    base_bg: str | None = bg
                elif (
                    first_cell is BLANK_CELL
                    or (
                        first_cell.character == " "
                        and first_cell.style.foreground is None
                        and not (
                            first_cell.style.bold
                            or first_cell.style.italic
                            or first_cell.style.dim
                            or first_cell.style.strike
                            or first_cell.style.reverse
                            or first_cell.style.underline
                            or first_cell.style.link is not None
                        )
                    )
                ) and (
                    (row_uniform is not None and row_uniform[y]) or (clean_from is not None and x0 >= clean_from[y])
                ):
                    uniform_dest = True
                    base_bg = first_cell.style.background
                else:
                    uniform_dest = False
                    base_bg = None
            elif self.surface:
                uniform_dest = True
                base_bg = bg
                target_row = None
            else:
                uniform_dest = False
                base_bg = None
                target_row = None

            if uniform_dest:
                right_w = right_raw.width if isinstance(right_raw, TextLine) else self._line_from_value(right_raw).width
                room_before_gap = width - right_w
                left_raw: str | TextLine | None = None
                left_spans: tuple[Span, ...] | None = None
                gap_raw: str | TextLine | None = None
                if right_w < width:
                    if room_before_gap <= GAP:
                        if self.gap_fill is not None and room_before_gap > 0:
                            gap_raw = self.gap_fill(0, room_before_gap, width)
                    else:
                        room = room_before_gap - GAP
                        left_raw = (
                            (self.left() if callable(self.left) else self.left)
                            if self.fit_left is None
                            else self.fit_left(room)
                        )
                        if self.gap_fill is not None:
                            gw_key: tuple[object, ...] = (x0 % 8, room, id(left_raw), self.surface, theme.muted)
                            gw_cached = self._gap_width_cache
                            if gw_cached is not None and gw_cached[0] == gw_key:
                                left_w = gw_cached[2]
                            else:
                                left_line = self._line_from_value(left_raw)
                                left_spans = truncate_spans(left_line.spans, room)
                                left_w = self._rendered_spans_width(x0, left_spans, room)
                                self._gap_width_cache = (gw_key, left_raw, left_w)
                            gap_w = width - right_w - left_w
                            if gap_w > 0:
                                gap_raw = self.gap_fill(left_w, gap_w, width)
                # Fast identity hit: when cached bar segments return the exact same objects,
                # skip span truncation, tinting, and value comparison entirely.
                fast_key: tuple[object, ...] = (
                    x0 % 8,
                    width,
                    self.surface,
                    base_bg,
                    theme.muted,
                    id(right_raw),
                    id(left_raw),
                    id(gap_raw),
                    canvas.uses_rust,
                )
                fast_cached = self._fast_id_cache
                if fast_cached is not None and fast_cached[0] == fast_key:
                    snap = fast_cached[2]
                    if isinstance(snap, Canvas):
                        canvas.blit_row(snap, x0, y, 0, 0, width)
                    else:
                        canvas.blit_cells(y, x0, snap)
                    return

                right_key = right_raw.spans if isinstance(right_raw, TextLine) else right_raw
                left_key = left_raw.spans if isinstance(left_raw, TextLine) else left_raw
                gap_key = gap_raw.spans if isinstance(gap_raw, TextLine) else gap_raw
                cache_key: tuple[object, ...] = (
                    x0 % 8,
                    width,
                    self.surface,
                    base_bg,
                    theme.muted,
                    right_key,
                    left_key,
                    gap_key,
                )
                if target_row is not None:
                    cached = self._row_cache
                    if cached is not None and cached[0] == cache_key:
                        canvas.blit_cells(y, x0, cached[1])
                        self._fast_id_cache = (fast_key, (right_raw, left_raw, gap_raw), cached[1])
                        return
                    if left_raw is not None and left_spans is None:
                        left_line = self._line_from_value(left_raw)
                        left_spans = truncate_spans(left_line.spans, room_before_gap - GAP)
                    self._paint_bar(
                        canvas, x0, y, width, right_raw, left_spans_override=left_spans, gap_override=gap_raw
                    )
                    row_snap = list(target_row[x0:x1])
                    self._row_cache = (cache_key, row_snap)
                    self._fast_id_cache = (fast_key, (right_raw, left_raw, gap_raw), row_snap)
                    return
                if x0 % 4 == 0 or not (
                    self._contains_tab(right_raw) or self._contains_tab(left_raw) or self._contains_tab(gap_raw)
                ):
                    rust_cached = self._rust_row_cache
                    if rust_cached is not None and rust_cached[0] == cache_key:
                        canvas.blit_row(rust_cached[1], x0, y, 0, 0, width)
                        self._fast_id_cache = (fast_key, (right_raw, left_raw, gap_raw), rust_cached[1])
                        return
                    if left_raw is not None and left_spans is None:
                        left_line = self._line_from_value(left_raw)
                        left_spans = truncate_spans(left_line.spans, room_before_gap - GAP)
                    offscreen = (
                        rust_cached[1]
                        if rust_cached is not None
                        and rust_cached[1].width == width
                        and rust_cached[1].uses_rust == canvas.uses_rust
                        else Canvas(width, 1, _use_rust=canvas.uses_rust)
                    )
                    self._paint_bar(
                        offscreen, 0, 0, width, right_raw, left_spans_override=left_spans, gap_override=gap_raw
                    )
                    canvas.blit_row(offscreen, x0, y, 0, 0, width)
                    self._rust_row_cache = (cache_key, offscreen)
                    self._fast_id_cache = (fast_key, (right_raw, left_raw, gap_raw), offscreen)
                    return
                if left_raw is not None and left_spans is None:
                    left_line = self._line_from_value(left_raw)
                    left_spans = truncate_spans(left_line.spans, room_before_gap - GAP)
                self._paint_bar(canvas, x0, y, width, right_raw, left_spans_override=left_spans, gap_override=gap_raw)
                return
        self._paint_bar(canvas, x0, y, width, right_raw)

    @staticmethod
    def _contains_tab(value: str | TextLine | None) -> bool:
        """Return whether ``value`` contains a tab whose stop alignment depends on ``x0``."""
        if value is None:
            return False
        if isinstance(value, TextLine):
            return any("\t" in span.text for span in value.spans)
        return "\t" in value

    @staticmethod
    def _rendered_spans_width(x0: int, spans: tuple[Span, ...], max_width: int) -> int:
        """Return the exact column count ``canvas.draw_spans(x0, ..., spans, max_width=max_width)`` consumes."""
        if max_width <= 0 or not spans:
            return 0
        used = 0
        for span in spans:
            if used >= max_width:
                break
            text = span.text
            if not text:
                continue
            rem = max_width - used
            if text.isascii() and text.isprintable():
                used += min(len(text), rem)
                continue
            span_used = 0
            for ch in text:
                if ch in "\r\n":
                    break
                if ch == "\t":
                    spaces = min(4 - ((x0 + used + span_used) % 4), max(0, rem - span_used))
                    span_used += spaces
                    continue
                _, ch_w = cell_glyph(ch)
                if span_used + ch_w > rem:
                    break
                span_used += ch_w
            used += span_used
        return used

    def _paint_bar(
        self,
        canvas: Canvas,
        x0: int,
        y: int,
        width: int,
        right_raw: str | TextLine,
        *,
        left_spans_override: tuple[Span, ...] | None = None,
        gap_override: str | TextLine | None = None,
    ) -> None:
        if self.surface:
            canvas.fill(x0, y, width, 1, Style(background=self.theme.surface))
        right = self._line_from_value(right_raw)
        right_width = right.width
        if right_width >= width:
            canvas.draw_spans(
                x0,
                y,
                truncate_spans(right.spans, width),
                max_width=width,
            )
            return
        room = width - right_width
        if room <= GAP:
            # Less than one column beside the gap: the right segment is the whole row.
            if self.gap_fill is not None and room > 0:
                gap = (
                    self._line_from_value(gap_override)
                    if gap_override is not None
                    else self._line(self.gap_fill(0, room, width))
                )
                if gap.spans:
                    canvas.draw_spans(x0, y, truncate_spans(gap.spans, room), max_width=room)
            canvas.draw_spans(
                x0 + width - right_width,
                y,
                right.spans,
                max_width=right_width,
            )
            return
        room -= GAP
        if left_spans_override is not None:
            left_spans = left_spans_override
        else:
            left = self._line(self.left if self.fit_left is None else self.fit_left(room))
            left_spans = truncate_spans(left.spans, room)
        left_width = canvas.draw_spans(x0, y, left_spans, max_width=room)
        if self.gap_fill is not None:
            gap_width = width - right_width - left_width
            if gap_width > 0:
                gap = (
                    self._line_from_value(gap_override)
                    if gap_override is not None
                    else self._line(self.gap_fill(left_width, gap_width, width))
                )
                if gap.spans:
                    canvas.draw_spans(
                        x0 + left_width,
                        y,
                        truncate_spans(gap.spans, gap_width),
                        max_width=gap_width,
                    )
        canvas.draw_spans(
            x0 + width - right_width,
            y,
            right.spans,
            max_width=right_width,
        )

    def _line(self, text: Text) -> TextLine:
        """Resolve a segment to a styled line, applying the bar style to bare spans."""
        return self._line_from_value(text() if callable(text) else text)

    def _line_from_value(self, value: str | TextLine) -> TextLine:
        """Apply the bar style to bare spans on an already-resolved segment value."""
        fallback = Style(foreground=self.theme.muted, background=self.theme.surface if self.surface else None)
        if isinstance(value, TextLine):
            return TextLine(tuple(self._tint(span, fallback) for span in value.spans), metadata=value.metadata)
        return TextLine((Span(value, fallback),))

    @staticmethod
    def _tint(span: Span, fallback: Style) -> Span:
        """Give an unstyled span the bar's style, and inherit surface background on styled spans."""
        st = span.style
        if st is DEFAULT_STYLE or st == DEFAULT_STYLE:
            return Span(span.text, fallback)
        if fallback.background is not None and st.background is None:
            return Span(
                span.text,
                Style(
                    foreground=st.foreground,
                    background=fallback.background,
                    bold=st.bold,
                    italic=st.italic,
                    dim=st.dim,
                    strike=st.strike,
                    reverse=st.reverse,
                    underline=st.underline,
                    link=st.link,
                ),
            )
        return span
