"""The drawings behind ``/usage``: numbers, bars, and the calendar grid.

Everything here turns a :class:`~zettcode.sdk.types.WorkspaceUsage` into *lines of
roles* — a line is a list of ``(text, role)`` pairs and a role is a name such as ``"input"``
or ``"heat3"`` — and never into colours. The page that owns a terminal decides what a role
looks like in the active theme, which keeps these functions testable as plain strings and
lets a light theme and a dark one share them.

The shell's sessions page and the commands' usage/context pages import these primitives from here; they are shared
drawing code, not app widget internals.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.sdk.types import GlobalUsage, SessionTotals, Totals, WorkspaceTotals, WorkspaceUsage

    UsageLedger = WorkspaceUsage | GlobalUsage

from zettcode.tui import BAR_EMPTY, ELLIPSIS
from zettcode.tui.render.text import display_width, truncate
from zettcode.tui.widgets.chrome import tail_text

from . import labels

#: One drawn line: text paired with the role that colours it.
Line = list[tuple[str, str]]

#: The units a count is written in above a thousand.
UNITS = "KMBT"

#: The eight steps of a block bar, from one eighth of a cell to a whole one.
EIGHTHS = " \u258f\u258e\u258d\u258c\u258b\u258a\u2589\u2588"

#: Sleek horizontal-rule bar glyphs for compact aligned tables: full, half-step, and empty track.
FINE_FILLED = "\u2501"
FINE_HALF = "\u2578"
FINE_EMPTY = "\u2500"

#: Eight-level vertical sparkline bars for daily trends and hourly/weekday distributions.
SPARK = " \u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"

#: Short Monday-first weekday initials for the weekday activity chart.
WEEKDAYS_MON = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

#: Month names, written out here so a locale cannot change the width of a label.
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

#: Columns a token count takes in the sessions list: ``1.46B`` with room for a thousands unit.
NUMBER = 7

#: Scale factor to represent speed as an integer pie/share value without losing the decimal shown by ``format_speed``.
_SPEED_SCALE = 1000

#: Day names in the order the calendar's rows run: Sunday first, as GitHub draws it.
WEEKDAYS = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")

#: A day of the calendar: a square and the gap that follows it, two cells wide in all.
CELL = "\u25a0 "

#: Columns the weekday names take at the left of the calendar.
LABEL_COLUMNS = 4

#: Weeks the calendar shows at most, which is a year and a week as GitHub's does.
MAX_WEEKS = 53

#: How many shades a day can have: none, and four of increasing use.
LEVELS = 5

#: Sort modes for the ``Models`` and ``All Models`` tabs, in the order ``s`` cycles through them.
MODEL_SORTS: tuple[tuple[str, str], ...] = (
    ("tokens", "Total tokens"),
    ("input", "Input tokens"),
    ("output", "Output tokens"),
    ("requests", "Requests"),
    ("speed", "Speed"),
    ("time", "Time"),
)

#: Sort modes for the ``Workspaces`` tab, in the order ``s`` cycles through them.
WORKSPACE_SORTS: tuple[tuple[str, str], ...] = (
    ("tokens", "Total tokens"),
    ("input", "Input tokens"),
    ("output", "Output tokens"),
    ("recent", "Recently active"),
    ("sessions", "Sessions"),
)

#: Distinct coloured slices before remaining workspaces fold into "Other".
MAX_PIE_SLICES = 5

#: Braille dot bit masks indexed by ``(dx, dy)`` within a 2x4 character cell.
_BRAILLE_BITS: tuple[tuple[int, int, int, int], tuple[int, int, int, int]] = (
    (0x01, 0x02, 0x04, 0x40),
    (0x08, 0x10, 0x20, 0x80),
)


def compact(count: int) -> str:
    """Return a count in three significant digits with a unit: ``12.3K``, ``1.46B``.

    A count under a thousand is written whole, because ``412`` is exact and ``0.41K`` is not
    shorter.
    """
    if abs(count) < 1000:
        return str(count)
    value = count / 1000
    index = 0
    while abs(value) >= 999.5 and index < len(UNITS) - 1:
        value /= 1000
        index += 1
    digits = 2 if abs(value) < 9.995 else 1 if abs(value) < 99.95 else 0
    return f"{value:.{digits}f}{UNITS[index]}"


def bar(value: int, maximum: int, width: int, *, curve: float = 1.0, log_scale: bool = False) -> str:
    """Return the filled part of a bar ``width`` cells wide: whole blocks and one partial.

    A value that is above zero draws at least an eighth of a cell, so a small share is
    still seen next to a large one instead of vanishing into the track. ``curve`` raises the
    share to a power; ``log_scale`` maps values through ``log1p`` before ``curve`` so a list
    spanning orders of magnitude (e.g. 100K to 2B) stays visually legible.
    """
    if width <= 0 or maximum <= 0 or value <= 0:
        return ""
    if log_scale:
        share = min(1.0, math.log1p(value) / math.log1p(maximum)) ** curve
    else:
        share = min(1.0, value / maximum) ** curve
    eighths = max(1, min(width * 8, round(share * width * 8)))
    whole, part = divmod(eighths, 8)
    return EIGHTHS[8] * whole + (EIGHTHS[part] if part else "")


def meter(value: int, maximum: int, width: int, role: str, *, curve: float = 1.0, log_scale: bool = False) -> Line:
    """Return a bar and the empty track after it, so every bar is the same width."""
    filled = bar(value, maximum, width, curve=curve, log_scale=log_scale)
    track = max(0, width - display_width(filled))
    return [(filled, role), (BAR_EMPTY * track, "track")]


def fine_meter(value: int, maximum: int, width: int, role: str, *, curve: float = 0.35) -> Line:
    """Return a sleek horizontal-rule bar (``━``/``╸``/``─``) of exact ``width`` cells.

    Uses a sub-linear power curve (default ``0.35``) so long-tail distributions spanning
    orders of magnitude (e.g. 28B vs 2.4B vs 600M) remain visually legible without
    collapsing tail rows to identical slivers.
    """
    if width <= 0:
        return []
    if maximum <= 0 or value <= 0:
        return [(FINE_EMPTY * width, "track")]
    share = min(1.0, value / maximum) ** curve
    halves = max(1, min(width * 2, round(share * width * 2)))
    whole, half = divmod(halves, 2)
    filled = FINE_FILLED * whole + (FINE_HALF if half else "")
    empty = max(0, width - whole - half)
    parts: Line = [(filled, role)]
    if empty:
        parts.append((FINE_EMPTY * empty, "track"))
    return parts


def fit(text: str, width: int, *, right: bool = False) -> str:
    """Return ``text`` cut or padded to exactly ``width`` columns."""
    text = truncate(text, width, ellipsis=ELLIPSIS) if display_width(text) > width else text
    padding = " " * max(0, width - display_width(text))
    return padding + text if right else text + padding


def percent(share: float | None) -> str:
    """Return a share as a percent to two decimals, or a dash when there was nothing to share."""
    return "\u2014" if share is None else f"{share * 100:.2f}%"


def format_duration(seconds: float) -> str:
    """Return a compact human duration (at most 6 columns): ``420ms``, ``1.4s``, ``18.2m``, ``42.3h``, ``142h``, or ``—``."""
    if seconds <= 0:
        return "\u2014"
    if seconds < 1.0:
        return f"{round(seconds * 1000)}ms"
    if seconds < 60.0:
        return f"{seconds:.1f}s"
    if seconds < 3600.0:
        return f"{seconds / 60.0:.1f}m"
    hours = seconds / 3600.0
    if hours >= 100.0:
        return f"{round(hours)}h"
    return f"{hours:.1f}h"


def format_speed(tps: float | None) -> str:
    """Return decode throughput as ``74.2/s``, ``128/s``, ``1.50K/s``, or ``—`` (at most 7 columns)."""
    if tps is None or tps <= 0:
        return "\u2014"
    if tps >= 1000.0:
        return f"{compact(round(tps))}/s"
    if tps >= 100.0:
        return f"{round(tps)}/s"
    return f"{tps:.1f}/s"


def _format_duration_metric(value: int) -> str:
    """Format a duration share metric in milliseconds for the pie legend."""
    return format_duration(value / 1000.0)


def _format_speed_metric(value: int) -> str:
    """Format a scaled speed metric for the pie legend and the Speed column."""
    return format_speed(value / _SPEED_SCALE)


def summary(
    ledger: UsageLedger,
    *,
    label: str = "All models",
    scope_tag: str | None = None,
    workspaces: int | None = None,
) -> Line:
    """Return the one line that totals the ledger with rich semantic accents."""
    total = ledger.total
    if workspaces is not None and scope_tag is None:
        counts = f"  {total.requests:,} req \u00b7 {len(ledger.sessions)} sessions \u00b7 {workspaces} ws"
    else:
        counts = f"  {total.requests:,} req \u00b7 {len(ledger.sessions)} sessions"
    prefix: Line = []
    if scope_tag is not None:
        badge_role = "scope_global" if workspaces is not None else "scope_ws"
        prefix.extend(((f" {scope_tag} ", badge_role), (" ", "text")))
    else:
        prefix.append(("\u25c6 ", "accent"))
    return [
        *prefix,
        (label, "heading"),
        (f"  {compact(total.total_tokens)} tokens", "value"),
        (f"  \u2191 in {compact(total.input_tokens)}", "input"),
        (f"  \u2193 out {compact(total.output_tokens)}", "output"),
        (f"  \u26a1 cached {percent(total.cache_share)}", "cached"),
        (counts, "subtle"),
    ]


def _model_sort_key(item: tuple[str, Totals], sort_by: str) -> tuple[object, ...]:
    name, tally = item
    if sort_by == "input":
        return (-tally.input_tokens, -tally.total_tokens, name)
    if sort_by == "output":
        return (-tally.output_tokens, -tally.total_tokens, name)
    if sort_by == "requests":
        return (-tally.requests, -tally.total_tokens, name)
    if sort_by == "speed":
        return (-(tally.tokens_per_second or 0.0), -tally.total_tokens, name)
    if sort_by == "time":
        return (-tally.duration_ns, -tally.total_tokens, name)
    return (-tally.total_tokens, name)


def _model_metric(tally: Totals, sort_by: str) -> int:
    if sort_by == "input":
        return tally.input_tokens
    if sort_by == "output":
        return tally.output_tokens
    if sort_by == "requests":
        return tally.requests
    if sort_by == "time":
        return tally.duration_ns // 1_000_000  # milliseconds for integer share
    if sort_by == "speed":
        return round((tally.tokens_per_second or 0.0) * _SPEED_SCALE)
    return tally.total_tokens


def _model_metric_unit(sort_by: str) -> str:
    if sort_by == "input":
        return "in"
    if sort_by == "output":
        return "out"
    if sort_by == "requests":
        return "req"
    if sort_by == "time":
        return "time"
    if sort_by == "speed":
        return "speed"
    return "tokens"


def _model_pie_slices(
    ranked: Sequence[tuple[str, Totals]], sort_by: str
) -> tuple[list[tuple[str, int, str, str | None]], dict[str, str]]:
    items = [(name, _model_metric(tally, sort_by)) for name, tally in ranked]
    items = [(name, value) for name, value in items if value > 0]
    if not items:
        return [], {}
    slices: list[tuple[str, int, str, str | None]] = []
    roles: dict[str, str] = {}
    if len(items) <= MAX_PIE_SLICES + 1:
        for idx, (name, value) in enumerate(items):
            role = f"pie{idx}"
            slices.append((name, value, role, None))
            roles[name] = role
    else:
        for idx, (name, value) in enumerate(items[:MAX_PIE_SLICES]):
            role = f"pie{idx}"
            slices.append((name, value, role, None))
            roles[name] = role
        other_total = sum(value for _, value in items[MAX_PIE_SLICES:])
        other_count = len(items) - MAX_PIE_SLICES
        slices.append((f"Other ({other_count})", other_total, "pie_other", None))
        for name, _ in items[MAX_PIE_SLICES:]:
            roles[name] = "pie_other"
    return slices, roles


def _telemetry_strip(total: Totals, width: int) -> list[Line]:
    """Return optional 1-2 compact summary lines for Prompt Cache breakdown and timing/speed."""
    lines: list[Line] = []
    if (
        total.cache_reported
        and total.input_tokens > 0
        and (total.cache_read_tokens > 0 or total.cache_write_tokens > 0)
    ):
        read_pct = total.cache_read_tokens / total.input_tokens * 100
        write_pct = total.cache_write_tokens / total.input_tokens * 100
        fresh_pct = max(0.0, 100.0 - read_pct - write_pct)
        cache_bar_w = 16 if width >= 72 else 10
        cache_slices = [
            ("Read", total.cache_read_tokens, "cached", None),
            ("Write", total.cache_write_tokens, "output", None),
            ("Fresh", total.uncached_input_tokens, "track", None),
        ]
        bar_spans = _fine_stacked_bar(cache_slices, cache_bar_w)
        line: Line = [
            ("  Cache   ", "muted"),
            *bar_spans,
            (f"  Read {read_pct:.1f}%", "cached"),
            (" \u00b7 ", "muted"),
            (f"Write {write_pct:.1f}%", "output" if total.cache_write_tokens > 0 else "muted"),
            (" \u00b7 ", "muted"),
            (f"Fresh {fresh_pct:.1f}%", "subtle"),
        ]
        lines.append(line)
    has_timing = total.duration_ns > 0 or total.avg_ttft_s is not None or total.tokens_per_second is not None
    if has_timing:
        parts: Line = [("  Timing  ", "muted")]
        items: list[tuple[str, str]] = []
        if total.duration_ns > 0:
            items.append((f"{format_duration(total.duration_s)} total", "value"))
        if total.reasoning_duration_ns > 0:
            items.append((f"{format_duration(total.reasoning_duration_s)} thinking", "reasoning"))
        if total.avg_ttft_s is not None:
            items.append((f"avg TTFT {format_duration(total.avg_ttft_s)}", "accent"))
        if total.tokens_per_second is not None:
            items.append((f"{format_speed(total.tokens_per_second)} decode", "input"))
        for idx, (text, role) in enumerate(items):
            if idx:
                parts.append((" \u00b7 ", "muted"))
            parts.append((text, role))
        lines.append(parts)
    if lines:
        lines.append([])
    return lines


def _fine_stacked_bar(slices: Sequence[tuple[str, int, str, str | None]], width: int) -> Line:
    """Render a sleek horizontal-rule (``━``) segmented share bar of exact ``width`` cells."""
    total = sum(value for _, value, _, _ in slices)
    if total <= 0 or width <= 0:
        return []
    raw = [value / total * width for _, value, _, _ in slices]
    widths = [max(1, int(share)) if value > 0 else 0 for (_, value, _, _), share in zip(slices, raw, strict=True)]
    while sum(widths) > width:
        widest = max(range(len(widths)), key=lambda i: widths[i])
        if widths[widest] <= 0:
            break
        widths[widest] -= 1
    while sum(widths) < width and slices:
        remainders = [raw[i] - widths[i] for i in range(len(widths))]
        best = max(range(len(widths)), key=lambda i: remainders[i])
        widths[best] += 1
    return [(FINE_FILLED * cells, role) for (_, _, role, _), cells in zip(slices, widths, strict=True) if cells > 0]


def _model_table_layout(
    width: int,
    rank_w: int = 2,
    natural_name: int = 24,
    *,
    has_timing: bool = False,
) -> tuple[int, int, bool, bool, bool, bool, bool, bool]:
    """Return ``(name_room, bar_width, show_io, show_cache, show_reason, show_perf, show_time, show_req)``."""
    show_time = has_timing and width >= 122
    show_perf = has_timing and width >= 106
    show_req = width >= 98
    show_reason = width >= 88
    show_io = width >= 78
    show_cache = width >= 58

    def fixed_cols(bar_w: int) -> int:
        # rank+space+dot+space (rank_w + 3) + gap(2) + share (bar_w + 1 + 6) + gap(2) + total (7)
        cols = (rank_w + 3) + 2 + (bar_w + 1 if bar_w else 0) + 6 + 2 + NUMBER
        if show_io:
            cols += 2 * (NUMBER + 2)
        if show_cache:
            cols += SHARE + 2
        if show_reason:
            cols += NUMBER + 2
        if show_perf:
            cols += (6 + 2) + (7 + 2)  # TTFT + Speed (``1.50K/s`` is seven columns)
        if show_time:
            cols += 6 + 2
        if show_req:
            cols += 6 + 2
        return cols

    desired_name = max(16, min(48, natural_name))
    bar_w = 0
    for candidate in (12, 10, 8, 6, 0):
        if width - fixed_cols(candidate) >= min(desired_name, 22):
            bar_w = candidate
            break
    avail = max(8, width - fixed_cols(bar_w))
    name_room = min(avail, desired_name) if avail >= desired_name else avail
    return name_room, bar_w, show_io, show_cache, show_reason, show_perf, show_time, show_req


def models_tab(
    ledger: UsageLedger,
    width: int,
    *,
    scope_label: str = "All models",
    scope_tag: str | None = None,
    workspaces: int | None = None,
    sort_by: str = "tokens",
) -> tuple[list[Line], list[Line]]:
    """Return the ``Models`` (or global ``All Models``) tab: share donut, telemetry strip, and aligned table."""
    head: list[Line] = [summary(ledger, label=scope_label, scope_tag=scope_tag, workspaces=workspaces)]
    if not ledger.models:
        empty_msg = (
            "No model replies have been recorded in any workspace yet."
            if workspaces is not None
            else "No model replies have been recorded in this workspace yet."
        )
        return head, [[(empty_msg, "muted")]]
    ranked = sorted(
        ((entry.model, entry.tokens) for entry in ledger.models), key=lambda item: _model_sort_key(item, sort_by)
    )
    pie_mode = sort_by
    if pie_mode in ("time", "speed") and sum(_model_metric(tally, pie_mode) for _, tally in ranked) <= 0:
        pie_mode = "tokens"
    # A relative share needs every part in the active metric's order. For speed, which is not additive,
    # each model's rate is compared with the sum of the model rates, so the pie and Share column follow
    # the same Speed sort as the table instead of silently falling back to tokens.
    pie_ranked = ranked if pie_mode == sort_by else sorted(ranked, key=lambda item: _model_sort_key(item, pie_mode))
    pie_slices, slice_roles = _model_pie_slices(pie_ranked, pie_mode)
    metric_total = sum(_model_metric(tally, pie_mode) for _, tally in ranked)
    metric_max = max((_model_metric(tally, pie_mode) for _, tally in ranked), default=0)
    model_word = "model" if len(ranked) == 1 else "models"
    scope_note = (
        f"{len(ranked)} {model_word} across {workspaces} workspaces"
        if workspaces is not None
        else f"{len(ranked)} {model_word} in this workspace"
    )
    if pie_mode == "time":
        center_label = format_duration(metric_total / 1000.0)
        format_value: Callable[[int], str] = _format_duration_metric
        value_width = 6
    elif pie_mode == "speed":
        timed_output = sum(tally.timed_output_tokens for _, tally in ranked)
        timed_ns = sum(tally.timed_duration_ns for _, tally in ranked)
        aggregate_speed = timed_output / (timed_ns / 1_000_000_000) if timed_ns > 0 and timed_output > 0 else None
        center_label = format_speed(aggregate_speed)
        format_value = _format_speed_metric
        value_width = 7
    else:
        center_label = compact(metric_total)
        format_value = compact
        value_width = 6
    body = _pie_section(
        pie_slices,
        metric_total,
        width,
        title=f"Share by model ({_model_metric_unit(pie_mode)})",
        footer_note=scope_note,
        center_text=center_label,
        truncate_tail=False,
        format_value=format_value,
        value_width=value_width,
    )
    body.extend(_telemetry_strip(ledger.total, width))

    has_timing = any(
        tally.duration_ns > 0 or tally.avg_ttft_s is not None or tally.tokens_per_second is not None
        for _, tally in ranked
    )
    rank_w = max(2, len(str(len(ranked))))
    natural_name = max((display_width(name) for name, _ in ranked), default=16)
    name_room, bar_w, show_io, show_cache, show_reason, show_perf, show_time, show_req = _model_table_layout(
        width, rank_w, natural_name, has_timing=has_timing
    )
    share_col = (bar_w + 1 if bar_w else 0) + 6

    def col_head(label: str, col_w: int, sort_key: str, *, default_role: str = "subtle") -> tuple[str, str]:
        active = sort_by == sort_key
        text = f"{label}\u25bc" if active and display_width(label) + 1 <= col_w else label
        return (fit(text, col_w, right=True), "accent" if active else default_role)

    header: Line = [
        (f"{'#':>{rank_w}}   ", "muted"),
        (fit("Model", name_room), "subtle"),
        ("  ", "text"),
        (fit("Share", share_col, right=True), "subtle"),
        ("  ", "text"),
        col_head("Total", NUMBER, "tokens"),
    ]
    if show_io:
        header.extend((("  ", "text"), col_head("Input", NUMBER, "input", default_role="input_label")))
        header.extend((("  ", "text"), col_head("Output", NUMBER, "output", default_role="output_label")))
    if show_cache:
        header.extend((("  ", "text"), (fit("Cached", SHARE, right=True), "cached_label")))
    if show_reason:
        header.extend((("  ", "text"), (fit("Reason", NUMBER, right=True), "subtle")))
    if show_perf:
        header.extend((("  ", "text"), (fit("TTFT", 6, right=True), "muted")))
        header.extend((("  ", "text"), col_head("Speed", 7, "speed", default_role="subtle")))
    if show_time:
        header.extend((("  ", "text"), col_head("Time", 6, "time", default_role="muted")))
    if show_req:
        header.extend((("  ", "text"), col_head("Req", 6, "requests", default_role="muted")))

    table_w = min(width, line_width(header))
    body.append(header)
    body.append([(FINE_EMPTY * table_w, "track")])

    for rank, (name, tally) in enumerate(ranked, start=1):
        rank_role = "rank_top" if rank == 1 else "accent" if rank == 2 else "muted"
        dot_role = slice_roles.get(name, "muted")
        metric_val = _model_metric(tally, pie_mode)
        pct = f"{metric_val / metric_total * 100:4.1f}%" if metric_total > 0 else " 0.0%"
        shown_name = truncate(name, name_room, ellipsis=ELLIPSIS) if display_width(name) > name_room else name
        name_pad = " " * max(0, name_room - display_width(shown_name))
        row: Line = [
            (f"{rank:>{rank_w}} ", rank_role),
            ("\u25cf ", dot_role),
            (shown_name, "heading"),
            (name_pad, "text"),
            ("  ", "text"),
        ]
        if bar_w:
            row.extend(fine_meter(metric_val, metric_max, bar_w, dot_role))
            row.append((" ", "text"))
        row.extend(
            [
                (f"{pct:>6}", "accent" if rank == 1 else "subtle"),
                ("  ", "text"),
                (f"{compact(tally.total_tokens):>{NUMBER}}", "value"),
            ]
        )
        if show_io:
            row.extend(
                [
                    ("  ", "text"),
                    (f"{compact(tally.input_tokens):>{NUMBER}}", "text" if tally.input_tokens else "muted"),
                    ("  ", "text"),
                    (f"{compact(tally.output_tokens):>{NUMBER}}", "text" if tally.output_tokens else "muted"),
                ]
            )
        if show_cache:
            row.extend(
                [
                    ("  ", "text"),
                    (f"{percent(tally.cache_share):>{SHARE}}", "cached_value" if tally.cache_share else "muted"),
                ]
            )
        if show_reason:
            reason_text = compact(tally.reasoning_tokens) if tally.reasoning_tokens > 0 else "\u2014"
            row.extend(
                [
                    ("  ", "text"),
                    (f"{reason_text:>{NUMBER}}", "reasoning" if tally.reasoning_tokens > 0 else "muted"),
                ]
            )
        if show_perf:
            ttft_text = format_duration(tally.avg_ttft_s) if tally.avg_ttft_s is not None else "\u2014"
            speed_text = _format_speed_metric(_model_metric(tally, "speed"))
            row.extend(
                [
                    ("  ", "text"),
                    (f"{ttft_text:>6}", "accent" if tally.avg_ttft_s is not None else "muted"),
                    ("  ", "text"),
                    (f"{speed_text:>7}", "input" if tally.tokens_per_second is not None else "muted"),
                ]
            )
        if show_time:
            time_text = format_duration(tally.duration_s) if tally.duration_ns > 0 else "\u2014"
            row.extend([("  ", "text"), (f"{time_text:>6}", "subtle" if tally.duration_ns > 0 else "muted")])
        if show_req:
            row.extend([("  ", "text"), (f"{compact(tally.requests):>6}", "subtle")])
        body.append(row)
    return head, body


def sessions_tab(
    ledger: UsageLedger,
    width: int,
    *,
    show_workspace: bool | None = None,
    scope_label: str = "All models",
    scope_tag: str | None = None,
    workspaces: int | None = None,
) -> tuple[list[Line], list[Line]]:
    """Return the ``Sessions`` tab: one row for each session, last changed first.

    A row says when the session began and when it last changed, what it is called, its input
    and output as bars, and the share of that input the provider served from its cache. A
    terminal too narrow for both times keeps the last change, which is what the order is; one
    too narrow for bars gets the numbers alone, because a bar of three cells is not a chart.
    When sessions come from multiple workspaces, an extra ``Workspace`` column sits beside the
    title when width allows.
    """
    head: list[Line] = [summary(ledger, label=scope_label, scope_tag=scope_tag, workspaces=workspaces)]
    if not ledger.sessions:
        empty_msg = (
            "No sessions have been recorded in any workspace yet."
            if workspaces is not None
            else "This workspace has no sessions yet."
        )
        return head, [[(empty_msg, "muted")]]
    most_in = max(row.tokens.input_tokens for row in ledger.sessions)
    most_out = max(row.tokens.output_tokens for row in ledger.sessions)
    has_ws = any(row.workspace for row in ledger.sessions) if show_workspace is None else show_workspace
    track, title_room, ws_room = session_columns_with_workspace(width) if has_ws else (*session_columns(width), 0)
    stamp, count = stamp_columns(width)
    column = track + 1 + NUMBER if track else NUMBER
    heading_line: Line = []
    if count == 2:
        heading_line.append((fit("Began", stamp) + "  ", "muted"))
    heading_line.append((fit("Updated", stamp) + "  ", "muted"))
    if ws_room:
        heading_line.append((f"{fit('Workspace', ws_room)}  ", "subtle"))
    heading_line.append((f"{fit('Title', title_room)}  ", "subtle"))
    heading_line.append((fit("Input", column, right=not track) + "  ", "input_label"))
    heading_line.append((fit("Output", column, right=not track) + "  ", "output_label"))
    share = shows_share(width)
    if share:
        heading_line.append((fit("Cached", cache_column(track), right=not track), "cached_label"))
    else:
        text, role = heading_line[-1]
        heading_line[-1] = (text.rstrip(), role)
    head.append(heading_line)
    if track:
        head.append(
            [
                (
                    "Token bars: log scale against the busiest session. Cached bar: 0–100%, full is all of it.",
                    "muted",
                )
            ]
        )
    body: list[Line] = []
    for row in ledger.sessions:
        body.append(_session_line(row, title_room, track, most_in, most_out, stamp, count, share, ws_room=ws_room))
    return head, body


#: Columns a timestamp takes when the month, day, hour and minute are all written.
STAMP = 12


def stamp_columns(width: int) -> tuple[int, int]:
    """Return how wide a timestamp is and how many the page has room for.

    Two times (began, last changed) in full need 28 columns; below that they lose the clock, and
    below 52 columns only the last change is kept — the order is by it, and a row is still a row.
    """
    if width >= 76:
        return STAMP, 2
    if width >= 52:
        return 8, 2
    return 8, 1


#: Columns a cache-hit share takes: ``100.00%``.
SHARE = 7


def cache_track(track: int) -> int:
    """Return the cells of a session's cache bar, which is shorter than a token bar: a share needs less room."""
    return max(4, track * 3 // 5) if track else 0


def cache_column(track: int) -> int:
    """Return the columns the cache column takes: its bar, a space, and the percentage."""
    bar_cells = cache_track(track)
    return bar_cells + 1 + SHARE if bar_cells else SHARE


def shows_share(width: int) -> bool:
    """Return whether the cache column fits beside a readable title; below that the two counts stay."""
    stamp, count = stamp_columns(width)
    prefix = count * (stamp + 2)
    return width - (prefix + 2 + 2 * (NUMBER + 2) + SHARE + 2) >= 10


#: Cap the title column on very wide terminals so the figures never drift far across the screen.
MAX_TITLE = 48


def session_columns(width: int) -> tuple[int, int]:
    """Return the width of a session's bars and of its title for a page ``width`` columns wide.

    The bars give way before the title does: a title under 18 columns is not a title, so the
    bars shrink and then go; then the cache column goes, and past that the title itself shrinks,
    so a row never runs past the page and takes the counts off its right edge. On wide screens
    the title caps at :data:`MAX_TITLE` so the bars stay comfortably close to the session names.
    """
    stamp, count = stamp_columns(width)
    prefix = count * (stamp + 2)
    shown = shows_share(width)

    def room(track: int) -> int:
        """Return the columns a title keeps when the bars are ``track`` cells wide."""
        column = track + 1 + NUMBER if track else NUMBER
        extra = cache_column(track) + 2 if shown else 0
        return width - (prefix + 2 + 2 * (column + 2) + extra)

    track = 0
    for track in (18, 14, 10, 6, 0):
        if room(track) >= 18:
            break
    return track, max(0, min(MAX_TITLE, room(track)))


def session_columns_with_workspace(width: int) -> tuple[int, int, int]:
    """Return ``(track, title_room, workspace_room)`` for global session tables.

    Carves out a workspace column when there is comfortable room beside the title, dropping it
    gracefully on narrow terminals so the counts and title stay legible.
    """
    stamp, count = stamp_columns(width)
    prefix = count * (stamp + 2)
    shown = shows_share(width)

    def spare(track: int) -> int:
        column = track + 1 + NUMBER if track else NUMBER
        extra = cache_column(track) + 2 if shown else 0
        return width - (prefix + 2 + 2 * (column + 2) + extra)

    for track in (14, 10, 6, 0):
        available = spare(track)
        if available >= 30:
            ws_room = max(10, min(18, available // 3))
            title_room = max(0, min(MAX_TITLE, available - ws_room - 2))
            return track, title_room, ws_room
    track, title_room = session_columns(width)
    return track, title_room, 0


def workspace_short_name(workspace: str) -> str:
    """Return a compact display name for a workspace path (its final folder component)."""
    name = Path(workspace).name
    return name or workspace


def workspace_display_path(workspace: str) -> str:
    """Return ``workspace`` with the home directory collapsed to ``~``."""
    return labels.compact_path(Path(workspace), limit=None)


def _stamp(moment: datetime, width: int) -> str:
    """Return one time as ``Oct 14 09:12``, ``Oct 14``, or the date padded to the column."""
    label = f"{MONTHS[moment.month - 1]} {moment.day:>2}"
    if width > 8:
        label += f" {moment.hour:02}:{moment.minute:02}"
    return f"{label:<{width}}"


def _session_line(
    row: SessionTotals,
    title_room: int,
    track: int,
    most_in: int,
    most_out: int,
    stamp: int,
    count: int,
    share: bool,
    *,
    ws_room: int = 0,
) -> Line:
    """Return one session's row for the ``Sessions`` tab."""
    began = row.started.astimezone()
    updated = row.updated.astimezone()
    title = row.title or "(untitled)"
    line: Line = []
    if count == 2:
        line.extend(((f"{_stamp(began, stamp)}", "muted"), ("  ", "text")))
    line.extend(((f"{_stamp(updated, stamp)}", "muted"), ("  ", "text")))
    if ws_room:
        ws_label = workspace_short_name(row.workspace) if row.workspace else ""
        line.extend(((fit(ws_label, ws_room), "accent" if ws_label else "muted"), ("  ", "text")))
    line.extend(
        (
            (fit(title, title_room), "text" if row.title else "muted"),
            ("  ", "text"),
        )
    )
    for value, most, role in (
        (row.tokens.input_tokens, most_in, "input"),
        (row.tokens.output_tokens, most_out, "output"),
    ):
        if track:
            line.extend(meter(value, most, track, role, curve=1.6, log_scale=True))
            line.append((" ", "text"))
        line.append((f"{compact(value):>{NUMBER}}", "text" if value else "muted"))
        line.append(("  ", "text"))
    share_value = row.tokens.cache_share
    if share:
        if track:
            # A share is read against a whole, not against the busiest row: full is every input token cached.
            line.extend(meter(round((share_value or 0) * 10_000), 10_000, cache_track(track), "cached"))
            line.append((" ", "text"))
        line.append((f"{percent(share_value):>{SHARE}}", "cached_value" if share_value else "muted"))
        line.append(("  ", "text"))
    return line


def week_start(day: date) -> date:
    """Return the Sunday that opens the week ``day`` falls in."""
    return day - timedelta(days=(day.weekday() + 1) % 7)


def weeks_that_fit(width: int) -> int:
    """Return how many weekly columns a page ``width`` columns wide can draw."""
    return max(1, min(MAX_WEEKS, (width - LABEL_COLUMNS) // len(CELL)))


def first_day(today: date, weeks: int) -> date:
    """Return the first day the calendar draws when it ends on the week of ``today``."""
    return week_start(today) - timedelta(weeks=weeks - 1)


def levels(days: dict[date, Totals]) -> dict[date, int]:
    """Return a shade from 1 to 4 for each day something was spent.

    The cut points are the quartiles of the days that were used, as GitHub's are, so the
    palette is spread over a person's own range: someone who spends a million a day and
    someone who spends a thousand both get a graph with dark days and pale ones.
    """
    totals = sorted(tally.total_tokens for tally in days.values() if tally.total_tokens > 0)
    if not totals:
        return {}
    cuts = [totals[min(len(totals) - 1, (len(totals) * numerator) // 4)] for numerator in (1, 2, 3)]
    shades: dict[date, int] = {}
    for day, tally in days.items():
        if tally.total_tokens <= 0:
            continue
        shades[day] = 1 + sum(tally.total_tokens > cut for cut in cuts)
    return shades


def streaks(days: dict[date, Totals], today: date) -> tuple[int, int]:
    """Return the longest run of used days and the run that reaches today.

    A run still counts if today has not been used yet but yesterday was, so a streak is not
    reported as broken at midnight, before there has been a chance to continue it.
    """
    used = sorted(day for day, tally in days.items() if tally.total_tokens > 0)
    longest = run = 0
    previous: date | None = None
    for day in used:
        run = run + 1 if previous is not None and day - previous == timedelta(days=1) else 1
        longest = max(longest, run)
        previous = day
    current = 0
    cursor = today if today in days and days[today].total_tokens > 0 else today - timedelta(days=1)
    while cursor in days and days[cursor].total_tokens > 0:
        current += 1
        cursor -= timedelta(days=1)
    return longest, current


def month_labels(start: date, weeks: int) -> dict[int, str]:
    """Return which column carries which month's name.

    A month is named over the first column that holds its 1st, and the first column is named
    too, so a calendar that opens mid-month still says which month it is. A name is three
    letters and takes two columns, so a month that begins one column after another's is left
    unnamed rather than printed over it; when that other is the opening partial month, it is
    the opening one that gives way, as on GitHub's graph.
    """
    names: dict[int, str] = {}
    free = 0
    for column in range(weeks):
        sunday = start + timedelta(weeks=column)
        first = next((day for day in (sunday + timedelta(days=n) for n in range(7)) if day.day == 1), None)
        month = first.month if first is not None else sunday.month if column == 0 else None
        if month is not None and column >= free:
            names[column] = MONTHS[month - 1]
            free = column + 2
        elif month is not None and column == 1 and 0 in names:
            del names[0]
            names[column] = MONTHS[month - 1]
            free = column + 2
    return names


def calendar_tab(
    ledger: UsageLedger,
    width: int,
    today: date,
    selected: date,
    *,
    scope_label: str = "All models",
    scope_tag: str | None = None,
    workspaces: int | None = None,
    window: str = "all",
) -> tuple[list[Line], list[Line], date, int]:
    """Return the ``Calendar`` tab, the first day it draws, and how many weeks it spans.

    Shape::

        Oct                   Nov
        Sun  ■ ■ ■ ■ ■ ■ ■ ■ ■ ■
        Mon  ■ ■ ■ ■ ■ ■ ■ ■ ■ ■     <- a week is a column, a day is a square
        ...
    """
    weeks = weeks_that_fit(width)
    start = first_day(today, weeks)
    shades = levels(_days(ledger))
    labels_row = [" "] * (weeks * len(CELL))
    for column, name in month_labels(start, weeks).items():
        labels_row[column * len(CELL) : column * len(CELL) + len(name)] = name
    months: Line = [(" " * LABEL_COLUMNS, "text"), ("".join(labels_row), "muted")]
    body: list[Line] = [months]
    for row in range(7):
        name = WEEKDAYS[row] if row in (1, 3, 5) else ""
        line: Line = [(fit(name, LABEL_COLUMNS), "muted")]
        for column in range(weeks):
            day = start + timedelta(weeks=column, days=row)
            if day > today:
                line.append((" " * len(CELL), "text"))
            else:
                role = f"heat{shades.get(day, 0)}"
                line.append((CELL, f"{role}*" if day == selected else role))
        body.append(line)
    body.append([])
    body.append(_legend())
    body.append([])
    body.extend(_facts(ledger, today, selected))
    body.extend(_selected_day_breakdown(ledger, selected, width))
    body.extend(_calendar_trends(ledger, today, selected, width, window=window))
    head: list[Line] = [summary(ledger, label=scope_label, scope_tag=scope_tag, workspaces=workspaces)]
    return head, body, start, weeks


def _legend() -> Line:
    """Return the key to the five shades."""
    line: Line = [(" " * LABEL_COLUMNS + "Less ", "muted")]
    line.extend((CELL, f"heat{level}") for level in range(LEVELS))
    line.append(("More", "muted"))
    return line


def _days(ledger: UsageLedger) -> dict[date, Totals]:
    """Return the ledger's days keyed by date, which is how the calendar looks them up."""
    return {entry.day: entry.tokens for entry in ledger.days}


def _facts(ledger: UsageLedger, today: date, selected: date) -> list[Line]:
    """Return the lines under the calendar: the chosen day, and the streaks."""
    days = _days(ledger)
    tally = days.get(selected)
    name = f"{WEEKDAYS[(selected.weekday() + 1) % 7]} {selected.day} {MONTHS[selected.month - 1]} {selected.year}"
    if tally is None or tally.total_tokens == 0:
        chosen: Line = [("\u25c7 ", "muted"), (name, "heading"), ("   nothing spent", "muted")]
    else:
        chosen = [
            ("\u25c6 ", "accent"),
            (name, "heading"),
            (f"   {compact(tally.total_tokens)} tokens", "value"),
            (f"   \u2191 in {compact(tally.input_tokens)}", "input"),
            (f"   \u2193 out {compact(tally.output_tokens)}", "output"),
            (f"   \u26a1 cached {percent(tally.cache_share)}", "cached"),
            (f"   {tally.requests:,} requests", "subtle"),
        ]
    lines: list[Line] = [chosen]
    if days:
        busiest = max(days.items(), key=lambda item: (item[1].total_tokens, item[0]))
        longest, current = streaks(days, today)
        active = sum(1 for tally in days.values() if tally.total_tokens > 0)
        busiest_date = f"{busiest[0].day} {MONTHS[busiest[0].month - 1]} {busiest[0].year}"
        lines.append(
            [
                (f"{active}", "accent"),
                (" active days \u00b7 longest streak ", "muted"),
                (f"{longest}", "rank_top"),
                (" \u00b7 current streak ", "muted"),
                (f"{current}", "input" if current > 0 else "muted"),
                (" \u00b7 busiest ", "muted"),
                (busiest_date, "subtle"),
                (f" ({compact(busiest[1].total_tokens)})", "reasoning"),
            ]
        )
    return lines


def _spark_char(value: int, maximum: int) -> str:
    if value <= 0 or maximum <= 0:
        return "\u2581"
    idx = max(1, min(len(SPARK) - 1, math.ceil(value / maximum * (len(SPARK) - 1))))
    return SPARK[idx]


def _spark_role(value: int, maximum: int, *, ramp: str = "heat") -> str:
    if value <= 0 or maximum <= 0:
        return f"{ramp}0"
    ratio = value / maximum
    if ratio >= 0.75:
        return f"{ramp}4"
    if ratio >= 0.45:
        return f"{ramp}3"
    if ratio >= 0.2:
        return f"{ramp}2"
    return f"{ramp}1"


def _selected_day_breakdown(ledger: UsageLedger, selected: date, width: int) -> list[Line]:
    """Return Top 3 models and (for global scope) Top 3 workspaces active on ``selected``."""
    entry = next((item for item in ledger.days if item.day == selected), None)
    if entry is None or entry.tokens.total_tokens <= 0:
        return []
    day_total = entry.tokens.total_tokens
    lines: list[Line] = []
    label_cap = max(12, min(28, width // 4))

    def build_row(prefix: str, items: Sequence[tuple[str, int]], *, tail: bool) -> Line:
        line: Line = [(prefix, "muted")]
        used = display_width(prefix)
        for idx, (raw_name, tokens) in enumerate(items[:3]):
            pct = tokens / day_total * 100
            name = tail_text(raw_name, label_cap) if tail else truncate(raw_name, label_cap, ellipsis=ELLIPSIS)
            sep: Line = [("  \u00b7  ", "muted")] if idx else []
            chunk: Line = [
                *sep,
                ("\u25cf ", f"pie{idx}"),
                (name, "text"),
                (f" {pct:.1f}%", "subtle"),
                (f" ({compact(tokens)})", "muted"),
            ]
            chunk_w = line_width(chunk)
            if idx > 0 and used + chunk_w > width:
                break
            line.extend(chunk)
            used += chunk_w
        return line

    if entry.models:
        lines.append(
            build_row(
                "  Models      ",
                [(m.model, m.tokens.total_tokens) for m in entry.models],
                tail=False,
            )
        )
    if entry.workspaces:
        lines.append(
            build_row(
                "  Workspaces  ",
                [(workspace_display_path(ws_path), ws_tokens.total_tokens) for ws_path, ws_tokens in entry.workspaces],
                tail=True,
            )
        )
    return lines


def _short_date(day: date) -> str:
    return f"{MONTHS[day.month - 1]} {day.day:>2}"


def _calendar_trends(
    ledger: UsageLedger, today: date, selected: date, width: int, *, window: str = "all"
) -> list[Line]:
    """Return stacked single-category micro-charts: daily trend, 24h activity, and weekday distribution."""
    days = _days(ledger)
    if not days:
        return []
    lines: list[Line] = [[]]
    chart_w = 30  # Align the right-side metric column across all three stacked charts.

    # 1. Daily trend sparkline, adapted to actual active history (no long leading empty line on new workspaces).
    if window != "today":
        max_span = 7 if window == "7d" else 30
        min_day = today - timedelta(days=max_span - 1)
        active_in_span = [d for d, tally in days.items() if min_day <= d <= today and tally.total_tokens > 0]
        if active_in_span:
            earliest = min(active_in_span)
            span = min(max_span, max(1, (today - earliest).days + 1))
        else:
            span = max_span
        window_days = [today - timedelta(days=span - 1 - i) for i in range(span)]
        series = [days[d].total_tokens if d in days else 0 for d in window_days]
        peak_day = max(series, default=0)

        # Widen each day's bar when fewer days are shown so short spans stay legible without empty padding.
        if span <= 7:
            bar_w, bar_gap = 3, 1
        elif span <= 14:
            bar_w, bar_gap = 2, 0
        else:
            bar_w, bar_gap = 1, 0

        label = fit(f"Last {span}d", 10)
        trend_line: Line = [(label, "muted")]
        used_w = 0
        for idx, (day_dt, val) in enumerate(zip(window_days, series, strict=True)):
            if idx and bar_gap:
                trend_line.append((" " * bar_gap, "text"))
                used_w += bar_gap
            # Paint the selected day in accent at its true bar height (never a full-cell background box).
            role = "accent" if day_dt == selected else _spark_role(val, peak_day, ramp="heat")
            trend_line.append((_spark_char(val, peak_day) * bar_w, role))
            used_w += bar_w
        pad = " " * max(2, chart_w - used_w + 2)
        avg_span = sum(series) // span
        trend_line.extend([(pad + "avg ", "muted"), (f"{compact(avg_span)}/d", "value")])
        if span >= 14:
            last_7 = sum(series[-7:])
            prev_7 = sum(series[-14:-7])
            avg_7 = last_7 // 7
            trend_line.extend([(" \u00b7 7d ", "muted"), (f"{compact(avg_7)}/d", "subtle")])
            if prev_7 > 0:
                delta = (last_7 - prev_7) / prev_7 * 100
                sign = "+" if delta >= 0 else ""
                trend_line.append((f" ({sign}{delta:.0f}%)", "input" if delta >= 0 else "output"))
        lines.append(trend_line)

        # Subtle start..end date axis under the trend bars.
        start_lbl = _short_date(window_days[0])
        end_lbl = _short_date(window_days[-1])
        if span == 1 or used_w < len(start_lbl) + len(end_lbl) + 2:
            axis_text = end_lbl if span == 1 else f"{start_lbl} - {end_lbl}"
        else:
            gap_axis = " " * (used_w - len(start_lbl) - len(end_lbl))
            axis_text = f"{start_lbl}{gap_axis}{end_lbl}"
        lines.append([(" " * 10 + axis_text, "muted")])

    # 2. 24-hour activity distribution (00-23), on its own row with time ticks.
    hour_totals = [0] * 24
    for entry in ledger.days:
        for hour, tokens in entry.hours:
            if 0 <= hour < 24:
                hour_totals[hour] += tokens
    if any(hour_totals):
        peak_hr = max(hour_totals)
        best_hr = hour_totals.index(peak_hr)
        hr_bar_line: Line = [("By hour   ", "muted")]
        for val in hour_totals:
            hr_bar_line.append((_spark_char(val, peak_hr), _spark_role(val, peak_hr, ramp="cool")))
        hr_pad = " " * max(2, chart_w - 24 + 2)
        hr_bar_line.extend([(hr_pad + "peak ", "muted"), (f"{best_hr:02d}:00", "accent")])
        lines.append(hr_bar_line)
        lines.append([(" " * 10 + "00    06    12    18  23", "muted")])

    # 3. Mon-Sun weekday distribution, on its own row with weekday labels.
    if window != "today":
        weekday_totals = [0] * 7
        for day_dt, tally in days.items():
            weekday_totals[day_dt.weekday()] += tally.total_tokens
        peak_wd = max(weekday_totals, default=0)
        wd_bar_line: Line = [("By day    ", "muted")]
        for wd_idx, val in enumerate(weekday_totals):
            if wd_idx:
                wd_bar_line.append((" ", "text"))
            wd_bar_line.append((_spark_char(val, peak_wd) * 3, _spark_role(val, peak_wd, ramp="cool")))
        wd_pad = " " * max(2, chart_w - 27 + 2)
        if peak_wd > 0:
            best_wd = weekday_totals.index(peak_wd)
            wd_bar_line.extend([(wd_pad + "peak ", "muted"), (WEEKDAYS_MON[best_wd], "accent")])
        lines.append(wd_bar_line)
        lines.append([(" " * 10 + " ".join(WEEKDAYS_MON), "muted")])

    return lines if len(lines) > 1 else []


def line_width(line: Sequence[tuple[str, str]]) -> int:
    """Return the columns a line takes."""
    return sum(display_width(text) for text, _ in line)


# -- workspaces tab & pie chart ----------------------------------------------
def _workspace_sort_key(entry: WorkspaceTotals, sort_by: str) -> tuple[object, ...]:
    if sort_by == "input":
        return (-entry.tokens.input_tokens, -entry.tokens.total_tokens, entry.workspace)
    if sort_by == "output":
        return (-entry.tokens.output_tokens, -entry.tokens.total_tokens, entry.workspace)
    if sort_by == "recent":
        ts = entry.updated.timestamp() if entry.updated is not None else 0.0
        return (-ts, -entry.tokens.total_tokens, entry.workspace)
    if sort_by == "sessions":
        return (-entry.sessions, -entry.tokens.total_tokens, entry.workspace)
    return (-entry.tokens.total_tokens, entry.workspace)


def _metric_of(entry: WorkspaceTotals, sort_by: str) -> int:
    if sort_by == "input":
        return entry.tokens.input_tokens
    if sort_by == "output":
        return entry.tokens.output_tokens
    if sort_by == "sessions":
        return entry.sessions
    return entry.tokens.total_tokens


def _metric_unit(sort_by: str) -> str:
    if sort_by == "input":
        return "in"
    if sort_by == "output":
        return "out"
    if sort_by == "sessions":
        return "sessions"
    return "tokens"


def _pie_slices(
    ranked: Sequence[WorkspaceTotals], sort_by: str
) -> tuple[list[tuple[str, int, str, str | None]], dict[str, str]]:
    """Build pie slices ``(label, value, role, workspace_or_none)`` and a ``workspace -> role`` map."""
    metric_mode = "tokens" if sort_by == "recent" else sort_by
    items = [(entry, _metric_of(entry, metric_mode)) for entry in ranked]
    items = [(entry, value) for entry, value in items if value > 0]
    if not items:
        return [], {}
    slices: list[tuple[str, int, str, str | None]] = []
    roles: dict[str, str] = {}
    if len(items) <= MAX_PIE_SLICES + 1:
        for idx, (entry, value) in enumerate(items):
            role = f"pie{idx}"
            slices.append((workspace_display_path(entry.workspace), value, role, entry.workspace))
            roles[entry.workspace] = role
    else:
        for idx, (entry, value) in enumerate(items[:MAX_PIE_SLICES]):
            role = f"pie{idx}"
            slices.append((workspace_display_path(entry.workspace), value, role, entry.workspace))
            roles[entry.workspace] = role
        other_total = sum(value for _, value in items[MAX_PIE_SLICES:])
        other_count = len(items) - MAX_PIE_SLICES
        slices.append((f"Other ({other_count})", other_total, "pie_other", None))
        for entry, _ in items[MAX_PIE_SLICES:]:
            roles[entry.workspace] = "pie_other"
    return slices, roles


def donut_chart(
    slices: Sequence[tuple[str, int, str, str | None]],
    *,
    center_text: str = "",
    cols: int = 18,
    rows: int = 9,
) -> list[Line]:
    """Render a smooth coloured Braille donut chart of ``slices``.

    Each terminal cell is a 2x4 Braille dot grid, matching standard ~1:2 terminal character
    aspect ratios so the ring reads as a clean circle. ``center_text`` is centred inside the
    hollow core when it is ASCII and at most ``cols - 10`` columns wide (8 columns for the
    default 18-column donut).
    """
    positive = [item for item in slices if item[1] > 0]
    total = sum(value for _, value, _, _ in positive)
    if total <= 0 or cols < 6 or rows < 4:
        return []
    # Cumulative angle boundaries in [0.0, 1.0), starting at 12 o'clock clockwise.
    bounds: list[tuple[float, str]] = []
    acc = 0.0
    for _, value, role, _ in positive:
        acc += value / total
        bounds.append((acc, role))

    def role_at(angle: float) -> str:
        for upper, role in bounds:
            if angle < upper:
                return role
        return bounds[-1][1]

    px_w = cols * 2
    px_h = rows * 4
    cx = (px_w - 1) / 2.0
    cy = (px_h - 1) / 2.0
    r_out = min(px_w, px_h) / 2.0 - 1.0
    r_in = r_out * 0.52

    center_row = rows // 2
    label = center_text if center_text.isascii() and display_width(center_text) <= max(0, cols - 10) else ""
    label_start = (cols - len(label)) // 2 if label else -1
    label_end = label_start + len(label) if label else -1

    lines: list[Line] = []
    for row in range(rows):
        cells: list[tuple[str, str]] = []
        for col in range(cols):
            if label and row == center_row and label_start <= col < label_end:
                cells.append((label[col - label_start], "value"))
                continue
            mask = 0
            votes: dict[str, int] = {}
            for dx in (0, 1):
                for dy in (0, 1, 2, 3):
                    px = col * 2 + dx - cx
                    py = row * 4 + dy - cy
                    dist = math.hypot(px, py)
                    if r_in <= dist <= r_out:
                        mask |= _BRAILLE_BITS[dx][dy]
                        angle = (math.atan2(px, -py) % (2.0 * math.pi)) / (2.0 * math.pi)
                        slice_role = role_at(angle)
                        votes[slice_role] = votes.get(slice_role, 0) + 1
            if mask:
                best_role = max(votes.items(), key=lambda pair: pair[1])[0]
                cells.append((chr(0x2800 | mask), best_role))
            else:
                cells.append((" ", "text"))
        # Coalesce adjacent cells sharing the same role into one span for crisp painting.
        merged: Line = []
        for ch, role in cells:
            if merged and merged[-1][1] == role:
                merged[-1] = (merged[-1][0] + ch, role)
            else:
                merged.append((ch, role))
        lines.append(merged)
    return lines


def stacked_share_bar(slices: Sequence[tuple[str, int, str, str | None]], width: int) -> Line:
    """Render a full-width horizontal segmented share bar for narrow terminals."""
    total = sum(value for _, value, _, _ in slices)
    if total <= 0 or width <= 0:
        return []
    # Give every positive slice at least one cell if room allows, then distribute the rest proportionally.
    raw = [value / total * width for _, value, _, _ in slices]
    widths = [max(1, int(share)) if value > 0 else 0 for (_, value, _, _), share in zip(slices, raw, strict=True)]
    while sum(widths) > width:
        widest = max(range(len(widths)), key=lambda i: widths[i])
        if widths[widest] <= 0:
            break
        widths[widest] -= 1
    while sum(widths) < width and slices:
        remainders = [raw[i] - widths[i] for i in range(len(widths))]
        best = max(range(len(widths)), key=lambda i: remainders[i])
        widths[best] += 1
    return [("\u2588" * cells, role) for (_, _, role, _), cells in zip(slices, widths, strict=True) if cells > 0]


def ranked_workspaces(ledger: GlobalUsage, sort_by: str = "tokens") -> list[WorkspaceTotals]:
    """Return ``ledger.workspaces`` ordered by ``sort_by``."""
    return sorted(ledger.workspaces, key=lambda entry: _workspace_sort_key(entry, sort_by))


def _workspace_table_layout(
    width: int, rank_w: int = 2, natural_name: int = 24
) -> tuple[int, int, bool, bool, bool, bool]:
    """Return ``(name_room, bar_width, show_io, show_cache, show_sess, show_updated)`` fitting ``width``."""
    show_updated = width >= 98
    show_sess = width >= 88
    show_io = width >= 78
    show_cache = width >= 58

    def fixed_cols(bar_w: int) -> int:
        # pointer(2) + rank(rank_w) + space(1) + dot+space(2) + gap(2) + share + gap(2) + total
        cols = (rank_w + 5) + 2 + (bar_w + 1 if bar_w else 0) + 6 + 2 + NUMBER
        if show_io:
            cols += 2 * (NUMBER + 2)
        if show_cache:
            cols += SHARE + 2
        if show_sess:
            cols += 5 + 2
        if show_updated:
            cols += 6 + 2
        return cols

    desired_name = max(16, min(56, natural_name))
    bar_w = 0
    for candidate in (12, 10, 8, 6, 0):
        if width - fixed_cols(candidate) >= desired_name:
            bar_w = candidate
            break
    else:
        for candidate in (12, 10, 8, 6, 0):
            if width - fixed_cols(candidate) >= 16:
                bar_w = candidate
                break
    avail = max(8, width - fixed_cols(bar_w))
    name_room = min(avail, desired_name) if avail >= desired_name else avail
    return name_room, bar_w, show_io, show_cache, show_sess, show_updated


def workspaces_tab(
    ledger: GlobalUsage,
    width: int,
    *,
    current_workspace: str | None = None,
    scope_tag: str | None = "Global",
    sort_by: str = "tokens",
    selected_index: int | None = None,
) -> tuple[list[Line], list[Line]]:
    """Return the ``Workspaces`` tab: a share donut chart and sleek aligned workspace table."""
    ws_count = len(ledger.workspaces)
    ws_word = "workspace" if ws_count == 1 else "workspaces"
    head: list[Line] = [summary(ledger, label=f"{ws_count} {ws_word}", scope_tag=scope_tag, workspaces=ws_count)]
    if not ledger.workspaces:
        return head, [[("No model replies have been recorded in any workspace yet.", "muted")]]

    ranked = ranked_workspaces(ledger, sort_by)
    metric_mode = "tokens" if sort_by == "recent" else sort_by
    # The recent sort shows a tokens pie, which must be ordered by its own metric rather than activity.
    pie_sort = "tokens" if sort_by == "recent" else sort_by
    pie_ranked = ranked if pie_sort == sort_by else ranked_workspaces(ledger, pie_sort)
    pie_slices, slice_roles = _pie_slices(pie_ranked, pie_sort)
    metric_total = sum(_metric_of(entry, metric_mode) for entry in ranked)
    metric_max = max((_metric_of(entry, metric_mode) for entry in ranked), default=0)

    has_current = current_workspace is not None and any(entry.workspace == current_workspace for entry in ranked)
    note_parts = [f"{len(ranked)} active {ws_word}"]
    if has_current:
        note_parts.append("* current")
    body = _pie_section(
        pie_slices,
        metric_total,
        width,
        title=f"Share by workspace ({_metric_unit(metric_mode)})",
        footer_note="  \u00b7  ".join(note_parts),
        highlight_key=current_workspace,
        truncate_tail=True,
    )

    rank_w = max(2, len(str(len(ranked))))
    natural_name = max(
        (
            display_width(workspace_display_path(entry.workspace))
            + (2 if current_workspace is not None and entry.workspace == current_workspace else 0)
            for entry in ranked
        ),
        default=16,
    )
    name_room, bar_w, show_io, show_cache, show_sess, show_updated = _workspace_table_layout(
        width, rank_w, natural_name
    )
    share_col = (bar_w + 1 if bar_w else 0) + 6

    def col_head(label: str, col_w: int, sort_key: str, *, default_role: str = "subtle") -> tuple[str, str]:
        active = sort_by == sort_key
        text = f"{label}\u25bc" if active and display_width(label) + 1 <= col_w else label
        return (fit(text, col_w, right=True), "accent" if active else default_role)

    header: Line = [
        (f"  {'#':>{rank_w}}   ", "muted"),
        (fit("Workspace", name_room), "subtle"),
        ("  ", "text"),
        (fit("Share", share_col, right=True), "subtle"),
        ("  ", "text"),
        col_head("Total", NUMBER, "tokens"),
    ]
    if show_io:
        header.extend((("  ", "text"), col_head("Input", NUMBER, "input", default_role="input_label")))
        header.extend((("  ", "text"), col_head("Output", NUMBER, "output", default_role="output_label")))
    if show_cache:
        header.extend((("  ", "text"), (fit("Cached", SHARE, right=True), "cached_label")))
    if show_sess:
        header.extend((("  ", "text"), col_head("Sess", 5, "sessions", default_role="subtle")))
    if show_updated:
        header.extend((("  ", "text"), col_head("Date", 6, "recent", default_role="muted")))

    table_w = min(width, line_width(header))
    body.append(header)
    body.append([(FINE_EMPTY * table_w, "track")])

    for idx, entry in enumerate(ranked):
        rank = idx + 1
        is_selected = selected_index is not None and idx == selected_index
        is_current = current_workspace is not None and entry.workspace == current_workspace
        dot_role = slice_roles.get(entry.workspace, "muted")
        rank_role = "rank_top" if rank == 1 else "accent" if rank == 2 else "muted"
        display = workspace_display_path(entry.workspace)
        path_budget = max(4, name_room - (2 if is_current else 0))
        shown_path = tail_text(display, path_budget) if display_width(display) > path_budget else display
        used_name = display_width(shown_path) + (2 if is_current else 0)
        name_pad = " " * max(0, name_room - used_name)

        metric_val = _metric_of(entry, metric_mode)
        pct = f"{metric_val / metric_total * 100:4.1f}%" if metric_total > 0 else " 0.0%"
        pointer = "\u25b8 " if is_selected else "  "
        row: Line = [
            (pointer, "accent" if is_selected else "text"),
            (f"{rank:>{rank_w}} ", rank_role),
            ("\u25cf ", dot_role),
            (shown_path, "heading" if (is_current or is_selected) else "text"),
        ]
        if is_current:
            row.append((" *", "accent"))
        row.append((name_pad + "  ", "text"))
        if bar_w:
            row.extend(fine_meter(metric_val, metric_max, bar_w, dot_role))
            row.append((" ", "text"))
        row.extend(
            [
                (f"{pct:>6}", "accent" if (rank == 1 or is_current or is_selected) else "subtle"),
                ("  ", "text"),
                (f"{compact(entry.tokens.total_tokens):>{NUMBER}}", "value"),
            ]
        )
        if show_io:
            row.extend(
                [
                    ("  ", "text"),
                    (
                        f"{compact(entry.tokens.input_tokens):>{NUMBER}}",
                        "text" if entry.tokens.input_tokens else "muted",
                    ),
                    ("  ", "text"),
                    (
                        f"{compact(entry.tokens.output_tokens):>{NUMBER}}",
                        "text" if entry.tokens.output_tokens else "muted",
                    ),
                ]
            )
        if show_cache:
            row.extend(
                [
                    ("  ", "text"),
                    (
                        f"{percent(entry.tokens.cache_share):>{SHARE}}",
                        "cached_value" if entry.tokens.cache_share else "muted",
                    ),
                ]
            )
        if show_sess:
            row.extend([("  ", "text"), (f"{entry.sessions:>5}", "subtle")])
        if show_updated:
            date_str = _stamp(entry.updated.astimezone(), 6).strip() if entry.updated is not None else "\u2014"
            row.extend([("  ", "text"), (f"{date_str:>6}", "muted")])
        if is_selected:
            row = [(text, f"sel:{role}") for text, role in row]
        body.append(row)

    return head, body


def _pie_section(
    slices: Sequence[tuple[str, int, str, str | None]],
    total: int,
    width: int,
    *,
    title: str,
    footer_note: str,
    center_text: str | None = None,
    highlight_key: str | None = None,
    truncate_tail: bool = True,
    format_value: Callable[[int], str] = compact,
    value_width: int = 6,
) -> list[Line]:
    """Render a side-by-side Braille donut + legend on wide screens, or a stacked share bar on narrow ones."""
    if not slices or total <= 0:
        return []
    body: list[Line] = []
    if width >= 62:
        donut = donut_chart(
            slices, center_text=center_text if center_text is not None else compact(total), cols=18, rows=9
        )
        legend_lines = _pie_legend_lines(
            slices,
            total,
            max(16, width - 24),
            title=title,
            footer_note=footer_note,
            highlight_key=highlight_key,
            truncate_tail=truncate_tail,
            format_value=format_value,
            value_width=value_width,
        )
        total_rows = max(len(donut), len(legend_lines))
        for idx in range(total_rows):
            row_line: Line = [("  ", "text")]
            if idx < len(donut):
                row_line.extend(donut[idx])
            else:
                row_line.append((" " * 18, "text"))
            if idx < len(legend_lines):
                row_line.append(("   ", "text"))
                row_line.extend(legend_lines[idx])
            body.append(row_line)
    else:
        bar_width = max(8, width - 2)
        body.append([(" ", "text"), *stacked_share_bar(slices, bar_width)])
        body.append([])
        body.extend(
            _pie_legend_lines(
                slices,
                total,
                max(12, width - 2),
                title=title,
                footer_note=footer_note,
                highlight_key=highlight_key,
                truncate_tail=truncate_tail,
                format_value=format_value,
                value_width=value_width,
            )
        )
    body.append([])
    return body


def _pie_legend_lines(
    slices: Sequence[tuple[str, int, str, str | None]],
    total: int,
    room: int,
    *,
    title: str,
    footer_note: str,
    highlight_key: str | None = None,
    truncate_tail: bool = True,
    format_value: Callable[[int], str] = compact,
    value_width: int = 6,
) -> list[Line]:
    lines: list[Line] = [[(title, "subtle")]]
    has_highlight = highlight_key is not None and any(key == highlight_key for _, _, _, key in slices)
    suffix_room = 2 if has_highlight else 0
    # Reserve columns for "● " (2) + "  " + pct (6) + "  " + val + optional " *" (2),
    # and give long workspace/model names generous room whenever the terminal allows.
    max_name = max(8, room - (2 + 2 + 6 + 2 + value_width + suffix_room))
    natural = max((display_width(label) for label, _, _, _ in slices), default=8)
    name_budget = min(max_name, max(12, min(52, natural)))
    for label, value, role, key in slices:
        is_highlighted = highlight_key is not None and key == highlight_key
        pct = f"{value / total * 100:5.1f}%"
        val = f"{format_value(value):>{value_width}}"
        if display_width(label) > name_budget:
            shown = tail_text(label, name_budget) if truncate_tail else truncate(label, name_budget, ellipsis=ELLIPSIS)
        else:
            shown = label
        padded = shown + " " * max(0, name_budget - display_width(shown))
        row: Line = [
            ("\u25cf ", role),
            (padded, "heading" if is_highlighted else "text"),
            (f"  {pct}", "accent" if is_highlighted else "subtle"),
            (f"  {val}", "value"),
        ]
        if is_highlighted:
            row.append((" *", "accent"))
        lines.append(row)
    lines.append([(footer_note, "muted")])
    return lines
