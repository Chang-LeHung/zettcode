"""Regression tests for responsive command panel layouts in ``zettcode-commands``."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from zettcode.app.ui.widgets.history_view import HistoryView
from zettcode.commands.help import help_text
from zettcode.commands.rewind import RewindPage
from zettcode.commands.usage_page import UsagePage
from zettcode.plugin_api import Command
from zettcode.presenters import usage_charts as charts
from zettcode.sdk.history import NativeHistory
from zettcode.sdk.session import TreeNode
from zettcode.sdk.types import (
    DayTotals,
    GlobalUsage,
    Message,
    ModelTotals,
    SessionTotals,
    Totals,
    WorkspaceTotals,
    WorkspaceUsage,
)
from zettcode.tui import DARK, Rect
from zettcode.tui.render import display_width
from zettcode.tui.testing import Harness
from zettcode.wire import HARNESS_ZETTCODE

TODAY = date(2026, 10, 16)
NOW = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)
WIDTHS = (200, 160, 140, 120, 100, 80, 60, 40)


def _rich_usage() -> tuple[WorkspaceUsage, GlobalUsage]:
    m1 = ModelTotals(
        "claude-opus-4-5-20251101-extended-thinking-preview",
        Totals(
            requests=142,
            input_tokens=45_200_000,
            output_tokens=1_850_000,
            cache_read_tokens=39_400_000,
            cache_write_tokens=2_100_000,
            reasoning_tokens=420_000,
            duration_ns=820_000_000_000,
            reasoning_duration_ns=120_000_000_000,
            timed_output_tokens=1_500_000,
            timed_duration_ns=20_000_000_000,
            ttft_ns_sum=180_000_000_000,
            ttft_count=140,
        ),
    )
    m2 = ModelTotals(
        "deepseek-reasoner-v3-2-chinese-model-\u6d4b\u8bd5\u6a21\u578b",
        Totals(
            requests=38,
            input_tokens=8_400_000,
            output_tokens=520_000,
            cache_read_tokens=5_100_000,
            reasoning_tokens=180_000,
            duration_ns=210_000_000_000,
            timed_output_tokens=500_000,
            timed_duration_ns=9_000_000_000,
            ttft_ns_sum=42_000_000_000,
            ttft_count=38,
        ),
    )
    sessions = tuple(
        SessionTotals(
            f"sess-{i:08x}",
            (
                f"Refactor command panels table layout & responsive sizing #{i} - "
                "\u4f18\u5316\u7ec8\u7aef\u8868\u683c\u5217\u5bbd\u4e0e\u7a7a\u95f4\u5229\u7528"
                if i % 2 == 0
                else f"Investigate long running subagent daemon streaming issue {i}"
            ),
            NOW - timedelta(days=i + 1, hours=2),
            NOW - timedelta(hours=i * 3),
            Totals(
                requests=10 + i,
                input_tokens=5_000_000 // (i + 1),
                output_tokens=300_000 // (i + 1),
                cache_read_tokens=3_500_000 // (i + 1),
            ),
            (m1.model,),
            workspace=f"/Users/dev/projects/very-long-workspace-name-organization/service-{i}",
        )
        for i in range(6)
    )
    days = tuple(
        DayTotals(
            TODAY - timedelta(days=i),
            Totals(
                requests=10 + i,
                input_tokens=2_000_000 + i * 100_000,
                output_tokens=100_000,
                cache_read_tokens=1_200_000,
            ),
            models=(m1, m2),
            workspaces=(("/Users/dev/projects/very-long-workspace-name-organization/service-0", m1.tokens),),
            hours=((9, 500_000), (14, 1_500_000), (21, 900_000)),
        )
        for i in range(14)
    )
    total = Totals(
        requests=180,
        input_tokens=53_600_000,
        output_tokens=2_370_000,
        cache_read_tokens=44_500_000,
        cache_write_tokens=2_100_000,
        reasoning_tokens=600_000,
        duration_ns=1_030_000_000_000,
        reasoning_duration_ns=120_000_000_000,
        timed_output_tokens=2_000_000,
        timed_duration_ns=29_000_000_000,
        ttft_ns_sum=222_000_000_000,
        ttft_count=178,
    )
    ws = WorkspaceUsage(sessions=sessions, models=(m1, m2), days=days, total=total)
    workspaces = tuple(
        WorkspaceTotals(
            workspace=f"/Users/dev/projects/very-long-workspace-name-organization/service-{i}-backend",
            sessions=12 - i,
            started=NOW - timedelta(days=30),
            updated=NOW - timedelta(hours=i * 5),
            tokens=Totals(
                requests=40 - i * 4,
                input_tokens=15_000_000 // (i + 1),
                output_tokens=600_000 // (i + 1),
                cache_read_tokens=11_000_000 // (i + 1),
            ),
            models=(m1.model,),
            model_totals=(m1,),
            days=days[:3],
        )
        for i in range(6)
    )
    gl = GlobalUsage(workspaces=workspaces, sessions=sessions, models=(m1, m2), days=days, total=total)
    return ws, gl


# -- /usage responsive layout & full-field visibility ---------------------------------------------


@pytest.mark.parametrize("tab", ["Models", "Sessions", "Calendar", "All Models", "Workspaces"])
@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("height", (40, 24))
def test_usage_page_never_overflows_across_tabs_widths_and_heights(tab: str, width: int, height: int) -> None:
    ws, gl = _rich_usage()
    page = UsagePage(
        ws,
        workspace="~/projects/very-long-workspace-name-organization/service-0-backend",
        workspace_path="/Users/dev/projects/very-long-workspace-name-organization/service-0-backend",
        global_ledger=gl,
        scope="global" if tab in ("Sessions", "Calendar") else "workspace",
        today=TODAY,
        tab=tab,
    )
    snap = Harness(page, width=width, height=height, theme=DARK).render()
    for line in snap.text.splitlines():
        assert display_width(line.rstrip()) <= width, (tab, width, height, line)


def test_usage_models_tab_uses_wide_width_fully_and_preserves_dropped_columns_when_narrow() -> None:
    ws, gl = _rich_usage()
    wide = UsagePage(ws, workspace="~/api", global_ledger=gl, today=TODAY, tab="Models")
    wide_text = Harness(wide, width=200, height=30, theme=DARK).render().text
    # On 200 columns, long ASCII and CJK model names render completely with zero truncation.
    assert "claude-opus-4-5-20251101-extended-thinking-preview" in wide_text
    assert "deepseek-reasoner-v3-2-chinese-model-\u6d4b\u8bd5\u6a21\u578b" in wide_text
    assert "\u2026" not in wide_text

    # On 60 columns, omitted columns (input/output/reason/TTFT/speed/req) stay visible on indented detail rows.
    narrow = UsagePage(ws, workspace="~/api", global_ledger=gl, today=TODAY, tab="Models")
    narrow_text = "\n".join("".join(t for t, _ in line) for line in narrow.lines(56)[1])
    assert "in 45.2M" in narrow_text
    assert "out 1.85M" in narrow_text
    assert "142 req" in narrow_text
    assert "claude-opus-4-5-20251101-extended-thinking-preview" in narrow_text


def test_usage_workspaces_tab_shows_full_paths_on_wide_and_detail_strip_on_narrow() -> None:
    ws, gl = _rich_usage()
    ws_path = "/Users/dev/projects/very-long-workspace-name-organization/service-0-backend"
    wide = UsagePage(ws, workspace="~/api", workspace_path=ws_path, global_ledger=gl, today=TODAY, tab="Workspaces")
    wide_text = Harness(wide, width=160, height=28, theme=DARK).render().text
    assert str(Path(ws_path)) in wide_text
    assert "\u2026" not in wide_text

    narrow = UsagePage(ws, workspace="~/api", workspace_path=ws_path, global_ledger=gl, today=TODAY, tab="Workspaces")
    narrow_text = Harness(narrow, width=60, height=24, theme=DARK).render().text
    # The pinned selected-workspace detail strip surfaces omitted columns cleanly.
    assert "in 15.0M" in narrow_text
    assert "out 600K" in narrow_text
    assert "12 sess" in narrow_text


def test_usage_sessions_tab_expands_titles_beyond_48_cols_on_wide_terminals() -> None:
    ws, gl = _rich_usage()
    page = UsagePage(ws, workspace="~/api", global_ledger=gl, scope="global", today=TODAY, tab="Sessions")
    wide_text = Harness(page, width=200, height=24, theme=DARK).render().text
    assert (
        "Refactor command panels table layout & responsive sizing #0 - "
        "\u4f18\u5316\u7ec8\u7aef\u8868\u683c\u5217\u5bbd\u4e0e\u7a7a\u95f4\u5229\u7528"
    ) in wide_text
    assert "\u2026" not in wide_text


def test_usage_calendar_tab_shows_untruncated_day_breakdown_and_wraps_on_narrow() -> None:
    ws, gl = _rich_usage()
    wide = UsagePage(ws, workspace="~/api", global_ledger=gl, scope="global", today=TODAY, tab="Calendar")
    wide_text = Harness(wide, width=140, height=28, theme=DARK).render().text
    assert "claude-opus-4-5-20251101-extended-thinking-preview" in wide_text
    assert "deepseek-reasoner-v3-2-chinese-model-\u6d4b\u8bd5\u6a21\u578b" in wide_text
    day_workspace = "/Users/dev/projects/very-long-workspace-name-organization/service-0"
    assert str(Path(day_workspace)) in wide_text

    narrow = UsagePage(ws, workspace="~/api", global_ledger=gl, scope="global", today=TODAY, tab="Calendar")
    narrow_text = Harness(narrow, width=60, height=28, theme=DARK).render().text
    assert "10 requests" in narrow_text
    assert "busiest" in narrow_text


def test_usage_page_empty_and_error_states_render_cleanly_at_narrow_widths() -> None:
    empty = WorkspaceUsage(sessions=(), models=(), days=(), total=Totals())
    page = UsagePage(empty, workspace="~/api", today=TODAY, tab="Models")
    text = Harness(page, width=40, height=16, theme=DARK).render().text
    assert "No model replies" in text

    async def boom() -> GlobalUsage:
        raise RuntimeError("network timeout connecting to remote ledger")

    err_page = UsagePage(empty, workspace="~/api", load_global=boom, today=TODAY, tab="All Models")
    err_page._load_error = "network timeout connecting to remote ledger"
    err_text = " ".join(Harness(err_page, width=40, height=16, theme=DARK).render().text.split())
    assert "network timeout connecting to remote ledger" in err_text and "press g to retry" in err_text


# -- /rewind responsive preview -------------------------------------------------------------------


@pytest.mark.parametrize("width", WIDTHS)
def test_rewind_page_shows_long_prompts_and_cjk_preview_without_overflow(width: int) -> None:
    long_prompt = (
        "Please audit all TUI command panels and optimize column widths, wrapping, and detail display "
        "across wide and narrow terminals with full CJK support "
        "\u8bf7\u68c0\u67e5\u6240\u6709\u547d\u4ee4\u9762\u677f\u7684\u8868\u683c\u5217\u5bbd\u4e0e\u5bbd\u5b57\u7b26\u5bf9\u9f50"
    )
    nodes = [
        TreeNode("n1", None, Message("user", "earlier short prompt"), True, True, NOW - timedelta(hours=2)),
        TreeNode("n2", "n1", Message("user", long_prompt), True, True, NOW - timedelta(minutes=5)),
    ]

    page = RewindPage(nodes, on_select=lambda _: None, on_cancel=lambda: None, now=NOW)
    snap = Harness(page, width=width, height=18, theme=DARK).render()
    for line in snap.text.splitlines():
        assert display_width(line.rstrip()) <= width, (width, line)
    if width >= 180:
        # No premature 160-character slicing on wide terminals.
        assert "\u5bf9\u9f50" in snap.text
    if width == 80:
        # Truncated selected prompt shows wrapped preview lines above the bottom rule.
        assert "\u8bf7\u68c0\u67e5\u6240\u6709\u547d\u4ee4\u9762\u677f" in snap.text


# -- external_history responsive chrome & footer --------------------------------------------------


@pytest.mark.parametrize("width", (140, 80, 60, 40))
async def test_history_view_renders_clean_rule_and_progressive_footer(width: int) -> None:
    async def read(_cursor: int | None) -> NativeHistory:
        return NativeHistory(messages=(Message("user", "hello history"),))

    view = HistoryView(HARNESS_ZETTCODE, "very-long-session-label-for-external-history-view", lambda: None, read)
    if view.task is not None:
        await view.task
    await asyncio.sleep(0)
    snap = Harness(view, width=width, height=16, theme=DARK).render()
    lines = snap.text.splitlines()
    for line in lines:
        assert display_width(line.rstrip()) <= width, (width, line)
    assert "\u2500" in lines[2]
    assert "Esc back" in lines[-1]


# -- Second-pass refinements: short-name canyon, Sessions detail, Calendar trends, Rewind scroll, /help ---


def test_usage_short_names_at_200w_avoid_blank_canyon() -> None:
    short_models = (
        ModelTotals(
            "gpt-5", Totals(requests=12, input_tokens=500_000, output_tokens=50_000, cache_read_tokens=300_000)
        ),
        ModelTotals("o3-mini", Totals(requests=4, input_tokens=100_000, output_tokens=20_000)),
    )
    local = WorkspaceUsage(
        sessions=(),
        models=short_models,
        days=(DayTotals(TODAY, short_models[0].tokens),),
        total=short_models[0].tokens,
    )
    api_path = str(Path("/tmp/api"))
    web_path = str(Path("/tmp/web"))
    ws = (
        WorkspaceTotals(api_path, 2, NOW, NOW, short_models[0].tokens, ("gpt-5",), short_models[:1], local.days),
        WorkspaceTotals(web_path, 1, NOW, NOW, short_models[1].tokens, ("o3-mini",), short_models[1:], local.days),
    )
    global_u = GlobalUsage(
        workspaces=ws, sessions=(), models=short_models, days=local.days, total=short_models[0].tokens
    )
    page = UsagePage(local, workspace="~/api", global_ledger=global_u, today=TODAY, tab="Models")
    snap = Harness(page, width=200, height=22, theme=DARK).render()
    model_row = next(line for line in snap.text.splitlines() if "gpt-5" in line and "\u2501" in line)
    # No giant 40+ space canyon between short name and share bar, and share bar expands cleanly.
    assert " " * 40 not in model_row
    assert "\u2501" * 28 in model_row

    page_ws = UsagePage(local, workspace="~/api", global_ledger=global_u, today=TODAY, tab="Workspaces")
    ws_snap = Harness(page_ws, width=200, height=22, theme=DARK).render()
    ws_row = next(line for line in ws_snap.text.splitlines() if api_path in line and "\u2501" in line)
    assert " " * 40 not in ws_row
    assert "\u2501" * 28 in ws_row


@pytest.mark.parametrize("width", (80, 60))
def test_usage_sessions_tab_surfaces_clipped_session_details(width: int) -> None:
    local, global_u = _rich_usage()
    page = UsagePage(local, workspace="~/api", global_ledger=global_u, today=TODAY, tab="Sessions")
    snap = Harness(page, width=width, height=20, theme=DARK).render()
    for line in snap.text.splitlines():
        assert display_width(line.rstrip()) <= width, (width, line)
    joined = " ".join(snap.text.split())
    # Pinned detail strip surfaces the clipped full CJK title and hidden metrics without breaking scrolling.
    assert "\u4f18\u5316\u7ec8\u7aef\u8868\u683c\u5217\u5bbd\u4e0e\u7a7a\u95f4\u5229\u7528" in joined
    if width == 60:
        assert "cached" in joined


@pytest.mark.parametrize("width", (200, 140, 80, 40))
def test_usage_calendar_tab_scales_trends_cleanly(width: int) -> None:
    local, global_u = _rich_usage()
    page = UsagePage(local, workspace="~/api", global_ledger=global_u, today=TODAY, tab="Calendar")
    snap = Harness(page, width=width, height=34, theme=DARK).render()
    for line in snap.text.splitlines():
        assert display_width(line.rstrip()) <= width, (width, line)
    all_body = "\n".join("".join(t for t, _ in line) for line in page.lines(max(1, width - 4))[1])
    assert "By day" in all_body
    if width >= 140:
        # Wide terminals stretch the 14-day / hourly / weekday sparkline micro-charts to chart_w = 60.
        last_line = next(line for line in all_body.splitlines() if "Last 14d" in line)
        assert display_width(last_line) >= 85


def test_rewind_page_layout_matches_render_and_shows_scroll_position_tag() -> None:
    nodes = [
        TreeNode(
            f"n{i}",
            f"n{i - 1}" if i else None,
            Message("user", f"Prompt number {i} asking to inspect command panel table layouts across widths"),
            True,
            True,
            NOW - timedelta(minutes=20 - i),
        )
        for i in range(15)
    ]

    page = RewindPage(nodes, on_select=lambda _: None, on_cancel=lambda: None, now=NOW)
    page.layout(Rect(0, 0, 80, 14))
    pre_height = page.list.rect.height
    assert pre_height > 0
    snap = Harness(page, width=80, height=14, theme=DARK).render()
    assert page.list.rect.height == pre_height
    assert "/15" in snap.text


def test_rewind_page_list_height_stays_constant_across_short_and_long_prompts() -> None:
    nodes = [
        TreeNode(
            f"n{i}",
            f"n{i - 1}" if i else None,
            Message(
                "user",
                f"Short {i}"
                if i % 2 == 0
                else (
                    f"Very long wrapping prompt {i} that spans multiple lines inside the preview area "
                    "so stepping between short and long prompts must never resize the list."
                ),
            ),
            True,
            True,
            NOW - timedelta(minutes=20 - i),
        )
        for i in range(12)
    ]
    from zettcode.tui import KeyEvent

    page = RewindPage(nodes, on_select=lambda _: None, on_cancel=lambda: None, now=NOW)
    harness = Harness(page, width=80, height=14, theme=DARK)
    harness.render()
    initial_height = page.list.rect.height
    assert initial_height > 0
    for _ in range(10):
        harness.dispatch(KeyEvent(key="up"))
        harness.render()
        assert page.list.rect.height == initial_height


def test_help_text_formats_key_groups_as_markdown_bullets() -> None:
    commands = (Command("/usage", "show token usage", None, "plugin"),)
    text = help_text(commands)
    assert "**Keys**\n- **Input**:" in text
    assert "- **Transcript**:" in text
    assert "- **While busy**:" in text
    assert "- **Sidebar**:" in text
    assert "- **Customize**:" in text


# -- Third-pass regressions: narrow-width clipping, dropped detail lines, and header/footer fit ---------------

WS_PATH = "/Users/dev/projects/very-long-workspace-name-organization/service-0-backend"


def _usage_page(tab: str, *, width: int = 80, height: int = 24, window: str = "all"):
    ws, gl = _rich_usage()
    return UsagePage(
        ws,
        workspace="~/projects/very-long-workspace-name-organization/service-0-backend",
        workspace_path=WS_PATH,
        global_ledger=gl,
        scope="global" if tab in ("Sessions", "Calendar") else "workspace",
        window=window,
        today=TODAY,
        tab=tab,
    )


@pytest.mark.parametrize("tab", ["Models", "Sessions", "Calendar", "All Models", "Workspaces"])
@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("window", ("all", "30d"))
def test_usage_generated_lines_never_exceed_the_page_room(tab: str, width: int, window: str) -> None:
    page = _usage_page(tab, window=window)
    room = width - 4
    head, body = page.lines(room)
    for line in (*head, *body):
        assert charts.line_width(line) <= room, (tab, width, window, "".join(text for text, _ in line))


def test_usage_summary_keeps_total_visible_with_a_long_window_badge_at_40_columns() -> None:
    snap = Harness(_usage_page("Models", window="30d"), width=40, height=24, theme=DARK).render()
    joined = " ".join(snap.text.split())
    assert "Workspace · 30d" in joined
    assert "38.5M tokens" in joined


def test_usage_calendar_narrow_wraps_breakdown_and_keeps_trend_stats_and_axis() -> None:
    page = _usage_page("Calendar")
    body_text = "\n".join("".join(text for text, _ in line) for line in page.lines(36)[1])
    assert "Models" in body_text and "Workspaces" in body_text
    assert "(47.0M)" in body_text and "(8.92M)" in body_text
    assert "avg 2.75M/d" in body_text
    assert "7d 2.40M/d (-23%)" in body_text
    assert "Oct  3  Oct 16" in body_text
    assert "Mo Tu We Th Fr Sa Su" in body_text
    assert "peak Sat" in body_text


def test_usage_calendar_narrow_renders_without_clipping_any_generated_line() -> None:
    page = _usage_page("Calendar")
    head, body = page.lines(36)
    rendered = Harness(page, width=40, height=40, theme=DARK).render()
    # The full generated set must fit the 36-column room so nothing is cut by the canvas edge.
    assert all(charts.line_width(line) <= 36 for line in (*head, *body))
    joined = " ".join(rendered.text.split())
    assert "(-23%)" in joined


def test_usage_sessions_detail_keeps_full_title_and_omitted_figures_at_40_columns() -> None:
    snap = Harness(_usage_page("Sessions"), width=40, height=24, theme=DARK).render()
    joined = " ".join(snap.text.split())
    assert "优化终端表格列宽与空间利用" in joined
    assert "began " in joined
    assert "cached 70.00%" in joined
    assert "service-0" in joined
    for line in snap.text.splitlines():
        assert display_width(line.rstrip()) <= 40


def test_usage_sessions_detail_at_short_height_marks_the_cut_with_an_ellipsis() -> None:
    snap = Harness(_usage_page("Sessions"), width=40, height=14, theme=DARK).render()
    detail_row = next(
        line for line in snap.text.splitlines() if "Refactor command panels table" in line.strip() and "▸" in line
    )
    assert detail_row.rstrip().endswith("…")


def test_usage_workspaces_detail_wraps_the_full_path_and_figures_at_40_columns() -> None:
    snap = Harness(_usage_page("Workspaces"), width=40, height=24, theme=DARK).render()
    joined = " ".join(snap.text.split())
    compact = "".join(snap.text.split())
    assert str(Path(WS_PATH)) in compact
    assert "in 15.0M" in joined and "out 600K" in joined
    assert "cached 73.33%" in joined and "12 sess" in joined


def test_usage_models_detail_wraps_full_model_names_at_40_columns() -> None:
    page = _usage_page("Models")
    head, body = page.lines(36)
    detail = "".join(
        "".join(text for text, _ in line).strip() for line in body if "".join(t for t, _ in line).startswith("     ")
    )
    assert "claude-opus-4-5-20251101-extended-thinking-preview" in detail
    assert "deepseek-reasoner-v3-2-chinese-model-测试模型" in detail
    assert all(charts.line_width(line) <= 36 for line in (*head, *body))


@pytest.mark.parametrize("width", (120, 140, 160))
def test_usage_header_keeps_the_scope_span_when_the_workspace_path_is_long(width: int) -> None:
    page = _usage_page("Models")
    snap = Harness(page, width=width, height=14, theme=DARK).render()
    header = snap.text.splitlines()[1]
    assert "Workspace" in header
    assert "service-0-backend" in header
    assert page._scope_hitbox is not None


def test_usage_workspaces_footer_stays_readable_at_40_columns() -> None:
    snap = Harness(_usage_page("Workspaces"), width=40, height=24, theme=DARK).render()
    assert snap.text.splitlines()[-1].rstrip().endswith("Esc back")


def test_usage_sessions_detail_matches_the_viewport_after_a_clamped_offset() -> None:
    lengths = (1, 30, 2, 25, 3, 20, 4, 15, 5, 10, 6, 8, 2, 28, 1, 22, 3, 18, 4, 12)
    sessions = tuple(
        SessionTotals(
            f"sess-{i:08x}",
            ("word " * n).strip(),
            NOW - timedelta(days=1),
            NOW - timedelta(hours=i),
            Totals(
                requests=10 + i,
                input_tokens=5_000_000 // (i + 1),
                output_tokens=300_000 // (i + 1),
                cache_read_tokens=3_500_000 // (i + 1),
            ),
            ("m",),
            workspace=WS_PATH if i % 2 else "",
        )
        for i, n in enumerate(lengths)
    )
    total = Totals(
        requests=100,
        input_tokens=10_000_000,
        output_tokens=500_000,
        cache_read_tokens=5_000_000,
    )
    ledger = WorkspaceUsage(sessions=sessions, models=(), days=(DayTotals(TODAY, total),), total=total)
    page = UsagePage(ledger, workspace="~/api", workspace_path=WS_PATH, today=TODAY, tab="Sessions")
    page.offset = 15
    snap = Harness(page, width=48, height=28, theme=DARK).render()
    # Clamping an out-of-range offset can change the detail strip's height, which changes the offset again:
    # the strip must belong to the row actually shown at the top, not an intermediate offset.
    assert page.offset == 3
    joined = " ".join(snap.text.split())
    assert "service-0-backend" in joined
    assert "4-15/20" in snap.text
