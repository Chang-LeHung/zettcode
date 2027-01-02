"""A framed modal body with a row of selectable actions."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from ..core.events import AnyEvent, KeyEvent, MouseAction, MouseEvent, TextEvent
from ..core.geometry import Constraints, Rect, Size
from ..core.host import Host
from ..core.keymap import event_key
from ..core.widget import Widget
from ..glyphs import ELLIPSIS
from ..layout import Border, Slot, VBox
from ..render import Canvas, Span, Style
from ..render.color import blend, contrast
from ..render.text import display_width, truncate, wrap_words
from .chrome import accent_ink


@dataclass(frozen=True, slots=True)
class DialogAction:
    """One button in a dialog.

    Attributes:
        label: Text drawn on the button.
        run: Called when the action is activated; ``None`` renders a button that
            cannot be committed.
    """

    label: str
    run: Callable[[], None] | None = None


class _ActionRow(Widget):
    """Internal row that paints the dialog buttons."""

    def __init__(self, dialog: Dialog) -> None:
        """Bind the row to the dialog that owns the actions."""
        super().__init__()
        self.dialog = dialog
        self.hitboxes: list[tuple[int, int, int, int]] = []

    def measure(self, constraints: Constraints) -> Size:
        """Request enough width for every action button and its spacing."""
        if not self.dialog.actions:
            return constraints.constrain(Size(1, 1))
        width = sum(display_width(action.label) + 2 for action in self.dialog.actions) + max(
            0, len(self.dialog.actions) - 1
        )
        return constraints.constrain(Size(max(1, width), 1))

    def render(self, canvas: Canvas) -> None:
        """Paint the actions along the last row of the assigned rectangle."""
        self.hitboxes.clear()
        if self.rect.empty:
            return
        theme = self.theme
        y = self.rect.y + self.rect.height - 1
        x = self.rect.x
        right = self.rect.x + self.rect.width
        for index, action in enumerate(self.dialog.actions):
            if x >= right:
                break
            label = f" {action.label} "
            selected = index == self.dialog.action_index
            fg = theme.surface if contrast(theme.surface, theme.accent) >= 4.5 else accent_ink(theme, theme.accent)
            style = (
                Style(foreground=fg, background=theme.accent, bold=True) if selected else Style(foreground=theme.subtle)
            )
            used = canvas.draw_text(x, y, truncate(label, right - x), style, max_width=right - x)
            if used > 0:
                self.hitboxes.append((y, x, x + used, index))
            x += used + 1

    def handle(self, event, host: Host) -> bool:
        """Activate a clicked action button."""
        if isinstance(event, MouseEvent) and event.action is MouseAction.DOWN and event.button in (0, 1):
            for by, bx0, bx1, index in self.hitboxes:
                if event.y == by and bx0 <= event.x < bx1:
                    self.dialog.action_index = index
                    self.dialog.activate()
                    return True
        return False


class Dialog(Widget):
    """A bordered body plus actions, meant to live on a modal screen.

    Shape::

        +-- Run this command? --------+  <- frame, title embedded in the top edge
        |rm -rf build/                |  <- body, takes the flexible rows
        |                             |
        | Run   Always   Abort        |  <- actions on the last row, one highlighted
        +-----------------------------+

    The frame uses box-drawing glyphs and clears its own rectangle before
    drawing, so a dialog over another screen is opaque. Left and Right move the
    highlight, Enter runs it, Escape cancels when ``on_cancel`` is given.
    """

    def __init__(
        self,
        body: Widget | None = None,
        *,
        title: str = "",
        actions: Sequence[DialogAction] = (),
        on_cancel: Callable[[], None] | None = None,
    ) -> None:
        """Wrap the body and the action row in a border, with or without a body.

        Args:
            body: Content above the buttons; ``None`` leaves a dialog of pure
                actions, which is still laid out with the same frame.
            title: Drawn into the top border when the dialog is wide enough.
            actions: Buttons in focus order; the first one starts highlighted.
            on_cancel: Called on Escape when one is provided.
        """
        super().__init__()
        self.body = body
        self.actions = tuple(actions)
        self.action_index = 0
        self.on_cancel = on_cancel
        self._action_row = _ActionRow(self)
        inner = (
            VBox([Slot(body, flex=1), Slot(self._action_row, size=1)])
            if body is not None
            else VBox([Slot(self._action_row, flex=1)])
        )
        self.frame = Border(inner, title=title)

    @property
    def focusable(self) -> bool:
        """Take focus so the arrow keys and Enter drive the actions."""
        return True

    @property
    def children(self) -> tuple[Widget, ...]:
        """Expose the bordered frame."""
        return (self.frame,)

    @property
    def current_action(self) -> DialogAction | None:
        """Return the highlighted action, or None when there are no actions."""
        if 0 <= self.action_index < len(self.actions):
            return self.actions[self.action_index]
        return None

    def activate(self) -> bool:
        """Run the selected action, if it has a handler."""
        action = self.current_action
        if action is None or action.run is None:
            return False
        action.run()
        return True

    def measure(self, constraints: Constraints) -> Size:
        """Measure the frame, which measures the body in turn."""
        return self.frame.measure(constraints)

    def layout(self, rect: Rect) -> None:
        """Give the frame the whole assigned rectangle."""
        super().layout(rect)
        self.frame.layout(rect)

    def render(self, canvas: Canvas) -> None:
        """Paint the frame and everything inside it."""
        self.frame.render(canvas)

    def handle(self, event, host: Host) -> bool:
        """Move between actions, run one, or cancel the dialog."""
        if not isinstance(event, KeyEvent) or host.focused_widget() is not self:
            return False
        match event.key:
            case "left" | "backtab":
                self._move(-1)
            case "right" | "tab":
                self._move(1)
            case "enter":
                return self.activate()
            case "escape" if self.on_cancel is not None:
                self.on_cancel()
                return True
            case _:
                return False
        return True

    def _move(self, amount: int) -> None:
        """Move the highlight, wrapping at both ends."""
        if self.actions:
            self.action_index = (self.action_index + amount) % len(self.actions)


ConfirmTone = Literal["info", "warning", "danger"]
ActionTone = Literal["default", "primary", "warning", "danger"]


@dataclass(frozen=True, slots=True)
class ConfirmAction:
    """One styled pill button in :class:`ConfirmDialog`."""

    label: str
    run: Callable[[], None] | None = None
    tone: ActionTone = "default"


class ConfirmDialog(Widget):
    """Centered floating confirmation card with rounded chrome, wrapped body, and clickable pill actions.

    Designed to be wrapped in :func:`~zettcode.tui.centered` on a modal screen so it sits cleanly in the
    center of the terminal rather than stretching edge-to-edge.
    """

    def __init__(
        self,
        message: str,
        *,
        title: str = "",
        actions: Sequence[ConfirmAction] = (),
        tone: ConfirmTone = "warning",
        on_cancel: Callable[[], None] | None = None,
        default_index: int | None = None,
        max_width: int = 78,
    ) -> None:
        super().__init__()
        self.message = message
        self.title = title
        self.actions = tuple(actions)
        self.tone: ConfirmTone = tone
        self.on_cancel = on_cancel
        if default_index is None:
            # Default focus to the first safe (non-danger) action so accidental Enter cannot trigger destructive work.
            resolved_index = next(
                (idx for idx, act in enumerate(self.actions) if act.tone != "danger"),
                0,
            )
        else:
            resolved_index = default_index
        self.action_index = max(0, min(resolved_index, len(self.actions) - 1)) if self.actions else 0
        self._max_width = max_width
        self._hovered_index: int | None = None
        self._button_hitboxes: list[tuple[int, int, int, int]] = []  # (y, x0, x1, index)
        self._rendered_action_indices: set[int] = set()
        self._has_rendered = False
        self._too_small = False
        self._pointer_cursor_active = False
        self._body_offset = 0
        self._body_total = 0
        self._body_visible = 0

    @property
    def focusable(self) -> bool:
        return True

    @property
    def current_action(self) -> ConfirmAction | None:
        if 0 <= self.action_index < len(self.actions):
            return self.actions[self.action_index]
        return None

    def activate(self) -> bool:
        action = self.current_action
        if action is None or action.run is None:
            return False
        # When rendered onto an unreadable or clipped screen, refuse to trigger destructive or off-screen buttons.
        if self._has_rendered:
            if self._too_small and action.tone == "danger":
                return False
            if self._rendered_action_indices and self.action_index not in self._rendered_action_indices:
                return False
        action.run()
        return True

    def _clear_pointer_cursor(self, host: Host | None = None) -> None:
        if self._pointer_cursor_active:
            self._pointer_cursor_active = False
            target = host if host is not None else self.app
            if target is not None:
                target.set_pointer_shape(None)

    def clear_hover(self, host: Host | None = None) -> None:
        """Clear hovered button state and pointer cursor when pointer leaves the card."""
        changed = self._hovered_index is not None
        self._hovered_index = None
        self._clear_pointer_cursor(host)
        if changed and host is not None:
            host.invalidate()

    def on_unmount(self) -> None:
        self._hovered_index = None
        self._clear_pointer_cursor()

    def _wrap_body(self, text_width: int) -> list[str]:
        width = max(12, text_width)
        lines: list[str] = []
        for raw_line in self.message.splitlines() or [""]:
            if not raw_line.strip():
                lines.append("")
            else:
                lines.extend(wrap_words(raw_line, width))
        return lines or [""]

    def _buttons_width(self) -> int:
        if not self.actions:
            return 0
        widths = [display_width(action.label) + 4 for action in self.actions]
        return sum(widths) + 2 * (len(widths) - 1)

    def measure(self, constraints: Constraints) -> Size:
        avail_w = constraints.max_width if constraints.max_width is not None else self._max_width + 4
        avail_h = constraints.max_height if constraints.max_height is not None else 24
        cap_w = max(24, min(self._max_width, avail_w - 4 if avail_w >= 30 else avail_w))
        header_w = display_width(self.title) + 8
        buttons_w = self._buttons_width() + 6
        hint_w = display_width("←→ select  Enter confirm  Esc cancel") + 6
        raw_body_w = max((display_width(line) for line in self.message.splitlines()), default=0) + 6
        ideal_w = max(42, header_w, buttons_w, min(cap_w, max(raw_body_w, hint_w)))
        width = min(cap_w, ideal_w)
        body_lines = self._wrap_body(max(12, width - 6))
        # top(1) + header(1) + rule(1) + pad(1) + body + pad(1) + buttons(1) + pad(1) + rule(1) + hints(1) + bottom(1)
        height = 10 + len(body_lines)
        if height > avail_h:
            # Drop breathing padding first on very short terminals.
            height = max(6, min(avail_h, 7 + len(body_lines)))
        return constraints.constrain(Size(max(24, width), height))

    def _tone_accent(self) -> tuple[str, str]:
        theme = self.theme
        if self.tone == "danger":
            return "✕", theme.error
        if self.tone == "info":
            return "◈", theme.accent_bright
        return "⚠", theme.warning

    def _button_fill(self, tone: ActionTone) -> str:
        theme = self.theme
        if tone == "danger":
            return theme.error
        if tone == "warning":
            return theme.warning
        if tone == "primary":
            return theme.accent_bright
        return theme.accent

    def render(self, canvas: Canvas) -> None:
        self._button_hitboxes.clear()
        self._rendered_action_indices.clear()
        self._has_rendered = True
        if self.rect.empty or self.rect.width < 6 or self.rect.height < 5:
            self._too_small = True
            return
        self._too_small = False
        theme = self.theme
        x, y, w, h = self.rect.x, self.rect.y, self.rect.width, self.rect.height
        inner_w = w - 2
        icon, tone_fg = self._tone_accent()
        border_fg = blend(theme.border, tone_fg, 0.55)
        border_style = Style(foreground=border_fg, background=theme.surface)
        rule_style = Style(foreground=theme.hairline, background=theme.surface)

        # Fill opaque elevated card surface so underlying screens never bleed through.
        canvas.fill(x, y, w, h, Style(background=theme.surface))
        if w < canvas.width or h < canvas.height:
            canvas.draw_shadow(x, y, w, h, page_bg=theme.page_bg, amount=0.35 if theme.is_dark else 0.16)

        # Top rounded border & side rails & bottom rounded border.
        horiz = "─" * inner_w
        canvas.draw_text(x, y, f"╭{horiz}╮", border_style, max_width=w)
        for row_y in range(y + 1, y + h - 1):
            canvas.draw_text(x, row_y, "│", border_style, max_width=1)
            canvas.draw_text(x + w - 1, row_y, "│", border_style, max_width=1)
        canvas.draw_text(x, y + h - 1, f"╰{horiz}╯", border_style, max_width=w)

        # Row 2: Header separator.
        cur_y = y + 2
        draw_separator = cur_y < y + h - 3
        if draw_separator:
            cur_y += 1

        # Reserve footer rows from bottom up: bottom border(1) + hints(1 if room) + footer rule(1 if room).
        show_hints = h >= 8
        show_footer_rule = h >= 9
        hints_y = y + h - 2 if show_hints else -1
        footer_rule_y = hints_y - 1 if show_footer_rule else -1
        content_bottom = footer_rule_y if show_footer_rule else (hints_y if show_hints else y + h - 1)

        # Split content area between body text and action buttons with calm vertical rhythm.
        body_lines = self._wrap_body(max(12, inner_w - 4))
        avail_content = max(0, content_bottom - cur_y)
        bottom_pad = 1 if avail_content >= len(body_lines) + 4 else 0
        buttons_y = content_bottom - 1 - bottom_pad
        body_gap = 1 if avail_content >= len(body_lines) + 3 else 0
        body_end = max(cur_y, buttons_y - body_gap)
        top_pad = 1 if (body_end - cur_y) >= len(body_lines) + 1 else 0
        visible_body = max(0, body_end - (cur_y + top_pad))
        self._body_total = len(body_lines)
        self._body_visible = visible_body
        max_offset = max(0, self._body_total - visible_body)
        self._body_offset = min(max(0, self._body_offset), max_offset)

        # Plan the header's scroll badge before painting so the title is truncated to make
        # room for it instead of being overwritten at the right edge.
        header_y = y + 1
        header_bg = blend(theme.surface_alt, tone_fg, 0.12)
        scroll_tag = ""
        if self._body_total > visible_body > 0:
            candidate = f"{self._body_offset + 1}-{self._body_offset + visible_body}/{self._body_total}"
            if inner_w > display_width(candidate) + 10:
                scroll_tag = candidate
        tag_w = display_width(scroll_tag)
        title_room = max(1, inner_w - 6 - (tag_w + 2 if scroll_tag else 0))
        canvas.fill(x + 1, header_y, inner_w, 1, Style(background=header_bg))
        canvas.draw_spans(
            x + 1,
            header_y,
            (
                Span("  ", Style(background=header_bg)),
                Span(icon, Style(foreground=tone_fg, background=header_bg, bold=True)),
                Span("  ", Style(background=header_bg)),
                Span(
                    truncate(self.title or "Confirm", title_room, ellipsis=ELLIPSIS),
                    Style(foreground=theme.text, background=header_bg, bold=True),
                ),
            ),
            max_width=inner_w,
        )
        if scroll_tag:
            canvas.draw_text(
                x + 1 + inner_w - tag_w - 2,
                header_y,
                scroll_tag,
                Style(foreground=theme.muted, background=header_bg),
                max_width=tag_w,
            )
        if draw_separator:
            canvas.draw_text(x, y + 2, "├", border_style, max_width=1)
            canvas.draw_text(x + 1, y + 2, horiz, rule_style, max_width=inner_w)
            canvas.draw_text(x + w - 1, y + 2, "┤", border_style, max_width=1)

        for idx, line in enumerate(body_lines[self._body_offset : self._body_offset + visible_body]):
            ly = cur_y + top_pad + idx
            if ly >= body_end:
                break
            canvas.draw_text(
                x + 3,
                ly,
                truncate(line, max(1, inner_w - 4), ellipsis=ELLIPSIS),
                Style(foreground=theme.text, background=theme.surface),
                max_width=max(1, inner_w - 4),
            )

        # Action pill buttons row (centered horizontally inside the card).
        if self.actions and buttons_y > header_y:
            canvas.fill(x + 1, buttons_y, inner_w, 1, Style(background=theme.surface))
            total_btn_w = self._buttons_width()
            bx = x + 1 + max(2, (inner_w - total_btn_w) // 2)
            right_limit = x + w - 2
            for idx, action in enumerate(self.actions):
                if bx >= right_limit:
                    break
                pill_text = f"  {action.label}  "
                pill_w = min(display_width(pill_text), right_limit - bx)
                is_selected = idx == self.action_index
                is_hovered = idx == self._hovered_index
                if is_selected:
                    bg = self._button_fill(action.tone)
                    fg = accent_ink(theme, bg)
                    style = Style(foreground=fg, background=bg, bold=True)
                elif is_hovered:
                    accent = self._button_fill(action.tone)
                    bg = blend(theme.surface_alt, accent, 0.28)
                    fg = theme.text
                    style = Style(foreground=fg, background=bg, bold=True)
                else:
                    bg = theme.surface_alt
                    fg = theme.error if action.tone == "danger" else theme.subtle
                    style = Style(foreground=fg, background=bg)
                canvas.draw_text(bx, buttons_y, truncate(pill_text, pill_w, ellipsis=ELLIPSIS), style, max_width=pill_w)
                self._button_hitboxes.append((buttons_y, bx, bx + pill_w, idx))
                self._rendered_action_indices.add(idx)
                bx += pill_w + 2

        if show_footer_rule and footer_rule_y > buttons_y:
            canvas.draw_text(x, footer_rule_y, "├", border_style, max_width=1)
            canvas.draw_text(x + 1, footer_rule_y, horiz, rule_style, max_width=inner_w)
            canvas.draw_text(x + w - 1, footer_rule_y, "┤", border_style, max_width=1)

        # Bottom key hint footer strip inside card.
        if show_hints and hints_y > buttons_y:
            hint_bg = theme.surface
            canvas.fill(x + 1, hints_y, inner_w, 1, Style(background=hint_bg))
            key_style = Style(foreground=theme.accent_bright, background=hint_bg, bold=True)
            lbl_style = Style(foreground=theme.subtle, background=hint_bg)
            gap_style = Style(foreground=theme.muted, background=hint_bg)
            scrollable = self._body_total > self._body_visible > 0
            hint_groups: list[tuple[Span, ...]] = []
            if scrollable:
                hint_groups.append(
                    (
                        Span("↑↓", key_style),
                        Span(" scroll", lbl_style),
                        Span("  ", gap_style),
                        Span("←→", key_style),
                        Span(" select", lbl_style),
                        Span("  ", gap_style),
                        Span("Enter", key_style),
                        Span(" confirm", lbl_style),
                        Span("  ", gap_style),
                        Span("Esc", key_style),
                        Span(" cancel", lbl_style),
                    )
                )
            hint_groups.extend(
                (
                    (
                        Span("←→", key_style),
                        Span(" select", lbl_style),
                        Span("  ", gap_style),
                        Span("Enter", key_style),
                        Span(" confirm", lbl_style),
                        Span("  ", gap_style),
                        Span("Esc", key_style),
                        Span(" cancel", lbl_style),
                    ),
                    (
                        Span("←→", key_style),
                        Span("  ", gap_style),
                        Span("Enter", key_style),
                        Span("  ", gap_style),
                        Span("Esc", key_style),
                    ),
                    (
                        Span("Enter", key_style),
                        Span("  ", gap_style),
                        Span("Esc", key_style),
                    ),
                )
            )
            chosen_parts = hint_groups[-1]
            for group in hint_groups:
                if sum(display_width(s.text) for s in group) <= max(1, inner_w - 2):
                    chosen_parts = group
                    break
            parts_w = sum(display_width(s.text) for s in chosen_parts)
            hx = x + 1 + max(1, (inner_w - parts_w) // 2)
            canvas.draw_spans(hx, hints_y, chosen_parts, max_width=max(1, x + w - 1 - hx))

    def _hit_button(self, px: int, py: int) -> int | None:
        for by, bx0, bx1, idx in self._button_hitboxes:
            if py == by and bx0 <= px < bx1:
                return idx
        return None

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, MouseEvent):
            hit = self._hit_button(event.x, event.y)
            if event.action is MouseAction.MOVE:
                changed = hit != self._hovered_index
                self._hovered_index = hit
                want_ptr = hit is not None
                if want_ptr != self._pointer_cursor_active:
                    self._pointer_cursor_active = want_ptr
                    host.set_pointer_shape("pointer" if want_ptr else None)
                if changed:
                    host.invalidate()
                return False
            if event.action is MouseAction.DOWN and event.button in (0, 1):
                if hit is not None:
                    self.action_index = hit
                    self._clear_pointer_cursor(host)
                    self.activate()
                    return True
                return False
            if event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN):
                if self._scroll_body(-3 if event.action is MouseAction.SCROLL_UP else 3):
                    host.invalidate()
                    return True
                return False
            return False

        if isinstance(event, (KeyEvent, TextEvent)):
            key = event_key(event)
            if key in ("up", "k"):
                if self._scroll_body(-1):
                    host.invalidate()
                    return True
                return False
            if key in ("down", "j"):
                if self._scroll_body(1):
                    host.invalidate()
                    return True
                return False
            if key == "page_up":
                if self._scroll_body(-max(1, self._body_visible - 1)):
                    host.invalidate()
                    return True
                return False
            if key == "page_down":
                if self._scroll_body(max(1, self._body_visible - 1)):
                    host.invalidate()
                    return True
                return False
            if key in ("left", "h", "backtab"):
                self._move(-1)
                host.invalidate()
                return True
            if key in ("right", "l", "tab"):
                self._move(1)
                host.invalidate()
                return True
            # A plain space arrives as text, never as a "space" key: only Enter confirms here.
            if key == "enter":
                self._clear_pointer_cursor(host)
                return self.activate()
            if key == "escape" and self.on_cancel is not None:
                self._clear_pointer_cursor(host)
                self.on_cancel()
                return True
        return False

    def _scroll_body(self, delta: int) -> bool:
        """Scroll overflowing confirmation body text when the card is height-constrained."""
        if self._body_total <= self._body_visible or self._body_visible <= 0:
            return False
        limit = max(0, self._body_total - self._body_visible)
        updated = min(limit, max(0, self._body_offset + delta))
        if updated == self._body_offset:
            return False
        self._body_offset = updated
        return True

    def _move(self, amount: int) -> None:
        if not self.actions:
            return
        drawn = sorted(self._rendered_action_indices) if self._has_rendered else []
        if drawn and len(drawn) < len(self.actions):
            # Some buttons were clipped: the highlight walks the drawn ones only, so Enter never lands on an
            # action the reader cannot see.
            if self.action_index not in drawn:
                self.action_index = drawn[0] if amount > 0 else drawn[-1]
                return
            position = drawn.index(self.action_index)
            self.action_index = drawn[(position + amount) % len(drawn)]
            return
        self.action_index = (self.action_index + amount) % len(self.actions)
