"""ZettCode's terminal frame, including chrome above full-page panels."""

from __future__ import annotations

from collections.abc import Callable

from zettcode.tui import Canvas, TextLine, TuiApp


class TerminalApp(TuiApp):
    """Keep the shell's pending hint visible without changing panel input or layout."""

    inbox_badge: Callable[[], TextLine] | None = None

    def render(self) -> Canvas:
        canvas = super().render()
        if self.inbox_badge is None or len(self.screens) == 1:
            return canvas
        badge = self.inbox_badge()
        if not badge.spans:
            return canvas
        row = canvas.cells[0]
        # Bottom panels leave the conversation header visible. Full pages usually leave
        # room to the right of their title; do not cover a title or any panel controls.
        if any(cell.character == badge.spans[0].text and cell.style.foreground == self.theme.error for cell in row):
            return canvas
        start = max(0, canvas.width - badge.width - 2)
        if all(cell.character == " " for cell in row[max(0, start - 1) :]):
            canvas.draw_spans(start, 0, badge.spans, max_width=canvas.width - start)
        return canvas
