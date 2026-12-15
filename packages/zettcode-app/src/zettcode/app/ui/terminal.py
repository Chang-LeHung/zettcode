"""ZettCode's terminal frame, including chrome above full-page panels."""

from __future__ import annotations

from collections.abc import Callable

from zettcode.tui import Canvas, Style, TextLine, TuiApp


class TerminalApp(TuiApp):
    """Keep the shell's pending hint visible without changing panel input or layout."""

    inbox_badge: Callable[[], TextLine] | None = None
    copy_flash: Callable[[], TextLine] | None = None

    def render(self) -> Canvas:
        canvas = super().render()
        if len(self.screens) == 1 or not canvas.height:
            return canvas
        self._paint_inbox_badge(canvas)
        if self.copy_flash is not None and (line := self.copy_flash()).spans:
            # Use the panel's footer row instead of floating a box over the transcript.
            width = min(line.width, canvas.width)
            y = canvas.height - 1
            background = canvas.cell_at(0, y).style.background if canvas.width else None
            canvas.fill(0, y, canvas.width, 1, Style(background=background))
            canvas.draw_spans((canvas.width - width) // 2, y, line.spans, max_width=width)
        return canvas

    def _paint_inbox_badge(self, canvas: Canvas) -> None:
        if self.inbox_badge is None:
            return
        badge = self.inbox_badge()
        if not badge.spans:
            return
        row = canvas.row_cells(0)
        # Bottom panels leave the conversation header visible. Full pages usually leave
        # room to the right of their title; do not cover a title or any panel controls.
        if any(cell.character == badge.spans[0].text and cell.style.foreground == self.theme.error for cell in row):
            return
        start = max(0, canvas.width - badge.width - 2)
        if all(cell.character == " " for cell in row[max(0, start - 1) :]):
            canvas.draw_spans(start, 0, badge.spans, max_width=canvas.width - start)
