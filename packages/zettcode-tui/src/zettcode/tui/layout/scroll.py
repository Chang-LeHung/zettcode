"""A virtualized scrollable window over a line source."""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from time import monotonic

from ..core.events import KeyEvent, MouseAction, MouseEvent
from ..core.geometry import Constraints, Rect, Size
from ..core.host import Host
from ..core.widget import Widget
from ..render import Canvas, CanvasImage, Cell, ImagePlacement, Style, TextLine, detect_graphics_protocol
from ..render.style import BLANK_CELL
from ..render.text import slice_columns

#: Rows one wheel event scrolls. One event is one row however fast they come, which is how Codex does it:
#: a mouse wheel's notch is one row, a trackpad that sends sixty events a second scrolls sixty rows a
#: second, and nothing grows with how long the wheel has been turning. The reader who wants it faster
#: says so (``ScrollView(wheel_speed=...)``, ``transcript.mouse_scroll_speed`` in the configuration)
#: instead of the view guessing from how hard they flicked. An earlier version did guess — a turn that
#: went on gained a row a notch, to ten — and a trackpad's momentum then threw the view across several
#: pages in one flick.
WHEEL_SPEED = 1.0

#: The most a single frame may move the view by the wheel, as a share of the window: half. Events that
#: pile up (a terminal that was busy, a flick delivered in one burst) are applied together and drawn
#: once, so without a bound the rows between where the view was and where it ends up are never drawn at
#: all, which reads as content that was skipped. Half a window always leaves half of what was on screen
#: still there to follow.
WHEEL_FRAME_SHARE = 0.5

#: A selection after clamping: its first cell and its last cell, each a row and a column.
Selection = tuple[tuple[int, int], tuple[int, int]]


class LineSource(ABC):
    """Supplies already-wrapped lines without materializing the whole list.

    ``count`` must be cheap, because it runs on every frame, and ``line`` is
    only ever called for rows that are actually visible. Subclass this and
    answer both; a class that merely looks compatible does not count.
    """

    @abstractmethod
    def count(self, width: int) -> int:
        """Return the total number of lines at ``width``; this runs every frame."""

    @abstractmethod
    def line(self, index: int, width: int) -> TextLine:
        """Return one line; only indexes that are actually visible are requested."""

    def cache_key(self, width: int) -> object | None:
        """Return an optional immutable version key for whole-viewport caching, or ``None``."""
        del width
        return None


class StaticLines(LineSource):
    """A LineSource over a fixed sequence of lines."""

    def __init__(self, lines: Sequence[TextLine] = ()) -> None:
        """Freeze an already-wrapped sequence of lines."""
        self.lines = tuple(lines)

    def count(self, width: int) -> int:
        """Return the number of stored lines; the width is ignored."""
        return len(self.lines)

    def line(self, index: int, width: int) -> TextLine:
        """Return one stored line; the width is already baked in."""
        return self.lines[index]


