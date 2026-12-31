"""The transient /btw answer, separate from the conversation and its scroll position."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal

from zettcode.plugin_api.presenters import CONTENT_INDENT
from zettcode.presenters.text import elapsed_text
from zettcode.tui import Canvas, EdgeInsets, MarkdownView, Rect, Span, Style, Widget
from zettcode.tui.render import display_width, truncate_spans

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

    @staticmethod
    def _body_pad(width: int) -> int:
        """Return horizontal inset shared by height measurement, layout, and rendering."""
        return min(CONTENT_INDENT, max(0, (width - 1) // 2))

    def preferred_height(self, width: int) -> int:
        """Collapse when empty, and never grow beyond the viewport budget."""
        if self.answer is None or width <= 0:
            return 0
        pad = self._body_pad(width)
        body_rows = min(MAX_ANSWER_ROWS, self.body.markdown.line_count(max(1, width - pad * 2)))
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
        pad = self._body_pad(rect.width)
        self.body.layout(Rect(rect.x + pad, rect.y + header, max(0, rect.width - pad * 2), body_height))

    def render(self, canvas: Canvas) -> None:
        answer, rect, theme = self.answer, self.rect.inset(PANEL_INSET), self.theme
        if answer is None or rect.empty:
            return
        bg = theme.surface_side
        canvas.fill(rect.x, rect.y, rect.width, rect.height, Style(background=bg), " ")
        # Paint the scrollable body first so its follow-tail offset is resolved for the header badge.
        self.body.render(canvas)
        pad = self._body_pad(rect.width)
        x = rect.x + pad
        width = max(0, rect.width - pad * 2)
        hint_text = CLOSE_HINT if width >= display_width(CLOSE_HINT) + 14 else ("Esc" if width >= 12 else "")
        hint_width = display_width(hint_text)
        title_width = width
        if hint_text and width >= hint_width + 6:
            title_width -= hint_width + 2
            if hint_text == CLOSE_HINT:
                hint_spans: tuple[Span, ...] = (
                    Span("Esc", Style(foreground=theme.accent_bright, background=bg, bold=True)),
                    Span(" to close", Style(foreground=theme.subtle, background=bg)),
                )
            else:
                hint_spans = (Span(hint_text, Style(foreground=theme.accent_bright, background=bg, bold=True)),)
            canvas.draw_spans(x + width - hint_width, rect.y, hint_spans, max_width=hint_width)
        title_spans = truncate_spans(
            (
                Span("btw \u203a ", Style(foreground=theme.accent_bright, background=bg, bold=True)),
                Span(one_line(answer.question), Style(foreground=theme.text, background=bg, bold=True)),
            ),
            title_width,
        )
        canvas.draw_spans(x, rect.y, title_spans, max_width=title_width)
        if rect.height >= HEADER_ROWS:
            elapsed = (answer.ended if answer.ended is not None else monotonic()) - answer.started
            activity = ", ".join(answer.tools.values()) if answer.tools and answer.ended is None else answer.activity
            state_glyph, state_fg = {
                "running": ("\u25cf", theme.accent_bright),
                "answered": ("\u2713", theme.addition),
                "stopped": ("\u2013", theme.warning),
                "failed": ("\u00d7", theme.error),
            }[answer.state]
            meta_tail = f" \u00b7 {elapsed_text(elapsed)}" + (f" \u00b7 {one_line(activity)}" if activity else "")
            body_w = max(1, self.body.rect.width or width)
            body_h = self.body.rect.height
            total_lines = self.body.markdown.line_count(body_w) if answer.body else 0
            sub_width = width
            if total_lines > body_h > 0:
                top_line = min(max(0, self.body.top), max(0, total_lines - body_h)) + 1
                end_line = min(total_lines, top_line + body_h - 1)
                badge = f"{top_line}\u2013{end_line}/{total_lines} · scroll"
                if display_width(badge) + 12 > width:
                    badge = f"{top_line}\u2013{end_line}/{total_lines}"
                badge_w = display_width(badge)
                if width >= badge_w + 10:
                    sub_width = width - badge_w - 2
                    canvas.draw_text(
                        x + width - badge_w,
                        rect.y + 1,
                        badge,
                        Style(foreground=theme.subtle, background=bg),
                        max_width=badge_w,
                    )
            state_spans = truncate_spans(
                (
                    Span(f"{state_glyph} {answer.state}", Style(foreground=state_fg, background=bg)),
                    Span(meta_tail, Style(foreground=theme.subtle, background=bg)),
                ),
                sub_width,
            )
            canvas.draw_spans(x, rect.y + 1, state_spans, max_width=sub_width)
