"""A full-screen page built around a scrollable list."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from zettcode.tui import SEPARATOR

from ..core.events import KeyEvent, TextEvent
from ..core.geometry import Rect
from ..core.host import Host
from ..core.widget import Widget
from ..render import Canvas, Style, display_width, truncate
from .chrome import draw_hint_line, draw_rule
from .list import ListItem, ListView, Parts, draw_parts


def _fuzzy_match(query: str, text: str) -> int | None:
    """Return a match rank (lower is better) when every query char appears in ``text`` in order."""
    needle = query.lower()
    hay = text.lower()
    if needle in hay:
        return hay.index(needle)
    pos = 0
    gaps = 0
    for ch in needle:
        found = hay.find(ch, pos)
        if found < 0:
            return None
        gaps += found - pos
        pos = found + 1
    return 1000 + gaps


class ListPage(Widget):
    """An opaque page with a title, a scrolling list, and a footer hint.

    Shape::

        Title                                  <- one row below the top edge
        Subtitle                               <- when there is one, over the rows
          > row one                            <- ListView: marker, band, scroll
            row two
        enter select \u00b7 esc back                 <- footer, on the bottom row

    The page owns the frame so a caller only maps data to rows: it fills its
    rectangle with ``surface_alt`` so whatever is underneath cannot show
    through, bounds the list to ``visible_rows``, and turns Escape into
    ``on_cancel`` before the list can consume the key. Its rows wrap, as the
    slash menu's already do: a picker whose last row refuses Down reads as one
    that ignores the key, and with four models the reader presses Up once to reach
    the last instead of three times to reach nothing. Paging wraps with it, since
    one flag governs every move. It composes
    :class:`ListView` rather than inheriting it, which keeps that list
    general-purpose.

    It paints into whatever rectangle it is given: the caller decides whether
    that is the whole screen or a panel anchored to the bottom edge.

    Args:
        items: Rows to show; the list scrolls past ``visible_rows``.
        title: Drawn one row below the page's top edge.
        subtitle: Drawn under the title for a page with a second fact to name —
            the file a report came from, say. It costs one row of the page's
            height, and is left out of the layout entirely when absent.
        subtitle_parts: The subtitle in colours, which must read as ``subtitle`` when joined; ``None`` draws the
            subtitle in the muted colour.
        footer: Hint drawn on the bottom row.
        on_select: Receives the row committed with Enter.
        on_cancel: Called when the user presses Escape; ``None`` lets the key
            pass through untouched.
        selected: Index highlighted first, clamped into range.
        visible_rows: Most rows shown at once; the list scrolls when there are
            more. ``None`` fills the rectangle the page is given, which is what
            a panel wants: its height already bounds the list.
    """

    def __init__(
        self,
        items: Sequence[ListItem],
        *,
        title: str,
        subtitle: str | None = None,
        subtitle_parts: Parts | None = None,
        footer: str = f"enter select {SEPARATOR} esc back",
        on_select: Callable[[ListItem], None] | None = None,
        on_cancel: Callable[[], None] | None = None,
        selected: int = 0,
        visible_rows: int | None = None,
        top_rule: bool = True,
        filterable: bool = False,
        activate_on_click: bool = False,
    ) -> None:
        """Build the page and its list, highlighting ``selected`` without notifying."""
        super().__init__()
        self.title = title
        self.subtitle = subtitle
        self.subtitle_parts = subtitle_parts
        self.footer = footer
        self.on_cancel = on_cancel
        self.visible_rows = None if visible_rows is None else max(1, visible_rows)
        self.top_rule = top_rule
        self.filterable = filterable
        self._all_items: tuple[ListItem, ...] = tuple(items)
        self._filter_query = ""
        self.list = ListView(
            items,
            on_select=on_select,
            wrap=True,
            band=True,
            activate_on_click=activate_on_click,
        )
        if items:
            self.list.select(selected, notify=False)

    def _apply_filter(self) -> None:
        """Filter ``_all_items`` by fuzzy subsequence match on label and description."""
        query = self._filter_query.strip()
        if not query:
            filtered: Sequence[ListItem] = self._all_items
        else:
            ranked: list[tuple[int, int, ListItem]] = []
            for idx, item in enumerate(self._all_items):
                score = _fuzzy_match(query, f"{item.label} {item.description}")
                if score is not None:
                    ranked.append((score, idx, item))
            ranked.sort(key=lambda entry: (entry[0], entry[1]))
            filtered = [item for _, _, item in ranked]
        self.list.set_items(filtered)
        first_enabled = next((idx for idx, item in enumerate(filtered) if not item.disabled), None)
        if first_enabled is not None:
            self.list.select(first_enabled, notify=False)
        else:
            self.list.selected = -1

    @property
    def children(self) -> tuple[Widget, ...]:
        """Expose the list so it lays out, paints, and takes focus."""
        return (self.list,)

    def _compact_chrome(self, height: int) -> bool:
        """Tighten vertical padding on very short rectangles so rows remain visible."""
        over = (1 if self.subtitle is not None else 0) + (1 if self.filterable else 0)
        return height < 6 + over

    def layout(self, rect: Rect) -> None:
        """Inset the list under the title, capped to the visible rows."""
        super().layout(rect)
        over = (1 if self.subtitle is not None else 0) + (1 if self.filterable else 0)
        if self._compact_chrome(rect.height):
            list_y = rect.y + 1 + over
            room = max(0, rect.height - 2 - over)
        else:
            list_y = rect.y + 3 + over
            room = max(0, rect.height - 5 - over)
        height = room if self.visible_rows is None else min(self.visible_rows, room)
        self.list.layout(Rect(rect.x + 2, list_y, max(0, rect.width - 4), height))

    def render(self, canvas: Canvas) -> None:
        """Fill the page, then draw the title, the list, and the footer."""
        if self.rect.empty:
            return
        theme = self.theme
        canvas.fill(self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(background=theme.surface_alt))
        heading = Style(foreground=theme.text, background=theme.surface_alt, bold=True)
        hint = Style(foreground=theme.muted, background=theme.surface_alt)
        sub_style = Style(foreground=theme.subtle, background=theme.surface_alt)
        room = max(0, self.rect.width - 4)
        compact = self._compact_chrome(self.rect.height)
        if not compact and self.top_rule:
            draw_rule(canvas, theme, self.rect.x, self.rect.y, self.rect.width, background=theme.surface_alt)
        title_y = self.rect.y if compact else self.rect.y + 1
        title_room = room
        total = len(self.list.items)
        if total > self.list.rect.height > 0 and self.list.selected >= 0:
            counter = f"{self.list.selected + 1}/{total}"
            counter_w = display_width(counter)
            if room >= counter_w + 10:
                title_room = room - counter_w - 2
                canvas.draw_text(
                    self.rect.x + 2 + room - counter_w,
                    title_y,
                    counter,
                    hint,
                    max_width=counter_w,
                )
        canvas.draw_text(self.rect.x + 2, title_y, truncate(self.title, title_room), heading, max_width=title_room)
        if self.subtitle is not None and title_y + 1 < self.rect.bottom - 1:
            if self.subtitle_parts is None:
                canvas.draw_text(self.rect.x + 2, title_y + 1, truncate(self.subtitle, room), sub_style, max_width=room)
            else:
                draw_parts(
                    canvas,
                    self.rect.x + 2,
                    title_y + 1,
                    self.subtitle_parts(theme),
                    sub_style,
                    max_width=room,
                )
        if self.filterable:
            search_y = title_y + 1 + (1 if self.subtitle is not None else 0)
            if search_y < self.rect.bottom - 1:
                canvas.fill(self.rect.x + 2, search_y, room, 1, Style(background=theme.surface), " ")
                if self._filter_query:
                    canvas.draw_text(
                        self.rect.x + 2,
                        search_y,
                        truncate(f" \u203a {self._filter_query}", room),
                        Style(foreground=theme.text, background=theme.surface),
                        max_width=room,
                    )
                else:
                    canvas.draw_text(
                        self.rect.x + 2,
                        search_y,
                        truncate(" \u203a Type to filter...", room),
                        Style(foreground=theme.muted, background=theme.surface),
                        max_width=room,
                    )
        self.list.render(canvas)
        if self.rect.height >= 2:
            self._draw_footer(canvas, self.rect.x + 2, self.rect.bottom - 1, room, hint)

    def _draw_footer(self, canvas: Canvas, x: int, y: int, room: int, hint: Style) -> None:
        """Draw the footer with bold ``accent_bright`` keycaps when formatted as ``key label · ...``."""
        if not self.footer or room <= 0:
            return
        if f" {SEPARATOR} " not in self.footer:
            canvas.draw_text(x, y, truncate(self.footer, room), hint, max_width=room)
            return
        draw_hint_line(canvas, self.theme, x, y, room, self.footer, background=self.theme.surface_alt)

    def capture_event(self, event, host: Host) -> bool:
        """Handle live fuzzy filtering (when enabled) and Escape dismissal."""
        if isinstance(event, KeyEvent) and event.key == "escape":
            if self.filterable and self._filter_query:
                self._filter_query = ""
                self._apply_filter()
                host.invalidate()
                return True
            if self.on_cancel is not None:
                self.on_cancel()
                return True
        if self.filterable:
            if isinstance(event, TextEvent) and event.text:
                clean = "".join(ch for ch in event.text if ch.isprintable())
                if not clean:
                    return False
                self._filter_query += clean
                self._apply_filter()
                host.invalidate()
                return True
            if isinstance(event, KeyEvent) and event.key == "backspace" and self._filter_query:
                self._filter_query = self._filter_query[:-1]
                self._apply_filter()
                host.invalidate()
                return True
            if isinstance(event, KeyEvent) and event.key == "ctrl_u" and self._filter_query:
                self._filter_query = ""
                self._apply_filter()
                host.invalidate()
                return True
        return False
