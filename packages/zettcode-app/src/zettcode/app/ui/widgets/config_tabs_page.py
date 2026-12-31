"""Tabbed configuration container for ``/config``: Models, Display, Agent, Features, and Plugins."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from zettcode.tui import (
    AnyEvent,
    Canvas,
    Constraints,
    Host,
    ListPage,
    MouseAction,
    MouseEvent,
    Rect,
    Size,
    Span,
    Style,
    TextArea,
    Widget,
    event_key,
    walk,
)
from zettcode.tui.core.geometry import Point
from zettcode.tui.render import display_width, truncate
from zettcode.tui.widgets.chrome import draw_rule

#: Columns reserved on each side of the tab bar.
TAB_MARGIN = 2
#: Rows occupied by the tab strip and its hairline divider above the active page.
TAB_BAR_ROWS = 2
#: Total panel height for the tabbed ``/config`` overlay.
CONFIG_PANEL_ROWS = 24


class ConfigTabsPage(Widget):
    """Host multiple configuration sub-pages under a clickable, keyboard-switchable tab bar.

    Only the active tab's widget is exposed through :attr:`children`, so focus traversal,
    mouse routing, and helpers that locate the active ``ListPage`` or ``ModelSettingsPage``
    behave identically to a standalone page while letting the reader switch cleanly across
    ``Models``, ``Display``, ``Agent``, ``Features``, and ``Plugins``.
    """

    def __init__(
        self,
        tabs: Sequence[tuple[str, str, Widget]],
        *,
        active: int = 0,
        on_cancel: Callable[[], None] | None = None,
    ) -> None:
        if not tabs:
            raise ValueError("ConfigTabsPage requires at least one tab")
        super().__init__()
        self._tabs: tuple[tuple[str, str, Widget], ...] = tuple(tabs)
        self._active: int = max(0, min(active, len(self._tabs) - 1))
        self.on_cancel = on_cancel
        self._tab_hits: list[tuple[int, int, int]] = []

    @property
    def active_index(self) -> int:
        """Return the zero-based index of the currently visible tab."""
        return self._active

    @property
    def active_key(self) -> str:
        """Return the stable key of the currently visible tab (e.g. ``'models'``)."""
        return self._tabs[self._active][0]

    @property
    def active_page(self) -> Widget:
        """Return the currently visible tab's widget."""
        return self._tabs[self._active][2]

    @property
    def tab_keys(self) -> tuple[str, ...]:
        """Return every tab key in display order."""
        return tuple(key for key, _, _ in self._tabs)

    @property
    def children(self) -> tuple[Widget, ...]:
        """Expose only the active tab so focus and rendering stay scoped to it."""
        return (self.active_page,)

    def on_mount(self) -> None:
        """Mount every tab's subtree so switching tabs has full parent/app ancestry immediately."""
        for _, _, page in self._tabs:
            if isinstance(page, ListPage):
                page.top_rule = False
            page.parent = self
            page.app = self.app
            page.mount()

    def on_unmount(self) -> None:
        """Unmount every tab's subtree when the overlay closes."""
        for _, _, page in self._tabs:
            page.unmount()

    def on_tick(self) -> bool:
        """Tick inactive tabs too so any in-flight rail animation settles and releases its token."""
        changed = False
        for index, (_, _, page) in enumerate(self._tabs):
            if index == self._active:
                continue
            for widget in walk(page):
                if widget.on_tick() is not False:
                    changed = True
        return changed

    def select_tab(self, index: int, host: Host | None = None) -> bool:
        """Switch to tab ``index`` (wrapped), laying it out and focusing its first control."""
        target = index % len(self._tabs)
        if target == self._active:
            return False
        self._active = target
        if self.app is not None:
            self.app._invalidate_tickables()
        page = self.active_page
        if self._mounted and page.parent is not self:
            page.parent = self
            page.app = self.app
            page.mount()
        if self.rect.width > 0 and self.rect.height > 0:
            self._layout_active()
        if host is not None:
            focus_target = next((widget for widget in walk(page) if widget.focusable), None)
            if focus_target is not None:
                host.focus(focus_target)
        return True

    def select_key(self, key: str, host: Host | None = None) -> bool:
        """Switch to the tab named ``key`` if present."""
        for index, (tab_key, _, _) in enumerate(self._tabs):
            if tab_key == key:
                return self.select_tab(index, host)
        return False

    def measure(self, constraints: Constraints) -> Size:
        """Fill the panel width and height offered by ``bottom_panel``."""
        width = constraints.max_width if constraints.max_width is not None else 80
        height = constraints.max_height if constraints.max_height is not None else CONFIG_PANEL_ROWS
        return constraints.constrain(Size(width, height))

    def _layout_active(self) -> None:
        body_y = self.rect.y + TAB_BAR_ROWS
        body_h = max(1, self.rect.height - TAB_BAR_ROWS)
        self.active_page.layout(Rect(self.rect.x, body_y, self.rect.width, body_h))

    def layout(self, rect: Rect) -> None:
        """Place the tab bar at the top and give the remaining rows to the active page."""
        super().layout(rect)
        self._layout_active()

    def cursor(self) -> Point | None:
        """Forward the hardware cursor from the active tab when a text field is focused."""
        return self.active_page.cursor()

    def render(self, canvas: Canvas) -> None:
        """Draw the tab strip, a hairline divider, and the active tab's page."""
        if self.rect.width <= 0 or self.rect.height <= 0:
            return
        theme = self.theme
        surface = theme.surface_alt
        canvas.fill(
            self.rect.x,
            self.rect.y,
            self.rect.width,
            min(TAB_BAR_ROWS, self.rect.height),
            Style(background=surface),
        )

        x = self.rect.x + TAB_MARGIN
        y = self.rect.y
        right_limit = self.rect.right - TAB_MARGIN
        self._tab_hits = []

        hint = "Tab / Shift+Tab · click tab"
        hint_w = display_width(hint)
        gap = 2
        pills = [(str(index + 1), label) for index, (_, label, _) in enumerate(self._tabs)]
        tabs_total = sum(display_width(f"{d} {lbl}" if lbl else d) for d, lbl in pills) + gap * max(0, len(pills) - 1)
        available = right_limit - x
        if tabs_total > available:
            gap = 1
            tabs_total = sum(display_width(f"{d} {lbl}" if lbl else d) for d, lbl in pills) + gap * max(
                0, len(pills) - 1
            )
        if tabs_total > available and self._tabs:
            # Ultra-compact tier for very narrow panes (<=50 cols): budget equal columns per tab down to digit labels.
            gaps = max(0, len(self._tabs) - 1)
            per_tab = max(1, (available - gaps) // len(self._tabs))
            pills = []
            for index, (_, label, _) in enumerate(self._tabs):
                digit = str(index + 1)
                if per_tab <= len(digit) + 1:
                    pills.append((digit[:per_tab], ""))
                else:
                    room = per_tab - len(digit) - 1
                    pills.append((digit, truncate(label, room, ellipsis="")))
            tabs_total = sum(display_width(f"{d} {lbl}" if lbl else d) for d, lbl in pills) + gaps
        show_hint = available >= tabs_total + hint_w + 2
        tabs_limit = right_limit - hint_w - 2 if show_hint else right_limit

        active_span: tuple[int, int] | None = None
        for index, (digit, label) in enumerate(pills):
            active = index == self._active
            text = f"{digit} {label}" if label else digit
            width = display_width(text)
            if x + width > tabs_limit:
                break
            if active:
                spans: tuple[Span, ...] = (
                    (
                        Span(f"{digit} ", Style(foreground=theme.accent_bright, background=surface, bold=True)),
                        Span(label, Style(foreground=theme.text, background=surface, bold=True)),
                    )
                    if label
                    else (Span(digit, Style(foreground=theme.accent_bright, background=surface, bold=True)),)
                )
                active_span = (x, x + width)
            else:
                spans = (
                    (
                        Span(f"{digit} ", Style(foreground=theme.muted, background=surface)),
                        Span(label, Style(foreground=theme.subtle, background=surface)),
                    )
                    if label
                    else (Span(digit, Style(foreground=theme.muted, background=surface)),)
                )
            canvas.draw_spans(x, y, spans, max_width=width)
            self._tab_hits.append((x, x + width, index))
            x += width + gap

        tabs_end = self._tab_hits[-1][1] if self._tab_hits else x
        if show_hint and right_limit - tabs_end >= hint_w + 2:
            canvas.draw_text(
                right_limit - hint_w,
                y,
                truncate(hint, hint_w),
                Style(foreground=theme.muted, background=surface),
                max_width=hint_w,
            )

        # Hairline divider with bold accent underline beneath the active tab.
        rule_w = max(0, self.rect.width - TAB_MARGIN * 2)
        if rule_w > 0 and self.rect.height >= TAB_BAR_ROWS:
            draw_rule(
                canvas,
                theme,
                self.rect.x + TAB_MARGIN,
                y + 1,
                rule_w,
                background=surface,
                active_span=active_span,
            )

        self.active_page.render(canvas)

    def _typing_in_text(self, host: Host) -> bool:
        focused = host.focused_widget()
        return isinstance(focused, TextArea)

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        """Handle tab bar clicks and tab-switching shortcuts without clashing with text editors."""
        if isinstance(event, MouseEvent) and event.action is MouseAction.DOWN and event.button == 0:
            if event.y == self.rect.y:
                for left, right, index in self._tab_hits:
                    if left <= event.x < right:
                        self.select_tab(index, host)
                        return True
                return False

        key = event_key(event)
        if key is None:
            return False

        # Tab / Shift+Tab and Alt/Ctrl + Left/Right always switch tabs across every tab.
        if key in ("tab", "alt+right", "ctrl+right"):
            self.select_tab(self._active + 1, host)
            return True
        if key in ("backtab", "alt+left", "ctrl+left"):
            self.select_tab(self._active - 1, host)
            return True

        # On the Models list tab, Left / Right also switch tabs smoothly.
        if isinstance(self.active_page, ListPage):
            if key == "right":
                self.select_tab(self._active + 1, host)
                return True
            if key == "left":
                self.select_tab(self._active - 1, host)
                return True

        # Outside text inputs, `[` / `]` and digit keys `1`..`N` switch tabs directly.
        if not self._typing_in_text(host):
            if key == "]":
                self.select_tab(self._active + 1, host)
                return True
            if key == "[":
                self.select_tab(self._active - 1, host)
                return True
            if len(key) == 1 and "1" <= key <= "9":
                chosen = int(key) - 1
                if chosen < len(self._tabs):
                    self.select_tab(chosen, host)
                    return True

        return False


__all__ = ["CONFIG_PANEL_ROWS", "TAB_BAR_ROWS", "ConfigTabsPage"]
