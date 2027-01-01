"""The page ``/usage`` opens: where the tokens went, by model, by session, and by day."""

from __future__ import annotations

import asyncio
import colorsys
import math
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, timedelta

from zettcode.presenters import usage_charts as charts
from zettcode.sdk.external_quotas import HarnessQuota, QuotaGroup, QuotaWindow
from zettcode.sdk.translation import (
    TIME_WINDOWS,
    slice_global_usage,
    slice_workspace_usage,
    workspace_usage_for,
)
from zettcode.sdk.types import GlobalUsage, SessionTotals, Totals, WorkspaceTotals, WorkspaceUsage
from zettcode.tui import ELLIPSIS, KeyEvent, MouseAction, MouseEvent, Span, Style, Theme, Widget
from zettcode.tui.render import (
    blend,
    character_width,
    display_width,
    parse_hex,
    relative_luminance,
    truncate,
    wrap_columns,
    wrap_words,
)
from zettcode.tui.widgets.chrome import (
    KeyHint,
    TabHitbox,
    TabItem,
    draw_key_footer,
    draw_rule,
    draw_tab_bar,
    tail_text,
)

#: The single-workspace tabs, in the order Tab walks through them.
TABS = ("Models", "Sessions", "Calendar")

#: The tabs when global multi-workspace data is available.
ALL_TABS = ("Models", "Sessions", "Calendar", "All Models", "Workspaces")

#: Rows above the body: a blank, the title, the tabs, and the totals.
HEAD_ROWS = 4

#: How far a mouse-wheel notch moves the body.
WHEEL_ROWS = 3

#: Shade of each calendar level, as how far it sits from the page colour towards the busiest day's colour.
#: The first level starts well clear of the empty cell, as GitHub's does: an active day must not read as
#: a quiet one, on a dark page least of all, where a faint blend vanishes into the background. The steps
#: still grow towards the top, so the busiest days pull away from the ones below them. They are wide at the
#: bottom (a pale green was hard to tell from the level above it) and narrow at the top.
HEAT = (0.0, 0.45, 0.65, 0.83, 1.0)

#: How far the calendar's colour sits between the palette's warning yellow (0) and its orange, the write colour (1):
#: an orange-gold that no other part of the page uses for data, and one every palette defines.
HEAT_ORANGE = 0.5

#: How the busiest day deepens the accent: more saturation and less lightness, so the top of
#: the ramp reads as a deeper colour than the accent the rest of the page draws.
DEEPER_SATURATION = 1.25
DEEPER_LIGHTNESS = 0.88


def deepened_accent(colour: str) -> str:
    """Return ``colour`` deeper and more saturated: the shade of the busiest calendar day.

    The ramp runs from the page towards this shade rather than towards the colour itself, so
    the four levels spread over a wider range and the top one is deeper than anything else on
    the page. A colour that cannot be parsed is returned unchanged, as :func:`blend` does.
    """
    rgb = parse_hex(colour)
    if rgb is None:
        return colour
    hue, lightness, saturation = colorsys.rgb_to_hls(*(channel / 255 for channel in rgb))
    deepened = colorsys.hls_to_rgb(hue, lightness * DEEPER_LIGHTNESS, min(1.0, saturation * DEEPER_SATURATION))
    return "#" + "".join(f"{round(channel * 255):02x}" for channel in deepened)


def heat_colour(theme: Theme) -> str:
    """Return the colour of the busiest calendar day in a palette: a deepened orange-gold.

    The calendar used to be shades of the accent, and the accent is a green made for text on a dark page; its four
    levels sat close together and close to the empty cell. An orange-gold is told apart from the grey of an empty
    day and from its own neighbours, and it takes nothing from the green the rest of the page draws.
    """
    return deepened_accent(blend(theme.warning, theme.tools.write, HEAT_ORANGE))


def _split_line(line: charts.Line, width: int) -> list[charts.Line]:
    """Split one styled line into rows of at most ``width`` columns, never mid-character."""
    width = max(1, width)
    rows: list[charts.Line] = []
    row: charts.Line = []
    used = 0
    for text, role in line:
        span_w = display_width(text)
        if used + span_w <= width:
            if row and row[-1][1] == role:
                row[-1] = (row[-1][0] + text, role)
            else:
                row.append((text, role))
            used += span_w
            continue
        for character in text:
            step = character_width(character)
            if used and used + step > width:
                rows.append(row)
                row = []
                used = 0
            if row and row[-1][1] == role:
                row[-1] = (row[-1][0] + character, role)
            else:
                row.append((character, role))
            used += step
    if row or not rows:
        rows.append(row)
    return rows


def _truncate_line(line: charts.Line, width: int) -> charts.Line:
    """Clamp one styled line to ``width`` columns, marking the cut with an ellipsis."""
    if width <= 0:
        return []
    if charts.line_width(line) <= width:
        return list(line)
    suffix = ELLIPSIS if display_width(ELLIPSIS) <= width else ""
    remaining = width - display_width(suffix)
    clipped: charts.Line = []
    last_role = "muted"
    for text, role in line:
        kept: list[str] = []
        used = 0
        for character in text:
            step = character_width(character)
            if used + step > remaining:
                break
            kept.append(character)
            used += step
        piece = "".join(kept)
        if piece:
            clipped.append((piece, role))
            last_role = role
            remaining -= used
        if len(piece) < len(text) or remaining <= 0:
            break
    if suffix:
        clipped.append((suffix, last_role))
    return clipped


def _clip_lines(lines: Sequence[charts.Line], limit: int, width: int) -> list[charts.Line]:
    """Keep at most ``limit`` lines, marking a cut after the last one with an ellipsis."""
    if limit <= 0:
        return []
    if len(lines) <= limit:
        return list(lines)
    kept = list(lines[: limit - 1])
    last = list(lines[limit - 1])
    if charts.line_width(last) + display_width(ELLIPSIS) <= width:
        last.append((ELLIPSIS, "muted"))
    else:
        last = _truncate_line(last, width)
    kept.append(last)
    return kept


def _wrap_chunks(
    prefix: charts.Line,
    chunks: Sequence[charts.Line],
    width: int,
    *,
    sep: Sequence[tuple[str, str]] = (("  ", "text"),),
    indent: str = "  ",
) -> list[charts.Line]:
    """Flow ``chunks`` after ``prefix`` into lines fitting ``width`` columns.

    A chunk too wide for a row after ``indent`` is split across rows instead of being clipped, so a
    long model id or path stays readable at narrow widths.
    """
    width = max(1, width)
    indent_text = indent if display_width(indent) < width else ""
    indent_w = display_width(indent_text)
    sep_w = charts.line_width(sep)
    lines: list[charts.Line] = []
    current: charts.Line = list(prefix)
    used = charts.line_width(current)
    has_chunk = False

    def flush() -> None:
        nonlocal current, used, has_chunk
        lines.append(current)
        current, used, has_chunk = [], 0, False

    def start_indented() -> None:
        nonlocal current, used, has_chunk
        current = [(indent_text, "text")] if indent_text else []
        used = indent_w
        has_chunk = False

    for chunk in chunks:
        if charts.line_width(chunk) == 0:
            continue
        chunk_w = charts.line_width(chunk)
        pieces = [chunk] if chunk_w <= width - indent_w else _split_line(chunk, max(1, width - indent_w))
        for idx, piece in enumerate(pieces):
            piece_w = charts.line_width(piece)
            if idx == 0:
                gap = sep_w if has_chunk else 0
                if used + gap + piece_w <= width:
                    if has_chunk:
                        current.extend(sep)
                        used += sep_w
                    current.extend(piece)
                    used += piece_w
                    has_chunk = True
                    continue
                if current:
                    flush()
                start_indented()
                current.extend(piece)
                used += piece_w
                has_chunk = True
                continue
            if current:
                flush()
            start_indented()
            current.extend(piece)
            used += piece_w
            has_chunk = True
    if current:
        lines.append(current)
    return lines


def _responsive_summary(
    ledger: WorkspaceUsage | GlobalUsage,
    width: int,
    *,
    label: str = "All models",
    scope_tag: str | None = None,
    workspaces: int | None = None,
) -> list[charts.Line]:
    """Return the totals strip on one line when it fits, or wrapped cleanly across two lines on narrow screens."""
    full = charts.summary(ledger, label=label, scope_tag=scope_tag, workspaces=workspaces)
    if charts.line_width(full) <= width:
        return [full]
    total = ledger.total
    prefix: charts.Line = []
    if scope_tag is not None:
        badge_role = "scope_global" if workspaces is not None else "scope_ws"
        prefix.extend(((f" {scope_tag} ", badge_role), (" ", "text")))
    else:
        prefix.append(("\u25c6 ", "accent"))
    prefix_w = charts.line_width(prefix)
    token_text = f"{charts.compact(total.total_tokens)} tokens"
    chunks: list[charts.Line] = [
        [(f"\u2191 in {charts.compact(total.input_tokens)}", "input")],
        [(f"\u2193 out {charts.compact(total.output_tokens)}", "output")],
        [(f"\u26a1 cached {charts.percent(total.cache_share)}", "cached")],
        [(f"{total.requests:,} req \u00b7 {len(ledger.sessions)} sessions", "subtle")],
    ]
    label_cap = width - prefix_w - 2 - display_width(token_text)
    if label_cap >= 4:
        shown_label = tail_text(label, label_cap) if display_width(label) > label_cap else label
        first: charts.Line = [*prefix, (shown_label, "heading"), (f"  {token_text}", "value")]
    else:
        # The badge leaves no room for label and total together: the total starts the wrapped figures.
        label_cap = max(4, width - prefix_w)
        shown_label = tail_text(label, label_cap) if display_width(label) > label_cap else label
        first = [*prefix, (shown_label, "heading")]
        chunks.insert(0, [(token_text, "value")])
    return [first, *_wrap_chunks([("  ", "text")], chunks, width, indent="  ")]


