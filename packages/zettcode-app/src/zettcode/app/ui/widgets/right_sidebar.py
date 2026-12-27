"""Extensible right-hand sidebar container hosting plugin-supplied :class:`RightPanelProvider` widgets."""

from __future__ import annotations

from collections.abc import Callable

from zettcode.tui import (
    ELLIPSIS,
    AnyEvent,
    Canvas,
    Constraints,
    Host,
    KeyEvent,
    MouseAction,
    MouseEvent,
    Rect,
    Size,
    Span,
    Style,
    TextArea,
    TextEvent,
    Widget,
    event_key,
)
from zettcode.tui.render import blend, display_width, truncate


def _first_focusable(widget: Widget) -> Widget | None:
    """Return the first focusable widget in ``widget``'s subtree, or ``None``."""
    if widget.focusable:
        return widget
    for child in widget.children:
        found = _first_focusable(child)
        if found is not None:
            return found
    return None


def _contains_widget(root: Widget, target: Widget | None) -> bool:
    """Return whether ``target`` is ``root`` or one of its descendants."""
    if target is None:
        return False
    if target is root:
        return True
    return any(_contains_widget(child, target) for child in root.children)


class RightPanelModalHost(Widget):
    """Focusable modal wrapper guaranteeing keyboard capture and ``Escape`` dismissal for plugin modals."""

    def __init__(self, body: Widget, *, on_close: Callable[[], None]) -> None:
        super().__init__()
        self._body = body
        self._on_close = on_close

    @property
    def body(self) -> Widget:
        return self._body

    @property
    def focusable(self) -> bool:
        return _first_focusable(self._body) is None

    @property
    def children(self) -> tuple[Widget, ...]:
        return (self._body,)

    @property
    def passes_backdrop_scroll(self) -> bool:
        return self._body.passes_backdrop_scroll

    def measure(self, constraints: Constraints) -> Size:
        return self._body.measure(constraints)

    def layout(self, rect: Rect) -> None:
        super().layout(rect)
        self._body.layout(rect)

    def render(self, canvas: Canvas) -> None:
        if not self._body.rect.empty:
            self._body.render(canvas)

    def cursor(self):
        return self._body.cursor()

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, (KeyEvent, TextEvent)) and event_key(event) == "escape":
            focused = host.focused_widget()
            if isinstance(focused, TextArea) and not getattr(focused, "browsing_history", False):
                self._on_close()
                return True
        return False

    def handle(self, event: AnyEvent, host: Host) -> bool:
        del host
        if isinstance(event, (KeyEvent, TextEvent)) and event_key(event) == "escape":
            self._on_close()
            return True
        return False

    def bubble_event(self, event: AnyEvent, host: Host) -> bool:
        return self.handle(event, host)


