"""The transient /btw answer, separate from the conversation and its scroll position."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal

from zettcode.presenters.text import elapsed_text
from zettcode.tui import Canvas, EdgeInsets, MarkdownView, Rect, Style, Widget
from zettcode.tui.render import display_width, truncate

from .follow_up import one_line

MAX_ANSWER_ROWS = 8
HEADER_ROWS = 2
VERTICAL_GAP = 1
BOTTOM_PADDING = 1
PANEL_INSET = EdgeInsets.symmetric(vertical=VERTICAL_GAP)
CLOSE_HINT = "Esc to close"


@dataclass(slots=True)
class SideAnswer:
    """One question's lifecycle and current activity."""

    question: str
    started: float = field(default_factory=monotonic)
    ended: float | None = None
    state: Literal["running", "answered", "stopped", "failed"] = "running"
    activity: str = "Waiting for model"
    tools: dict[str, str] = field(default_factory=dict)
    body: str = ""


class SideAnswerPanel(Widget):
    """Keep the question and the state fixed above a bounded Markdown viewport."""

    def __init__(self) -> None:
        super().__init__()
        self.answer: SideAnswer | None = None
        self.body = MarkdownView(focusable=False)
        self.body.selectable = False
        self._timer: asyncio.TimerHandle | None = None

    @property
    def children(self) -> tuple[Widget, ...]:
        return (self.body,)

    @property
    def minimum_visible_height(self) -> int:
        """Leave room for the title and both outer gaps, or hide the panel entirely."""
        return 2 * VERTICAL_GAP + 1

    def preferred_height(self, width: int) -> int:
        """Collapse when empty, and never grow beyond the viewport budget."""
        if self.answer is None or width <= 0:
            return 0
        body_rows = min(MAX_ANSWER_ROWS, self.body.markdown.line_count(max(1, width - 2)))
        return 2 * VERTICAL_GAP + HEADER_ROWS + body_rows + BOTTOM_PADDING

    def set_answer(self, answer: SideAnswer | None) -> None:
        """Replace the single slot and show ``answer``'s accumulated body."""
        self.answer = answer
        self.body.set_text("" if answer is None else answer.body)
        self.body.scroll_end()
        self.refresh()

    def refresh(self) -> None:
        """Reflow streamed text and keep the elapsed label ticking only while running."""
        if self.app is not None:
            self.app.request_layout()
        self._sync_timer()

    def _sync_timer(self) -> None:
        if self.app is None or self.answer is None or self.answer.ended is not None:
            self._stop_timer()
        elif self._timer is None:
            self._timer = asyncio.get_running_loop().call_later(0.2, self._tick)

    def _tick(self) -> None:
        self._timer = None
        if self.app is not None:
            self.app.invalidate()
        self._sync_timer()

    def on_mount(self) -> None:
        self._sync_timer()

    def on_unmount(self) -> None:
        self._stop_timer()

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def layout(self, rect: Rect) -> None:
        super().layout(rect)
        rect = rect.inset(PANEL_INSET)
        header = min(rect.height, HEADER_ROWS)
        body_height = max(0, rect.height - header - BOTTOM_PADDING)
        self.body.layout(Rect(rect.x + 1, rect.y + header, max(0, rect.width - 2), body_height))

    def render(self, canvas: Canvas) -> None:
        answer, rect, theme = self.answer, self.rect.inset(PANEL_INSET), self.theme
        if answer is None or rect.empty:
            return
        canvas.fill(rect.x, rect.y, rect.width, rect.height, Style(background=theme.surface), " ")
        width = max(0, rect.width - 2)
        hint_width = display_width(CLOSE_HINT)
        title_width = width
        if width >= hint_width + 8:
            title_width -= hint_width + 2
            canvas.draw_text(
                rect.x + 1 + width - hint_width,
                rect.y,
                CLOSE_HINT,
                Style(foreground=theme.muted),
                max_width=hint_width,
            )
        canvas.draw_text(
            rect.x + 1,
            rect.y,
            truncate(f"btw › {one_line(answer.question)}", title_width),
            Style(foreground=theme.accent, bold=True),
            max_width=title_width,
        )
        if rect.height >= HEADER_ROWS:
            elapsed = (answer.ended if answer.ended is not None else monotonic()) - answer.started
            state = f"{answer.state} · {elapsed_text(elapsed)}"
            activity = ", ".join(answer.tools.values()) if answer.tools and answer.ended is None else answer.activity
            label = f"{state} · {one_line(activity)}" if activity else state
            canvas.draw_text(
                rect.x + 1,
                rect.y + 1,
                truncate(label, width),
                Style(foreground=theme.error if answer.state == "failed" else theme.muted),
                max_width=width,
            )
        self.body.render(canvas)
