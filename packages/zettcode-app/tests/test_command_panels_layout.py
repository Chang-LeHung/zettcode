"""Regression tests for responsive layout & full-field visibility across command page widgets."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from types import SimpleNamespace

import pytest

from zettcode.app.ui.shell import UPDATE_ROWS
from zettcode.app.ui.widgets.context_page import ContextPage
from zettcode.app.ui.widgets.effort_page import EFFORT_ROWS, EffortPage
from zettcode.app.ui.widgets.keybinds_page import KeybindsPage
from zettcode.app.ui.widgets.model_page import ModelPage
from zettcode.app.ui.widgets.model_settings_page import Action, ModelSettingsPage, Setting, model_settings_rows
from zettcode.app.ui.widgets.plugins_page import PluginRow, PluginsPage
from zettcode.app.ui.widgets.self_compact_page import SelfCompactPage
from zettcode.app.ui.widgets.send_kind_page import SendKindPage
from zettcode.app.ui.widgets.sessions_page import SessionsPage
from zettcode.app.ui.widgets.statusline_page import StatuslinePage
from zettcode.app.ui.widgets.update_page import UpdatePage
from zettcode.budget import SOURCES
from zettcode.commands.handlers import EFFORT_NOTES
from zettcode.presenters.statusline import Part
from zettcode.sdk.types import ContextReport, ContextShare, ModelInfo, SessionInfo, SessionStatsInfo
from zettcode.tui import DARK, KeyEvent, Rect, TextEvent
from zettcode.tui.render import display_width
from zettcode.tui.testing import Harness

NOW = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)
WIDTHS = (200, 160, 140, 120, 100, 80, 60, 40)


def _context_page() -> ContextPage:
    counts = (4_200, 1_850, 12_400, 3_100, 24_800, 78_900, 2_500)
    items = (1, 3, 18, 9, 22, 41, 1)
    shares = tuple(ContextShare(name, c, it) for name, c, it in zip(SOURCES, counts, items, strict=False))
    report = ContextReport(window=200_000, used=127_750, measured_by="tiktoken", shares=shares, from_provider=True)
    return ContextPage(
        report,
        path=PurePosixPath("/Users/dev/.zettcode/sessions/long-hash/conversation.jsonl"),
        workspace=PurePosixPath("/Users/dev/projects/backend-api-server"),
        model="claude-opus-4-5-20251101-extended-thinking-preview",
        trigger=160_000,
        compact_percent=80.0,
        cache_hit_rate=0.842,
        cache_read_tokens=107_500,
        on_apply=lambda _: None,
        on_cancel=lambda: None,
    )


# -- /context responsive bars, grid, and rail -----------------------------------------------------


@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("height", (40, 24))
def test_context_page_scales_to_full_width_and_never_overflows(width: int, height: int) -> None:
    page = _context_page()
    snap = Harness(page, width=width, height=height, theme=DARK).render()
    lines = snap.text.splitlines()
    for line in lines:
        assert display_width(line.rstrip()) <= width, (width, height, line)
    if width >= 140:
        # Full-width gauge, stacked bar, source table, and compress rail span well past the old 72-col cap.
        gauge = next(line for line in lines if "\u2588" in line and "\u2591" in line)
        assert display_width(gauge.rstrip()) == width - 2
        assert page._rail is not None and page._rail[2] > 90
        # Wide layout places window metrics in a two-column grid.
        assert any("Used" in line and "Until compaction" in line for line in lines)


# -- /keybinds dynamic columns & wrapped details --------------------------------------------------


@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("height", (40, 24))
def test_keybinds_page_uses_content_sized_columns_and_wraps_notes(width: int, height: int) -> None:
    page = KeybindsPage({}, on_change=lambda a, k: None, on_reset_all=lambda: None, on_cancel=lambda: None)
    snap = Harness(page, width=width, height=height, theme=DARK).render()
    lines = snap.text.splitlines()
    for line in lines:
        assert display_width(line.rstrip()) <= width, (width, height, line)
    if width >= 120:
        assert "Focus sidebar / composer" in snap.text
        assert "also via chord + !" in snap.text
    # Footer sits flush on the bottom row with no dead blank row beneath it.
    assert "Esc close" in lines[-1]


# -- /plugins responsive widths & narrow safety ---------------------------------------------------


@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("height", (30, 20))
def test_plugins_page_adapts_columns_on_wide_and_narrow_screens(width: int, height: int) -> None:
    rows = (
        PluginRow(
            "project-instructions",
            "zettcode-instructions",
            setting="instructions.enabled",
            description="Load AGENTS.md, CLAUDE.md, and workspace-specific instructions into every turn",
        ),
        PluginRow(
            "very-long-third-party-plugin-name",
            "zettcode-very-long-third-party-pkg",
            description="\u63d0\u4f9b\u5b8c\u6574\u7684\u591a\u6a21\u578b\u76d1\u63a7\u4e0e HTML \u5bfc\u51fa",
        ),
        PluginRow(
            "broken-plugin",
            "zettcode-broken",
            failure="ModuleNotFoundError: No module named 'optional_dependency_xyz'",
        ),
    )
    page = PluginsPage(rows, on_apply=lambda _: None, on_cancel=lambda: None)
    snap = Harness(page, width=width, height=height, theme=DARK).render()
    lines = snap.text.splitlines()
    for line in lines:
        assert display_width(line.rstrip()) <= width, (width, height, line)
    # Even at 40 columns, the switch rail + on/off stay visible without clipping past the right edge.
    assert "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u25cf on" in snap.text
    if width >= 160:
        assert "very-long-third-party-plugin-name" in snap.text
        assert "zettcode-very-long-third-party-pkg" in snap.text


# -- /resume (SessionsPage) flush-right alignment & narrow detail bar -----------------------------


@pytest.mark.parametrize("width", WIDTHS)
def test_sessions_page_aligns_right_on_wide_and_shows_detail_bar_on_narrow(width: int) -> None:
    sessions = [
        SessionInfo(
            "01a1010fabcdef12",
            "Refactor command panels table layout & responsive sizing for wide terminals",
            NOW - timedelta(minutes=3),
            NOW - timedelta(minutes=3),
        ),
        SessionInfo(
            "01a10119abcdef34",
            "\u4f18\u5316 TUI \u547d\u4ee4\u9762\u677f\u8868\u683c\u5217\u5bbd\u4e0e\u5bbd\u5b57\u7b26\u5bf9\u9f50",
            NOW - timedelta(hours=2),
            NOW - timedelta(hours=2),
        ),
    ]
    stats = {
        "01a1010fabcdef12": SessionStatsInfo("01a1010fabcdef12", 142, 18, 123_450, 12_345, 107_400),
        "01a10119abcdef34": SessionStatsInfo("01a10119abcdef34", 35, 6, 45_000, 4_200, 31_000),
    }
    page = SessionsPage(sessions, stats=stats, on_select=lambda _: None, on_cancel=lambda: None, now=NOW)
    snap = Harness(page, width=width, height=18, theme=DARK).render()
    lines = snap.text.splitlines()
    for line in lines:
        assert display_width(line.rstrip()) <= width, (width, line)
    if width >= 140:
        first_row = next(line for line in lines if "01a1010f" in line)
        assert display_width(first_row.rstrip()) == width - 2
    if width == 40:
        # Omitted figure columns surface in the selected-session detail strip.
        assert "142 entries" in snap.text and "01a1010f" in snap.text


# -- /model balanced columns & full detail strip --------------------------------------------------


@pytest.mark.parametrize("width", WIDTHS)
def test_model_page_balances_columns_and_surfaces_full_model_details(width: int) -> None:
    models = (
        ModelInfo(
            name="Claude Opus 4.5 Extended Thinking Preview (Production)",
            model="claude-opus-4-5-20251101-extended-thinking-preview",
            api="anthropic",
            provider="anthropic-enterprise-gateway",
            token_env="ANTHROPIC_ENTERPRISE_API_KEY",
            multimodal=True,
            active=True,
            context_window=200_000,
            efforts=("off", "low", "medium", "high", "max"),
        ),
        ModelInfo(
            name="\u6df1\u5ea6\u6c42\u7d22 DeepSeek-R1 \u63a8\u7406\u6a21\u578b\u9ad8\u6027\u80fd\u7248",
            model="deepseek-reasoner-v3",
            api="openai-chat",
            provider=None,
            token_env=None,
            multimodal=False,
            active=False,
            context_window=128_000,
            efforts=("off", "low", "medium", "high"),
        ),
    )
    client = SimpleNamespace(models=models)
    page = ModelPage(client, on_select=lambda _: None, on_cancel=lambda: None)  # type: ignore[arg-type]
    snap = Harness(page, width=width, height=18, theme=DARK).render()
    for line in snap.text.splitlines():
        assert display_width(line.rstrip()) <= width, (width, line)
    if width >= 80:
        assert "200K ctx" in snap.text
        assert "claude-opus-4-5-20251101-extended-thinking-preview" in snap.text
        # Row 2 metadata stays visible alongside CJK model name at 80w.
        assert "openai-chat" in snap.text
    if width >= 140:
        assert "current  plugin" in snap.text, "label_parts and description keep a two-space gap"


# -- /statusline, /config model settings, /self-compact, /effort, /send-kind, /update -------------


@pytest.mark.parametrize("width", (140, 80, 60, 40))
def test_statusline_page_handles_long_custom_part_and_wraps_description(width: int) -> None:
    extra = (Part("turn-git-worktree", "The active git branch and dirty line count at the end of a request"),)
    page = StatuslinePage((), extra=extra, on_apply=lambda _: None, on_cancel=lambda: None)
    snap = Harness(page, width=width, height=14, theme=DARK).render()
    for line in snap.text.splitlines():
        assert display_width(line.rstrip()) <= width, (width, line)
    if width == 60:
        # Full selected description wraps into the spare row above the footer instead of truncating.
        assert "at the start of the header" in " ".join(snap.text.split())


@pytest.mark.parametrize("width", (140, 80, 60, 40))
def test_model_settings_page_keeps_choices_and_edited_badge_within_margin(width: int) -> None:
    settings = (
        Setting(
            "api",
            "API",
            "choice",
            words=("chat", "responses", "anthropic", "gemini-vertex"),
            value=2,
            hint="Wire protocol spoken by the model endpoint when sending requests.",
        ),
        Setting("model", "Model id", "text", initial="claude-opus-4-5", required=True),
    )
    page = ModelSettingsPage(
        "Claude Opus 4.5 Extended Thinking Preview (current)",
        settings,
        (Action("use", "Use this model", "save changes and switch now", saves=True),),
        on_save=lambda _: None,
        on_action=lambda a, v: None,
        on_cancel=lambda: None,
    )
    page._rows["api"].choose(1)  # type: ignore[attr-defined]
    snap = Harness(page, width=width, height=14, theme=DARK).render()
    lines = snap.text.splitlines()
    for line in lines:
        assert display_width(line.rstrip()) <= width - 1, (width, line)
    assert "edited" in lines[0]
    if width <= 60:
        # Choice row never clips mid-letter at the right border.
        assert "responses (2/4)" in snap.text


@pytest.mark.parametrize("width", (140, 60, 40))
def test_self_compact_effort_send_kind_and_update_pages_wrap_details_cleanly(width: int) -> None:
    sc = SelfCompactPage(None, False, on_apply=lambda a, b: None, on_cancel=lambda: None)
    sc_snap = Harness(sc, width=width, height=14, theme=DARK).render()
    for line in sc_snap.text.splitlines():
        assert display_width(line.rstrip()) <= width
    assert "whatever it becomes" in " ".join(sc_snap.text.split())

    ef = EffortPage(
        ("off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"),
        "ultra",
        notes=EFFORT_NOTES,
        on_select=lambda _: None,
        on_cancel=lambda: None,
    )
    ef_snap = Harness(ef, width=width, height=14, theme=DARK).render()
    for line in ef_snap.text.splitlines():
        assert display_width(line.rstrip()) <= width
    assert "when it must" in " ".join(ef_snap.text.split())

    sk = SendKindPage(
        "stop editing and explain the diff in detail across all modified files",
        on_choice=lambda _: None,
        on_cancel=lambda: None,
    )
    sk_snap = Harness(sk, width=width, height=14, theme=DARK).render()
    for line in sk_snap.text.splitlines():
        assert display_width(line.rstrip()) <= width
    assert "(f)" in sk_snap.text and "(s)" in sk_snap.text

    up = UpdatePage(
        "0.8.0",
        "0.7.0",
        ("uv", "tool", "upgrade", "zettcode", "--index-url", "https://pypi.org/simple"),
        on_choice=lambda _: None,
    )
    up_snap = Harness(up, width=width, height=14, theme=DARK).render()
    for line in up_snap.text.splitlines():
        assert display_width(line.rstrip()) <= width
    # The complete upgrade command is always readable, even on a 40-column terminal.
    assert "https://pypi.org/simple" in up_snap.text


# -- Second-pass refinements: /context 1-row metrics & 40w names, ModelSettings prefix, Statusline, Plugins, Keybinds --


def test_context_page_wide_metrics_single_row_and_40w_full_sources() -> None:
    page = _context_page()
    snap200 = Harness(page, width=200, height=22, theme=DARK).render()
    metric_line = next(line for line in snap200.text.splitlines() if "Until compaction" in line)
    assert "Used" in metric_line and "Free in window" in metric_line and "Cache hit" in metric_line
    assert " " * 20 not in metric_line

    snap40 = Harness(page, width=40, height=26, theme=DARK).render()
    for line in snap40.text.splitlines():
        assert display_width(line.rstrip()) <= 40, line
    assert "System prompt" in snap40.text
    assert "Environment notes" in snap40.text
    assert "Assistant messages" in snap40.text


def test_model_settings_unfocused_long_text_shows_prefix_and_focused_shows_value() -> None:
    settings = (
        Setting("token", "Token", "secret", initial="sk-secret-value-1234567890"),
        Setting(
            "address",
            "Address",
            "text",
            initial="https://api.enterprise.internal.example.com/v1/anthropic",
            hint="Base endpoint URL.",
        ),
        Setting(
            "model",
            "Model id",
            "text",
            initial="claude-opus-4-5-20251101-extended-thinking",
            required=True,
            hint="Provider model id.",
        ),
    )
    page = ModelSettingsPage(
        "Claude Opus 4.5 (current)",
        settings,
        (Action("use", "Use this model", "save changes and switch now", saves=True),),
        on_save=lambda _: None,
        on_action=lambda a, v: None,
        on_cancel=lambda: None,
    )
    harness = Harness(page, width=60, height=14, theme=DARK)
    harness.app.focus(page.editor("token"))
    snap = harness.render()
    assert "https://api.enterprise" in snap.text
    assert "claude-opus-4-5" in snap.text
    assert "e.com/v1/anthropic" not in snap.text

    # Focusing the overflowing text row surfaces the full value in spare rows below the list.
    harness.app.focus(page.editor("address"))
    focused_snap = harness.render()
    assert "Value:" in focused_snap.text
    assert "https://api.enterprise.internal.example.com/v1/anthropic" in focused_snap.text


def test_statusline_request_line_preview_keeps_right_margin() -> None:
    page = StatuslinePage((), on_apply=lambda _: None, on_cancel=lambda: None)
    snap = Harness(page, width=60, height=16, theme=DARK).render()
    lines = snap.text.splitlines()
    # Row 5 is the Request line preview; it must keep the same right margin as Header and Status line.
    assert display_width(lines[5].rstrip()) <= 58


def test_plugins_page_20_rows_shows_two_line_detail_and_scroll_tag() -> None:
    rows = [
        PluginRow(
            f"plugin-name-{i:02d}",
            f"zettcode-plugin-{i:02d}",
            enabled=True,
            setting=f"plugin{i}.enabled" if i % 2 == 0 else "",
            description=(
                f"Very detailed description for plugin {i} explaining everything it adds "
                "to ZettCode in one long sentence that overflows medium widths"
            ),
        )
        for i in range(20)
    ]
    page = PluginsPage(rows, on_apply=lambda _: None, on_cancel=lambda: None)
    harness = Harness(page, width=120, height=24, theme=DARK)
    snap = harness.render()
    joined = " ".join(snap.text.split())
    assert "1-13/20" in snap.text
    assert "overflows medium widths" in joined

    # Page Down / Page Up move cleanly across the scrolling list.
    harness.app.dispatch(KeyEvent(key="page_down"))
    assert page.mark > 0
    harness.app.dispatch(KeyEvent(key="home"))
    assert page.mark == 0


def test_keybinds_page_wraps_full_capture_and_error_notes_and_supports_paging() -> None:
    page = KeybindsPage(
        {"toggle_sidebar": "ctrl+alt+shift+s"},
        on_change=lambda a, k: None,
        on_reset_all=lambda: None,
        on_cancel=lambda: None,
    )
    harness = Harness(page, width=60, height=20, theme=DARK)
    harness.render()
    # Enter capture mode: full prompt including "Esc to cancel" is visible, and action labels stay untruncated.
    harness.app.dispatch(KeyEvent(key="enter"))
    cap_snap = harness.render()
    assert "Esc to cancel" in " ".join(cap_snap.text.split())
    assert "Focus sidebar / composer" in cap_snap.text

    # Sending non-ASCII Option-composed text surfaces the complete recovery command.
    harness.app.dispatch(TextEvent(text="\u00df"))
    err_snap = harness.render()
    assert "`/keybinds toggle_sidebar <keys>`." in " ".join(err_snap.text.split())

    # Cancel capture and verify page_down / home / end navigation.
    harness.app.dispatch(KeyEvent(key="escape"))
    harness.app.dispatch(KeyEvent(key="page_down"))
    assert page._selected > 0
    harness.app.dispatch(KeyEvent(key="end"))
    assert page._selected == len(page._specs) - 1
    harness.app.dispatch(KeyEvent(key="home"))
    assert page._selected == 0


def test_sessions_and_model_pages_show_scroll_tags_and_unified_layout() -> None:
    sessions = [
        SessionInfo(f"{i:02x}a1010f-1234", f"Session {i} with a concise title", NOW, NOW - timedelta(minutes=i))
        for i in range(16)
    ]
    sp = SessionsPage(sessions, on_select=lambda _: None, on_cancel=lambda: None, now=NOW)
    sp.layout(Rect(0, 0, 100, 16))
    pre_sp_h = sp.list.rect.height
    assert pre_sp_h > 0
    sp_snap = Harness(sp, width=100, height=16, theme=DARK).render()
    assert sp.list.rect.height == pre_sp_h
    assert "/16" in sp_snap.text

    models = tuple(
        ModelInfo(
            name=f"Model {i:02d}",
            model=f"model-{i:02d}",
            api="anthropic",
            provider=None,
            token_env=None,
            multimodal=True,
            active=i == 0,
            context_window=128_000,
            efforts=("low", "medium", "high"),
        )
        for i in range(16)
    )
    mp = ModelPage(SimpleNamespace(models=models), on_select=lambda _: None, on_cancel=lambda: None)  # type: ignore[arg-type]
    mp.layout(Rect(0, 0, 100, 14))
    pre_mp_h = mp.list.rect.height
    assert pre_mp_h > 0
    mp_snap = Harness(mp, width=100, height=14, theme=DARK).render()
    assert mp.list.rect.height == pre_mp_h
    assert "/16" in mp_snap.text


# -- Third-pass regressions: real panel heights, narrow row clipping, and spare-height detail ------------------


def test_model_page_shows_ellipsized_rows_and_full_details_at_40_columns_and_shipped_height() -> None:
    models = (
        ModelInfo(
            name="Claude Opus 4.5 Extended Thinking Preview (Production)",
            model="claude-opus-4-5-20251101-extended-thinking-preview",
            api="anthropic",
            provider="anthropic-enterprise-gateway",
            token_env="ANTHROPIC_ENTERPRISE_API_KEY",
            multimodal=True,
            active=True,
            context_window=200_000,
            efforts=("off", "low", "medium", "high", "max"),
        ),
        ModelInfo(
            name="\u6df1\u5ea6\u6c42\u7d22 DeepSeek-R1 \u63a8\u7406\u6a21\u578b\u9ad8\u6027\u80fd\u7248",
            model="deepseek-reasoner-v3",
            api="openai-chat",
            provider=None,
            token_env=None,
            multimodal=False,
            active=False,
            context_window=128_000,
            efforts=("off", "low", "medium", "high"),
        ),
    )
    page = ModelPage(SimpleNamespace(models=models), on_select=lambda _: None, on_cancel=lambda _: None)  # type: ignore[arg-type]
    snap = Harness(page, width=40, height=14, theme=DARK).render()
    lines = snap.text.splitlines()
    for line in lines:
        assert display_width(line.rstrip()) <= 40
    model_row = next(line for line in lines if "Claude Opus" in line)
    assert model_row.rstrip().endswith("\u2026"), "the long model name is clipped with an ellipsis, not mid-letter"
    joined = " ".join(snap.text.split())
    assert "200K ctx" in joined
    assert "plugin anthropic-enterprise-gateway" in joined
    assert "anthropic \u00b7 multimodal" in joined
    assert "needs $ANTHROPIC_ENTERPRISE_API_KEY" in joined


def test_keybinds_notes_are_fully_readable_at_narrow_panel_height() -> None:
    page = KeybindsPage(
        {"toggle_sidebar": "ctrl+alt+shift+s"},
        on_change=lambda a, k: None,
        on_reset_all=lambda: None,
        on_cancel=lambda: None,
    )
    harness = Harness(page, width=40, height=14, theme=DARK)
    harness.render()
    harness.app.dispatch(KeyEvent(key="enter"))
    capture = " ".join(harness.render().text.split())
    assert "Esc to cancel" in capture
    harness.app.dispatch(TextEvent(text="\u00df"))
    error = " ".join(harness.render().text.split())
    assert "`/keybinds toggle_sidebar <keys>`." in error


def test_plugins_page_uses_spare_height_to_show_the_full_detail_at_40_columns() -> None:
    rows = (
        PluginRow(
            "project-instructions",
            "zettcode-instructions",
            setting="instructions.enabled",
            description="Load AGENTS.md, CLAUDE.md, and workspace-specific instructions into every turn",
        ),
    )
    page = PluginsPage(rows, on_apply=lambda _: None, on_cancel=lambda _: None)
    snap = Harness(page, width=40, height=24, theme=DARK).render()
    joined = " ".join(snap.text.split())
    assert "project-instructions: zettcode-instructions (instructions.enabled) loads at the next start" in joined


def test_model_settings_choice_click_cycles_in_the_narrow_fallback() -> None:
    settings = (
        Setting(
            "api",
            "API",
            "choice",
            words=("chat", "responses", "anthropic", "gemini-vertex"),
            value=2,
            hint="Wire protocol spoken by the model endpoint when sending requests.",
        ),
        Setting("address", "Address", "text", initial="https://api.enterprise.internal.example.com/v1/anthropic"),
    )
    page = ModelSettingsPage(
        "Claude Opus 4.5 (current)",
        settings,
        (Action("use", "Use this model", "save changes and switch now", saves=True),),
        on_save=lambda _: None,
        on_action=lambda a, v: None,
        on_cancel=lambda _: None,
    )
    harness = Harness(page, width=40, height=14, theme=DARK)
    lines = harness.render().text.splitlines()
    row = next(index for index, line in enumerate(lines) if "API" in line and "\u25c9" in line)
    assert "anthropic (3/4)" in lines[row]
    harness.click(lines[row].index("\u25c9"), row)
    assert page.values["api"] == "gemini-vertex"
    assert "gemini-vertex (4/4)" in harness.render().text


def test_model_settings_shows_focused_overflowing_value_with_zero_spare_rows() -> None:
    settings = (
        Setting("api", "API", "choice", words=("chat", "responses"), value=0, hint="Wire protocol."),
        Setting(
            "address",
            "Address",
            "text",
            initial="https://api.enterprise.internal.example.com/v1/anthropic",
            hint="Base endpoint URL.",
        ),
    )
    page = ModelSettingsPage(
        "Claude Opus 4.5 (current)",
        settings,
        (Action("use", "Use this model", "save changes and switch now", saves=True),),
        on_save=lambda _: None,
        on_action=lambda a, v: None,
        on_cancel=lambda _: None,
    )
    height = model_settings_rows(len(settings), 1)
    harness = Harness(page, width=40, height=height, theme=DARK)
    harness.app.focus(page.editor("address"))
    joined = " ".join(harness.render().text.split())
    assert "Value: https://api.enterprise" in joined
    for line in harness.render().text.splitlines():
        assert display_width(line.rstrip()) <= 40


def test_effort_note_wraps_at_the_shipped_panel_height() -> None:
    page = EffortPage(
        ("off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"),
        "ultra",
        notes=EFFORT_NOTES,
        on_select=lambda _: None,
        on_cancel=lambda _: None,
    )
    snap = Harness(page, width=40, height=EFFORT_ROWS, theme=DARK).render()
    assert "when it must" in " ".join(snap.text.split())
    for line in snap.text.splitlines():
        assert display_width(line.rstrip()) <= 40


def test_update_page_shows_the_full_command_at_40_columns_and_shipped_height() -> None:
    page = UpdatePage(
        "0.8.0",
        "0.7.0",
        ("uv", "tool", "upgrade", "zettcode", "--index-url", "https://pypi.org/simple"),
        on_choice=lambda _: None,
    )
    snap = Harness(page, width=40, height=UPDATE_ROWS, theme=DARK).render()
    joined = " ".join(snap.text.split())
    assert "Upgrade now: uv tool upgrade zettcode --index-url https://pypi.org/simple" in joined
    for line in snap.text.splitlines():
        assert display_width(line.rstrip()) <= 40


def test_model_page_live_search_filters_selects_and_clears_on_escape() -> None:
    models = (
        ModelInfo(
            name="claude-sonnet-4",
            model="claude-sonnet-4-20250514",
            api="anthropic",
            provider="anthropic",
            token_env=None,
            multimodal=True,
            active=True,
            context_window=200_000,
            efforts=("off", "medium", "high"),
        ),
        ModelInfo(
            name="deepseek-v4.1-flash",
            model="deepseek-chat",
            api="openai-chat",
            provider="deepseek",
            token_env=None,
            multimodal=False,
            active=False,
            context_window=128_000,
            efforts=("off", "high", "ultra"),
        ),
        ModelInfo(
            name="gpt-5-codex",
            model="gpt-5-codex",
            api="openai-responses",
            provider="openai",
            token_env=None,
            multimodal=True,
            active=False,
            context_window=400_000,
            efforts=("off", "high"),
        ),
    )
    chosen: list[ModelInfo] = []
    cancelled: list[bool] = []
    page = ModelPage(
        SimpleNamespace(models=models),  # type: ignore[arg-type]
        on_select=chosen.append,
        on_cancel=lambda: cancelled.append(True),
    )
    harness = Harness(page, width=80, height=14, theme=DARK)
    initial = harness.render().text
    assert "Search:" in initial and "3 models" in initial

    for ch in "deep":
        harness.app.dispatch(TextEvent(text=ch))
    filtered = harness.render().text
    assert page.query == "deep"
    assert "deepseek-v4.1-flash" in filtered
    assert "claude-sonnet-4" not in filtered
    assert "1/3 models" in filtered

    # First Esc clears the query rather than dismissing the model picker.
    harness.app.dispatch(KeyEvent(key="escape"))
    assert page.query == ""
    assert cancelled == []
    assert "claude-sonnet-4" in harness.render().text

    # Re-filter and press Enter to pick the matching model.
    for ch in "codex":
        harness.app.dispatch(TextEvent(text=ch))
    harness.app.dispatch(KeyEvent(key="enter"))
    assert [m.name for m in chosen] == ["gpt-5-codex"]

    # Esc on empty query closes the picker.
    harness.app.dispatch(KeyEvent(key="escape"))
    harness.app.dispatch(KeyEvent(key="escape"))
    assert cancelled == [True]