class ScrollView(Widget):
    """Show a window of a LineSource and keep scrolling anchored.

    ``top`` is an absolute line index rather than a distance from the bottom,
    so appending content never moves the view while the reader is scrolled up.
    Call :meth:`adjust_for_insertion` when lines are inserted above the window
    to keep the same content on screen.

    Shape::

        line 01                           <- row 0 of the window (top = 0 here)
        line 02
        line 03                           <- only rect.height lines are asked for
        line 04
        ------
        ^ the source is never materialised: count(width) then line(i, width)

    ``measure`` claims nothing, because the window size comes from the slot it
    is placed in, not from its contents. With ``selectable`` a drag inverts the
    covered cells and copies them on release.
    """

    def __init__(
        self,
        source: LineSource,
        *,
        follow_tail: bool = True,
        focusable: bool = False,
        selectable: bool = False,
        clock: Callable[[], float] = monotonic,
        double_click_seconds: float = 0.4,
        wheel_speed: float = WHEEL_SPEED,
        cache_rows: bool = False,
    ) -> None:
        """Configure the window, the tail behavior, and the selection state.

        Args:
            source: Supplies already-wrapped lines; only visible indexes are read.
            follow_tail: Stick to the newest line until the reader scrolls up.
            focusable: Let Tab traversal land on the view so its keys work.
            selectable: Enable mouse selection and copying.
            clock: Time source used to detect double clicks.
            double_click_seconds: Window in which two clicks on one line count as
                a double click, which selects the whole line.
            wheel_speed: Rows one wheel event scrolls; a fraction is carried to the next event, so
                ``0.5`` is a row every second event. Not positive or not finite is the default.
        """
        super().__init__()
        self.source = source
        self.follow_tail = follow_tail
        self.top = 0
        self._focusable = focusable
        self.selectable = selectable
        self.clock = clock
        self.double_click_seconds = double_click_seconds
        self._selection_start: tuple[int, int] | None = None
        self._selection_end: tuple[int, int] | None = None
        self._dragging = False
        self._mouse_down: tuple[int, int] | None = None
        self._mouse_down_at = float("-inf")
        self._double_click = False
        self._last_click_at = float("-inf")
        self._last_click_line: int | None = None
        self._last_click_cell: tuple[int, int] | None = None
        self.wheel_speed = wheel_speed if math.isfinite(wheel_speed) and wheel_speed > 0 else WHEEL_SPEED
        self._wheel_owed = 0.0
        self._frame_start: int | None = None
        self.cache_rows = cache_rows
        self._row_cache: dict[tuple[int, int, str | None], tuple[TextLine, list[Cell]]] = {}
        self._inv_row_cache: dict[tuple[int, int, str | None], tuple[TextLine, list[Cell]]] = {}
        self._viewport_cache: tuple[tuple[object, ...], Canvas, tuple[CanvasImage, ...]] | None = None
        self._last_vp_key: tuple[object, ...] | None = None

    def set_source(self, source: LineSource) -> None:
        """Swap the backing ``LineSource`` and clear selection and row caches."""
        self.source = source
        self.clear_selection()
        self._row_cache.clear()
        self._inv_row_cache.clear()
        self._viewport_cache = None
        self._last_vp_key = None
        self.invalidate()

    @property
    def focusable(self) -> bool:
        """Report whether Tab traversal may land on this view."""
        return self._focusable

    @property
    def selects_text(self) -> bool:
        """Keep the drag: this view selects its own lines rather than the frame."""
        return self.selectable

    @property
    def line_width(self) -> int:
        """Return the width lines are wrapped to, never below one column."""
        return max(1, self.rect.width)

    def measure(self, constraints: Constraints) -> Size:
        """Claim no preferred size; the parent decides the viewport."""
        return constraints.constrain(Size(0, 0))

    def on_resize(self, rect: Rect) -> None:
        """Drop a screen-cell click anchor when the view is resized."""
        self._forget_reflowed_click()
        super().on_resize(rect)

    def render(self, canvas: Canvas) -> None:
        """Clamp the window first, then paint the visible rows and selection."""
        count = self.line_count()
        wanted = count - self.rect.height if self.follow_tail else self.top
        self.top = self._clamp(wanted, count)
        selection = self._clamped_selection(count)
        if selection is None and self.selection_bounds() is not None and not (self._dragging or self._double_click):
            self.clear_selection()
        self._frame_start = None  # the next frame measures how far the wheel has moved from here
        # Row cell caching is only used on pure-Python canvases; when the Rust core is active,
        # drawing directly into the flat u64 buffer is faster than copying Python Cell slices.
        use_cache = self.cache_rows and not canvas.uses_rust and self.rect.width > 0 and canvas._cells is not None
        if use_cache and len(self._row_cache) > 1024:
            self._row_cache.clear()
            self._inv_row_cache.clear()
        elif use_cache and len(self._inv_row_cache) > 1024:
            self._inv_row_cache.clear()
        line_width = self.line_width
        rect_x = self.rect.x
        rect_y = self.rect.y
        rect_w = self.rect.width
        row_uniform = canvas._row_uniform
        clean_from = canvas._row_clean_from
        cells = canvas._cells
        x1_clamped = min(canvas.width, rect_x + rect_w)
        span_w = x1_clamped - rect_x
        x_in_bounds = 0 <= rect_x < canvas.width and span_w > 0
        canvas_h = canvas.height
        top = self.top
        visible_rows = min(self.rect.height, max(0, count - top))
        rect_h = self.rect.height
        # Whole-viewport retained snapshot cache: when the backing LineSource provides a versioned
        # cache_key and nothing in the visible viewport changed (e.g. typing in the composer or
        # animating an unrelated widget), blit the cached viewport in one operation instead of
        # re-fetching and re-painting every visible row.
        source_key = self.source.cache_key(line_width) if use_cache and rect_h > 0 and rect_x % 4 == 0 else None
        if source_key is not None and cells is not None and x_in_bounds and 0 <= rect_y and rect_y + rect_h <= canvas_h:
            first_cell = cells[rect_y][rect_x]
            dest_bg: str | None = first_cell.style.background
            uniform_vp = (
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
            ) and all(
                cells[y][rect_x] is first_cell
                and (
                    (row_uniform is not None and row_uniform[y]) or (clean_from is not None and rect_x >= clean_from[y])
                )
                for y in range(rect_y, rect_y + rect_h)
            )
            if uniform_vp:
                vp_key: tuple[object, ...] = (
                    rect_x,
                    rect_y,
                    span_w,
                    rect_h,
                    line_width,
                    top,
                    count,
                    selection,
                    dest_bg,
                    source_key,
                    detect_graphics_protocol(),
                )
                cached_vp = self._viewport_cache
                if cached_vp is not None and cached_vp[0] == vp_key:
                    canvas.blit_rect(cached_vp[1], rect_x, rect_y)
                    for img in cached_vp[2]:
                        canvas.add_image(img)
                    return
                # During rapid streaming ``vp_key`` changes every frame: paint directly into
                # ``canvas`` with zero offscreen allocation overhead, and snapshot only once a
                # key repeats across consecutive frames (typing/idle/animating).
                if self._last_vp_key != vp_key:
                    self._last_vp_key = vp_key
                    self._render_rows_into(
                        canvas,
                        count=count,
                        top=top,
                        visible_rows=visible_rows,
                        selection=selection,
                        line_width=line_width,
                        use_cache=use_cache,
                    )
                    return
                # Paint into a cached offscreen viewport canvas on the second consecutive matching frame.
                vp_canvas = (
                    cached_vp[1]
                    if cached_vp is not None
                    and cached_vp[1].width == span_w
                    and cached_vp[1].height == rect_h
                    and not cached_vp[1].uses_rust
                    else Canvas(span_w, rect_h, _use_rust=False)
                )
                if dest_bg is not None:
                    vp_canvas.clear(Style(background=dest_bg))
                else:
                    vp_canvas.clear()
                orig_rect = self.rect
                self.rect = Rect(0, 0, span_w, rect_h)
                try:
                    self._render_rows_into(
                        vp_canvas,
                        count=count,
                        top=top,
                        visible_rows=visible_rows,
                        selection=selection,
                        line_width=line_width,
                        use_cache=use_cache,
                    )
                finally:
                    self.rect = orig_rect
                shifted_images = tuple(
                    CanvasImage(
                        image_id=img.image_id,
                        png_bytes=img.png_bytes,
                        x=img.x + rect_x,
                        y=img.y + rect_y,
                        cols=img.cols,
                        rows=img.rows,
                        px_width=img.px_width,
                        px_height=img.px_height,
                        src_row_start=img.src_row_start,
                        src_row_count=img.src_row_count,
                        total_rows=img.total_rows,
                    )
                    for img in vp_canvas.images
                )
                self._viewport_cache = (vp_key, vp_canvas, shifted_images)
                canvas.blit_rect(vp_canvas, rect_x, rect_y)
                for img in shifted_images:
                    canvas.add_image(img)
                return
        self._render_rows_into(
            canvas,
            count=count,
            top=top,
            visible_rows=visible_rows,
            selection=selection,
            line_width=line_width,
            use_cache=use_cache,
        )

    def _render_rows_into(
        self,
        canvas: Canvas,
        *,
        count: int,
        top: int,
        visible_rows: int,
        selection: Selection | None,
        line_width: int,
        use_cache: bool,
    ) -> None:
        """Render visible rows into ``canvas`` using ``self.rect`` geometry."""
        image_tracks: dict[tuple[int, int], tuple[ImagePlacement, int, int, set[int]]] = {}
        rect_x = self.rect.x
        rect_y = self.rect.y
        rect_w = self.rect.width
        source_line = self.source.line
        row_uniform = canvas._row_uniform
        clean_from = canvas._row_clean_from
        cells = canvas._cells
        x1_clamped = min(canvas.width, rect_x + rect_w)
        span_w = x1_clamped - rect_x
        x_in_bounds = 0 <= rect_x < canvas.width and span_w > 0
        canvas_h = canvas.height
        sel_first = selection[0][0] if selection is not None else -1
        sel_first_col = selection[0][1] if selection is not None else 0
        sel_last = selection[1][0] if selection is not None else -1
        sel_last_col = selection[1][1] if selection is not None else 0
        row_cache = self._row_cache
        inv_row_cache = self._inv_row_cache
        row_cache_get = row_cache.get
        inv_row_cache_get = inv_row_cache.get
        for row in range(visible_rows):
            index = top + row
            line = source_line(index, line_width)
            y = rect_y + row
            in_sel = selection is not None and sel_first <= index <= sel_last
            if use_cache and x_in_bounds and 0 <= y < canvas_h:
                assert cells is not None
                target_row = cells[y]
                first_cell = target_row[rect_x]
                uniform_bg = (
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
                    (row_uniform is not None and row_uniform[y])
                    or (clean_from is not None and rect_x >= clean_from[y])
                    or all(cell is first_cell for cell in target_row[rect_x:x1_clamped])
                )
                if uniform_bg:
                    key = (id(line), span_w, first_cell.style.background)
                    full_sel = in_sel and (
                        (sel_first < index < sel_last)
                        or (index == sel_first == sel_last and sel_first_col == 0 and sel_last_col >= line.width)
                        or (index == sel_first < sel_last and sel_first_col == 0)
                        or (sel_first < index == sel_last and sel_last_col >= line.width)
                    )
                    if full_sel:
                        inv_cached = inv_row_cache_get(key)
                        if inv_cached is not None and inv_cached[0] is line:
                            target_row[rect_x:x1_clamped] = inv_cached[1]
                            if row_uniform is not None:
                                row_uniform[y] = False
                            if clean_from is not None and x1_clamped > clean_from[y]:
                                clean_from[y] = x1_clamped
                        else:
                            cached = row_cache_get(key)
                            if cached is not None and cached[0] is line:
                                target_row[rect_x:x1_clamped] = cached[1]
                                if row_uniform is not None:
                                    row_uniform[y] = False
                                if clean_from is not None and x1_clamped > clean_from[y]:
                                    clean_from[y] = x1_clamped
                            else:
                                canvas.draw_spans(rect_x, y, line.spans, max_width=rect_w)
                                row_cache[key] = (line, list(target_row[rect_x:x1_clamped]))
                            self._paint_selection(canvas, row, index, line, selection)
                            inv_row_cache[key] = (line, list(target_row[rect_x:x1_clamped]))
                    else:
                        cached = row_cache_get(key)
                        if cached is not None and cached[0] is line:
                            target_row[rect_x:x1_clamped] = cached[1]
                            if row_uniform is not None:
                                row_uniform[y] = False
                            if clean_from is not None and x1_clamped > clean_from[y]:
                                clean_from[y] = x1_clamped
                        else:
                            canvas.draw_spans(rect_x, y, line.spans, max_width=rect_w)
                            row_cache[key] = (line, list(target_row[rect_x:x1_clamped]))
                        if in_sel:
                            self._paint_selection(canvas, row, index, line, selection)
                else:
                    canvas.draw_spans(rect_x, y, line.spans, max_width=rect_w)
                    if in_sel:
                        self._paint_selection(canvas, row, index, line, selection)
            else:
                canvas.draw_spans(rect_x, y, line.spans, max_width=rect_w)
                if in_sel:
                    self._paint_selection(canvas, row, index, line, selection)
            raw_meta = line.metadata
            if raw_meta is not None and isinstance(raw_meta, dict) and not in_sel:
                meta = raw_meta.get("image_placement")
                if isinstance(meta, tuple) and len(meta) == 3 and isinstance(meta[0], ImagePlacement):
                    placement, row_idx, x_offset = meta
                    origin_y = y - row_idx
                    track_key = (id(placement), origin_y)
                    if track_key not in image_tracks:
                        image_tracks[track_key] = (placement, rect_x + x_offset, origin_y, {row_idx})
                    else:
                        image_tracks[track_key][3].add(row_idx)
        for placement, img_x, img_y, seen_rows in image_tracks.values():
            if not seen_rows:
                continue
            row_start = min(seen_rows)
            row_end = max(seen_rows)
            vis_rows = row_end - row_start + 1
            vis_y = img_y + row_start
            if (
                len(seen_rows) == vis_rows
                and vis_rows >= 1
                and vis_y >= self.rect.y
                and vis_y + vis_rows <= self.rect.bottom
                and img_x >= self.rect.x
                and img_x + placement.cols <= self.rect.right
            ):
                canvas.add_image(
                    CanvasImage(
                        image_id=placement.image_id,
                        x=img_x,
                        y=vis_y,
                        cols=placement.cols,
                        rows=vis_rows,
                        png_bytes=placement.png_bytes,
                        px_width=placement.px_width,
                        px_height=placement.px_height,
                        src_row_start=row_start,
                        src_row_count=vis_rows,
                        total_rows=placement.rows,
                    )
                )
                # On stateful Kitty protocol, blank the covered box so differential repaints skip
                # interior cells; on stateless iTerm2 OSC 1337, keep the Chafa symbol cells underneath
                # so active scrolling glides at 60 FPS with zero blank flash before Retina settle.
                if detect_graphics_protocol() == "kitty":
                    bg = canvas.cell_at(self.rect.x, vis_y).style.background
                    canvas.fill(img_x, vis_y, placement.cols, vis_rows, Style(background=bg))

    def handle(self, event, host: Host) -> bool:
        """Scroll with the wheel or keys, running selection when enabled."""
        if isinstance(event, MouseEvent) and self.selectable:
            return self._handle_pointer(event, host)
        if isinstance(event, MouseEvent) and self.rect.contains(event.x, event.y):
            if event.action is MouseAction.SCROLL_UP:
                self._wheel(-1)
                return True
            if event.action is MouseAction.SCROLL_DOWN:
                self._wheel(1)
                return True
            return False
        if not isinstance(event, KeyEvent) or host.focused_widget() is not self:
            return False
        page = max(1, self.rect.height - 1)
        match event.key:
            case "up":
                self.scroll_by(-1)
            case "down":
                self.scroll_by(1)
            case "page_up":
                self.scroll_by(-page)
            case "page_down":
                self.scroll_by(page)
            case "home" | "ctrl_home":
                self.scroll_to(0)
            case "end" | "ctrl_end":
                self.scroll_end()
            case _:
                return False
        return True

    def selection_bounds(self) -> Selection | None:
        """Return the sorted selection corners, or None when nothing is selected."""
        if self._selection_start is None or self._selection_end is None:
            return None
        start, end = sorted((self._selection_start, self._selection_end))
        return None if start == end else (start, end)

    def has_selection(self) -> bool:
        """Return whether a selection still covers at least one cell in the source.

        This asks the source for its current count, so a virtualized source may
        synchronize itself; it does not change the selection.
        """
        return self._clamped_selection() is not None

    def _clamped_selection(self, count: int | None = None) -> Selection | None:
        """Return the selection clamped to the current source, or None when nothing remains.

        A transcript can shrink while a selection is held. The old line numbers
        then name rows that no longer exist; this is the one place that maps them
        onto the current source for painting, copying and the Escape predicate.
        Leading and trailing rows that cover no cell are dropped, so a selection
        does not copy blank lines or answer Escape when nothing is visible. Rows
        are matched by index only: a rewrap changes what a row holds, and the
        selection follows the row, not the text that was under the pointer.
        """
        bounds = self.selection_bounds()
        if bounds is None:
            return None
        count = self.line_count() if count is None else count
        if count <= 0:
            return None
        (first, first_column), (last, last_column) = bounds
        if first >= count:
            return None
        removed_end = last >= count
        last = min(last, count - 1)

        def row_span(index: int) -> tuple[int, int] | None:
            width = self.source.line(index, self.line_width).width
            left = min(max(0, first_column), width) if index == first else 0
            if index == last and removed_end:
                right = width
            elif index == last:
                right = min(max(0, last_column), width)
            else:
                right = width
            return None if right <= left else (left, right)

        start: tuple[int, int] | None = None
        for index in range(first, last + 1):
            span = row_span(index)
            if span is not None:
                start = (index, span[0])
                break
        if start is None:
            return None
        end: tuple[int, int] | None = None
        for index in range(last, start[0] - 1, -1):
            span = row_span(index)
            if span is not None:
                end = (index, span[1])
                break
        return None if end is None else (start, end)

    def selected_text(self) -> str:
        """Return the text the current selection covers, clamped to the source."""
        bounds = self._clamped_selection()
        if bounds is None:
            return ""
        (first, first_column), (last, last_column) = bounds
        lines: list[str] = []
        width = self.line_width
        source_line = self.source.line
        for index in range(first, last + 1):
            line = source_line(index, width)
            left = first_column if index == first else 0
            right = last_column if index == last else line.width
            if left <= 0 and right >= line.width:
                lines.append(line.text)
            else:
                lines.append(slice_columns(line.text, left, right))
        return "\n".join(lines)

    def clear_selection(self) -> None:
        """Drop both selection corners and end any drag that belonged to them."""
        self._selection_start = None
        self._selection_end = None
        self._dragging = False
        self._double_click = False
        self._mouse_down = None
        self._mouse_down_at = float("-inf")
        self._forget_reflowed_click()

    def _keep_click_at_cell(self, x: int, y: int) -> None:
        """Match the next double click by screen cell after an action reflows the source.

        Like an ordinary double click, the second press selects the whole line
        under the pointer; dragging from there extends that selection.
        """
        self._last_click_cell = (x, y)
        self._last_click_at = self.clock()

    def _forget_reflowed_click(self) -> None:
        """Cancel a pending double click anchored by a reflowing action."""
        if self._last_click_cell is not None:
            self._last_click_cell = None
            self._last_click_at = float("-inf")
            self._last_click_line = None

    def _handle_pointer(self, event: MouseEvent, host: Host) -> bool:
        """Implement click, drag, and double-click selection for the mouse."""
        inside = self.rect.contains(event.x, event.y)
        if event.action is MouseAction.SCROLL_UP and inside:
            self._wheel(-1)
            return True
        if event.action is MouseAction.SCROLL_DOWN and inside:
            self._wheel(1)
            return True
        if event.action is MouseAction.DOWN and event.button == 0 and inside:
            point = self._point(event.x, event.y)
            now = self.clock()
            same_target = (
                self._last_click_line == point[0]
                if self._last_click_cell is None
                else self._last_click_cell == (event.x, event.y)
            )
            self._double_click = (
                not event.shift and same_target and now - self._last_click_at <= self.double_click_seconds
            )
            self._last_click_cell = None
            self._mouse_down = point
            self._mouse_down_at = now
            if self._double_click:
                self._select_line(point[0])
                self._dragging = False
            else:
                if not event.shift or self._selection_start is None:
                    self._selection_start = point
                self._selection_end = point
                self._dragging = True
            return True
        if event.action is MouseAction.MOVE and (self._dragging or self._double_click):
            # A double click that keeps moving is a drag: the second press
            # selected the whole line, and carrying on from there extends it
            # instead of leaving the reader stuck with that one row.
            was_double = self._double_click
            prev_top = self.top
            prev_end = self._selection_end
            self._double_click = False
            self._dragging = True
            if event.y < self.rect.y:
                self.scroll_by(-1)
            elif event.y >= self.rect.y + self.rect.height:
                self.scroll_by(1)
            new_end = self._point_clamped(event.x, event.y)
            self._selection_end = new_end
            # Avoid scheduling a full repaint when the clamped selection corner and viewport did not move.
            return was_double or self.top != prev_top or new_end != prev_end
        if event.action is MouseAction.UP and (self._dragging or self._double_click):
            finish_double_click = self._double_click
            self._double_click = False
            if self._dragging:
                self._dragging = False
                if inside:
                    self._selection_end = self._point(event.x, event.y)
                clicked = inside and self._point(event.x, event.y) == self._mouse_down
                if clicked:
                    self._last_click_at = self._mouse_down_at
                    self._last_click_line = self._mouse_down[0] if self._mouse_down else None
                else:
                    self._last_click_at = float("-inf")
                    self._last_click_line = None
            if finish_double_click:
                self._last_click_at = float("-inf")
                self._last_click_line = None
            self._copy_selection(host)
            return True
        return False

    def _paint_selection(
        self,
        canvas: Canvas,
        row: int,
        index: int,
        line: TextLine,
        bounds: Selection | None,
    ) -> None:
        """Invert the cells the selection covers on one visible row."""
        if bounds is None:
            return
        (first, first_column), (last, last_column) = bounds
        if not first <= index <= last:
            return
        start = max(0, min(first_column if index == first else 0, self.rect.width))
        end = max(0, min(last_column if index == last else line.width, self.rect.width))
        if end > start:
            canvas.invert_range(self.rect.x + start, self.rect.y + row, end - start)

    def _copy_selection(self, host: Host) -> None:
        """Hand the selected text to the host clipboard."""
        selected = self.selected_text()
        if selected:
            host.copy(selected)

    def _select_line(self, index: int) -> None:
        """Select a whole line, clamping the index to the buffer."""
        if self.line_count() == 0:
            return
        index = min(max(0, index), self.line_count() - 1)
        width = self.source.line(index, self.line_width).width
        self._selection_start = (index, 0)
        self._selection_end = (index, max(1, width))

    def _point(self, x: int, y: int) -> tuple[int, int]:
        """Translate a screen cell into a clamped (line, column) point."""
        count = max(0, self.line_count())
        line = min(max(0, self.top + y - self.rect.y), max(0, count - 1))
        width = self.source.line(line, self.line_width).width if count else 0
        column = min(max(0, x - self.rect.x), width)
        return line, column

    def _point_clamped(self, x: int, y: int) -> tuple[int, int]:
        """Translate a point outside the viewport, as during a drag."""
        clamped_x = min(max(x, self.rect.x), max(self.rect.x, self.rect.x + self.rect.width - 1))
        clamped_y = min(max(y, self.rect.y), max(self.rect.y, self.rect.y + self.rect.height - 1))
        return self._point(clamped_x, clamped_y)

    def line_count(self) -> int:
        """Return how many lines the source reports at the current width."""
        return self.source.count(self.line_width)

    @property
    def max_top(self) -> int:
        """Return the largest ``top`` that still fills the viewport."""
        return max(0, self.line_count() - self.rect.height)

    def visible_range(self) -> tuple[int, int]:
        """Return the half-open range of line indexes currently on screen."""
        count = self.line_count()
        return self.top, min(count, self.top + self.rect.height)

    def scroll_to(self, index: int) -> None:
        """Jump so that index is the first visible line.

        Args:
            index: Absolute line index, clamped into the scrollable range. The
                tail is followed again only when the window reaches the end.
        """
        self._forget_reflowed_click()
        count = self.line_count()
        maximum = max(0, count - self.rect.height)
        self.top = min(max(0, index), maximum)
        self.follow_tail = maximum == 0 or self.top >= maximum

    def _wheel(self, direction: int) -> None:
        """Scroll one wheel event: :attr:`wheel_speed` rows, and never far enough in a frame to skip content.

        The fraction of a row a slow speed leaves over is carried to the next event, and dropped when the
        wheel turns the other way, so a reversal starts from a whole row.

        Args:
            direction: ``-1`` for up, ``1`` for down.
        """
        if self._wheel_owed * direction < 0:
            self._wheel_owed = 0.0
        self._wheel_owed += direction * self.wheel_speed
        rows = int(self._wheel_owed)
        # A speed such as 0.1 reaches a whole row after repeated addition only by a hair; round the hair off.
        if rows == 0 and abs(round(self._wheel_owed) - self._wheel_owed) < 1e-9 and round(self._wheel_owed) != 0:
            rows = int(round(self._wheel_owed))
        self._wheel_owed -= rows
        if rows == 0:
            return
        if self._frame_start is None:
            self._frame_start = self.top
        reach = max(1, int(self.rect.height * WHEEL_FRAME_SHARE))
        target = min(max(self.top + rows, self._frame_start - reach), self._frame_start + reach)
        self.scroll_to(target)

    def scroll_by(self, amount: int) -> None:
        """Move the window by a relative number of lines."""
        self.scroll_to(self.top + amount)

    def scroll_end(self) -> None:
        """Follow the tail again, so appended lines stay visible."""
        self._forget_reflowed_click()
        self.follow_tail = True

    def adjust_for_insertion(self, index: int, count: int = 1) -> None:
        """Keep the same content visible when lines are inserted above.

        Args:
            index: Line index where the inserted lines begin.
            count: How many lines were inserted there.
        """
        if index < self.top:
            self.top += count

    def _clamp(self, top: int, count: int) -> int:
        """Keep ``top`` inside the scrollable range."""
        return min(max(0, top), max(0, count - self.rect.height))
