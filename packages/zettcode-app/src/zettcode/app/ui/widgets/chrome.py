"""Shared full-screen page chrome for terminal command views."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from zettcode.presenters.text import terminal_safe
from zettcode.tui import Rect, Span, Style, TextLine, Theme
from zettcode.tui.render import blend, display_width, wrap_columns, wrap_words
from zettcode.tui.widgets.chrome import (
    EMPTY_VALUE,
    RULE_GLYPH,
    KeyHint,
    TabHitbox,
    TabItem,
    accent_ink,
    draw_key_footer,
    draw_rule,
    draw_tab_bar,
    tail_text,
)

from .document_page import DocumentPage

#: Minimum cache-hit colour blend so even low measured rates read distinctly from dashes.
_CACHE_FLOOR = 0.4

#: One grouped section in :class:`DetailPage`: ``(heading, ((label, value), ...))``.
DetailSection = tuple[str, Sequence[tuple[str, str]]]

__all__ = [
    "EMPTY_VALUE",
    "RULE_GLYPH",
    "DetailPage",
    "DetailSection",
    "KeyHint",
    "TabHitbox",
    "TabItem",
    "accent_ink",
    "cache_colour",
    "context_colour",
    "draw_key_footer",
    "draw_rule",
    "draw_tab_bar",
    "state_colour",
    "state_glyph",
    "tail_text",
]


def state_glyph(state: str) -> str:
    """Return a shape-distinct status glyph that stays legible even without colour."""
    if state == "working":
        return "\u25cf"  # ●
    if state in ("idle", "live"):
        return "\u25cb"  # ○
    if state == "external":
        return "\u25c7"  # ◇
    if state in ("offline", "dead"):
        return "\u25cc"  # ◌
    if state in ("unknown", "unseen"):
        return "?"
    return "\u25d0"  # ◐ starting / stopping / transitional


def state_colour(theme: Theme, state: str) -> str:
    """Return the semantic foreground colour for a session or daemon state."""
    if state == "working":
        return theme.accent_bright
    if state in ("idle", "live"):
        return theme.accent
    if state in ("external", "starting", "stopping", "unknown", "unseen"):
        return theme.warning
    return theme.muted


def context_colour(theme: Theme, percent: float | None) -> str:
    """Return a calm-to-hot semantic colour for a context-window fill percentage (0..100)."""
    if percent is None:
        return theme.muted
    if percent >= 80.0:
        return theme.error
    if percent >= 60.0:
        return theme.warning
    return theme.text


def cache_colour(theme: Theme, rate: float | None) -> str:
    """Return a softly scaled accent colour for a cache hit ratio (0..1)."""
    if rate is None:
        return theme.muted
    clamped = min(1.0, max(0.0, rate))
    return blend(theme.subtle, theme.accent, _CACHE_FLOOR + (1.0 - _CACHE_FLOOR) * clamped)


class DetailPage(DocumentPage):
    """Grouped key-value detail viewer shared by ``/hub``, ``/tree``, and ``/inbox``."""

    def __init__(
        self,
        sections: Sequence[DetailSection],
        *,
        title: str,
        note: str = "",
        on_cancel: Callable[[], None] | None = None,
    ) -> None:
        super().__init__("", title=title, plain=True, on_cancel=on_cancel)
        self._heading = title
        self._sections = tuple(
            (heading, tuple((label, value) for label, value in pairs)) for heading, pairs in sections if pairs
        )
        self._note = note

    def layout(self, rect: Rect) -> None:
        super().layout(rect)
        self.title = self._heading if rect.height >= 6 else ""

    def _lines(self, width: int) -> Sequence[TextLine]:
        theme = self.theme
        heading_style = Style(foreground=theme.accent_bright, bold=True)
        rule_style = Style(foreground=theme.border)
        label_style = Style(foreground=theme.muted)
        value_style = Style(foreground=theme.text)

        all_labels = [label for _, pairs in self._sections for label, _ in pairs]
        label_width = (max((display_width(label) for label in all_labels), default=0) + 2) if all_labels else 0
        stacked = width < label_width + 16 or (label_width > 16 and label_width > (width * 2) // 5)
        lines: list[TextLine] = []
        for heading, pairs in self._sections:
            if lines:
                lines.append(TextLine(()))
            lines.extend(TextLine((Span(row, heading_style),)) for row in wrap_words(heading, width))
            lines.append(TextLine((Span(RULE_GLYPH * max(1, width), rule_style),)))
            for label, raw_value in pairs:
                value = terminal_safe(raw_value) or EMPTY_VALUE
                if stacked:
                    lines.extend(TextLine((Span(row, label_style),)) for row in wrap_words(label, width))
                room = max(1, width if stacked else width - label_width)
                wrap_fn = wrap_words if room >= 24 else wrap_columns
                wrapped = [row for part in value.split("\n") for row in wrap_fn(part, room)]
                for idx, row in enumerate(wrapped):
                    label_cell = label if idx == 0 else ""
                    padded_label = label_cell + " " * max(0, label_width - display_width(label_cell))
                    prefix = () if stacked else (Span(padded_label, label_style),)
                    lines.append(TextLine((*prefix, Span(row, value_style))))
        if self._note:
            lines.append(TextLine(()))
            lines.extend(TextLine((Span(row, label_style),)) for row in wrap_words(self._note, width))
        return lines
