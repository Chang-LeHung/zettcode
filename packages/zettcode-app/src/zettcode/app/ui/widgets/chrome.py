"""Shared full-screen page chrome for terminal command views."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from zettcode.presenters.text import terminal_safe
from zettcode.tui import SEPARATOR, Canvas, Rect, Span, Style, TextLine, Theme
from zettcode.tui.render import blend, contrast, display_width, wrap_columns, wrap_words

from .document_page import DocumentPage

#: Horizontal rule glyph used under headers and above footers.
RULE_GLYPH = "\u2500"

#: Placeholder for unavailable cell values.
EMPTY_VALUE = "\u2014"

#: Minimum cache-hit colour blend so even low measured rates read distinctly from dashes.
_CACHE_FLOOR = 0.4

#: Key-value hint pair shown in a page footer, e.g. ``("i", "details")``.
KeyHint = tuple[str, str]

#: One grouped section in :class:`DetailPage`: ``(heading, ((label, value), ...))``.
DetailSection = tuple[str, Sequence[tuple[str, str]]]


@dataclass(frozen=True, slots=True)
class TabItem:
    """One tab in a full-screen page header."""

    label: str
    count: int | None = None


def accent_ink(theme: Theme, background: str | None = None) -> str:
    """Return a high-contrast foreground colour for text painted over ``background``."""
    fill = background or theme.accent
    ink = theme.surface_alt
    if contrast(ink, fill) < 4.5:
        return max(("#ffffff", "#000000"), key=lambda colour: contrast(colour, fill))
    return ink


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


def tail_text(text: str, width: int) -> str:
    """Keep the trailing ``width`` cells of ``text``, prefixing an ellipsis when the head is clipped."""
    if width <= 0:
        return ""
    if display_width(text) <= width:
        return text
    if width == 1:
        return "\u2026"
    kept: list[str] = []
    used = 1
    for ch in reversed(text):
        step = display_width(ch)
        if used + step > width:
            break
        kept.append(ch)
        used += step
    return "\u2026" + "".join(reversed(kept))


def draw_rule(canvas: Canvas, theme: Theme, x: int, y: int, width: int, *, background: str | None = None) -> None:
    """Paint a subtle horizontal separator across ``width`` columns."""
    if width <= 0:
        return
    fill = background if background is not None else theme.surface_alt
    canvas.draw_text(x, y, RULE_GLYPH * width, Style(foreground=theme.border, background=fill), max_width=width)


def _tab_spans(
    tab: TabItem,
    *,
    is_active: bool,
    show_count: bool,
    active_style: Style,
    inactive_style: Style,
    count_style: Style,
) -> tuple[Span, ...]:
    suffix = f" {tab.count}" if show_count and tab.count is not None else ""
    if is_active:
        return (Span(f" {tab.label}{suffix} ", active_style),)
    if suffix:
        return (Span(tab.label, inactive_style), Span(suffix, count_style))
    return (Span(tab.label, inactive_style),)


def _spans_width(spans: Sequence[Span]) -> int:
    return sum(display_width(span.text) for span in spans)


def draw_tab_bar(
    canvas: Canvas,
    theme: Theme,
    x: int,
    y: int,
    room: int,
    *,
    title: str,
    tabs: Sequence[TabItem],
    active: int,
    short_title: str = "",
    right_spans: Sequence[Span] = (),
    background: str | None = None,
) -> bool:
    """Draw a responsive title + tab strip + optional right-aligned status spans.

    Returns whether the full tab strip was shown (``False`` when narrow mode collapsed to the active tab only).
    """
    if room <= 0 or not tabs:
        return False
    active = max(0, min(active, len(tabs) - 1))
    fill = background if background is not None else theme.surface_alt
    title_style = Style(foreground=theme.text, background=fill, bold=True)
    active_style = Style(foreground=accent_ink(theme, theme.accent), background=theme.accent, bold=True)
    inactive_style = Style(foreground=theme.subtle, background=fill)
    count_style = Style(foreground=theme.muted, background=fill)
    spacer_style = Style(background=fill)

    def build(show_counts: bool, gap: int) -> tuple[Span, ...]:
        out: list[Span] = []
        for idx, tab in enumerate(tabs):
            if idx:
                out.append(Span(" " * gap, spacer_style))
            out.extend(
                _tab_spans(
                    tab,
                    is_active=idx == active,
                    show_count=show_counts,
                    active_style=active_style,
                    inactive_style=inactive_style,
                    count_style=count_style,
                )
            )
        return tuple(out)

    # Pick the richest tab layout that fits (prefer keeping the page title before dropping it for counts).
    chosen_tabs: tuple[Span, ...] | None = None
    chosen_title = ""
    title_gap = 0
    title_candidates = tuple(dict.fromkeys(t for t in (title, short_title, "") if t is not None))
    for candidate_title in title_candidates:
        for show_counts in (True, False):
            for gap in (2, 1):
                strip = build(show_counts, gap)
                strip_width = _spans_width(strip)
                t_gap = (2 if gap == 1 else 3) if candidate_title else 0
                if display_width(candidate_title) + t_gap + strip_width <= room:
                    chosen_tabs = strip
                    chosen_title = candidate_title
                    title_gap = t_gap
                    break
            if chosen_tabs is not None:
                break
        if chosen_tabs is not None:
            break

    compact = chosen_tabs is None
    if chosen_tabs is None:
        chosen_tabs = _tab_spans(
            tabs[active],
            is_active=True,
            show_count=False,
            active_style=active_style,
            inactive_style=inactive_style,
            count_style=count_style,
        )
        chosen_title = ""
        title_gap = 0

    cursor = x
    if chosen_title:
        cursor += canvas.draw_text(cursor, y, chosen_title, title_style, max_width=room)
        cursor += title_gap
    cursor += canvas.draw_spans(cursor, y, chosen_tabs, max_width=max(0, x + room - cursor))

    if right_spans and not compact:
        right_width = _spans_width(right_spans)
        if cursor + 2 + right_width <= x + room:
            canvas.draw_spans(x + room - right_width, y, tuple(right_spans), max_width=right_width)
    return not compact


def draw_key_footer(
    canvas: Canvas,
    theme: Theme,
    x: int,
    y: int,
    room: int,
    candidates: Sequence[Sequence[KeyHint]],
    *,
    background: str | None = None,
) -> None:
    """Paint the first key-hint candidate list that fits cleanly in ``room`` columns."""
    if room <= 0 or not candidates:
        return
    fill = background if background is not None else theme.surface_alt
    key_style = Style(foreground=theme.accent_bright, background=fill, bold=True)
    label_style = Style(foreground=theme.subtle, background=fill)
    sep_style = Style(foreground=theme.muted, background=fill)

    chosen = candidates[-1]
    for group in candidates:
        rendered = f" {SEPARATOR} ".join(f"{k} {label}" if label else k for k, label in group if k or label)
        if display_width(rendered) <= room:
            chosen = group
            break

    spans: list[Span] = []
    for key, label in chosen:
        if not key and not label:
            continue
        if spans:
            spans.append(Span(f" {SEPARATOR} ", sep_style))
        if key:
            spans.append(Span(key, key_style))
        if label:
            spans.append(Span(f" {label}" if key else label, label_style))
    canvas.draw_spans(x, y, tuple(spans), max_width=room)


class DetailPage(DocumentPage):
    """Grouped key-value detail viewer shared by ``/hub`` and ``/tree``."""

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
        stacked = width < label_width + 16
        lines: list[TextLine] = []
        for heading, pairs in self._sections:
            if lines:
                lines.append(TextLine(()))
            lines.extend(TextLine((Span(row, heading_style),)) for row in wrap_columns(heading, width))
            rule_width = min(width, max(display_width(heading) + 4, 24))
            lines.append(TextLine((Span(RULE_GLYPH * rule_width, rule_style),)))
            for label, raw_value in pairs:
                value = terminal_safe(raw_value) or EMPTY_VALUE
                if stacked:
                    lines.extend(TextLine((Span(row, label_style),)) for row in wrap_columns(label, width))
                room = max(1, width if stacked else width - label_width)
                wrapped = [row for part in value.split("\n") for row in wrap_columns(part, room)]
                for idx, row in enumerate(wrapped):
                    label_cell = label if idx == 0 else ""
                    padded_label = label_cell + " " * max(0, label_width - display_width(label_cell))
                    prefix = () if stacked else (Span(padded_label, label_style),)
                    lines.append(TextLine((*prefix, Span(row, value_style))))
        if self._note:
            lines.append(TextLine(()))
            lines.extend(TextLine((Span(row, label_style),)) for row in wrap_words(self._note, width))
        return lines
