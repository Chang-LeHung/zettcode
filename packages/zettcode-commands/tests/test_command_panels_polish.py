"""Regression tests for responsive command panel layouts in ``zettcode-commands``."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest

from zettcode.commands.external_history import HistoryView
from zettcode.commands.rewind import RewindPage
from zettcode.commands.usage_page import UsagePage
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
from zettcode.tui import DARK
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
    assert "/Users/dev/projects/very-long-workspace-name-organization/service-0-backend" in wide_text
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
    assert "very-long-workspace-name-organization/service-0" in wide_text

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
