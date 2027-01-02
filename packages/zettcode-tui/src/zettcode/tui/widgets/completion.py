"""Completion candidates shown next to an editor."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ..core.events import MouseAction, MouseEvent
from ..core.geometry import Constraints, Size
from ..core.host import Host
from ..core.widget import Widget
from ..render import Canvas, Style, blend, truncate
from ..render.text import display_width


@dataclass(frozen=True, slots=True)
class CompletionItem:
    """One candidate: the text to insert plus how to present it.

    Attributes:
        value: Text inserted into the editor when the candidate is chosen.
        label: Row text; falls back to ``value`` when empty.
        description: Muted text shown after the label when space allows.
        type: Optional command owner displayed in a right-aligned column.
        final: Choosing the candidate completes the draft, so Enter inserts it and sends the draft
            instead of only inserting it (the word after a command that is all the command needs).
        current: The candidate stands for what is in force now: it is drawn with a mark, and the menu
            opens with it highlighted.
    """

    value: str
    label: str = ""
    description: str = ""
    type: str = ""
    final: bool = False
    current: bool = False

    @property
    def display(self) -> str:
        """Return the text to show, preferring the label over the inserted value."""
        return self.label or self.value


class Completer(ABC):
    """Return candidates for the token under the cursor.

    Subclass this and implement ``__call__``; the editor stores one and calls it
    with the draft and the cursor position on every keystroke.
    """

    @abstractmethod
    def __call__(self, text: str, position: int) -> Sequence[CompletionItem]:
        """Return the candidates for the token ending at ``position``."""


class CompletionPopup(Widget):
    """A borderless, scrolling list of completion candidates.

    Each row is a command column followed by a muted description, and the
    selected row is painted as a full-width band so the choice reads at a
    glance. The popup never takes focus: the editor keeps the cursor and drives
    the selection, so Tab and Enter still belong to the text being typed.

    Shape::

        /clear  clear the transcript      <- selected: band across the whole row
        /quit   exit                      <- command column, muted description
        /theme  switch palette
                 ^
                 descriptions start here, at 1 + longest command + 2

    The command column is as wide as the longest candidate, so the descriptions
    never shift as the selection moves; the band is a ``fill`` of the row, not
    just a styled label.
    """

    def __init__(
        self,
        items: Sequence[CompletionItem] = (),
        *,
        selected: int = 0,
        max_height: int = 8,
        on_select: Callable[[CompletionItem], None] | None = None,
    ) -> None:
        """Build the popup with an optional initial selection.

        Args:
            items: Candidates to show; the popup hides itself while empty.
            selected: Index highlighted first, clamped into range.
            max_height: Most candidate rows to show; the popup is exactly that
                tall, with no frame around it.
            on_select: Optional callback fired when a candidate row is clicked.
        """
        super().__init__()
        self.max_height = max(1, max_height)
        self.on_select = on_select
        self.items: tuple[CompletionItem, ...] = ()
        self.selected = 0
        self.top = 0
        self.footer: str = ""
        self.set_items(items, selected=selected)

    def handle(self, event, host: Host) -> bool:
        """Allow mouse click to accept a completion candidate and wheel to scroll."""
        if not self.items or not isinstance(event, MouseEvent) or not self.rect.contains(event.x, event.y):
            return False
        if event.action is MouseAction.SCROLL_UP:
            self.move(-1)
            host.invalidate()
            return True
        if event.action is MouseAction.SCROLL_DOWN:
            self.move(1)
            host.invalidate()
            return True
        if event.action is MouseAction.DOWN and event.button == 0:
            self._scroll_into_view()
            show_footer = bool(self.footer) and self.rect.height > 1
            list_rows = self.rect.height - (1 if show_footer else 0)
            row = event.y - self.rect.y
            index = self.top + row
            if 0 <= row < list_rows and 0 <= index < len(self.items):
                self.selected = index
                if self.on_select is not None:
                    self.on_select(self.items[index])
                host.invalidate()
                return True
        return False

    def set_items(self, items: Sequence[CompletionItem], *, selected: int | None = None) -> None:
        """Replace the candidates, clamping the selection into range.

        Args:
            items: New candidate list.
            selected: Index to highlight; ``None`` keeps the current index, which
                is what makes cycling through a refreshed list stable.
        """
        self.items = tuple(items)
        if not self.items:
            self.selected = 0
            self.top = 0
            return
        self.selected = min(max(0, self.selected if selected is None else selected), len(self.items) - 1)

    def move(self, amount: int) -> None:
        """Move the highlight, wrapping at both ends."""
        if self.items:
            self.selected = (self.selected + amount) % len(self.items)

    @property
    def current(self) -> CompletionItem | None:
        """Return the highlighted candidate, or None when the list is empty."""
        return self.items[self.selected] if 0 <= self.selected < len(self.items) else None

    @property
    def visible_height(self) -> int:
        """Return how many candidate rows the popup shows at most (plus optional footer hint)."""
        if not self.items:
            return 0
        return min(len(self.items), self.max_height) + (1 if self.footer else 0)

    @property
    def visible(self) -> bool:
        """Return whether the popup has anything to show."""
        return bool(self.items)

    @property
    def name_width(self) -> int:
        """Return the columns reserved for the command column."""
        return max((display_width(item.display) for item in self.items), default=0)

    @staticmethod
    def _right_width(item: CompletionItem) -> int:
        """Return the display width of the right-aligned mark and category for ``item``."""
        mark = 1 if item.current else 0
        cat = display_width(f"[{item.type}]") if item.type else 0
        if mark and cat:
            return mark + 1 + cat
        return mark + cat

    def preferred_size(self) -> Size:
        """Size the popup to its columns, capped at ``max_height`` rows.

        The width is only a hint: a caller that hands the popup a wider slot,
        such as a full-width row above a composer, gets the whole span painted.
        """
        if not self.items:
            return Size(0, 0)
        widest_desc = max((display_width(item.description) for item in self.items), default=0)
        widest_right = max((self._right_width(item) for item in self.items), default=0)
        if widest_desc:
            natural = 1 + self.name_width + 2 + widest_desc + (2 + widest_right if widest_right else 1)
        elif widest_right:
            natural = 1 + self.name_width + 2 + widest_right + 1
        else:
            natural = 1 + self.name_width + 2 + 1
        if self.footer:
            natural = max(natural, 1 + display_width(self.footer) + 1)
        return Size(natural, self.visible_height)

    def measure(self, constraints: Constraints) -> Size:
        """Clamp the preferred size into the offered constraints."""
        return constraints.constrain(self.preferred_size())

    def _scroll_into_view(self) -> None:
        """Keep the highlighted candidate inside the visible window."""
        footer_rows = 1 if self.footer and self.rect.height > 1 else 0
        rows = min(max(1, self.rect.height - footer_rows), len(self.items))
        self.top = min(self.top, max(0, len(self.items) - rows))
        if self.selected < self.top:
            self.top = self.selected
        elif self.selected >= self.top + rows:
            self.top = self.selected - rows + 1

    def _description_column(self, width: int) -> int:
        """Return the column where descriptions begin, balancing long names against descriptions."""
        natural = 1 + self.name_width + 2
        widest_desc = max((display_width(item.description) for item in self.items if item.description), default=0)
        widest_right = max((self._right_width(item) + 2 for item in self.items if self._right_width(item)), default=0)
        if not widest_desc:
            return width
        if natural + widest_desc + widest_right <= width:
            return natural
        usable = width - widest_right - 3
        if width >= 28 and usable >= 16 and self.name_width > 0:
            min_desc = min(widest_desc, max(10, usable // 3))
            min_name = min(self.name_width, max(10, usable // 3))
            if self.name_width + min_desc <= usable:
                name_col = self.name_width
            else:
                share = round(usable * self.name_width / (self.name_width + max(1, widest_desc)))
                name_col = min(self.name_width, max(min_name, min(share, usable - min_desc)))
            return 1 + name_col + 2
        return natural

    def render(self, canvas: Canvas) -> None:
        """Draw the visible candidates on a raised surface, banding the selected row full width."""
        if not self.items or self.rect.empty:
            return
        theme = self.theme
        width = self.rect.width
        show_footer = bool(self.footer) and self.rect.height > 1
        list_rows = self.rect.height - (1 if show_footer else 0)
        self._scroll_into_view()
        visible = max(0, min(list_rows, len(self.items) - self.top))
        if visible == 0:
            return
        total_rows = visible + (1 if show_footer else 0)
        canvas.fill(self.rect.x, self.rect.y, width, total_rows, Style(background=theme.surface), " ")
        # Every description starts at the same column, so the command column
        # stays aligned no matter which candidate is highlighted.
        description_column = self._description_column(width)
        selected_quiet = blend(theme.subtle, theme.text, 0.5)
        for row in range(visible):
            item = self.items[self.top + row]
            selected = self.top + row == self.selected
            base = (
                Style(foreground=theme.text, background=theme.selection, bold=True)
                if selected
                else Style(foreground=theme.text, background=theme.surface)
            )
            if selected:
                # A band across the whole row, not just behind the text: that is
                # what makes the current choice readable at a glance.
                canvas.fill(self.rect.x, self.rect.y + row, width, 1, base, " ")
            quiet_fg = selected_quiet if selected else theme.muted
            desc_fg = selected_quiet if selected else theme.subtle
            right_parts: list[tuple[str, Style]] = []
            if item.current:
                right_parts.append(
                    (
                        "\u2713",
                        Style(
                            foreground=theme.accent_bright if selected else theme.accent,
                            background=base.background,
                            bold=True,
                        ),
                    )
                )
            if item.type:
                if right_parts:
                    right_parts.append((" ", Style(background=base.background)))
                right_parts.append((f"[{item.type}]", Style(foreground=quiet_fg, background=base.background)))
            right_width = sum(display_width(text) for text, _ in right_parts)
            right_column = width - right_width - 1
            if item.description and description_column < width:
                show_right = bool(right_parts) and right_column > description_column
                room = (right_column - 1 if show_right else width) - description_column
                show_desc = room > 3
                if not show_desc and right_parts and right_column >= 4:
                    show_right = True
                name_limit = (
                    max(0, description_column - 2) if show_desc else (max(0, right_column - 1) if show_right else width)
                )
            else:
                show_desc = False
                room = 0
                show_right = bool(right_parts) and right_column >= 4
                name_limit = max(0, right_column - 1) if show_right else width
            if selected and name_limit >= 1:
                canvas.draw_text(
                    self.rect.x,
                    self.rect.y + row,
                    "\u258e",
                    Style(foreground=theme.accent_bright, background=theme.selection),
                    max_width=1,
                )
                if name_limit > 1:
                    canvas.draw_text(
                        self.rect.x + 1,
                        self.rect.y + row,
                        truncate(item.display, name_limit - 1),
                        base,
                        max_width=name_limit - 1,
                    )
            else:
                canvas.draw_text(
                    self.rect.x,
                    self.rect.y + row,
                    truncate(f" {item.display}", name_limit),
                    base,
                    max_width=name_limit,
                )
            if show_desc:
                canvas.draw_text(
                    self.rect.x + description_column,
                    self.rect.y + row,
                    truncate(item.description, room),
                    Style(foreground=desc_fg, background=base.background),
                    max_width=room,
                )
            if show_right:
                cursor_x = self.rect.x + right_column
                for text, style in right_parts:
                    cursor_x += canvas.draw_text(
                        cursor_x, self.rect.y + row, text, style, max_width=display_width(text)
                    )
        if show_footer:
            footer_style = Style(foreground=theme.muted, background=theme.surface, italic=True)
            footer_limit = width
            if len(self.items) > visible:
                counter = f"{self.selected + 1}/{len(self.items)} "
                counter_w = display_width(counter)
                if width >= counter_w + 10:
                    footer_limit = width - counter_w - 1
                    canvas.draw_text(
                        self.rect.x + width - counter_w,
                        self.rect.y + visible,
                        counter,
                        Style(foreground=theme.muted, background=theme.surface),
                        max_width=counter_w,
                    )
            canvas.draw_text(
                self.rect.x,
                self.rect.y + visible,
                truncate(f" {self.footer}", footer_limit),
                footer_style,
                max_width=footer_limit,
            )