class RightSidebarContainer(Widget):
    """Chrome wrapper (header, close button, focus fallback) around a plugin's right-panel widget."""

    def __init__(
        self,
        title: str,
        body: Widget,
        *,
        on_close: Callable[[], None],
        on_leave: Callable[[], None],
        on_resize: Callable[[int], None] | None = None,
    ) -> None:
        super().__init__()
        self._title = title
        self._body = body
        self._on_close = on_close
        self._on_leave = on_leave
        self._on_resize = on_resize
        self._pointer: tuple[int, int] | None = None
        self._close_hitbox: tuple[int, int, int] | None = None
        self._pointer_cursor_active = False

    @property
    def title(self) -> str:
        """Current header title of the mounted right panel."""
        return self._title

    def set_title(self, title: str) -> None:
        """Update the header title and repaint when it changes."""
        if title != self._title:
            self._title = title
            self.invalidate()

    @property
    def body(self) -> Widget:
        """Plugin-constructed widget mounted inside this container."""
        return self._body

    @property
    def focusable(self) -> bool:
        """Participate in Tab focus only when the plugin body has no focusable widget of its own."""
        return _first_focusable(self._body) is None

    @property
    def selects_text(self) -> bool:
        """Allow terminal frame text selection/copy unless the plugin body opts out itself."""
        return False

    @property
    def children(self) -> tuple[Widget, ...]:
        return (self._body,)

    def focus_target(self) -> Widget:
        """Return the inner focusable widget if the plugin provides one, else this container."""
        return _first_focusable(self._body) or self

    def _click_focus_target(self, event: MouseEvent) -> Widget:
        """Prefer the clicked widget or its nearest focusable ancestor over the panel default."""
        node = self._body
        if not node.rect.contains(event.x, event.y):
            return self.focus_target()
        ancestor = None
        while True:
            if node.focusable:
                ancestor = node
            child = next((child for child in reversed(node.children) if child.rect.contains(event.x, event.y)), None)
            if child is None:
                return ancestor or _first_focusable(node) or self.focus_target()
            node = child

    def contains_widget(self, target: Widget | None) -> bool:
        """Return whether ``target`` lives inside this right sidebar."""
        return _contains_widget(self, target)

    def _clear_pointer_cursor(self, host: Host | None = None) -> None:
        if self._pointer_cursor_active:
            self._pointer_cursor_active = False
            target = host if host is not None else self.app
            if target is not None:
                target.set_pointer_shape(None)

    def _update_hover(self, event: MouseEvent, host: Host) -> None:
        inside = self.rect.contains(event.x, event.y)
        prev = self._pointer
        self._pointer = (event.x, event.y) if inside else None
        over_close = (
            self._close_hitbox is not None
            and inside
            and event.y == self._close_hitbox[0]
            and self._close_hitbox[1] <= event.x < self._close_hitbox[2]
        )
        if over_close != self._pointer_cursor_active:
            self._pointer_cursor_active = over_close
            host.set_pointer_shape("pointer" if over_close else None)
        if prev != self._pointer and self._close_hitbox is not None:
            close_y = self._close_hitbox[0]
            if (prev is not None and prev[1] == close_y) or (self._pointer is not None and self._pointer[1] == close_y):
                host.invalidate()

    def clear_hover(self, host: Host) -> None:
        """Reset hover highlight and pointer shape when the pointer leaves the right sidebar."""
        body_clear = getattr(self._body, "clear_hover", None)
        if callable(body_clear):
            body_clear(host)
        if self._pointer is not None or self._pointer_cursor_active:
            self._pointer = None
            self._clear_pointer_cursor(host)
            host.invalidate()

    def clear_interaction_state(self) -> None:
        """Reset pointer and hover state when the right sidebar hides or collapses by resize."""
        body_clear = getattr(self._body, "clear_hover", None)
        if callable(body_clear) and self.app is not None:
            body_clear(self.app)
        self._pointer = None
        self._close_hitbox = None
        self._clear_pointer_cursor()

    def on_unmount(self) -> None:
        self._clear_pointer_cursor()

    @staticmethod
    def _header_rows(height: int) -> int:
        return 1 if height >= 4 else 0

    def measure(self, constraints: Constraints) -> Size:
        width = constraints.max_width if constraints.max_width is not None else 34
        height = constraints.max_height if constraints.max_height is not None else 1
        return constraints.constrain(Size(width, height))

    def layout(self, rect: Rect) -> None:
        super().layout(rect)
        if rect.empty:
            self._close_hitbox = None
            self._clear_pointer_cursor()
            self._body.layout(Rect(rect.x, rect.y, 0, 0))
            return
        header_rows = self._header_rows(rect.height)
        body_rect = Rect(rect.x, rect.y + header_rows, rect.width, max(0, rect.height - header_rows))
        self._body.layout(body_rect)

    def _pointer_in(self, y: int, x0: int, x1: int) -> bool:
        return self._pointer is not None and self._pointer[1] == y and x0 <= self._pointer[0] < x1

    def render(self, canvas: Canvas) -> None:
        self._close_hitbox = None
        if self.rect.empty:
            return
        header_rows = self._header_rows(self.rect.height)
        if header_rows:
            self._paint_header(canvas, self.rect.y)
        if not self._body.rect.empty:
            self._body.render(canvas)

    def _paint_header(self, canvas: Canvas, y: int) -> None:
        theme = self.theme
        icons = self.icons
        x = self.rect.x
        width = self.rect.width
        focused_inside = self.app is not None and self.contains_widget(self.app.focused_widget())
        fill = blend(theme.surface_alt, theme.accent, 0.24) if focused_inside else theme.surface_alt
        canvas.fill(x, y, width, 1, Style(background=fill))

        right_end = x + width
        if width >= 8:
            close_label = f" {icons.close} "
            close_w = display_width(close_label)
            close_x = right_end - close_w
            hovered = self._pointer_in(y, close_x, right_end)
            canvas.draw_spans(
                close_x,
                y,
                (
                    Span(
                        close_label,
                        Style(
                            foreground=theme.accent_bright
                            if hovered
                            else (theme.text if focused_inside else theme.subtle),
                            background=fill,
                            bold=hovered or focused_inside,
                        ),
                    ),
                ),
                max_width=close_w,
            )
            self._close_hitbox = (y, close_x, close_x + close_w)
            right_end = close_x

        left_budget = max(1, right_end - x)
        if focused_inside:
            lead_spans: tuple[Span, ...] = (
                Span("▌", Style(foreground=theme.accent_bright, background=fill, bold=True)),
                Span(f"{icons.panel} ", Style(foreground=theme.accent_bright, background=fill, bold=True)),
            )
            title_fg = theme.text
        else:
            lead_spans = (Span(f" {icons.panel} ", Style(foreground=theme.tools.subagent, background=fill, bold=True)),)
            title_fg = blend(theme.subtle, theme.text, 0.65)
        lead_w = sum(display_width(span.text) for span in lead_spans)
        title_budget = max(0, left_budget - lead_w)
        canvas.draw_spans(
            x,
            y,
            (
                *lead_spans,
                Span(
                    truncate(self._title, title_budget, ellipsis=ELLIPSIS),
                    Style(foreground=title_fg, background=fill, bold=True),
                ),
            ),
            max_width=left_budget,
        )

    def cursor(self):
        return self._body.cursor()

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        """Track hover across header and body, and let Escape leave a focused TextArea."""
        if isinstance(event, MouseEvent) and event.action is MouseAction.MOVE:
            self._update_hover(event, host)
            return False
        if isinstance(event, (KeyEvent, TextEvent)) and event_key(event) == "escape":
            focused = host.focused_widget()
            if isinstance(focused, TextArea) and not getattr(focused, "browsing_history", False):
                self._on_leave()
                return True
        return False

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, MouseEvent):
            inside = self.rect.contains(event.x, event.y)
            if event.action is MouseAction.MOVE:
                self._update_hover(event, host)
                return False
            if event.action is MouseAction.DOWN and inside and event.button in (0, 1):
                if self._close_hitbox is not None:
                    cy, cx0, cx1 = self._close_hitbox
                    if event.y == cy and cx0 <= event.x < cx1:
                        self._clear_pointer_cursor(host)
                        self._on_close()
                        host.invalidate()
                        return True
                host.focus(self.focus_target())
                host.invalidate()
                return True
            return False

        if isinstance(event, (KeyEvent, TextEvent)):
            return self._handle_key(event)
        return False

    def bubble_event(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, MouseEvent) and event.action is MouseAction.DOWN and event.button in (0, 1):
            if self.rect.contains(event.x, event.y):
                host.focus(self._click_focus_target(event))
                host.invalidate()
                return True
        if isinstance(event, (KeyEvent, TextEvent)):
            return self._handle_key(event)
        return False

    def _handle_key(self, event: KeyEvent | TextEvent) -> bool:
        key = event_key(event)
        if key == "escape":
            self._on_leave()
            return True
        # Right sidebar sits on the right edge: '[' moves its divider LEFT (widening it), ']' moves it RIGHT (narrowing it).
        if key in ("[", "【") and self._on_resize is not None:
            self._on_resize(2)
            return True
        if key in ("]", "】") and self._on_resize is not None:
            self._on_resize(-2)
            return True
        return False
