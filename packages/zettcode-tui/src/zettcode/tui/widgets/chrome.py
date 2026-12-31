"""Shared full-screen page chrome primitives: tab strips, horizontal rules, and key footers."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from ..core.theme import Theme
from ..glyphs import SEPARATOR
from ..render import Canvas, Span, Style, blend, contrast, display_width, relative_luminance, truncate_spans

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from .document_page import DetailPage as DetailPage

#: Horizontal rule glyph used under headers and above footers.
RULE_GLYPH = "\u2500"

#: Placeholder for unavailable cell values.
EMPTY_VALUE = "\u2014"

#: Minimum cache-hit colour blend so even low measured rates read distinctly from dashes.
_CACHE_FLOOR = 0.4

#: Units used by :func:`compact` for counts above a thousand.
_COMPACT_UNITS = "KMBT"

#: Cyclic neon-plasma stops for dark and light surfaces (electric cyan -> aurora violet -> hot magenta -> solar gold).
_PLASMA_DARK = ("#22d3ee", "#a855f7", "#f43f5e", "#f59e0b", "#22d3ee")
_PLASMA_LIGHT = ("#0284c7", "#7c3aed", "#e11d48", "#d97706", "#0284c7")

#: Solar-overdrive stops for high-intensity gauges (molten amber -> solar gold -> hot orange).
_OVERDRIVE_DARK = ("#f59e0b", "#fbbf24", "#fb923c", "#fde047")
_OVERDRIVE_LIGHT = ("#b45309", "#d97706", "#ea580c", "#ca8a04")

#: ANSI escape sequences and non-printable C0/C1 controls stripped from detail values.
_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")

#: Key-value hint pair shown in a page footer, e.g. ``("i", "details")``.
KeyHint = tuple[str, str]

#: One grouped section in :class:`DetailPage`: ``(heading, ((label, value), ...))``.
DetailSection = tuple[str, Sequence[tuple[str, str]]]

#: Inclusive-start, exclusive-end column range and tab index recorded by :func:`draw_tab_bar`.
TabHitbox = tuple[int, int, int]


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


def rule_colour(theme: Theme, *, background: str | None = None) -> str:
    """Return a calm divider colour guaranteed legible against ``background`` (defaults to ``surface_alt``)."""
    fill = background if background is not None else theme.surface_alt
    return theme.hairline if contrast(theme.hairline, fill) >= 1.25 else theme.border


def draw_rule(
    canvas: Canvas,
    theme: Theme,
    x: int,
    y: int,
    width: int,
    *,
    background: str | None = None,
    active_span: tuple[int, int] | None = None,
) -> None:
    """Paint a calm surface-aware hairline separator, with an optional active-tab ``━`` accent segment."""
    if width <= 0:
        return
    fill = background if background is not None else theme.surface_alt
    rule_fg = rule_colour(theme, background=fill)
    canvas.draw_text(x, y, RULE_GLYPH * width, Style(foreground=rule_fg, background=fill), max_width=width)
    if active_span is not None:
        start = max(x, active_span[0])
        end = min(x + width, active_span[1])
        if end > start:
            canvas.draw_text(
                start,
                y,
                "\u2501" * (end - start),
                Style(foreground=theme.accent_bright, background=fill, bold=True),
                max_width=end - start,
            )


def draw_hint_line(
    canvas: Canvas,
    theme: Theme,
    x: int,
    y: int,
    room: int,
    text: str,
    *,
    background: str | None = None,
) -> None:
    """Paint a `` · ``-separated ``key label`` footer string with bold ``accent_bright`` keycaps."""
    if not text or room <= 0:
        return
    fill = background if background is not None else theme.surface_alt
    sep = f" {SEPARATOR} "
    muted = Style(foreground=theme.muted, background=fill)
    key_style = Style(foreground=theme.accent_bright, background=fill, bold=True)
    label_style = Style(foreground=theme.subtle, background=fill)
    spans: list[Span] = []
    for index, chunk in enumerate(text.split(sep)):
        if index:
            spans.append(Span(sep, muted))
        parts = chunk.split(" ")
        arrows = ("\u2191", "\u2193", "\u2190", "\u2192")
        if len(parts) >= 3 and parts[0] in arrows and parts[1] in arrows:
            key = " ".join(parts[:2])
            desc = " ".join(parts[2:])
            spans.append(Span(key, key_style))
            spans.append(Span(" " + desc, label_style))
        elif len(parts) >= 2 and parts[0]:
            spans.append(Span(parts[0], key_style))
            spans.append(Span(" " + " ".join(parts[1:]), label_style))
        else:
            spans.append(Span(chunk, muted))
    canvas.draw_spans(x, y, truncate_spans(tuple(spans), room), max_width=room)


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
    hitboxes: list[TabHitbox] | None = None,
) -> bool:
    """Draw a responsive title + tab strip + optional right-aligned status spans.

    When ``hitboxes`` is provided, it is cleared and populated with ``(start_x, end_x, index)`` ranges for each
    rendered tab so mouse clicks can hit the exact drawn columns.

    Returns whether the full tab strip was shown (``False`` when narrow mode collapsed to the active tab only).
    """
    if hitboxes is not None:
        hitboxes.clear()
    if room <= 0 or not tabs:
        return False
    active = max(0, min(active, len(tabs) - 1))
    fill = background if background is not None else theme.surface_alt
    title_style = Style(foreground=theme.text, background=fill, bold=True)
    active_style = Style(foreground=theme.text, background=theme.selection, bold=True)
    inactive_style = Style(foreground=theme.subtle, background=fill)
    count_style = Style(foreground=theme.muted, background=fill)
    spacer_style = Style(background=fill)

    def build(show_counts: bool, gap: int) -> tuple[tuple[int, tuple[Span, ...]], ...]:
        return tuple(
            (
                idx,
                _tab_spans(
                    tab,
                    is_active=idx == active,
                    show_count=show_counts,
                    active_style=active_style,
                    inactive_style=inactive_style,
                    count_style=count_style,
                ),
            )
            for idx, tab in enumerate(tabs)
        )

    def strip_width(entries: Sequence[tuple[int, tuple[Span, ...]]], gap: int) -> int:
        if not entries:
            return 0
        return sum(_spans_width(spans) for _, spans in entries) + gap * (len(entries) - 1)

    # Pick the richest tab layout that fits (prefer keeping the page title before dropping it for counts).
    chosen_entries: tuple[tuple[int, tuple[Span, ...]], ...] | None = None
    chosen_title = ""
    chosen_gap = 2
    title_gap = 0
    title_candidates = tuple(dict.fromkeys(t for t in (title, short_title, "") if t is not None))
    for candidate_title in title_candidates:
        for show_counts in (True, False):
            for gap in (2, 1):
                entries = build(show_counts, gap)
                t_gap = (2 if gap == 1 else 3) if candidate_title else 0
                if display_width(candidate_title) + t_gap + strip_width(entries, gap) <= room:
                    chosen_entries = entries
                    chosen_title = candidate_title
                    chosen_gap = gap
                    title_gap = t_gap
                    break
            if chosen_entries is not None:
                break
        if chosen_entries is not None:
            break

    compact = chosen_entries is None
    compact_pos_text = ""
    if chosen_entries is None:
        active_with_count = _tab_spans(
            tabs[active],
            is_active=True,
            show_count=True,
            active_style=active_style,
            inactive_style=inactive_style,
            count_style=count_style,
        )
        active_plain = _tab_spans(
            tabs[active],
            is_active=True,
            show_count=False,
            active_style=active_style,
            inactive_style=inactive_style,
            count_style=count_style,
        )
        active_spans = active_with_count if _spans_width(active_with_count) <= room else active_plain
        active_w = _spans_width(active_spans)
        pos_label = f" {active + 1}/{len(tabs)}" if len(tabs) > 1 else ""
        pos_w = display_width(pos_label)
        # Keep the short page title when room allows alongside the active tab pill.
        chosen_title = ""
        title_gap = 0
        for candidate_title in tuple(dict.fromkeys(t for t in (short_title, title) if t)):
            t_w = display_width(candidate_title)
            if t_w + 2 + active_w + pos_w <= room:
                chosen_title = candidate_title
                title_gap = 2
                break
        if display_width(chosen_title) + title_gap + active_w + pos_w <= room:
            compact_pos_text = pos_label
        chosen_entries = ((active, active_spans),)
        chosen_gap = 0

    right_edge = x + room
    cursor = x
    if chosen_title:
        cursor += canvas.draw_text(cursor, y, chosen_title, title_style, max_width=room)
        if title_gap:
            gap_room = max(0, right_edge - cursor)
            if gap_room > 0:
                cursor += canvas.draw_text(cursor, y, " " * title_gap, spacer_style, max_width=gap_room)

    for pos, (idx, spans) in enumerate(chosen_entries):
        if pos and chosen_gap:
            gap_room = max(0, right_edge - cursor)
            if gap_room <= 0:
                break
            cursor += canvas.draw_text(cursor, y, " " * chosen_gap, spacer_style, max_width=gap_room)
        remaining = max(0, right_edge - cursor)
        if remaining <= 0:
            break
        start = cursor
        used = canvas.draw_spans(cursor, y, spans, max_width=remaining)
        cursor += used
        if hitboxes is not None and used > 0:
            hitboxes.append((start, start + used, idx))

    if compact_pos_text and cursor < right_edge:
        cursor += canvas.draw_text(cursor, y, compact_pos_text, count_style, max_width=right_edge - cursor)

    if right_spans:
        right_width = _spans_width(right_spans)
        if cursor + 2 + right_width <= right_edge:
            canvas.draw_spans(right_edge - right_width, y, tuple(right_spans), max_width=right_width)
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
        rendered = f" {SEPARATOR} ".join(
            f"{k} {label}" if (k and label) else (k or label) for k, label in group if k or label
        )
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
    canvas.draw_spans(x, y, truncate_spans(tuple(spans), room), max_width=room)


def _safe_text(text: str) -> str:
    """Strip terminal escapes and replace non-printable control/bidi characters while preserving newlines."""
    cleaned = _ANSI_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n").expandtabs(4)
    if cleaned.replace("\n", "").isprintable():
        return cleaned
    return "".join(ch if ch == "\n" or ch.isprintable() else "\ufffd" for ch in cleaned)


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


def _is_dark(theme: Theme, surface: str | None = None) -> bool:
    lum = relative_luminance(surface or theme.surface)
    return lum is None or lum < 0.5


def heat_colour(theme: Theme, heat: float) -> str:
    """Return the colour of a point on a 0..1 intensity scale, from cheap to dear.

    The ramp runs through the theme's own accents — green, a brighter green, amber, and the error colour
    — rather than through fixed hues, so it follows ``/theme`` and a light palette gets the darker ends of
    the same story.
    """
    stops = (theme.accent, theme.accent_bright, theme.warning, theme.error)
    scaled = min(max(heat, 0.0), 1.0) * (len(stops) - 1)
    index = min(int(scaled), len(stops) - 2)
    return blend(stops[index], stops[index + 1], scaled - index)


def plasma_colour(theme: Theme, phase: float, *, surface: str | None = None) -> str:
    """Return a vivid cyclic neon-plasma colour adapted to dark or light surfaces."""
    stops = _PLASMA_DARK if _is_dark(theme, surface) else _PLASMA_LIGHT
    wrapped = phase % 1.0
    scaled = wrapped * (len(stops) - 1)
    index = min(int(scaled), len(stops) - 2)
    return blend(stops[index], stops[index + 1], scaled - index)


def overdrive_colour(theme: Theme, heat: float, phase: float = 0.0, *, surface: str | None = None) -> str:
    """Return a molten solar-gold colour with subtle thermal shimmer."""
    stops = _OVERDRIVE_DARK if _is_dark(theme, surface) else _OVERDRIVE_LIGHT
    wave = 0.5 + 0.5 * math.sin(phase * 2.0 * math.pi)
    t = min(1.0, max(0.0, heat * 0.65 + wave * 0.35))
    scaled = t * (len(stops) - 1)
    index = min(int(scaled), len(stops) - 2)
    return blend(stops[index], stops[index + 1], scaled - index)


def bloom_background(
    theme: Theme,
    glow_colour: str,
    intensity: float,
    *,
    surface: str | None = None,
) -> str | None:
    """Return a subtle glowing background fill blended from ``surface`` toward ``glow_colour``."""
    if intensity <= 0.04:
        return None
    base = surface or theme.surface
    cap = 0.42 if _is_dark(theme, base) else 0.26
    return blend(base, glow_colour, min(cap, intensity * cap))


def whole_if_whole(number: float) -> int | float:
    """Return ``80`` for ``80.0``, so formatted settings read ``80`` rather than ``80.0``."""
    return int(number) if float(number).is_integer() else number


def format_ago(moment: datetime, *, now: datetime | None = None) -> str:
    """Return how long ago ``moment`` was, in the coarsest unit that fits.

    Args:
        moment: The event's time (for example a message or session update); stored times are UTC.
        now: Current time, injected by tests; defaults to the real clock.
    """
    seconds = max(0, int(((now or datetime.now(timezone.utc)) - moment).total_seconds()))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86_400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86_400}d ago"


def compact(count: int) -> str:
    """Return a count in three significant digits with a unit: ``12.3K``, ``1.46B``.

    A count under a thousand is written whole, because ``412`` is exact and ``0.41K`` is not shorter.
    """
    if abs(count) < 1000:
        return str(count)
    value = count / 1000
    index = 0
    while abs(value) >= 999.5 and index < len(_COMPACT_UNITS) - 1:
        value /= 1000
        index += 1
    digits = 2 if abs(value) < 9.995 else 1 if abs(value) < 99.95 else 0
    return f"{value:.{digits}f}{_COMPACT_UNITS[index]}"


def __getattr__(name: str) -> object:
    if name == "DetailPage":
        from .document_page import DetailPage

        return DetailPage
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
