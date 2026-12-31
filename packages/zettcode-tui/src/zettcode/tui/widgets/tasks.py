"""A compact panel of ordered tasks with one of them in progress."""

from __future__ import annotations

from collections.abc import Sequence

from zettcode.tui import BAR_EMPTY, BAR_FULL, DONE, MARKER, PENDING

from ..core.geometry import Constraints, Size
from ..core.widget import Widget
from ..render import Canvas, Span, Style, blend, truncate
from ..render.text import display_width

MARKERS = {
    "completed": DONE,
    "in_progress": MARKER,
    "pending": PENDING,
}


class TaskPanel(Widget):
    """Show ordered tasks in a clean inset card; a panel with no tasks occupies no space.

    The widget only knows about a state name and a label, which keeps the
    framework free of any particular task vocabulary.

    Shape::

                                           <- blank row, so the card is not glued
         Plan                       ━━── 1/3   <- header bar with progress indicator
         ✓ read the renderer                   <- completed: green check, struck out
         ▸ preview widgets                     <- in_progress: subtle accent tint, bold
         · run make check                      <- pending: calm body text

    An unknown state falls back to the pending dot, and ``preferred_height()``
    is the slot size an owner passes to keep the panel exactly as tall as its
    contents (zero rows when there is nothing to show). A panel too narrow for a
    card drops the header and keeps the compact rows.
    """

    #: Horizontal cells of padding around a task label (inset + internal padding + marker + space).
    FRAME_COLUMNS = 6
    #: Blank breathing row above the card.
    SEPARATOR_ROWS = 1

    def __init__(self, title: str = "Plan") -> None:
        """Start empty; the panel occupies no space until tasks arrive.

        Args:
            title: Heading drawn in the card's header row.
        """
        super().__init__()
        self.title = title
        self.tasks: tuple[tuple[str, str], ...] = ()

    @property
    def visible(self) -> bool:
        """Return whether the panel has anything to show."""
        return bool(self.tasks)

    def set_tasks(self, tasks: Sequence[tuple[str, str]]) -> bool:
        """Replace the list and report whether anything actually changed.

        Args:
            tasks: ``(state, label)`` pairs in display order. ``state`` is looked
                up in ``MARKERS`` for the glyph and for the colour; an unknown
                state falls back to a neutral dot.
        """
        updated = tuple((state, label) for state, label in tasks)
        if updated == self.tasks:
            return False
        self.tasks = updated
        self.invalidate()
        return True

    def preferred_height(self) -> int:
        """Return the rows needed for the separator, the header bar, and the tasks."""
        return len(self.tasks) + self.SEPARATOR_ROWS + 1 if self.tasks else 0

    def measure(self, constraints: Constraints) -> Size:
        """Ask for the widest task label plus the marker and inset card padding."""
        row_width = max((display_width(label) for _, label in self.tasks), default=0) + self.FRAME_COLUMNS
        header_width = display_width(self.title) + 10
        width = max(row_width, header_width) if self.tasks else 0
        return constraints.constrain(Size(width, self.preferred_height()))

    def render(self, canvas: Canvas) -> None:
        """Paint the borderless inset card, header with progress, and one row per task."""
        if not self.tasks or self.rect.empty:
            return
        theme = self.theme
        top = self.rect.y + self.SEPARATOR_ROWS
        width = self.rect.width
        height = self.rect.height
        card_mode = width >= 14 and height >= self.SEPARATOR_ROWS + 2

        if not card_mode:
            for offset, (state, text) in enumerate(self.tasks):
                row = top + offset
                if row >= self.rect.y + height:
                    return
                marker = MARKERS.get(state, PENDING)
                if state == "completed":
                    style = Style(foreground=theme.muted, strike=True)
                elif state == "in_progress":
                    style = Style(foreground=theme.accent_bright, bold=True)
                else:
                    style = Style(foreground=theme.text)
                canvas.draw_text(self.rect.x, row, truncate(f"  {marker} {text}", width), style, max_width=width)
            return

        inset = 1 if width >= 20 else 0
        card_x = self.rect.x + inset
        card_w = width - inset * 2
        card_bg = theme.surface_alt
        inner_x = card_x + 1
        inner_w = max(1, card_w - 2)

        total = len(self.tasks)
        done_count = sum(1 for state, _ in self.tasks if state == "completed")
        has_active = any(state == "in_progress" for state, _ in self.tasks)
        all_done = done_count == total

        # Header row: title on left, subtle progress bar + fraction on right.
        canvas.fill(card_x, top, card_w, 1, Style(background=card_bg))
        progress_label = f"{DONE} {done_count}/{total}" if all_done else f"{done_count}/{total}"
        progress_fg = theme.addition if all_done else (theme.accent_bright if has_active else theme.muted)

        bar_slots = 0
        if card_w >= 28 and total > 0:
            bar_slots = min(8, max(4, card_w // 6))
        right_spans: list[Span] = []
        right_w = 0
        if bar_slots > 0:
            filled = round(bar_slots * done_count / total)
            if filled > 0:
                right_spans.append(
                    Span(
                        BAR_FULL * filled,
                        Style(foreground=theme.addition if all_done else theme.accent, background=card_bg),
                    )
                )
            if bar_slots - filled > 0:
                right_spans.append(
                    Span(BAR_EMPTY * (bar_slots - filled), Style(foreground=theme.muted, background=card_bg))
                )
            right_spans.append(Span(" ", Style(background=card_bg)))
            right_w += bar_slots + 1
        right_spans.append(Span(progress_label, Style(foreground=progress_fg, background=card_bg, bold=all_done)))
        right_w += display_width(progress_label)

        title_fg = theme.addition if all_done else (theme.text if has_active else theme.subtle)
        title_budget = max(1, inner_w - (right_w + 2 if inner_w >= right_w + 6 else 0))
        canvas.draw_text(
            inner_x,
            top,
            truncate(self.title, title_budget),
            Style(foreground=title_fg, background=card_bg, bold=True),
            max_width=title_budget,
        )
        if inner_w >= right_w + 6:
            canvas.draw_spans(card_x + card_w - 1 - right_w, top, tuple(right_spans), max_width=right_w)

        # Task rows inside the inset card.
        active_bg = blend(card_bg, theme.accent, 0.14)
        for offset, (state, text) in enumerate(self.tasks):
            row = top + 1 + offset
            if row >= self.rect.y + height:
                return
            marker = MARKERS.get(state, PENDING)
            is_active = state == "in_progress"
            row_bg = active_bg if is_active else card_bg
            canvas.fill(card_x, row, card_w, 1, Style(background=row_bg))

            if state == "completed":
                marker_style = Style(foreground=theme.addition, background=row_bg)
                text_style = Style(foreground=theme.muted, background=row_bg, strike=True)
            elif is_active:
                marker_style = Style(foreground=theme.accent_bright, background=row_bg, bold=True)
                text_style = Style(foreground=theme.text, background=row_bg, bold=True)
            else:
                marker_style = Style(foreground=theme.muted, background=row_bg)
                text_style = Style(foreground=theme.subtle, background=row_bg)

            marker_w = display_width(marker) + 1
            text_room = max(1, inner_w - marker_w)
            canvas.draw_spans(
                inner_x,
                row,
                (
                    Span(f"{marker} ", marker_style),
                    Span(truncate(text, text_room), text_style),
                ),
                max_width=inner_w,
            )
