"""Selectable list with keyboard navigation and a scrolling window."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from zettcode.tui import MARKER

from ..core.events import KeyEvent, MouseAction, MouseEvent
from ..core.geometry import Constraints, Size
from ..core.host import Host
from ..core.theme import Theme
from ..core.widget import Widget
from ..render import Canvas, Cell, Span, Style, blend, truncate, truncate_spans
from ..render.text import display_width

#: Text and the colour to draw it in; ``None`` leaves the colour the row would have had.
Part = tuple[str, str | None]

#: Pieces of a line in the active theme's colours, which only the theme can say.
Parts = Callable[[Theme], Sequence[Part]]


#: Bounded cache of truncated ``Span`` tuples for ``draw_parts`` so list scrolling
#: skips per-part ``Style`` allocation and ``display_width``/``truncate_spans`` work.
_PARTS_SPAN_CACHE_LIMIT = 512
_PARTS_SPAN_CACHE: dict[tuple[tuple[Part, ...], Style, int], tuple[Span, ...]] = {}


def draw_parts(canvas: Canvas, x: int, y: int, parts: Sequence[Part], style: Style, *, max_width: int) -> int:
    """Draw coloured pieces one after another and return the columns used.

    Args:
        canvas: Where to paint.
        x: Column of the first piece.
        y: Row.
        parts: Text and foreground colour of each piece, in order; a ``None`` colour keeps ``style``'s.
        style: Everything but the foreground: background, weight.
        max_width: Column budget for all the pieces together; overflow is clamped cleanly with one ellipsis.
    """
    if max_width <= 0 or not parts:
        return 0
    parts_key = parts if isinstance(parts, tuple) else tuple(parts)
    key = (parts_key, style, max_width)
    cache_key: tuple[tuple[Part, ...], Style, int] | None = key
    cached: tuple[Span, ...] | None = None
    try:
        cached = _PARTS_SPAN_CACHE.get(key)
    except TypeError:
        cache_key = None
    if cached is None:
        bg = style.background
        bold = style.bold
        spans = tuple(
            Span(
                text,
                style if colour is None else Style(foreground=colour, background=bg, bold=bold),
            )
            for text, colour in parts_key
            if text
        )
        cached = tuple(truncate_spans(spans, max_width)) if spans else ()
        if cache_key is not None:
            if len(_PARTS_SPAN_CACHE) >= _PARTS_SPAN_CACHE_LIMIT:
                _PARTS_SPAN_CACHE.clear()
            _PARTS_SPAN_CACHE[cache_key] = cached
    if not cached:
        return 0
    return canvas.draw_spans(x, y, cached, max_width=max_width)


@dataclass(frozen=True, slots=True)
class ListItem:
    """One row of a ListView.

    Attributes:
        value: Opaque payload handed back to the callbacks.
        label: Left-hand text of the row.
        description: Secondary text drawn after the label when space allows.
        disabled: Skipped by navigation and refused by ``activate``.
        parts: The same description in colours. It must read as ``description`` when its pieces are joined, which
            is what sizes the column; ``None`` draws ``description`` in the muted colour.
        current: Draw the row in the accent colour, for a row that is the one in effect.
        danger: Draw the row in the error colour, for a row that names something banned.
        label_parts: The label in colours, which must read as ``label`` when joined; ``None`` draws ``label`` in the
            row's default style.
    """

    value: object = None
    label: str = ""
    description: str = ""
    disabled: bool = False
    parts: Parts | None = field(default=None, compare=False)
    current: bool = False
    danger: bool = False
    label_parts: Parts | None = field(default=None, compare=False)


class ListView(Widget):
    """Show rows and let one of them be selected.

    The window is an absolute row index so the list never rebuilds itself, and
    the selection is always kept inside the visible window.

    Shape::

        > alpha  first                    <- selected: marker, bold, selection band
          beta   second                   <- descriptions share one column
          gamma                           <- disabled: dim, no marker, refuses Enter
          delta  fourth

    Only ``rect.height`` rows are drawn, starting at ``top``; the marker is part
    of the label (U+25B8 selected, two spaces otherwise) and the muted
    description keeps the row's background so the selection band stays
    continuous. Descriptions start in one column, the width of the widest label
    plus a gap, measured in cells so a CJK label counts double; when the row is
    too narrow for that column the description falls back to sitting one cell
    after its own label, and a label with a description is truncated to the
    column so the two can never collide.
    """

    MARKERS = (f"{MARKER} ", "  ")
    #: Cells the marker column occupies, and the gap before the description column.
    MARKER_WIDTH = 2
    COLUMN_GAP = 2

    def __init__(
        self,
        items: Sequence[ListItem] = (),
        *,
        on_select: Callable[[ListItem], None] | None = None,
        on_highlight: Callable[[ListItem], None] | None = None,
        wrap: bool = True,
        band: bool = False,
        activate_on_click: bool = False,
    ) -> None:
        """Configure the rows, the callbacks, and whether the selection wraps.

        Args:
            items: Initial rows; ``set_items`` replaces them wholesale.
            on_select: Called with the row when Enter or ``activate`` commits it.
            on_highlight: Called only when the selection actually moves, which
                makes it safe to use for previewing the highlighted row.
            wrap: Wrap from the last row to the first and back.
            band: Fill the entire highlighted row, not just the label.
            activate_on_click: Commit the clicked row immediately on primary click.
        """
        super().__init__()
        self._items = tuple(items)
        self.on_select = on_select
        self.on_highlight = on_highlight
        self.wrap = wrap
        self.band = band
        self.activate_on_click = activate_on_click
        self.selected = 0 if self._items else -1
        self.top = 0
        self._metrics_cache: tuple[tuple[ListItem, ...], int, int, bool] | None = None
        self._row_cell_cache: dict[tuple[object, ...], tuple[ListItem, list[Cell]]] = {}
        self._row_cell_theme: Theme | None = None

    @property
    def focusable(self) -> bool:
        """Let Tab land on the list so the arrow keys work without a click."""
        return True

    @property
    def items(self) -> tuple[ListItem, ...]:
        """Return the rows currently shown."""
        return self._items

    def set_items(self, items: Sequence[ListItem]) -> None:
        """Replace the rows and reset the selection to the top."""
        self._items = tuple(items)
        self.selected = 0 if self._items else -1
        self.top = 0
        self._metrics_cache = None
        self._row_cell_cache.clear()

    def _item_metrics(self, items: Sequence[ListItem]) -> tuple[int, int, bool]:
        """Return ``(max_label_width, max_desc_width, uniform_labels)``, cached for ``self._items``."""
        cached = self._metrics_cache
        if cached is not None and cached[0] is items:
            return cached[1], cached[2], cached[3]
        max_label = 0
        max_desc = 0
        uniform = len(items) > 1
        first_label_w = -1
        for item in items:
            lw = display_width(item.label)
            if lw > max_label:
                max_label = lw
            if uniform:
                if first_label_w < 0:
                    first_label_w = lw
                elif lw != first_label_w:
                    uniform = False
            if item.description:
                dw = display_width(item.description)
                if dw > max_desc:
                    max_desc = dw
        if items is self._items:
            self._metrics_cache = (self._items, max_label, max_desc, uniform)
        return max_label, max_desc, uniform

    @property
    def current(self) -> ListItem | None:
        """Return the selected row, or None when the list is empty."""
        if 0 <= self.selected < len(self._items):
            return self._items[self.selected]
        return None

    def select(self, index: int, *, notify: bool = True) -> None:
        """Move the selection to a row, skipping disabled entries.

        Args:
            index: Target row, clamped to the list; a disabled row is refused.
            notify: Call ``on_highlight`` when the row actually changes. Pass
                False for programmatic resets that should stay silent.
        """
        if not self._items:
            self.selected = -1
            return
        index = min(max(0, index), len(self._items) - 1)
        if self._items[index].disabled:
            return
        changed = index != self.selected
        self.selected = index
        if changed and notify and self.on_highlight is not None:
            self.on_highlight(self._items[index])

    def move(self, amount: int) -> None:
        """Move the selection, wrapping when configured to."""
        if not self._items:
            return
        count = len(self._items)
        index = self.selected + amount
        if self.wrap:
            index %= count
        else:
            index = min(max(0, index), count - 1)
        step = 1 if amount >= 0 else -1
        for offset in range(count):
            candidate = (index + offset * step) % count
            if not self._items[candidate].disabled:
                self.select(candidate)
                return

    def activate(self) -> bool:
        """Fire the select callback for the current row."""
        item = self.current
        if item is None or item.disabled or self.on_select is None:
            return False
        self.on_select(item)
        return True

    def measure(self, constraints: Constraints) -> Size:
        """Ask for the label column, the gap, the widest description, and a row each."""
        column, description, _ = self._item_metrics(self._items)
        width = self.MARKER_WIDTH + column
        if description:
            width += self.COLUMN_GAP + description
        return constraints.constrain(Size(width, len(self._items)))

    def render(self, canvas: Canvas) -> None:
        """Scroll the selection into view, then paint the visible rows."""
        column, _, _ = self._item_metrics(self._items)
        self.render_rows(canvas, self._items, column=column, balance=True)

    def _description_column(self, items: Sequence[ListItem], column: int, *, balance: bool) -> tuple[int, bool]:
        """Return ``(start_column, is_aligned)`` for descriptions inside ``self.rect.width``.

        When all labels and descriptions fit naturally, descriptions align after
        the widest label. When ``balance`` is enabled and natural widths overflow
        the viewport, label and description columns split the width so one
        outlier label never starves descriptions or creates a wide empty gap
        across shorter rows. Callers that pre-pad every label to a uniform
        column width (multi-column tables built over ``ListView``) keep their
        exact column alignment whenever at least 10 columns remain for
        descriptions. Very narrow viewports fall back to tucking each
        description one space after its own label.
        """
        natural = self.MARKER_WIDTH + column + self.COLUMN_GAP
        if items is self._items:
            cached_col, max_desc, cached_uniform = self._item_metrics(items)
            uniform_labels = cached_uniform and cached_col == column
        else:
            max_desc = max((display_width(item.description) for item in items if item.description), default=0)
            uniform_labels = False
        if not max_desc:
            return self.rect.width, False
        if natural + max_desc <= self.rect.width:
            return natural, True
        if balance:
            # Uniformly pre-padded multi-column labels (e.g., HarnessPage) already aligned
            # themselves to a header row above the list; keep their boundary while room allows.
            if items is not self._items:
                uniform_labels = len(items) > 1 and all(display_width(item.label) == column for item in items)
            if uniform_labels and self.rect.width - natural >= 10:
                return natural, True
            inner = self.rect.width - self.MARKER_WIDTH - self.COLUMN_GAP
            if self.rect.width >= 18 and inner >= 12 and column > 0:
                # Reserve up to 40% of the inner width for descriptions (at least 12 cols
                # when needed) and give primary labels the rest up to their natural width.
                min_desc = min(max_desc, max(12, (inner * 2) // 5))
                label_col = min(column, max(10, inner - min_desc))
                start = self.MARKER_WIDTH + label_col + self.COLUMN_GAP
                if self.rect.width - start > 3:
                    return start, True
        if self.rect.width - natural > 3:
            return natural, True
        return natural, False

    def render_rows(self, canvas: Canvas, items: Sequence[ListItem], *, column: int, balance: bool = False) -> None:
        """Paint a one-to-one display projection of the rows, with a known label column width.

        The original rows still own selection, scrolling, and callbacks.
        """
        if not items or self.rect.height <= 0:
            return
        self._ensure_visible()
        theme = self.theme
        aligned, use_aligned = self._description_column(items, column, balance=balance)
        base_bg = theme.surface_alt if self.band else None
        sel_bg = theme.selection
        style_disabled = Style(foreground=theme.muted, dim=True)
        style_normal = Style(foreground=theme.text, background=base_bg)
        style_current = Style(foreground=theme.accent, background=base_bg)
        style_danger = Style(foreground=theme.error, background=base_bg)
        style_sel = Style(foreground=theme.text, background=sel_bg, bold=True)
        style_sel_current = Style(foreground=theme.accent_bright, background=sel_bg, bold=True)
        style_sel_danger = Style(foreground=theme.error, background=sel_bg, bold=True)
        style_sel_marker = Style(foreground=theme.accent_bright, background=sel_bg, bold=True)
        parts_base_normal = Style(background=base_bg, bold=False)
        parts_base_sel = Style(background=sel_bg, bold=False)
        quiet_muted_normal = Style(foreground=theme.subtle if self.band else theme.muted, background=base_bg)
        quiet_muted_disabled = Style(foreground=theme.muted, background=None)
        quiet_current_disabled = Style(foreground=theme.accent, background=None)
        quiet_danger_disabled = Style(foreground=theme.error, background=None)
        quiet_sel_normal: Style | None = None
        quiet_current_normal = Style(foreground=theme.accent, background=base_bg)
        quiet_current_sel = Style(foreground=theme.accent_bright, background=sel_bg)
        quiet_danger_normal = Style(foreground=theme.error, background=base_bg)
        quiet_danger_sel = Style(foreground=theme.error, background=sel_bg)
        rect_x = self.rect.x
        rect_y = self.rect.y
        rect_w = self.rect.width
        x1 = min(canvas.width, rect_x + rect_w)
        span_w = x1 - rect_x
        can_cache_rows = (
            not canvas.uses_rust and canvas._cells is not None and 0 <= rect_x < canvas.width and span_w > 0
        )
        if can_cache_rows:
            if self._row_cell_theme is not theme:
                self._row_cell_cache.clear()
                self._row_cell_theme = theme
            elif len(self._row_cell_cache) > 1024:
                self._row_cell_cache.clear()
        cells = canvas._cells
        row_uniform = canvas._row_uniform
        clean_from = canvas._row_clean_from
        row_cache = self._row_cell_cache
        row_cache_get = row_cache.get
        for row in range(self.rect.height):
            index = self.top + row
            if index >= len(items):
                break
            item = items[index]
            selected = index == self.selected
            y = rect_y + row
            cache_key: tuple[object, ...] | None = None
            if can_cache_rows and item.label_parts is None and item.parts is None and 0 <= y < canvas.height:
                assert cells is not None
                target_row = cells[y]
                first_cell = target_row[rect_x]
                uniform_bg = (
                    first_cell.character == " "
                    and first_cell.style == Style(background=first_cell.style.background)
                    and (
                        (row_uniform is not None and row_uniform[y])
                        or (clean_from is not None and rect_x >= clean_from[y])
                    )
                )
                if uniform_bg:
                    cache_key = (
                        id(item),
                        selected,
                        self.band,
                        rect_w,
                        span_w,
                        aligned,
                        use_aligned,
                        column,
                        first_cell.style.background,
                    )
                    cached_row = row_cache_get(cache_key)
                    if cached_row is not None and cached_row[0] is item:
                        canvas.blit_cells(y, rect_x, cached_row[1])
                        continue
            marker = self.MARKERS[0] if selected else self.MARKERS[1]
            if item.disabled:
                style = style_disabled
            elif item.danger:
                style = style_sel_danger if selected else style_danger
            elif selected:
                style = style_sel_current if item.current else style_sel
            elif item.current:
                style = style_current
            else:
                style = style_normal
            if selected and self.band:
                canvas.fill(rect_x, y, rect_w, 1, style)
            # Without room for a second column, the description falls back to
            # one space after the label, as it did before the column existed.
            if use_aligned:
                start = aligned
                gap_reserve = self.COLUMN_GAP if start < self.MARKER_WIDTH + column + self.COLUMN_GAP else 1
                limit = rect_w if not item.description else max(0, start - gap_reserve)
            else:
                start = display_width(marker + item.label) + 1
                limit = rect_w if not item.description else min(rect_w, max(0, start - 1))
            marker_style = style_sel_marker if (selected and not item.disabled and not item.danger) else style
            if item.label_parts is None or item.disabled:
                if selected and not item.disabled and not item.danger:
                    marker_w = canvas.draw_text(rect_x, y, marker, marker_style, max_width=limit)
                    if limit > marker_w:
                        canvas.draw_text(
                            rect_x + marker_w,
                            y,
                            truncate(item.label, limit - marker_w),
                            style,
                            max_width=limit - marker_w,
                        )
                else:
                    label = truncate(marker + item.label, limit)
                    canvas.draw_text(rect_x, y, label, style, max_width=limit)
            else:
                marker_w = canvas.draw_text(rect_x, y, marker, marker_style, max_width=limit)
                if limit > marker_w:
                    draw_parts(
                        canvas,
                        rect_x + marker_w,
                        y,
                        item.label_parts(theme),
                        style,
                        max_width=limit - marker_w,
                    )
            if item.description:
                # Columns, not code points: a label of CJK characters is twice
                # as wide as it is long, and counting its length would pull the
                # description left by one column per wide glyph.
                room = rect_w - start
                if room > 3:
                    if item.parts is None or item.disabled:
                        if item.disabled:
                            if item.danger:
                                quiet = quiet_danger_disabled
                            elif item.current:
                                quiet = quiet_current_disabled
                            else:
                                quiet = quiet_muted_disabled
                        elif item.danger:
                            quiet = quiet_danger_sel if selected else quiet_danger_normal
                        elif item.current:
                            quiet = quiet_current_sel if selected else quiet_current_normal
                        elif selected:
                            if quiet_sel_normal is None:
                                quiet_sel_normal = Style(
                                    foreground=blend(theme.subtle, theme.text, 0.5),
                                    background=sel_bg,
                                )
                            quiet = quiet_sel_normal
                        else:
                            quiet = quiet_muted_normal
                        canvas.draw_text(
                            rect_x + start,
                            y,
                            truncate(item.description, room),
                            quiet,
                            max_width=room,
                        )
                    else:
                        draw_parts(
                            canvas,
                            rect_x + start,
                            y,
                            item.parts(theme),
                            parts_base_sel if selected else parts_base_normal,
                            max_width=room,
                        )
            if cache_key is not None and cells is not None:
                row_cache[cache_key] = (item, list(cells[y][rect_x:x1]))

    def scroll_by(self, delta: int) -> bool:
        """Scroll the viewport by ``delta`` rows without wrapping, keeping selection inside."""
        if not self._items or delta == 0 or self.rect.height <= 0:
            return False
        count = len(self._items)
        height = self.rect.height
        max_top = max(0, count - height)
        if max_top > 0:
            new_top = min(max(0, self.top + delta), max_top)
            if new_top != self.top:
                window_end = min(count, new_top + height)
                if new_top <= self.selected < window_end and not self._items[self.selected].disabled:
                    self.top = new_top
                    return True
                candidates = range(new_top, window_end) if delta > 0 else range(window_end - 1, new_top - 1, -1)
                target = next((idx for idx in candidates if not self._items[idx].disabled), None)
                if target is not None:
                    self.top = new_top
                    self.select(target)
                    return True
        step = 1 if delta > 0 else -1
        start = self.selected + step if self.selected >= 0 else (0 if step > 0 else count - 1)
        target = start
        while 0 <= target < count and self._items[target].disabled:
            target += step
        if 0 <= target < count:
            self.select(target)
            return True
        return False

    def handle(self, event, host: Host) -> bool:
        """Select the clicked row, scroll with the wheel, or move with the arrow and page keys."""
        if isinstance(event, MouseEvent) and self.rect.contains(event.x, event.y):
            if event.action is MouseAction.DOWN and event.button == 0:
                target = self.top + event.y - self.rect.y
                self.select(target)
                host.focus(self)
                if self.activate_on_click and 0 <= target < len(self._items) and not self._items[target].disabled:
                    self.activate()
                return True
            if event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN):
                self.scroll_by(-3 if event.action is MouseAction.SCROLL_UP else 3)
                return True
            return False
        if not isinstance(event, KeyEvent) or host.focused_widget() is not self:
            return False
        page = max(1, self.rect.height - 1)
        match event.key:
            case "up":
                self.move(-1)
            case "down":
                self.move(1)
            case "page_up":
                self.move(-page)
            case "page_down":
                self.move(page)
            case "home":
                self.select(0)
            case "end":
                self.select(len(self._items) - 1)
            case "enter":
                return self.activate()
            case _:
                return False
        return True

    def _ensure_visible(self) -> None:
        """Scroll the window so the selected row stays on screen."""
        height = max(1, self.rect.height)
        if self.selected < self.top:
            self.top = self.selected
        elif self.selected >= self.top + height:
            self.top = self.selected - height + 1
        self.top = min(max(0, self.top), max(0, len(self._items) - height))
