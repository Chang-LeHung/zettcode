"""Single-line text editors built on :class:`~zettcode.tui.widgets.textarea.TextArea`."""

from __future__ import annotations

from ..core.geometry import Point
from ..render import Canvas, Span, Style, display_width, truncate
from .textarea import TextArea

#: What stands in for each character of a secret, so the reader sees that something was typed.
MASK = "\u2022"


class LineArea(TextArea):
    """A :class:`TextArea` that holds one line: no newline can be typed or pasted into it.

    A key is not a paragraph. A paste that carries the newline it was copied with (a token selected by triple click
    takes it along) would otherwise leave a second row in a field that has room for one, and the value saved with a
    line break inside it. Single-line editors scroll horizontally around the cursor rather than wrapping vertically
    onto a hidden second row, so the typed value always remains visible even in narrow bare-mode fields.
    """

    NEWLINE_KEYS: tuple[str, ...] = ()

    def paste(self, text: str) -> None:
        """Insert pasted text with its line breaks removed."""
        self._insert(text.replace("\r", "").replace("\n", ""))

    def _cell_width(self, text: str) -> int:
        """Return the columns ``text`` occupies when this editor paints it."""
        return display_width(text)

    def render(self, canvas: Canvas) -> None:
        """Paint one horizontally scrolled line keeping the cursor and surrounding text visible."""
        if self.rect.empty:
            return
        theme = self.theme
        width = max(1, self.rect.width)
        top = 1 if self.surface and self.rect.height >= 3 else 0
        background = theme.surface_alt if self.surface else None
        if self.surface:
            canvas.fill(self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(background=background))
        body_style = Style(foreground=theme.text, background=background)
        y = self.rect.y + top
        prompt_width = self.prompt_width
        if self.prompt:
            canvas.draw_text(
                self.rect.x,
                y,
                self.prompt,
                Style(foreground=theme.accent_bright, background=background, bold=True),
                max_width=width,
            )
        field_x = self.rect.x + prompt_width
        room = width - prompt_width
        if room <= 0:
            self._cursor_screen = Point(self.rect.x + min(width - 1, prompt_width), y)
            return
        if not self.text:
            if self.placeholder:
                canvas.draw_text(
                    field_x,
                    y,
                    truncate(self.placeholder, room),
                    Style(foreground=theme.muted, background=background),
                    max_width=room,
                )
            self._cursor_screen = Point(field_x, y)
            return

        # Compute a horizontal window in character indices that keeps the cursor on screen.
        pos = max(0, min(self.position, len(self.text)))
        # Keep a cell for the cursor whenever the editor is focused, including mid-line
        # insertion points, so it is drawn on the character it precedes.
        cursor_room = max(1, room - 1) if self.focused else room
        start = 0
        before_w = self._cell_width(self.text[:pos])
        if before_w > cursor_room:
            # Walk left from pos until the slice fits cursor_room.
            used = 0
            start = pos
            while start > 0:
                step = self._cell_width(self.text[start - 1])
                if used + step > cursor_room:
                    break
                used += step
                start -= 1
        # Collect as many characters from start as fit in room.
        end = start
        used = 0
        while end < len(self.text):
            step = self._cell_width(self.text[end])
            if used + step > room:
                break
            used += step
            end += 1
        visible = self.text[start:end]
        if not self.expand_tabs:
            visible = visible.replace("\t", "\u21e5")
        canvas.draw_spans(field_x, y, self.spans_for(visible, start, body_style), max_width=room)
        cursor_col = min(max(0, room - 1), self._cell_width(self.text[start:pos]))
        self._cursor_screen = Point(field_x + cursor_col, y)


class SecretLine(LineArea):
    """A :class:`LineArea` that paints a bullet for every character instead of the character.

    Only the painting is changed; the text, the cursor and the editing keys are the editor's own, so a paste,
    Backspace and Ctrl-U work as they do anywhere, and what is saved is what was typed.
    """

    def spans_for(self, line: str, start: int, body: Style) -> tuple[Span, ...]:
        """Paint the row as bullets."""
        return (Span(MASK * len(line), body),)

    def _cell_width(self, text: str) -> int:
        """Return the columns ``text`` occupies as masked bullets, one per character."""
        return display_width(MASK) * len(text)


__all__ = ["MASK", "LineArea", "SecretLine"]