def _responsive_pie_legend(
    slices: Sequence[tuple[str, int, str, str | None]],
    total: int,
    room: int,
    *,
    title: str,
    footer_note: str,
    highlight_key: str | None = None,
    truncate_tail: bool = True,
    format_value: Callable[[int], str] = charts.compact,
    value_width: int = 6,
) -> list[charts.Line]:
    """Render a pie legend that grows its label column to use full available ``room``."""
    lines: list[charts.Line] = [[(title, "subtle")]]
    has_highlight = highlight_key is not None and any(key == highlight_key for _, _, _, key in slices)
    suffix_room = 2 if has_highlight else 0
    max_name = max(8, room - (2 + 2 + 6 + 2 + value_width + suffix_room))
    natural = max((display_width(label) for label, _, _, _ in slices), default=8)
    name_budget = min(max_name, max(12, natural))
    for label, value, role, key in slices:
        is_highlighted = highlight_key is not None and key == highlight_key
        pct = f"{value / total * 100:5.1f}%"
        val = f"{format_value(value):>{value_width}}"
        if display_width(label) > name_budget:
            shown = tail_text(label, name_budget) if truncate_tail else truncate(label, name_budget, ellipsis=ELLIPSIS)
        else:
            shown = label
        padded = shown + " " * max(0, name_budget - display_width(shown))
        row: charts.Line = [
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


def _responsive_pie_section(
    slices: Sequence[tuple[str, int, str, str | None]],
    total: int,
    width: int,
    *,
    title: str,
    footer_note: str,
    center_text: str | None = None,
    highlight_key: str | None = None,
    truncate_tail: bool = True,
    format_value: Callable[[int], str] = charts.compact,
    value_width: int = 6,
) -> list[charts.Line]:
    """Render donut + full-width legend on wide screens, or stacked bar + legend on narrow ones."""
    if not slices or total <= 0:
        return []
    body: list[charts.Line] = []
    if width >= 62:
        donut = charts.donut_chart(
            slices, center_text=center_text if center_text is not None else charts.compact(total), cols=18, rows=9
        )
        legend_lines = _responsive_pie_legend(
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
            row_line: charts.Line = [("  ", "text")]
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
        body.append([(" ", "text"), *charts.stacked_share_bar(slices, bar_width)])
        body.append([])
        body.extend(
            _responsive_pie_legend(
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


def _format_quota_pct(used: float) -> str:
    """Format consumed quota percentage in 4 columns without rounding tiny use to 0% or sub-100% to 100%."""
    clamped = max(0.0, min(100.0, used))
    if clamped <= 0.0:
        pct = 0
    elif clamped < 1.0:
        pct = 1
    elif 99.0 < clamped < 100.0:
        pct = 99
    else:
        pct = round(clamped)
    return f"{pct:3d}%"


def _format_quota_reset(resets_at: float | None, now_epoch: float) -> str:
    """Return a compact reset countdown (at most 6 columns): ``1h 46m``, ``2d 10h``, ``42m``, ``now``, or ``""``."""
    if resets_at is None or not math.isfinite(resets_at) or resets_at <= 0:
        return ""
    remaining = resets_at - now_epoch
    if remaining <= 0:
        return "now"
    if remaining < 60:
        return "<1m"
    if remaining < 3600:
        return f"{max(1, round(remaining / 60))}m"
    if remaining < 86_400:
        hours = int(remaining // 3600)
        mins = int((remaining % 3600) // 60)
        return f"{hours}h {mins:02d}m" if mins > 0 and hours < 10 else f"{hours}h"
    days = int(remaining // 86_400)
    hours = int((remaining % 86_400) // 3600)
    return f"{days}d {hours}h" if hours > 0 and days < 10 else f"{days}d"


def _quota_bar_role(window: QuotaWindow) -> str:
    if window.status == "rejected" or window.used_percent >= 90.0:
        return "quota_hot"
    if window.status == "warning" or window.used_percent >= 75.0:
        return "output"
    return "cached"


def _quota_row_label(quota: HarnessQuota, group: QuotaGroup, *, multi_group: bool) -> str:
    base = f"{quota.title} ({quota.plan})" if quota.plan else quota.title
    gname = group.name.strip()
    redundant = gname.lower() in ("", quota.title.lower(), quota.harness.lower(), "all models", "default")
    if multi_group and not redundant:
        return f"{base} \u00b7 {gname}"
    if not redundant and gname.lower() not in base.lower():
        return f"{base} \u00b7 {gname}"
    return base


def _responsive_quota_section(
    quotas: Sequence[HarnessQuota],
    width: int,
    *,
    now_epoch: float | None = None,
) -> list[charts.Line]:
    """Render logged-in 5h & weekly account quotas side-by-side on wide screens or stacked when narrow.

    Returns ``[]`` when no logged-in account has a 5h or weekly quota window, leaving the page unchanged.
    """
    rows_data: list[tuple[str, str, QuotaGroup]] = []
    dot_roles = ("pie0", "pie1", "pie2", "pie3", "pie4", "pie5")
    for q_idx, quota in enumerate(quotas):
        valid_groups = [grp for grp in quota.groups if grp.five_hour is not None or grp.weekly is not None]
        if not valid_groups:
            continue
        dot_role = dot_roles[q_idx % len(dot_roles)]
        multi = len(valid_groups) > 1
        for grp in valid_groups:
            rows_data.append((_quota_row_label(quota, grp, multi_group=multi), dot_role, grp))
    if not rows_data or width <= 0:
        return []

    current_epoch = time.time() if now_epoch is None else now_epoch
    lines: list[charts.Line] = [_truncate_line([("  Account quota (used)", "subtle")], width)]

    if width >= 76:
        show_reset = width >= 84
        reset_cols = 8 if show_reset else 0  # "  " + 6-col countdown
        natural_label = max((display_width(lbl) for lbl, _, _ in rows_data), default=14)
        bar_w = 8
        for cand in (16, 14, 12, 10, 8):
            win_cols = 3 + cand + 5 + reset_cols
            needed = 4 + 2 * win_cols + 3 + 2
            if width - needed >= min(max(16, natural_label), 32):
                bar_w = cand
                break
        win_cols = 3 + bar_w + 5 + reset_cols
        avail_label = max(10, width - (4 + 2 * win_cols + 3 + 2))
        label_room = min(avail_label, max(natural_label + 2, 22))

        def _window_cells(tag: str, win: QuotaWindow | None) -> charts.Line:
            if win is None:
                return [(f"{tag:<3}", "muted"), (charts.fit("\u2014", win_cols - 3), "muted")]
            role = _quota_bar_role(win)
            scaled = round(max(0.0, min(100.0, win.used_percent)) * 10)
            spans: charts.Line = [
                (f"{tag:<3}", "subtle"),
                *charts.fine_meter(scaled, 1000, bar_w, role, curve=1.0),
                (f" {_format_quota_pct(win.used_percent)}", role if win.used_percent >= 75.0 else "value"),
            ]
            if show_reset:
                rst = _format_quota_reset(win.resets_at, current_epoch) or "\u2014"
                spans.append((f"  {charts.fit(rst, 6, right=True)}", "muted"))
            return spans

        for label, dot_role, grp in rows_data:
            shown = truncate(label, label_room, ellipsis=ELLIPSIS) if display_width(label) > label_room else label
            pad = " " * max(0, label_room - display_width(shown))
            line: charts.Line = [
                ("  ", "text"),
                ("\u25cf ", dot_role),
                (shown, "heading"),
                (pad + "  ", "text"),
                *_window_cells("5h", grp.five_hour),
                ("   ", "text"),
                *_window_cells("7d", grp.weekly),
            ]
            lines.append(_truncate_line(line, width))
        lines.append([])
        return lines

    # Narrow / compact layout (< 76 cols, safe down to width = 1).
    for label, dot_role, grp in rows_data:
        lines.append(_truncate_line([("  ", "text"), ("\u25cf ", dot_role), (label, "heading")], width))
        for tag, win in (("5h", grp.five_hour), ("7d", grp.weekly)):
            if win is None:
                continue
            role = _quota_bar_role(win)
            pct_str = _format_quota_pct(win.used_percent)
            rst = _format_quota_reset(win.resets_at, current_epoch)
            if width >= 36:
                bar_w = max(6, min(14, width - 24))
                scaled = round(max(0.0, min(100.0, win.used_percent)) * 10)
                w_line: charts.Line = [
                    ("    ", "text"),
                    (f"{tag:<3}", "subtle"),
                    *charts.fine_meter(scaled, 1000, bar_w, role, curve=1.0),
                    (f" {pct_str}", role if win.used_percent >= 75.0 else "value"),
                ]
                if rst:
                    w_line.append((f"  {rst}", "muted"))
                lines.append(_truncate_line(w_line, width))
            else:
                compact_piece = f"{tag} {pct_str.strip()}"
                w_line = [("  ", "text"), (compact_piece, role)]
                if rst:
                    w_line.append((f" {rst}", "muted"))
                lines.append(_truncate_line(w_line, width))
    lines.append([])
    return lines


def _responsive_telemetry_strip(total: Totals, width: int) -> list[charts.Line]:
    """Wrap cache/timing telemetry cleanly when narrow instead of clipping at the right edge."""
    lines: list[charts.Line] = []
    if (
        total.cache_reported
        and total.input_tokens > 0
        and (total.cache_read_tokens > 0 or total.cache_write_tokens > 0)
    ):
        read_pct = total.cache_read_tokens / total.input_tokens * 100
        write_pct = total.cache_write_tokens / total.input_tokens * 100
        fresh_pct = max(0.0, 100.0 - read_pct - write_pct)
        cache_bar_w = max(10, min(28, width // 4)) if width >= 60 else 10
        cache_slices = [
            ("Read", total.cache_read_tokens, "cached", None),
            ("Write", total.cache_write_tokens, "output", None),
            ("Fresh", total.uncached_input_tokens, "track", None),
        ]
        bar_spans = charts._fine_stacked_bar(cache_slices, cache_bar_w)
        chunks: list[charts.Line] = [
            [(f"Read {read_pct:.1f}%", "cached")],
            [(f"Write {write_pct:.1f}%", "output" if total.cache_write_tokens > 0 else "muted")],
            [(f"Fresh {fresh_pct:.1f}%", "subtle")],
        ]
        lines.extend(
            _wrap_chunks(
                [("  Cache   ", "muted"), *bar_spans, ("  ", "text")],
                chunks,
                width,
                sep=[(" \u00b7 ", "muted")],
                indent="          ",
            )
        )
    has_timing = total.duration_ns > 0 or total.avg_ttft_s is not None or total.tokens_per_second is not None
    if has_timing:
        items: list[charts.Line] = []
        if total.duration_ns > 0:
            items.append([(f"{charts.format_duration(total.duration_s)} total", "value")])
        if total.reasoning_duration_ns > 0:
            items.append([(f"{charts.format_duration(total.reasoning_duration_s)} thinking", "reasoning")])
        if total.avg_ttft_s is not None:
            items.append([(f"avg TTFT {charts.format_duration(total.avg_ttft_s)}", "accent")])
        if total.tokens_per_second is not None:
            items.append([(f"{charts.format_speed(total.tokens_per_second)} decode", "input")])
        lines.extend(
            _wrap_chunks([("  Timing  ", "muted")], items, width, sep=[(" \u00b7 ", "muted")], indent="          ")
        )
    if lines:
        lines.append([])
    return lines


def _responsive_models_tab(
    ledger: WorkspaceUsage | GlobalUsage,
    width: int,
    *,
    scope_label: str = "All models",
    scope_tag: str | None = None,
    workspaces: int | None = None,
    sort_by: str = "tokens",
    quotas: Sequence[HarnessQuota] = (),
    now_epoch: float | None = None,
) -> tuple[list[charts.Line], list[charts.Line]]:
    """Render ``Models``/``All Models`` filling full width with overflow detail rows when columns narrow."""
    head = _responsive_summary(ledger, width, label=scope_label, scope_tag=scope_tag, workspaces=workspaces)
    quota_lines = _responsive_quota_section(quotas, width, now_epoch=now_epoch)
    if not ledger.models:
        empty_msg = (
            "No model replies have been recorded in any workspace yet."
            if workspaces is not None
            else "No model replies have been recorded in this workspace yet."
        )
        return head, [*quota_lines, *[[(row, "muted")] for row in wrap_words(empty_msg, max(12, width))]]

    ranked = sorted(
        ((entry.model, entry.tokens) for entry in ledger.models),
        key=lambda item: charts._model_sort_key(item, sort_by),
    )
    pie_mode = sort_by
    if pie_mode in ("time", "speed") and sum(charts._model_metric(tally, pie_mode) for _, tally in ranked) <= 0:
        pie_mode = "tokens"
    pie_ranked = (
        ranked if pie_mode == sort_by else sorted(ranked, key=lambda item: charts._model_sort_key(item, pie_mode))
    )
    pie_slices, slice_roles = charts._model_pie_slices(pie_ranked, pie_mode)
    metric_total = sum(charts._model_metric(tally, pie_mode) for _, tally in ranked)
    metric_max = max((charts._model_metric(tally, pie_mode) for _, tally in ranked), default=0)
    model_word = "model" if len(ranked) == 1 else "models"
    scope_note = (
        f"{len(ranked)} {model_word} across {workspaces} workspaces"
        if workspaces is not None
        else f"{len(ranked)} {model_word} in this workspace"
    )
    if pie_mode == "time":
        center_label = charts.format_duration(metric_total / 1000.0)
        format_value: Callable[[int], str] = charts._format_duration_metric
        value_width = 6
    elif pie_mode == "speed":
        timed_output = sum(tally.timed_output_tokens for _, tally in ranked)
        timed_ns = sum(tally.timed_duration_ns for _, tally in ranked)
        aggregate_speed = timed_output / (timed_ns / 1_000_000_000) if timed_ns > 0 and timed_output > 0 else None
        center_label = charts.format_speed(aggregate_speed)
        format_value = charts._format_speed_metric
        value_width = 7
    else:
        center_label = charts.compact(metric_total)
        format_value = charts.compact
        value_width = 6

    body = [
        *quota_lines,
        *_responsive_pie_section(
            pie_slices,
            metric_total,
            width,
            title=f"Share by model ({charts._model_metric_unit(pie_mode)})",
            footer_note=scope_note,
            center_text=center_label,
            truncate_tail=False,
            format_value=format_value,
            value_width=value_width,
        ),
    ]
    body.extend(_responsive_telemetry_strip(ledger.total, width))

    has_timing = any(
        tally.duration_ns > 0 or tally.avg_ttft_s is not None or tally.tokens_per_second is not None
        for _, tally in ranked
    )
    rank_w = max(2, len(str(len(ranked))))
    natural_name = max((display_width(name) for name, _ in ranked), default=12)

    show_time = has_timing and width >= 118
    show_perf = has_timing and width >= 102
    show_req = width >= 94
    show_reason = width >= 84
    show_io = width >= 74
    show_cache = width >= 54

    def fixed_cols(bar_w: int) -> int:
        cols = (rank_w + 3) + 2 + (bar_w + 1 if bar_w else 0) + 6 + 2 + charts.NUMBER
        if show_io:
            cols += 2 * (charts.NUMBER + 2)
        if show_cache:
            cols += charts.SHARE + 2
        if show_reason:
            cols += charts.NUMBER + 2
        if show_perf:
            cols += (6 + 2) + (7 + 2)
        if show_time:
            cols += 6 + 2
        if show_req:
            cols += 6 + 2
        return cols

    # Fill available width cleanly: satisfy natural model name first, grow share bar up to 36 cells,
    # and cap name_room when names are short so wide terminals never leave a 100-column empty canyon.
    bar_w = 0
    for candidate in (36, 32, 28, 24, 20, 16, 12, 10, 8, 6, 0):
        if width - fixed_cols(candidate) >= max(16, natural_name):
            bar_w = candidate
            break
    else:
        for candidate in (12, 10, 8, 6, 0):
            if width - fixed_cols(candidate) >= min(max(12, natural_name), 22):
                bar_w = candidate
                break
    avail_name = max(8, width - fixed_cols(bar_w))
    name_room = min(avail_name, max(natural_name + 4, 28))

    def col_head(label: str, col_w: int, sort_key: str, *, default_role: str = "subtle") -> tuple[str, str]:
        active = sort_by == sort_key
        text = f"{label}\u25bc" if active and display_width(label) + 1 <= col_w else label
        return (charts.fit(text, col_w, right=True), "accent" if active else default_role)

    share_col = (bar_w + 1 if bar_w else 0) + 6
    header: charts.Line = [
        (f"{'#':>{rank_w}}   ", "muted"),
        (charts.fit("Model", name_room), "subtle"),
        ("  ", "text"),
        (charts.fit("Share", share_col, right=True), "subtle"),
        ("  ", "text"),
        col_head("Total", charts.NUMBER, "tokens"),
    ]
    if show_io:
        header.extend((("  ", "text"), col_head("Input", charts.NUMBER, "input", default_role="input_label")))
        header.extend((("  ", "text"), col_head("Output", charts.NUMBER, "output", default_role="output_label")))
    if show_cache:
        header.extend((("  ", "text"), (charts.fit("Cached", charts.SHARE, right=True), "cached_label")))
    if show_reason:
        header.extend((("  ", "text"), (charts.fit("Reason", charts.NUMBER, right=True), "subtle")))
    if show_perf:
        header.extend((("  ", "text"), (charts.fit("TTFT", 6, right=True), "muted")))
        header.extend((("  ", "text"), col_head("Speed", 7, "speed", default_role="subtle")))
    if show_time:
        header.extend((("  ", "text"), col_head("Time", 6, "time", default_role="muted")))
    if show_req:
        header.extend((("  ", "text"), col_head("Req", 6, "requests", default_role="muted")))

    table_w = min(width, charts.line_width(header))
    body.append(header)
    body.append([(charts.FINE_EMPTY * table_w, "track")])

    detail_indent = " " * (rank_w + 3)
    for rank, (name, tally) in enumerate(ranked, start=1):
        rank_role = "rank_top" if rank == 1 else "accent" if rank == 2 else "muted"
        dot_role = slice_roles.get(name, "muted")
        metric_val = charts._model_metric(tally, pie_mode)
        pct = f"{metric_val / metric_total * 100:4.1f}%" if metric_total > 0 else " 0.0%"
        name_truncated = display_width(name) > name_room
        shown_name = truncate(name, name_room, ellipsis=ELLIPSIS) if name_truncated else name
        name_pad = " " * max(0, name_room - display_width(shown_name))
        row: charts.Line = [
            (f"{rank:>{rank_w}} ", rank_role),
            ("\u25cf ", dot_role),
            (shown_name, "heading"),
            (name_pad, "text"),
            ("  ", "text"),
        ]
        if bar_w:
            row.extend(charts.fine_meter(metric_val, metric_max, bar_w, dot_role))
            row.append((" ", "text"))
        row.extend(
            [
                (f"{pct:>6}", "accent" if rank == 1 else "subtle"),
                ("  ", "text"),
                (f"{charts.compact(tally.total_tokens):>{charts.NUMBER}}", "value"),
            ]
        )
        if show_io:
            row.extend(
                [
                    ("  ", "text"),
                    (
                        f"{charts.compact(tally.input_tokens):>{charts.NUMBER}}",
                        "text" if tally.input_tokens else "muted",
                    ),
                    ("  ", "text"),
                    (
                        f"{charts.compact(tally.output_tokens):>{charts.NUMBER}}",
                        "text" if tally.output_tokens else "muted",
                    ),
                ]
            )
        if show_cache:
            row.extend(
                [
                    ("  ", "text"),
                    (
                        f"{charts.percent(tally.cache_share):>{charts.SHARE}}",
                        "cached_value" if tally.cache_share else "muted",
                    ),
                ]
            )
        if show_reason:
            reason_text = charts.compact(tally.reasoning_tokens) if tally.reasoning_tokens > 0 else "\u2014"
            row.extend(
                [
                    ("  ", "text"),
                    (f"{reason_text:>{charts.NUMBER}}", "reasoning" if tally.reasoning_tokens > 0 else "muted"),
                ]
            )
        if show_perf:
            ttft_text = charts.format_duration(tally.avg_ttft_s) if tally.avg_ttft_s is not None else "\u2014"
            speed_text = charts._format_speed_metric(charts._model_metric(tally, "speed"))
            row.extend(
                [
                    ("  ", "text"),
                    (f"{ttft_text:>6}", "accent" if tally.avg_ttft_s is not None else "muted"),
                    ("  ", "text"),
                    (f"{speed_text:>7}", "input" if tally.tokens_per_second is not None else "muted"),
                ]
            )
        if show_time:
            time_text = charts.format_duration(tally.duration_s) if tally.duration_ns > 0 else "\u2014"
            row.extend([("  ", "text"), (f"{time_text:>6}", "subtle" if tally.duration_ns > 0 else "muted")])
        if show_req:
            row.extend([("  ", "text"), (f"{charts.compact(tally.requests):>6}", "subtle")])
        body.append(row)

        # Surface any truncated model name or omitted columns on compact indented detail lines so nothing is lost.
        extras: list[charts.Line] = []
        if name_truncated:
            extras.append([(name, "subtle")])
        if not show_io:
            extras.append([(f"in {charts.compact(tally.input_tokens)}", "input")])
            extras.append([(f"out {charts.compact(tally.output_tokens)}", "output")])
        if not show_cache and tally.cache_share is not None:
            extras.append([(f"cached {charts.percent(tally.cache_share)}", "cached")])
        if not show_reason and tally.reasoning_tokens > 0:
            extras.append([(f"reason {charts.compact(tally.reasoning_tokens)}", "reasoning")])
        if not show_perf:
            if tally.avg_ttft_s is not None:
                extras.append([(f"TTFT {charts.format_duration(tally.avg_ttft_s)}", "accent")])
            if tally.tokens_per_second is not None:
                extras.append([(f"{charts.format_speed(tally.tokens_per_second)}", "input")])
        if not show_time and tally.duration_ns > 0:
            extras.append([(f"time {charts.format_duration(tally.duration_s)}", "subtle")])
        if not show_req:
            extras.append([(f"{charts.compact(tally.requests)} req", "muted")])
        if extras and width >= 24:
            body.extend(
                _wrap_chunks(
                    [(detail_indent, "text")],
                    extras,
                    width,
                    sep=[(" \u00b7 ", "muted")],
                    indent=detail_indent,
                )
            )
    return head, body


def _responsive_sessions_tab(
    ledger: WorkspaceUsage | GlobalUsage,
    width: int,
    *,
    show_workspace: bool | None = None,
    scope_label: str = "All models",
    scope_tag: str | None = None,
    workspaces: int | None = None,
) -> tuple[list[charts.Line], list[charts.Line], tuple[tuple[SessionTotals, ...], int, bool, bool, bool] | None]:
    """Render ``Sessions`` filling full width without artificial title/workspace caps, 1 row per session."""
    head = _responsive_summary(ledger, width, label=scope_label, scope_tag=scope_tag, workspaces=workspaces)
    if not ledger.sessions:
        empty_msg = (
            "No sessions have been recorded in any workspace yet."
            if workspaces is not None
            else "This workspace has no sessions yet."
        )
        return head, [[(row, "muted")] for row in wrap_words(empty_msg, max(12, width))], None

    most_in = max(row.tokens.input_tokens for row in ledger.sessions)
    most_out = max(row.tokens.output_tokens for row in ledger.sessions)
    has_ws = any(row.workspace for row in ledger.sessions) if show_workspace is None else show_workspace
    stamp, count = charts.stamp_columns(width)
    prefix = count * (stamp + 2)
    share = charts.shows_share(width)

    natural_title = max((display_width(row.title or "(untitled)") for row in ledger.sessions), default=18)
    natural_ws = (
        max(
            (display_width(charts.workspace_short_name(row.workspace)) for row in ledger.sessions if row.workspace),
            default=9,
        )
        if has_ws
        else 0
    )

    def spare(track_w: int) -> int:
        col = track_w + 1 + charts.NUMBER if track_w else charts.NUMBER
        extra = charts.cache_column(track_w) + 2 if share else 0
        return width - (prefix + 2 + 2 * (col + 2) + extra)

    ws_room = 0
    track = 0
    if has_ws:
        desired_ws = max(10, min(28, natural_ws))
        desired_combined = min(max(36, natural_title + desired_ws + 2), max(36, width // 2))
        for candidate in (20, 16, 12, 8, 6, 0):
            avail = spare(candidate)
            if avail >= desired_combined:
                track = candidate
                break
        else:
            for candidate in (12, 8, 6, 0):
                if spare(candidate) >= 30:
                    track = candidate
                    break
        avail = spare(track)
        if avail >= 30:
            ws_room = max(10, min(desired_ws, avail // 3))
            title_room = max(12, min(avail - ws_room - 2, max(natural_title + 4, 32)))
        else:
            ws_room = 0
            title_room = max(0, min(avail, max(natural_title + 4, 32)))
    else:
        desired_title = min(max(24, natural_title), max(24, width - prefix - 32))
        for candidate in (22, 18, 14, 10, 6, 0):
            if spare(candidate) >= desired_title:
                track = candidate
                break
        else:
            for candidate in (14, 10, 6, 0):
                if spare(candidate) >= 18:
                    track = candidate
                    break
        title_room = max(0, min(spare(track), max(natural_title + 4, 32)))

    column = track + 1 + charts.NUMBER if track else charts.NUMBER
    heading_line: charts.Line = []
    if count == 2:
        heading_line.append((charts.fit("Began", stamp) + "  ", "muted"))
    heading_line.append((charts.fit("Updated", stamp) + "  ", "muted"))
    if ws_room:
        heading_line.append((f"{charts.fit('Workspace', ws_room)}  ", "subtle"))
    heading_line.append((f"{charts.fit('Title', title_room)}  ", "subtle"))
    heading_line.append((charts.fit("Input", column, right=not track) + "  ", "input_label"))
    heading_line.append((charts.fit("Output", column, right=not track) + "  ", "output_label"))
    if share:
        heading_line.append((charts.fit("Cached", charts.cache_column(track), right=not track), "cached_label"))
    else:
        text, role = heading_line[-1]
        heading_line[-1] = (text.rstrip(), role)
    head.append(heading_line)
    if track:
        head.append(
            [
                (
                    truncate(
                        "Token bars: log scale against the busiest session. Cached bar: 0\u2013100%, full is all of it.",
                        width,
                        ellipsis=ELLIPSIS,
                    ),
                    "muted",
                )
            ]
        )

    body: list[charts.Line] = []
    for row in ledger.sessions:
        body.append(
            charts._session_line(row, title_room, track, most_in, most_out, stamp, count, share, ws_room=ws_room)
        )
    dropped_ws = has_ws and ws_room == 0
    dropped_cache = not share
    dropped_began = count < 2
    meta = (tuple(ledger.sessions), title_room, dropped_ws, dropped_cache, dropped_began)
    return head, body, meta


def _responsive_workspaces_tab(
    ledger: GlobalUsage,
    width: int,
    *,
    current_workspace: str | None = None,
    scope_tag: str | None = "Global",
    sort_by: str = "tokens",
    selected_index: int | None = None,
) -> tuple[list[charts.Line], list[charts.Line], tuple[WorkspaceTotals, bool, bool] | None]:
    """Render ``Workspaces`` filling full width and report whether the selected row needs a detail strip."""
    ws_count = len(ledger.workspaces)
    ws_word = "workspace" if ws_count == 1 else "workspaces"
    head = _responsive_summary(ledger, width, label=f"{ws_count} {ws_word}", scope_tag=scope_tag, workspaces=ws_count)
    if not ledger.workspaces:
        empty_msg = "No model replies have been recorded in any workspace yet."
        return head, [[(row, "muted")] for row in wrap_words(empty_msg, max(12, width))], None

    ranked = charts.ranked_workspaces(ledger, sort_by)
    metric_mode = "tokens" if sort_by == "recent" else sort_by
    pie_sort = "tokens" if sort_by == "recent" else sort_by
    pie_ranked = ranked if pie_sort == sort_by else charts.ranked_workspaces(ledger, pie_sort)
    pie_slices, slice_roles = charts._pie_slices(pie_ranked, pie_sort)
    metric_total = sum(charts._metric_of(entry, metric_mode) for entry in ranked)
    metric_max = max((charts._metric_of(entry, metric_mode) for entry in ranked), default=0)

    has_current = current_workspace is not None and any(entry.workspace == current_workspace for entry in ranked)
    note_parts = [f"{len(ranked)} active {ws_word}"]
    if has_current:
        note_parts.append("* current")
    body = _responsive_pie_section(
        pie_slices,
        metric_total,
        width,
        title=f"Share by workspace ({charts._metric_unit(metric_mode)})",
        footer_note="  \u00b7  ".join(note_parts),
        highlight_key=current_workspace,
        truncate_tail=True,
    )

    rank_w = max(2, len(str(len(ranked))))
    natural_name = max(
        (
            display_width(charts.workspace_display_path(entry.workspace))
            + (2 if current_workspace is not None and entry.workspace == current_workspace else 0)
            for entry in ranked
        ),
        default=16,
    )
    show_updated = width >= 96
    show_sess = width >= 86
    show_io = width >= 76
    show_cache = width >= 56

    def fixed_cols(bar_w: int) -> int:
        cols = (rank_w + 5) + 2 + (bar_w + 1 if bar_w else 0) + 6 + 2 + charts.NUMBER
        if show_io:
            cols += 2 * (charts.NUMBER + 2)
        if show_cache:
            cols += charts.SHARE + 2
        if show_sess:
            cols += 5 + 2
        if show_updated:
            cols += 6 + 2
        return cols

    bar_w = 0
    for candidate in (36, 32, 28, 24, 20, 16, 12, 10, 8, 6, 0):
        if width - fixed_cols(candidate) >= max(16, natural_name):
            bar_w = candidate
            break
    else:
        for candidate in (12, 10, 8, 6, 0):
            if width - fixed_cols(candidate) >= 16:
                bar_w = candidate
                break
    avail_name = max(8, width - fixed_cols(bar_w))
    name_room = min(avail_name, max(natural_name + 4, 28))
    share_col = (bar_w + 1 if bar_w else 0) + 6

    def col_head(label: str, col_w: int, sort_key: str, *, default_role: str = "subtle") -> tuple[str, str]:
        active = sort_by == sort_key
        text = f"{label}\u25bc" if active and display_width(label) + 1 <= col_w else label
        return (charts.fit(text, col_w, right=True), "accent" if active else default_role)

    header: charts.Line = [
        (f"  {'#':>{rank_w}}   ", "muted"),
        (charts.fit("Workspace", name_room), "subtle"),
        ("  ", "text"),
        (charts.fit("Share", share_col, right=True), "subtle"),
        ("  ", "text"),
        col_head("Total", charts.NUMBER, "tokens"),
    ]
    if show_io:
        header.extend((("  ", "text"), col_head("Input", charts.NUMBER, "input", default_role="input_label")))
        header.extend((("  ", "text"), col_head("Output", charts.NUMBER, "output", default_role="output_label")))
    if show_cache:
        header.extend((("  ", "text"), (charts.fit("Cached", charts.SHARE, right=True), "cached_label")))
    if show_sess:
        header.extend((("  ", "text"), col_head("Sess", 5, "sessions", default_role="subtle")))
    if show_updated:
        header.extend((("  ", "text"), col_head("Date", 6, "recent", default_role="muted")))

    table_w = min(width, charts.line_width(header))
    body.append(header)
    body.append([(charts.FINE_EMPTY * table_w, "track")])

    dropped_cols = not (show_io and show_cache and show_sess and show_updated)
    selected_detail: tuple[WorkspaceTotals, bool, bool] | None = None
    for idx, entry in enumerate(ranked):
        rank = idx + 1
        is_selected = selected_index is not None and idx == selected_index
        is_current = current_workspace is not None and entry.workspace == current_workspace
        dot_role = slice_roles.get(entry.workspace, "muted")
        rank_role = "rank_top" if rank == 1 else "accent" if rank == 2 else "muted"
        display = charts.workspace_display_path(entry.workspace)
        path_budget = max(4, name_room - (2 if is_current else 0))
        path_truncated = display_width(display) > path_budget
        shown_path = tail_text(display, path_budget) if path_truncated else display
        used_name = display_width(shown_path) + (2 if is_current else 0)
        name_pad = " " * max(0, name_room - used_name)

        metric_val = charts._metric_of(entry, metric_mode)
        pct = f"{metric_val / metric_total * 100:4.1f}%" if metric_total > 0 else " 0.0%"
        pointer = "\u25b8 " if is_selected else "  "
        row: charts.Line = [
            (pointer, "accent" if is_selected else "text"),
            (f"{rank:>{rank_w}} ", rank_role),
            ("\u25cf ", dot_role),
            (shown_path, "heading" if (is_current or is_selected) else "text"),
        ]
        if is_current:
            row.append((" *", "accent"))
        row.append((name_pad + "  ", "text"))
        if bar_w:
            row.extend(charts.fine_meter(metric_val, metric_max, bar_w, dot_role))
            row.append((" ", "text"))
        row.extend(
            [
                (f"{pct:>6}", "accent" if (rank == 1 or is_current or is_selected) else "subtle"),
                ("  ", "text"),
                (f"{charts.compact(entry.tokens.total_tokens):>{charts.NUMBER}}", "value"),
            ]
        )
        if show_io:
            row.extend(
                [
                    ("  ", "text"),
                    (
                        f"{charts.compact(entry.tokens.input_tokens):>{charts.NUMBER}}",
                        "text" if entry.tokens.input_tokens else "muted",
                    ),
                    ("  ", "text"),
                    (
                        f"{charts.compact(entry.tokens.output_tokens):>{charts.NUMBER}}",
                        "text" if entry.tokens.output_tokens else "muted",
                    ),
                ]
            )
        if show_cache:
            row.extend(
                [
                    ("  ", "text"),
                    (
                        f"{charts.percent(entry.tokens.cache_share):>{charts.SHARE}}",
                        "cached_value" if entry.tokens.cache_share else "muted",
                    ),
                ]
            )
        if show_sess:
            row.extend([("  ", "text"), (f"{entry.sessions:>5}", "subtle")])
        if show_updated:
            date_str = charts._stamp(entry.updated.astimezone(), 6).strip() if entry.updated is not None else "\u2014"
            row.extend([("  ", "text"), (f"{date_str:>6}", "muted")])
        if is_selected:
            row = [(text, f"sel:{role}") for text, role in row]
            selected_detail = (entry, path_truncated, dropped_cols)
        body.append(row)

    return head, body, selected_detail


def _responsive_calendar_tab(
    ledger: WorkspaceUsage | GlobalUsage,
    width: int,
    today: date,
    selected: date,
    *,
    scope_label: str = "All models",
    scope_tag: str | None = None,
    workspaces: int | None = None,
    window: str = "all",
) -> tuple[list[charts.Line], list[charts.Line]]:
    """Render ``Calendar`` with wrapped day facts and full-width model/workspace breakdowns."""
    _, base_body, _, _ = charts.calendar_tab(
        ledger,
        width,
        today,
        selected,
        scope_label=scope_label,
        scope_tag=scope_tag,
        workspaces=workspaces,
        window=window,
    )
    head = _responsive_summary(ledger, width, label=scope_label, scope_tag=scope_tag, workspaces=workspaces)
    # Keep the exact calendar heatmap grid + legend (first 11 lines: months + 7 weekday rows + blank + legend + blank).
    body: list[charts.Line] = list(base_body[:11])

    # Selected day facts & streaks, wrapped cleanly on narrow screens.
    days = charts._days(ledger)
    tally = days.get(selected)
    name = f"{charts.WEEKDAYS[(selected.weekday() + 1) % 7]} {selected.day} {charts.MONTHS[selected.month - 1]} {selected.year}"
    if tally is None or tally.total_tokens == 0:
        body.append([("\u25c7 ", "muted"), (name, "heading"), ("   nothing spent", "muted")])
    else:
        day_chunks: list[charts.Line] = [
            [(f"{charts.compact(tally.total_tokens)} tokens", "value")],
            [(f"\u2191 in {charts.compact(tally.input_tokens)}", "input")],
            [(f"\u2193 out {charts.compact(tally.output_tokens)}", "output")],
            [(f"\u26a1 cached {charts.percent(tally.cache_share)}", "cached")],
            [(f"{tally.requests:,} requests", "subtle")],
        ]
        body.extend(
            _wrap_chunks(
                [("\u25c6 ", "accent"), (name, "heading"), ("   ", "text")], day_chunks, width, sep=[("   ", "text")]
            )
        )
    if days:
        busiest = max(days.items(), key=lambda item: (item[1].total_tokens, item[0]))
        longest, current = charts.streaks(days, today)
        active = sum(1 for item in days.values() if item.total_tokens > 0)
        busiest_date = f"{busiest[0].day} {charts.MONTHS[busiest[0].month - 1]} {busiest[0].year}"
        streak_chunks: list[charts.Line] = [
            [(f"{active}", "accent"), (" active days", "muted")],
            [("longest streak ", "muted"), (f"{longest}", "rank_top")],
            [("current streak ", "muted"), (f"{current}", "input" if current > 0 else "muted")],
            [
                ("busiest ", "muted"),
                (busiest_date, "subtle"),
                (f" ({charts.compact(busiest[1].total_tokens)})", "reasoning"),
            ],
        ]
        body.extend(_wrap_chunks([], streak_chunks, width, sep=[(" \u00b7 ", "muted")], indent="  "))

    # Full-width selected-day breakdown (no artificial 28-col label cap; wraps cleanly when narrow).
    entry = next((item for item in ledger.days if item.day == selected), None)
    if entry is not None and entry.tokens.total_tokens > 0:
        day_total = entry.tokens.total_tokens

        def breakdown_lines(label: str, items: Sequence[tuple[str, int]], *, tail: bool) -> list[charts.Line]:
            prepared: list[tuple[int, str, str, str]] = []
            for idx, (raw_name, tokens) in enumerate(items[:3]):
                pct_text = f" {tokens / day_total * 100:.1f}%"
                token_text = f" ({charts.compact(tokens)})"
                prepared.append((idx, raw_name, pct_text, token_text))
            if not prepared:
                return []
            max_pct = max(display_width(pct) for _, _, pct, _ in prepared)
            max_tok = max(display_width(tok) for _, _, _, tok in prepared)
            aligned_prefix = f"  {label:<12}"
            # Align the label column while a readable name fits after it; narrower, put a heading on its own row.
            aligned = width >= display_width(aligned_prefix) + 2 + max_pct + max_tok + 8
            if aligned:
                budget = max(8, width - display_width(aligned_prefix) - 2 - max_pct - max_tok)
                indent = " " * display_width(aligned_prefix)
            else:
                budget = max(8, width - 4 - 2 - max_pct - max_tok)
                indent = "    "
            chunks: list[charts.Line] = []
            for idx, raw_name, pct_text, token_text in prepared:
                shown = tail_text(raw_name, budget) if tail else truncate(raw_name, budget, ellipsis=ELLIPSIS)
                chunks.append(
                    [
                        ("\u25cf ", f"pie{idx}"),
                        (shown, "text"),
                        (pct_text, "subtle"),
                        (token_text, "muted"),
                    ]
                )
            if aligned:
                return _wrap_chunks(
                    [(aligned_prefix, "muted")], chunks, width, sep=[("  \u00b7  ", "muted")], indent=indent
                )
            heading: list[charts.Line] = [[(f"  {label}", "muted")]]
            return [
                *heading,
                *_wrap_chunks([(indent, "text")], chunks, width, sep=[("  \u00b7  ", "muted")], indent=indent),
            ]

        if entry.models:
            body.extend(breakdown_lines("Models", [(m.model, m.tokens.total_tokens) for m in entry.models], tail=False))
        if entry.workspaces:
            body.extend(
                breakdown_lines(
                    "Workspaces",
                    [(charts.workspace_display_path(p), t.total_tokens) for p, t in entry.workspaces],
                    tail=True,
                )
            )

    # Responsive trend micro-charts: widen bars on wide terminals (>= 100 cols) and wrap metrics when narrow.
    body.extend(_responsive_calendar_trends(ledger, today, selected, width, window=window))
    return head, body


def _responsive_calendar_trends(
    ledger: WorkspaceUsage | GlobalUsage,
    today: date,
    selected: date,
    width: int,
    *,
    window: str = "all",
) -> list[charts.Line]:
    """Return stacked trend micro-charts scaled to terminal width, wrapping right-side stats when narrow."""
    days = charts._days(ledger)
    if not days:
        return []
    wide = width >= 104
    chart_w = 60 if wide else 30
    avail = max(1, width - 10)
    lines: list[charts.Line] = [[]]

    def append_with_stats(prefix_bar: charts.Line, used_w: int, stats: Sequence[charts.Line]) -> None:
        if not stats:
            lines.append(prefix_bar)
            return
        pad = " " * max(2, chart_w - used_w + 2)
        combined = [*prefix_bar, (pad, "text")]
        for index, chunk in enumerate(stats):
            if index:
                combined.append((" \u00b7 ", "muted"))
            combined.extend(chunk)
        if charts.line_width(combined) <= width:
            lines.append(combined)
        else:
            lines.append(prefix_bar)
            lines.extend(_wrap_chunks([(" " * 10, "text")], stats, width, sep=[(" \u00b7 ", "muted")], indent=" " * 10))

    def pick_bars(span: int, preferred: Sequence[tuple[int, int]]) -> tuple[int, int]:
        for bar_w, bar_gap in (*preferred, (1, 0)):
            if span * bar_w + max(0, span - 1) * bar_gap <= avail:
                return bar_w, bar_gap
        return 1, 0

    if window != "today":
        max_span = 7 if window == "7d" else 30
        min_day = today - timedelta(days=max_span - 1)
        active_in_span = [d for d, tally in days.items() if min_day <= d <= today and tally.total_tokens > 0]
        span = min(max_span, max(1, (today - min(active_in_span)).days + 1)) if active_in_span else max_span
        # Keep every bar on screen: a narrow page shows the last days it has room for.
        span = max(1, min(span, avail))
        window_days = [today - timedelta(days=span - 1 - i) for i in range(span)]
        series = [days[d].total_tokens if d in days else 0 for d in window_days]
        peak_day = max(series, default=0)

        preferred: Sequence[tuple[int, int]]
        if wide:
            preferred = (
                ((6, 1), (3, 1), (2, 0), (1, 0))
                if span <= 7
                else (((3, 1), (2, 1), (2, 0), (1, 0)) if span <= 14 else ((2, 0), (1, 1), (1, 0)))
            )
        else:
            preferred = (
                ((3, 1), (2, 1), (2, 0), (1, 0))
                if span <= 7
                else (((2, 1), (2, 0), (1, 1), (1, 0)) if span <= 14 else ((1, 1), (1, 0)))
            )
        bar_w, bar_gap = pick_bars(span, preferred)

        trend_bar: charts.Line = [(charts.fit(f"Last {span}d", 10), "muted")]
        used_w = 0
        for idx, (day_dt, val) in enumerate(zip(window_days, series, strict=True)):
            if idx and bar_gap:
                trend_bar.append((" " * bar_gap, "text"))
                used_w += bar_gap
            role = "accent" if day_dt == selected else charts._spark_role(val, peak_day, ramp="heat")
            trend_bar.append((charts._spark_char(val, peak_day) * bar_w, role))
            used_w += bar_w

        avg_span = sum(series) // span
        stats: list[charts.Line] = [[("avg ", "muted"), (f"{charts.compact(avg_span)}/d", "value")]]
        if span >= 14:
            last_7 = sum(series[-7:])
            prev_7 = sum(series[-14:-7])
            week: charts.Line = [("7d ", "muted"), (f"{charts.compact(last_7 // 7)}/d", "subtle")]
            if prev_7 > 0:
                delta = (last_7 - prev_7) / prev_7 * 100
                sign = "+" if delta >= 0 else ""
                week.append((f" ({sign}{delta:.0f}%)", "input" if delta >= 0 else "output"))
            stats.append(week)
        append_with_stats(trend_bar, used_w, stats)

        start_lbl = charts._short_date(window_days[0])
        end_lbl = charts._short_date(window_days[-1])
        if span == 1 or used_w < len(start_lbl) + len(end_lbl) + 2:
            axis_text = end_lbl if span == 1 else f"{start_lbl} - {end_lbl}"
        else:
            axis_text = f"{start_lbl}{' ' * (used_w - len(start_lbl) - len(end_lbl))}{end_lbl}"
        lines.append([(" " * 10 + truncate(axis_text, avail), "muted")])

    hour_totals = [0] * 24
    for entry in ledger.days:
        for hour, tokens in entry.hours:
            if 0 <= hour < 24:
                hour_totals[hour] += tokens
    if any(hour_totals) and avail >= 24:
        peak_hr = max(hour_totals)
        best_hr = hour_totals.index(peak_hr)
        hr_cell = 2 if wide and 48 <= avail else 1
        hr_bar: charts.Line = [("By hour   ", "muted")]
        for val in hour_totals:
            hr_bar.append((charts._spark_char(val, peak_hr) * hr_cell, charts._spark_role(val, peak_hr, ramp="cool")))
        append_with_stats(hr_bar, 24 * hr_cell, [[("peak ", "muted"), (f"{best_hr:02d}:00", "accent")]])
        ticks = "00          06          12          18        23" if hr_cell == 2 else "00    06    12    18  23"
        lines.append([(" " * 10 + ticks, "muted")])

    if window != "today" and avail >= 20:
        weekday_totals = [0] * 7
        for day_dt, tally in days.items():
            weekday_totals[day_dt.weekday()] += tally.total_tokens
        peak_wd = max(weekday_totals, default=0)
        if wide and 48 <= avail:
            wd_cell = 6
        elif avail >= 27:
            wd_cell = 3
        else:
            wd_cell = 2
        wd_labels = [day[:2] if wd_cell == 2 else day for day in charts.WEEKDAYS_MON]
        wd_bar: charts.Line = [("By day    ", "muted")]
        for wd_idx, val in enumerate(weekday_totals):
            if wd_idx:
                wd_bar.append((" ", "text"))
            wd_bar.append((charts._spark_char(val, peak_wd) * wd_cell, charts._spark_role(val, peak_wd, ramp="cool")))
        wd_stats: list[charts.Line] = (
            [[("peak ", "muted"), (charts.WEEKDAYS_MON[weekday_totals.index(peak_wd)], "accent")]]
            if peak_wd > 0
            else []
        )
        append_with_stats(wd_bar, 7 * wd_cell + 6, wd_stats)
        wd_axis = " ".join(f"{day:<{wd_cell}}" for day in wd_labels).rstrip()
        lines.append([(" " * 10 + wd_axis, "muted")])

    return lines if len(lines) > 1 else []


class UsagePage(Widget):
    """A full-screen page showing workspace and global token usage.

    Shape::

        Usage   Models  Sessions  Calendar  All Models  Workspaces    Workspace ~/api · g
        ─────────────────────────────────────────────────────────────────────────────────
         Workspace  ~/api   1.2B tokens   ↑ in ...   ↓ out ...   ⚡ cached ...
        <body>                                                        <- scrolls
        Tab / 1-5 switch · s sort · g global · ↑↓ scroll · Esc back   <- footer

    **Models** shows the active workspace's models with a Braille donut chart and detail
    bars, **Sessions** and **Calendar** show sessions and a GitHub-style weekly heatmap
    (toggleable between this workspace and global via ``g``), **All Models** aggregates
    every model across all workspaces, and **Workspaces** ranks workspaces with a donut
    share chart and detail bars.
    """

    opaque = True

    def __init__(
        self,
        ledger: WorkspaceUsage,
        *,
        workspace: str = "",
        workspace_path: str | None = None,
        session_ledger: WorkspaceUsage | None = None,
        session_label: str = "",
        global_ledger: GlobalUsage | None = None,
        load_global: Callable[[], Awaitable[GlobalUsage]] | None = None,
        quotas: Sequence[HarnessQuota] = (),
        load_quotas: Callable[[], Awaitable[Sequence[HarnessQuota]]] | None = None,
        now_epoch: float | None = None,
        scope: str = "workspace",
        window: str = "all",
        on_cancel: Callable[[], None] | None = None,
        today: date | None = None,
        tab: str = TABS[0],
    ) -> None:
        """Hold the ledger to draw and start on one tab.

        Args:
            ledger: What the current workspace has spent.
            workspace: Compact path shown beside the title, so the page says whose usage it is.
            workspace_path: Resolved canonical path of the current workspace, used to highlight
                it inside the global ``Workspaces`` ranking.
            global_ledger: Preloaded usage aggregated across all workspaces, if already fetched.
            load_global: Async loader called lazily the first time the user opens the global
                scope or ``Workspaces`` tab.
            scope: Starting scope for ``Sessions``/``Calendar`` (``"workspace"`` or ``"global"``).
            window: Starting time window (``"all"``, ``"30d"``, ``"7d"``, or ``"today"``).
            on_cancel: Called on Escape instead of the page popping itself, for an owner that
                keeps its own screen stack; most callers leave it out.
            today: The last day the calendar draws; the real date when omitted.
            tab: Which tab opens first.
        """
        super().__init__()
        self.ledger = ledger
        self.workspace = workspace
        self.workspace_path = workspace_path
        self.session_ledger = session_ledger
        self.session_label = session_label
        self._has_session = session_ledger is not None
        self.global_ledger = global_ledger
        self._load_global = load_global
        self._has_global = global_ledger is not None or load_global is not None
        self.quotas: tuple[HarnessQuota, ...] = tuple(quotas)
        self._load_quotas = load_quotas
        self._now_epoch = now_epoch
        self._tabs = ALL_TABS if self._has_global else TABS
        if scope == "global" and self._has_global:
            self.scope = "global"
        elif scope == "session" and self._has_session:
            self.scope = "session"
        else:
            self.scope = "workspace"
        window_keys = [key for key, _ in TIME_WINDOWS]
        self.window_index = window_keys.index(window) if window in window_keys else 0
        self.sort_index = 0
        self.model_sort_index = 0
        self.selected_workspace = 0
        self.inspected_workspace: str | None = None
        self._inspected_ledger: WorkspaceUsage | None = None
        self._ws_slice_cache: tuple[tuple[int, str, date], WorkspaceUsage] | None = None
        self._global_slice_cache: tuple[tuple[int, str, date], GlobalUsage] | None = None
        self._style_cache: tuple[Theme, dict[str, Style]] | None = None
        self.on_cancel = on_cancel
        self.today = today or date.today()
        self.tab = self._tabs.index(tab) if tab in self._tabs else 0
        self.selected = self.today
        self.offset = 0
        self._body_rows = 0
        self._tab_hitboxes: list[TabHitbox] = []
        self._scope_hitbox: tuple[int, int] | None = None
        self._selected_workspace_detail: tuple[WorkspaceTotals, bool, bool] | None = None
        self._sessions_detail_meta: tuple[tuple[SessionTotals, ...], int, bool, bool, bool] | None = None
        self._closed = False
        self._load_task: asyncio.Task[None] | None = None
        self._quota_task: asyncio.Task[None] | None = None
        self._extra_tasks: list[asyncio.Task[object]] = []
        self._load_error: str | None = None
        if self._needs_global():
            self._ensure_global_loaded()

    def on_mount(self) -> None:
        """Start any background quota refresh once the page is mounted on a live screen."""
        self._ensure_quotas_loaded()

    def set_quotas(self, quotas: Sequence[HarnessQuota]) -> None:
        """Swap in freshly discovered 5h/weekly account quotas in place."""
        if self._closed:
            return
        self.quotas = tuple(quotas)
        if self.app is not None:
            self.app.invalidate()

    def set_ledger(self, ledger: WorkspaceUsage, *, session_ledger: WorkspaceUsage | None = None) -> None:
        """Swap in a freshly read workspace ledger in place."""
        if self._closed:
            return
        self.ledger = ledger
        if session_ledger is not None:
            self.session_ledger = session_ledger
            self._has_session = True
        self._ws_slice_cache = None
        if self.app is not None:
            self.app.invalidate()

    def set_global_ledger(self, global_ledger: GlobalUsage) -> None:
        """Swap in a freshly read global ledger in place, refreshing any open workspace drill-down."""
        if self._closed:
            return
        self.global_ledger = global_ledger
        self._load_error = None
        self._global_slice_cache = None
        if self.inspected_workspace is not None:
            refreshed = workspace_usage_for(global_ledger, self.inspected_workspace)
            if refreshed is not None:
                self._inspected_ledger = refreshed
                self._ws_slice_cache = None
        if self.app is not None:
            self.app.invalidate()

    def attach_bg_tasks(self, *tasks: asyncio.Task[object]) -> None:
        """Bind background refresh tasks so closing the page cancels all of them cleanly."""
        self._extra_tasks.extend(tasks)

    @property
    def focusable(self) -> bool:
        """Take the keyboard when the page opens, so its keys work without a click."""
        return True

    @property
    def tab_name(self) -> str:
        """Return the name of the open tab."""
        return self._tabs[self.tab]

    @property
    def window(self) -> str:
        """Return the active time window key (``all``, ``30d``, ``7d``, or ``today``)."""
        return TIME_WINDOWS[self.window_index][0]

    @property
    def window_label(self) -> str:
        """Return the display label for the active time window."""
        return TIME_WINDOWS[self.window_index][1]

    @property
    def sort_by(self) -> str:
        """Return the active sort key for the ``Workspaces`` tab."""
        return charts.WORKSPACE_SORTS[self.sort_index][0]

    @property
    def model_sort_by(self) -> str:
        """Return the active sort key for ``Models`` and ``All Models`` tabs."""
        return charts.MODEL_SORTS[self.model_sort_index][0]

    def _is_session_view(self) -> bool:
        """Return whether the currently open tab is showing current-session data."""
        if not self._has_session or self.inspected_workspace is not None:
            return False
        if self.tab_name in ("All Models", "Workspaces"):
            return False
        return self.scope == "session"

    def _effective_workspace_ledger(self) -> WorkspaceUsage:
        if self._inspected_ledger is not None:
            base = self._inspected_ledger
        elif self._is_session_view() and self.session_ledger is not None:
            base = self.session_ledger
        else:
            base = self.ledger
        key = (id(base), self.window, self.today)
        if self._ws_slice_cache is not None and self._ws_slice_cache[0] == key:
            return self._ws_slice_cache[1]
        sliced = slice_workspace_usage(base, self.window, self.today)
        self._ws_slice_cache = (key, sliced)
        return sliced

    def _effective_global_ledger(self) -> GlobalUsage | None:
        if self.global_ledger is None:
            return None
        key = (id(self.global_ledger), self.window, self.today)
        if self._global_slice_cache is not None and self._global_slice_cache[0] == key:
            return self._global_slice_cache[1]
        sliced = slice_global_usage(self.global_ledger, self.window, self.today)
        self._global_slice_cache = (key, sliced)
        return sliced

    def _is_global_view(self) -> bool:
        """Return whether the currently open tab is showing global (all-workspaces) data."""
        if not self._has_global:
            return False
        if self.tab_name in ("All Models", "Workspaces"):
            return True
        if self.tab_name == "Models" or self.inspected_workspace is not None:
            return False
        return self.scope == "global"

    def _needs_global(self) -> bool:
        return self._is_global_view()

    def _scope_badge(self, base: str) -> str:
        return f"{base} \u00b7 {self.window_label}" if self.window != "all" else base

    def _ensure_quotas_loaded(self) -> None:
        if self._load_quotas is None or self._quota_task is not None or self._closed:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._quota_task = asyncio.create_task(self._fetch_quotas())

    async def _fetch_quotas(self) -> None:
        try:
            assert self._load_quotas is not None
            loaded = await self._load_quotas()
            if self._closed:
                return
            self.quotas = tuple(loaded)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - optional quota probe failure leaves page clean
            return
        finally:
            self._quota_task = None
            self._load_quotas = None
            if not self._closed and self.app is not None:
                self.app.invalidate()

    def _ensure_global_loaded(self) -> None:
        if (
            self.global_ledger is not None
            or self._load_global is None
            or self._load_task is not None
            or self._closed
            or self._load_error is not None
        ):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._load_error = None
        self._load_task = asyncio.create_task(self._fetch_global())

    async def _fetch_global(self) -> None:
        try:
            assert self._load_global is not None
            loaded = await self._load_global()
            if self._closed:
                return
            self.global_ledger = loaded
            self._load_error = None
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - keep the page interactive and allow retry
            self._load_error = str(error)
        finally:
            self._load_task = None
            if not self._closed and self.app is not None:
                self.app.invalidate()

    # -- content ------------------------------------------------------------
    def lines(self, width: int) -> tuple[list[charts.Line], list[charts.Line]]:
        """Return the open tab's fixed heading lines and its scrolling body."""
        self._selected_workspace_detail = None
        self._sessions_detail_meta = None
        if self._is_global_view():
            self._ensure_global_loaded()
            global_data = self._effective_global_ledger()
            if global_data is None:
                if self._load_error is not None:
                    msg = f"Could not load global usage: {self._load_error} (press g to retry)."
                    return [], [[(row, "muted")] for row in wrap_words(msg, max(12, width))]
                return [], [[("Loading usage across all workspaces\u2026", "muted")]]
            ws_count = len(global_data.workspaces)
            ws_word = "workspace" if ws_count == 1 else "workspaces"
            global_label = f"{ws_count} {ws_word}"
            badge = self._scope_badge("Global")
            if self.tab_name == "Workspaces":
                if ws_count:
                    self.selected_workspace = min(max(0, self.selected_workspace), ws_count - 1)
                else:
                    self.selected_workspace = 0
                head, body, detail = _responsive_workspaces_tab(
                    global_data,
                    width,
                    current_workspace=self.workspace_path,
                    scope_tag=badge,
                    sort_by=self.sort_by,
                    selected_index=self.selected_workspace if ws_count else None,
                )
                self._selected_workspace_detail = detail
                return head, body
            if self.tab_name == "All Models":
                return _responsive_models_tab(
                    global_data,
                    width,
                    scope_label=global_label,
                    scope_tag=badge,
                    workspaces=ws_count,
                    sort_by=self.model_sort_by,
                    quotas=self.quotas,
                    now_epoch=self._now_epoch,
                )
            if self.tab_name == "Sessions":
                head, body, meta = _responsive_sessions_tab(
                    global_data,
                    width,
                    show_workspace=True,
                    scope_label=global_label,
                    scope_tag=badge,
                    workspaces=ws_count,
                )
                self._sessions_detail_meta = meta
                return head, body
            return _responsive_calendar_tab(
                global_data,
                width,
                self.today,
                self.selected,
                scope_label=global_label,
                scope_tag=badge,
                workspaces=ws_count,
                window=self.window,
            )

        ws_ledger = self._effective_workspace_ledger()
        if self.inspected_workspace is not None:
            ws_title = charts.workspace_display_path(self.inspected_workspace)
            scope_tag: str | None = self._scope_badge("Inspect")
            scope_label = tail_text(ws_title, max(12, min(60, width // 2)))
        elif self._is_session_view():
            sess_title = self.session_label or "Current session"
            scope_tag = self._scope_badge("Session")
            scope_label = tail_text(sess_title, max(12, min(60, width // 2)))
        elif self._has_global or self._has_session:
            ws_title = self.workspace or "This workspace"
            scope_tag = self._scope_badge("Workspace")
            scope_label = tail_text(ws_title, max(12, min(60, width // 2)))
        else:
            scope_tag = self.window_label if self.window != "all" else None
            scope_label = "All models"
        if self.tab_name == "Models":
            return _responsive_models_tab(
                ws_ledger,
                width,
                scope_label=scope_label,
                scope_tag=scope_tag,
                sort_by=self.model_sort_by,
                quotas=() if self.inspected_workspace is not None else self.quotas,
                now_epoch=self._now_epoch,
            )
        if self.tab_name == "Sessions":
            head, body, meta = _responsive_sessions_tab(
                ws_ledger,
                width,
                show_workspace=None if self.inspected_workspace is None else False,
                scope_label=scope_label,
                scope_tag=scope_tag,
            )
            self._sessions_detail_meta = meta
            return head, body
        return _responsive_calendar_tab(
            ws_ledger,
            width,
            self.today,
            self.selected,
            scope_label=scope_label,
            scope_tag=scope_tag,
            window=self.window,
        )

    # -- input --------------------------------------------------------------
    def _stop_loading(self) -> None:
        self._closed = True
        if self._load_task is not None:
            self._load_task.cancel()
            self._load_task = None
        if self._quota_task is not None:
            self._quota_task.cancel()
            self._quota_task = None
        if self._extra_tasks:
            for task in self._extra_tasks:
                task.cancel()
            self._extra_tasks.clear()

    def on_unmount(self) -> None:
        """Cancel any in-flight global load if the screen stack unmounts the page directly."""
        self._stop_loading()

    def close(self) -> None:
        """Leave the page: through the owner's callback when it gave one, else by popping itself."""
        self._stop_loading()
        if self.on_cancel is not None:
            self.on_cancel()
        elif self.app is not None and self.app.screens.top.widget is self:
            self.app.pop_screen()
            self.app.request_layout()

    def capture_event(self, event, host) -> bool:
        """Exit workspace drill-down on Escape first, otherwise close the page."""
        if isinstance(event, KeyEvent) and event.key == "escape":
            if self.inspected_workspace is not None:
                self._exit_inspect()
                host.invalidate()
                return True
            self.close()
            return True
        return False

    def handle(self, event, host) -> bool:
        """Switch tabs, toggle scope, change workspace sort, scroll, or choose a calendar day."""
        if isinstance(event, MouseEvent):
            if event.action is MouseAction.SCROLL_UP:
                self._scroll(-WHEEL_ROWS)
            elif event.action is MouseAction.SCROLL_DOWN:
                self._scroll(WHEEL_ROWS)
            elif event.action is MouseAction.DOWN and event.y == self.rect.y + 1:
                for start_x, end_x, idx in self._tab_hitboxes:
                    if start_x <= event.x < end_x:
                        self._open(idx)
                        host.invalidate()
                        return True
                if self._scope_hitbox is not None:
                    s_start, s_end = self._scope_hitbox
                    if s_start <= event.x < s_end:
                        self._toggle_scope()
                        host.invalidate()
                        return True
                return False
            else:
                return False
            host.invalidate()
            return True
        key = self._key_of(event)
        if key is None:
            return False
        if key in ("tab", "backtab"):
            self._open((self.tab + (1 if key == "tab" else -1)) % len(self._tabs))
        elif key in ("1", "2", "3", "4", "5") and int(key) <= len(self._tabs):
            self._open(int(key) - 1)
        elif key == "t":
            self.window_index = (self.window_index + 1) % len(TIME_WINDOWS)
            self.selected_workspace = 0
            self.offset = 0
        elif key == "backspace" and self.inspected_workspace is not None:
            self._exit_inspect()
        elif key == "enter" and self.tab_name == "Workspaces":
            self._enter_workspace()
        elif key == "g" and (self._has_global or self._has_session):
            self._toggle_scope()
        elif key == "c" and self._has_session:
            self._toggle_session_scope()
        elif key == "s" and self.tab_name == "Workspaces":
            self.sort_index = (self.sort_index + 1) % len(charts.WORKSPACE_SORTS)
            self.selected_workspace = 0
            self.offset = 0
        elif key == "s" and self.tab_name in ("Models", "All Models"):
            self._cycle_model_sort()
        elif self.tab_name == "Workspaces" and key in ("up", "k", "down", "j", "home", "end", "page_up", "page_down"):
            self._move_workspace(key)
        elif self.tab_name == "Calendar" and key in ("left", "right", "up", "down", "home", "end"):
            self._move_day(key)
        elif key in ("left", "right"):
            self._open((self.tab + (1 if key == "right" else -1)) % len(self._tabs))
        elif key in ("up", "k"):
            self._scroll(-1)
        elif key in ("down", "j"):
            self._scroll(1)
        elif key == "page_up":
            self._scroll(-max(1, self._body_rows - 1))
        elif key == "page_down":
            self._scroll(max(1, self._body_rows - 1))
        elif key == "home":
            self.offset = 0
        elif key == "end":
            self._scroll(10**9)
        elif key == "q":
            self.close()
        else:
            return False
        host.invalidate()
        return True

    @staticmethod
    def _key_of(event: object) -> str | None:
        """Return the key an event names, whether it came as a key or as typed text."""
        if isinstance(event, KeyEvent):
            return None if event.alt or event.control else event.key
        text = getattr(event, "text", None)
        return text if isinstance(text, str) and len(text) == 1 else None

    def _open(self, tab: int) -> None:
        """Show another tab from its top."""
        self.tab = tab
        self.offset = 0
        if self.tab_name in ("All Models", "Workspaces"):
            self.inspected_workspace = None
            self._inspected_ledger = None
            self._ws_slice_cache = None
        if self._needs_global():
            self._ensure_global_loaded()

    def _enter_workspace(self) -> None:
        """Drill into the currently highlighted workspace from the ``Workspaces`` table."""
        global_data = self._effective_global_ledger()
        if global_data is None or self.global_ledger is None or not global_data.workspaces:
            return
        ranked = charts.ranked_workspaces(global_data, self.sort_by)
        idx = min(max(0, self.selected_workspace), len(ranked) - 1)
        target = ranked[idx].workspace
        full = workspace_usage_for(self.global_ledger, target)
        if full is None:
            return
        self.inspected_workspace = target
        self._inspected_ledger = full
        self._ws_slice_cache = None
        self.tab = 0
        self.offset = 0

    def _cycle_model_sort(self) -> None:
        """Advance model sort order, skipping timing sorts when no model has timing data."""
        active: WorkspaceUsage | GlobalUsage | None = (
            self._effective_global_ledger() if self._is_global_view() else self._effective_workspace_ledger()
        )
        has_timing = active is not None and any(
            m.tokens.duration_ns > 0 or m.tokens.avg_ttft_s is not None or m.tokens.tokens_per_second is not None
            for m in active.models
        )
        total = len(charts.MODEL_SORTS)
        for _ in range(total):
            self.model_sort_index = (self.model_sort_index + 1) % total
            if has_timing or charts.MODEL_SORTS[self.model_sort_index][0] not in ("speed", "time"):
                break
        self.offset = 0

    def _exit_inspect(self) -> None:
        """Leave workspace drill-down and return to the ``Workspaces`` table."""
        self.inspected_workspace = None
        self._inspected_ledger = None
        self._ws_slice_cache = None
        if "Workspaces" in self._tabs:
            self.tab = self._tabs.index("Workspaces")
        self._ensure_workspace_visible()

    def _body_viewport(self, head: Sequence[charts.Line], room: int) -> tuple[int, int, list[charts.Line], bool, int]:
        """Compute ``(top, body_rows, detail_lines, has_bottom_rule, detail_top)`` consistently."""
        rect = self.rect
        top = rect.y + 3 + len(head) + 1
        footer_y = rect.bottom - 1
        bottom_rule_y = footer_y - 1
        # Keep at least two rows for the scrolling body whenever a detail strip is pinned below it.
        budget = max(0, bottom_rule_y - (top + 2))
        detail_lines = self._active_detail_lines(room, budget) if rect.height >= 12 else []
        if detail_lines and len(detail_lines) > budget:
            detail_lines = detail_lines[:budget]
        if detail_lines:
            detail_top = bottom_rule_y - len(detail_lines)
            has_bottom_rule = True
            body_end = detail_top
        else:
            detail_top = bottom_rule_y
            has_bottom_rule = bottom_rule_y > top + 2
            body_end = bottom_rule_y if has_bottom_rule else footer_y
        return top, max(0, body_end - top), detail_lines, has_bottom_rule, detail_top

    def _ensure_workspace_visible(self) -> None:
        """Adjust ``offset`` so ``selected_workspace`` sits inside the visible body viewport."""
        global_data = self._effective_global_ledger()
        count = len(global_data.workspaces) if global_data is not None else 0
        if count <= 0:
            self.offset = 0
            return
        self.selected_workspace = min(max(0, self.selected_workspace), count - 1)
        if self.selected_workspace == 0:
            self.offset = 0
            return
        room = max(1, self.rect.width - 4)
        head, body = self.lines(room)
        if not self.rect.empty:
            _, body_rows, _, _, _ = self._body_viewport(head, room)
        else:
            body_rows = self._body_rows
        row_index = max(0, len(body) - count + self.selected_workspace)
        if body_rows > 0:
            if row_index < self.offset:
                self.offset = row_index
            elif row_index >= self.offset + body_rows:
                self.offset = row_index - body_rows + 1
            furthest = max(0, len(body) - body_rows)
            self.offset = min(max(0, self.offset), furthest)

    def _move_workspace(self, key: str) -> None:
        """Move the selection cursor in the ``Workspaces`` table and keep it scrolled into view."""
        global_data = self._effective_global_ledger()
        count = len(global_data.workspaces) if global_data is not None else 0
        if count <= 0:
            return
        step_page = max(1, self._body_rows - 1)
        if key in ("up", "k"):
            self.selected_workspace = max(0, self.selected_workspace - 1)
        elif key in ("down", "j"):
            self.selected_workspace = min(count - 1, self.selected_workspace + 1)
        elif key == "page_up":
            self.selected_workspace = max(0, self.selected_workspace - step_page)
        elif key == "page_down":
            self.selected_workspace = min(count - 1, self.selected_workspace + step_page)
        elif key == "home":
            self.selected_workspace = 0
        elif key == "end":
            self.selected_workspace = count - 1
        self._ensure_workspace_visible()

    def _toggle_session_scope(self) -> None:
        """Toggle directly into or out of current-session scope."""
        if not self._has_session:
            return
        if self.inspected_workspace is not None:
            self.inspected_workspace = None
            self._inspected_ledger = None
            self._ws_slice_cache = None
        if self.tab_name in ("All Models", "Workspaces"):
            self.scope = "session"
            self._open(0)
            return
        self.scope = "workspace" if self.scope == "session" else "session"
        self.offset = 0

    def _toggle_scope(self) -> None:
        """Cycle between workspace, global, and current-session views."""
        if not self._has_global and not self._has_session:
            return
        if self.inspected_workspace is not None:
            self._exit_inspect()
            return
        if self.tab_name == "Models":
            if self.scope == "session":
                self.scope = "workspace"
                self.offset = 0
                return
            if self._has_global:
                self._open(self._tabs.index("All Models"))
                return
            if self._has_session:
                self.scope = "session"
                self.offset = 0
                return
        if self.tab_name in ("All Models", "Workspaces"):
            if self._load_error is not None and self.global_ledger is None:
                self._load_error = None
                self._ensure_global_loaded()
                return
            self.scope = "session" if self._has_session else "workspace"
            self._open(0)
            return
        if self.scope == "global" and self._load_error is not None and self.global_ledger is None:
            self._load_error = None
            self._ensure_global_loaded()
            return
        if self.scope == "workspace":
            self.scope = "global" if self._has_global else "session"
        elif self.scope == "global":
            self.scope = "session" if self._has_session else "workspace"
        else:
            self.scope = "workspace"
        self.offset = 0
        if self._needs_global():
            self._ensure_global_loaded()

    def _scroll(self, rows: int) -> None:
        """Move the body, never past its first row or its last."""
        _, body = self.lines(max(1, self.rect.width - 4))
        furthest = max(0, len(body) - self._body_rows)
        self.offset = min(max(0, self.offset + rows), furthest)

    def _move_day(self, key: str) -> None:
        """Move the chosen calendar day: a day for up and down, a week for left and right."""
        step = {"left": -7, "right": 7, "up": -1, "down": 1}.get(key)
        earliest = charts.first_day(self.today, charts.weeks_that_fit(max(1, self.rect.width - 4)))
        if key == "home":
            self.selected = earliest
        elif key == "end":
            self.selected = self.today
        elif step is not None:
            self.selected = min(self.today, max(earliest, self.selected + timedelta(days=step)))

    # -- painting -----------------------------------------------------------
    def style_of(self, role: str) -> Style:
        """Return how a role is painted in the active theme, cached per theme and role."""
        theme = self.theme
        cached = self._style_cache
        if cached is None or cached[0] is not theme:
            styles: dict[str, Style] = {}
            self._style_cache = (theme, styles)
        else:
            styles = cached[1]
        style = styles.get(role)
        if style is not None:
            return style
        style = self._compute_style(role, theme)
        styles[role] = style
        return style

    def _compute_style(self, role: str, theme: Theme) -> Style:
        """Build one role's style for ``theme``, blending its colours once."""
        page = theme.surface_alt
        lum = relative_luminance(page)
        dark = lum is None or lum < 0.5
        if role.startswith("sel:"):
            base = self.style_of(role.removeprefix("sel:"))
            ground = blend(page, theme.accent, 0.18 if dark else 0.14)
            return Style(foreground=base.foreground, background=ground, bold=base.bold)
        if role.startswith("heat"):
            chosen = role.endswith("*")
            level = int(role.removeprefix("heat").removesuffix("*"))
            if level == 0:
                colour = blend(page, theme.text, 0.14)
            else:
                colour = blend(page, heat_colour(theme), HEAT[level])
            # The day the arrow keys are on sits on a neutral lift of the page: the ramp's own colours are the data,
            # and a tinted ground would pull the cell towards one of its neighbours.
            ground = blend(page, theme.text, 0.24 if dark else 0.18) if chosen else page
            return Style(foreground=colour, background=ground, bold=chosen)
        if role.startswith("cool"):
            level = int(role.removeprefix("cool"))
            cached_base = "#45b8ac" if dark else "#0d9488"
            if level == 0:
                colour = blend(page, theme.text, 0.14)
            else:
                colour = blend(page, cached_base, HEAT[level])
            return Style(foreground=colour, background=page)
        if role == "scope_ws":
            return Style(foreground=theme.text, background=blend(page, theme.text, 0.16), bold=True)
        if role == "scope_global":
            return Style(foreground=theme.accent_bright, background=blend(page, theme.accent, 0.26), bold=True)
        reasoning = "#c084fc" if dark else "#7c3aed"
        rank_top = "#fbbf24" if dark else "#b45309"
        cached = "#45b8ac" if dark else "#0d9488"
        pie_sky = "#38bdf8" if dark else "#0284c7"
        pie_rose = "#fb7185" if dark else "#e11d48"
        colours = {
            "text": theme.text,
            "heading": theme.text,
            "value": theme.text,
            "subtle": theme.subtle,
            "muted": theme.muted,
            "accent": theme.accent_bright,
            "rank_top": rank_top,
            "reasoning": reasoning,
            "input": theme.accent,
            "output": theme.warning,
            "quota_hot": theme.error,
            "cached": cached,
            "cached_value": cached,
            "input_label": blend(theme.muted, theme.accent, 0.72),
            "output_label": blend(theme.muted, theme.warning, 0.72),
            "cached_label": blend(theme.muted, cached, 0.72),
            "track": blend(page, theme.text, 0.24),
            "pie0": theme.accent,
            "pie1": pie_sky,
            "pie2": theme.warning,
            "pie3": reasoning,
            "pie4": pie_rose,
            "pie5": cached,
            "pie_other": theme.muted,
        }
        bold = role in ("heading", "value", "rank_top")
        return Style(foreground=colours.get(role, theme.text), background=page, bold=bold)

    def render(self, canvas) -> None:
        """Fill the page, then draw the unified tab bar, rule, totals, scrolling body, and key footer."""
        if self.rect.empty:
            self._tab_hitboxes.clear()
            self._scope_hitbox = None
            return
        theme = self.theme
        surface = theme.surface_alt
        rect = self.rect
        canvas.fill(rect.x, rect.y, rect.width, rect.height, Style(background=surface))
        x = rect.x + 2
        room = max(0, rect.width - 4)
        if rect.height < 3:
            self._tab_hitboxes.clear()
            self._scope_hitbox = None
            draw_key_footer(
                canvas, theme, x, rect.bottom - 1, room, self._footer_candidates(scrollable=False), background=surface
            )
            return

        ws_ledger = self._effective_workspace_ledger()
        global_ledger = self._effective_global_ledger()
        sessions_ledger = (
            global_ledger
            if (self._has_global and self.scope == "global" and self.inspected_workspace is None)
            else ws_ledger
        )
        sessions_count = len(sessions_ledger.sessions) if sessions_ledger is not None else None
        tab_items: list[TabItem] = [
            TabItem("Models", len(ws_ledger.models)),
            TabItem("Sessions", sessions_count),
            TabItem("Calendar"),
        ]
        if self._has_global:
            all_models_count = len(global_ledger.models) if global_ledger is not None else None
            ws_count = len(global_ledger.workspaces) if global_ledger is not None else None
            tab_items.append(TabItem("All Models", all_models_count))
            tab_items.append(TabItem("Workspaces", ws_count))

        strip_w = self._header_strip_width(tab_items, self.tab)
        right_limit = max(0, room - strip_w - 2) if strip_w <= room else 0
        right_spans = self._right_header_spans(theme, surface, room, max_width=right_limit) if right_limit > 0 else ()
        full_strip = draw_tab_bar(
            canvas,
            theme,
            x,
            rect.y + 1,
            room,
            title="Usage",
            tabs=tuple(tab_items),
            active=self.tab,
            right_spans=right_spans,
            background=surface,
            hitboxes=self._tab_hitboxes,
        )
        self._scope_hitbox = None
        if self._has_global and right_spans and full_strip:
            right_width = sum(display_width(span.text) for span in right_spans)
            tabs_end = self._tab_hitboxes[-1][1] if self._tab_hitboxes else x
            right_edge = x + room
            if tabs_end + 2 + right_width <= right_edge:
                self._scope_hitbox = (right_edge - right_width, right_edge)
        rule_y = rect.y + 2
        if rule_y < rect.bottom - 1:
            draw_rule(canvas, theme, x, rule_y, room, background=surface)

        head, body = self.lines(room)
        head_y = rect.y + 3
        for row, line in enumerate(head):
            if head_y + row >= rect.bottom - 1:
                break
            self._draw(canvas, x, head_y + row, line, room)
        footer_y = rect.bottom - 1
        bottom_rule_y = footer_y - 1
        while True:
            top, body_rows, detail_lines, has_bottom_rule, detail_top = self._body_viewport(head, room)
            self._body_rows = body_rows
            clamped = min(self.offset, max(0, len(body) - self._body_rows))
            if clamped == self.offset:
                break
            self.offset = clamped
        for row, line in enumerate(body[self.offset : self.offset + self._body_rows]):
            self._draw(canvas, x, top + row, line, room)
        if detail_lines:
            for row, line in enumerate(detail_lines):
                self._draw(canvas, x, detail_top + row, line, room)
        if has_bottom_rule:
            draw_rule(canvas, theme, x, bottom_rule_y, room, background=surface)
            if len(body) > self._body_rows:
                shown_end = min(len(body), self.offset + self._body_rows)
                pos_tag = f" {self.offset + 1}-{shown_end}/{len(body)} "
                tag_w = display_width(pos_tag)
                if tag_w < room:
                    canvas.draw_text(
                        x + room - tag_w,
                        bottom_rule_y,
                        pos_tag,
                        Style(foreground=theme.muted, background=surface),
                        max_width=tag_w,
                    )
        draw_key_footer(
            canvas,
            theme,
            x,
            footer_y,
            room,
            self._footer_candidates(scrollable=len(body) > self._body_rows),
            background=surface,
        )

    def _active_detail_lines(self, room: int, max_lines: int) -> list[charts.Line]:
        """Return pinned detail lines for the active Workspaces or Sessions row when clipped."""
        if max_lines <= 0:
            return []
        if self._selected_workspace_detail is not None:
            return self._workspace_detail_lines(room, max_lines)
        if self._sessions_detail_meta is not None:
            return self._session_detail_lines(room, max_lines)
        return []

    def _session_detail_lines(self, room: int, max_lines: int) -> list[charts.Line]:
        """Return full title and omitted columns for the top visible session when any field was clipped."""
        meta = self._sessions_detail_meta
        if meta is None or room < 20 or max_lines <= 0:
            return []
        sessions, title_room, dropped_ws, dropped_cache, dropped_began = meta
        if not sessions:
            return []
        idx = min(max(0, self.offset), len(sessions) - 1)
        row = sessions[idx]
        title = row.title or "(untitled)"
        title_truncated = display_width(title) > title_room
        if not (title_truncated or dropped_ws or dropped_cache or dropped_began):
            return []
        chunks: list[charts.Line] = []
        if dropped_ws and row.workspace:
            ws_disp = charts.workspace_display_path(row.workspace)
            chunks.append([(tail_text(ws_disp, max(12, room // 2)), "accent")])
        if dropped_began:
            chunks.append([(f"began {charts._stamp(row.started.astimezone(), 12).strip()}", "muted")])
        if dropped_cache:
            chunks.append([(f"cached {charts.percent(row.tokens.cache_share)}", "cached")])
        lines: list[charts.Line] = []
        if title_truncated:
            title_w = max(8, room - 2)
            for idx, part in enumerate(wrap_words(title, title_w)):
                prefix = "\u25b8 " if idx == 0 else "  "
                lines.append([(prefix, "accent" if idx == 0 else "text"), (part, "heading" if idx == 0 else "subtle")])
        if chunks:
            lead = "  " if lines else "\u25b8 "
            lead_role = "text" if lines else "accent"
            lines.extend(_wrap_chunks([(lead, lead_role)], chunks, room, sep=[(" \u00b7 ", "muted")], indent="  "))
        return _clip_lines(lines, max_lines, room)

    def _workspace_detail_lines(self, room: int, max_lines: int) -> list[charts.Line]:
        """Return a compact detail strip for the selected workspace when its path or columns were clipped."""
        detail = self._selected_workspace_detail
        if detail is None or room < 20 or max_lines <= 0:
            return []
        entry, path_truncated, dropped_cols = detail
        if not (path_truncated or dropped_cols):
            return []
        display = charts.workspace_display_path(entry.workspace)
        lines: list[charts.Line] = []
        if path_truncated:
            path_room = max(8, room - 2)
            path_budget = max(1, max_lines - (1 if dropped_cols else 0))
            wrapped_path = wrap_columns(display, path_room)
            if len(wrapped_path) > path_budget:
                shown_tail = tail_text(display, path_room)
                lines.append([("\u25b8 ", "accent"), (shown_tail, "heading")])
            else:
                for idx, part in enumerate(wrapped_path):
                    prefix = "\u25b8 " if idx == 0 else "  "
                    lines.append([(prefix, "accent" if idx == 0 else "text"), (part, "heading")])
        if dropped_cols:
            date_str = charts._stamp(entry.updated.astimezone(), 6).strip() if entry.updated is not None else "\u2014"
            chunks: list[charts.Line] = [
                [(f"in {charts.compact(entry.tokens.input_tokens)}", "input")],
                [(f"out {charts.compact(entry.tokens.output_tokens)}", "output")],
                [(f"cached {charts.percent(entry.tokens.cache_share)}", "cached")],
                [(f"{entry.sessions} sess", "subtle")],
                [(date_str, "muted")],
            ]
            lead = "  " if lines else "\u25b8 "
            lead_role = "text" if lines else "accent"
            lines.extend(
                _wrap_chunks(
                    [(lead, lead_role)],
                    chunks,
                    room,
                    sep=[(" \u00b7 ", "muted")],
                    indent="  ",
                )
            )
        return _clip_lines(lines, max_lines, room)

    @staticmethod
    def _header_strip_width(tab_items: Sequence[TabItem], active: int) -> int:
        """Return the columns the full title and tab strip with counts takes, as :func:`draw_tab_bar` lays it out."""
        total = display_width("Usage") + 3
        for index, tab in enumerate(tab_items):
            suffix = f" {tab.count}" if tab.count is not None else ""
            if index == active:
                total += display_width(f" {tab.label}{suffix} ")
            else:
                total += display_width(tab.label) + display_width(suffix)
        return total + 2 * max(0, len(tab_items) - 1)

    def _right_header_spans(
        self, theme: Theme, surface: str, room: int, *, max_width: int | None = None
    ) -> tuple[Span, ...]:
        limit = room if max_width is None else min(room, max_width)
        if limit <= 0:
            return ()
        win_suffix = f" \u00b7 {self.window_label}" if self.window != "all" else ""
        if self._has_global or self._has_session:
            if self.inspected_workspace is not None:
                tail = f"{win_suffix} \u00b7 esc"
                fixed = display_width("Inspect ") + display_width(tail)
                max_label = max(8, min(72, room // 2) - 12)
                label_room = min(max_label, limit - fixed)
                if label_room < 8:
                    return ()
                ws_label = tail_text(charts.workspace_display_path(self.inspected_workspace), label_room)
                return (
                    Span("Inspect ", Style(foreground=theme.warning, background=surface, bold=True)),
                    Span(ws_label, Style(foreground=theme.text, background=surface)),
                    Span(tail, Style(foreground=theme.muted, background=surface)),
                )
            if self._is_session_view():
                tail = f"{win_suffix} \u00b7 g"
                fixed = display_width("Session ") + display_width(tail)
                max_label = max(8, min(72, room // 2) - 10)
                label_room = min(max_label, limit - fixed)
                if label_room < 6:
                    return ()
                sess_label = tail_text(self.session_label or "current", label_room)
                return (
                    Span("Session ", Style(foreground=theme.accent, background=surface, bold=True)),
                    Span(sess_label, Style(foreground=theme.text, background=surface)),
                    Span(tail, Style(foreground=theme.muted, background=surface)),
                )
            if self._is_global_view():
                global_data = self._effective_global_ledger()
                tail = f"{win_suffix} \u00b7 g"
                labels = ["Global"]
                if global_data is not None:
                    labels = [f"Global ({len(global_data.workspaces)} ws)", "Global"]
                for label in labels:
                    if display_width(label) + display_width(tail) <= limit:
                        return (
                            Span(label, Style(foreground=theme.accent_bright, background=surface, bold=True)),
                            Span(tail, Style(foreground=theme.muted, background=surface)),
                        )
                return ()
            tail = f"{win_suffix} \u00b7 g"
            fixed = display_width("Workspace ") + display_width(tail)
            max_label = max(8, min(72, room // 2) - 10)
            label_room = min(max_label, limit - fixed)
            if label_room < 8:
                return ()
            ws_label = tail_text(self.workspace or "This workspace", label_room)
            return (
                Span("Workspace ", Style(foreground=theme.muted, background=surface)),
                Span(ws_label, Style(foreground=theme.subtle, background=surface)),
                Span(tail, Style(foreground=theme.muted, background=surface)),
            )
        if self.workspace:
            tail = win_suffix
            max_budget = max(12, min(72, room // 2))
            budget = min(max_budget, limit - display_width(tail))
            if budget < 4:
                return ()
            text = tail_text(self.workspace, budget) + tail
            return (Span(text, Style(foreground=theme.muted, background=surface)),)
        return ()

    def _footer_candidates(self, *, scrollable: bool) -> tuple[tuple[KeyHint, ...], ...]:
        tab_key = f"Tab / 1-{len(self._tabs)}"
        esc_label = "workspaces" if self.inspected_workspace is not None else "back"
        window_hint: KeyHint = ("t", f"range:{self.window_label}")
        if self.inspected_workspace:
            next_scope_label = "workspaces"
        elif self._is_session_view():
            next_scope_label = "workspace"
        elif self._is_global_view():
            next_scope_label = "session" if self._has_session else "workspace"
        else:
            next_scope_label = "global" if self._has_global else "session"
        scope_hint: tuple[KeyHint, ...] = (("g", next_scope_label),) if (self._has_global or self._has_session) else ()
        scroll_hint: tuple[KeyHint, ...] = (("\u2191\u2193", "scroll"),) if scrollable else ()
        esc_only: tuple[KeyHint, ...] = (("Esc", esc_label),)
        if self.tab_name == "Workspaces":
            return (
                (
                    (tab_key, "switch"),
                    ("Enter", "inspect"),
                    ("s", "sort"),
                    window_hint,
                    *scope_hint,
                    ("Esc", esc_label),
                ),
                (("Tab", "switch"), ("Enter", "inspect"), ("s", "sort"), ("t", "range"), ("Esc", esc_label)),
                (("Tab", "switch"), ("Enter", "inspect"), ("Esc", esc_label)),
                (("Enter", "inspect"), *scroll_hint, ("Esc", esc_label)),
                (("Enter", "inspect"), ("s", "sort"), ("Esc", esc_label)),
                (("Enter", "inspect"), ("Esc", esc_label)),
                esc_only,
            )
        if self.tab_name in ("Models", "All Models"):
            scroll_or_scope = (
                (("Tab", "switch"), *scroll_hint, ("Esc", esc_label))
                if scrollable
                else (("Tab", "switch"), *scope_hint, ("Esc", esc_label))
            )
            return (
                ((tab_key, "switch"), ("s", "sort"), window_hint, *scope_hint, *scroll_hint, ("Esc", esc_label)),
                (("Tab", "switch"), ("s", "sort"), ("t", "range"), *scope_hint, *scroll_hint, ("Esc", esc_label)),
                (("Tab", "switch"), ("s", "sort"), *scope_hint, *scroll_hint, ("Esc", esc_label)),
                scroll_or_scope,
                (("Tab", "switch"), *scope_hint, ("Esc", esc_label)),
                (("Tab", "switch"), ("Esc", esc_label)),
                esc_only,
            )
        if self.tab_name == "Calendar":
            return (
                (
                    (tab_key, "switch"),
                    window_hint,
                    *scope_hint,
                    ("\u2190\u2192\u2191\u2193", "choose day"),
                    ("Esc", esc_label),
                ),
                (("Tab", "switch"), ("t", "range"), *scope_hint, ("arrows", "day"), ("Esc", esc_label)),
                (("Tab", "switch"), ("arrows", "day"), ("Esc", esc_label)),
                (("Tab", "switch"), ("Esc", esc_label)),
                esc_only,
            )
        if scrollable:
            return (
                ((tab_key, "switch"), window_hint, *scope_hint, ("\u2191\u2193", "scroll"), ("Esc", esc_label)),
                (("Tab", "switch"), ("t", "range"), *scope_hint, ("\u2191\u2193", "scroll"), ("Esc", esc_label)),
                (("Tab", "switch"), ("t", "range"), ("\u2191\u2193", "scroll"), ("Esc", esc_label)),
                (("Tab", "switch"), *scope_hint, ("\u2191\u2193", "scroll"), ("Esc", esc_label)),
                (("Tab", "switch"), *scope_hint, ("Esc", esc_label)),
                (("Tab", "switch"), ("Esc", esc_label)),
                esc_only,
            )
        return (
            ((tab_key, "switch"), window_hint, *scope_hint, ("Esc", esc_label)),
            (("Tab", "switch"), *scope_hint, ("Esc", esc_label)),
            (("Tab", "switch"), ("Esc", esc_label)),
            esc_only,
        )

    def _draw(self, canvas, x: int, y: int, line: charts.Line, room: int) -> None:
        """Draw one line of roles from ``x``, stopping at the edge of the page."""
        used = 0
        for text, role in line:
            if used >= room:
                break
            used += canvas.draw_text(x + used, y, text, self.style_of(role), max_width=room - used)
