"""Multi-width responsive layout regressions for transcript, session tree, and shell bars."""

from __future__ import annotations

import pytest
from test_zettcode_app import build_app

from zettcode.app import Transcript, TranscriptView
from zettcode.app.ui.widgets.session_tree import SessionTreePage
from zettcode.plugin_api.entries import EntryKind, MarkdownEntry
from zettcode.sdk.session_tree import TreeSession, TreeTelemetry, project_tree
from zettcode.sdk.types import Usage
from zettcode.tui import DARK, TuiApp
from zettcode.tui.render import DEFAULT_STYLE, display_width
from zettcode.tui.testing import Harness
from zettcode.wire import SessionCache

WIDTHS = (200, 160, 140, 120, 100, 80, 60, 40)
HEIGHTS = (60, 40, 24)


def _tree_sessions(now: float, count: int = 4) -> list[TreeSession]:
    sessions = [
        TreeSession(
            session_id="0194be61-95d8-7e80-9c1b-000000000001",
            title="Refactor terminal markdown table layout and session tree columns",
            harness="zettcode",
            workspace="/Users/dev/projects/zettcode-monorepo-workspace",
            status="working",
            active=True,
            updated_at=now - 120,
            telemetry=TreeTelemetry(
                model="claude-opus-4-6-20250929",
                effort="xhigh",
                context_tokens=142_000,
                context_window=200_000,
                session_cache=SessionCache(85, 100, 4, 5),
            ),
        ),
        TreeSession(
            session_id="0194be61-95d8-7e80-9c1b-000000000002",
            daemon_parent_session_id="0194be61-95d8-7e80-9c1b-000000000001",
            title="跨語系會話標題測試：修復表格寬度計算與截斷問題",
            harness="claude-code",
            workspace="/Users/dev/projects/中文工作區目錄",
            status="idle",
            active=True,
            updated_at=now - 3800,
            telemetry=TreeTelemetry(
                model="claude-sonnet-4-5-20250929",
                effort="medium",
                context_tokens=32_000,
                context_window=200_000,
            ),
        ),
        TreeSession(
            session_id="0194be61-95d8-7e80-9c1b-000000000003",
            daemon_parent_session_id="0194be61-95d8-7e80-9c1b-000000000002",
            title="Nested worker inspecting status bar responsive breakpoints",
            harness="codex",
            workspace="/Users/dev/projects/zettcode-monorepo-workspace",
            status="idle",
            active=True,
            updated_at=now - 86_400 * 2,
            telemetry=TreeTelemetry(
                model="gpt-5.3-codex",
                effort="high",
                context_tokens=180_000,
                context_window=200_000,
            ),
        ),
        TreeSession(
            session_id="0194be61-95d8-7e80-9c1b-000000000004",
            title="Archived migration session with long descriptive name",
            harness="antigravity",
            workspace="/Users/dev/projects/other-very-long-workspace-name",
            active=False,
            updated_at=now - 86_400 * 14,
            telemetry=TreeTelemetry(model="gemini-2.5-pro", effort="low"),
        ),
    ]
    for idx in range(5, count + 1):
        sessions.append(
            TreeSession(
                session_id=f"0194be61-95d8-7e80-9c1b-{idx:012d}",
                title=f"Background worker task #{idx:02d}",
                harness="zettcode",
                workspace="/Users/dev/projects/zettcode-monorepo-workspace",
                status="idle",
                active=idx % 2 == 0,
                updated_at=now - idx * 1200,
                telemetry=TreeTelemetry(model="gpt-5-mini", effort="medium"),
            )
        )
    return sessions


# -- Transcript responsive layout & narrow badge --------------------------------------------------


@pytest.mark.parametrize("width", WIDTHS)
def test_transcript_markdown_table_uses_inner_width_and_keeps_right_margin(width: int):
    md = (
        "| Setting | Description |\n"
        "| --- | --- |\n"
        "| `max_output_tokens` | Maximum number of output tokens allowed per model turn before truncation kicks in automatically during long streaming sessions |\n"
    )
    entry = MarkdownEntry(id=1, kind=EntryKind.ANSWER)
    entry.markdown.append(md)
    entry.text = md
    transcript = Transcript(clock=lambda: 0.0)
    transcript.replace([entry])

    view = TranscriptView(transcript, theme=DARK)
    app = TuiApp(view, width=width, height=24, theme=DARK)
    app.mount()
    canvas = app.render()

    for row in canvas.cells:
        for col in (width - 2, width - 1):
            assert row[col].character == " " and row[col].style == DEFAULT_STYLE and not row[col].continuation

    lines = ["".join(cell.character for cell in row).rstrip() for row in canvas.cells]
    rules = [line for line in lines if "\u2500" in line]
    assert rules
    # On wide screens the full natural table fits without truncation; on narrower screens it fills the inner width.
    if width >= 150:
        assert any("during long streaming sessions" in line for line in lines)
    else:
        assert max(display_width(rule) for rule in rules) == width - 2


@pytest.mark.parametrize(
    ("width", "expected_text"),
    [
        (40, "back to bottom"),
        (26, "back to bottom"),
        (24, "bottom · Esc"),
        (20, "bottom · Esc"),
        (16, "↓ Esc"),
        (10, "↓ Esc"),
        (6, "↓"),
    ],
)
def test_transcript_return_badge_steps_down_and_keeps_right_margin_on_narrow_panes(width: int, expected_text: str):
    transcript = Transcript(clock=lambda: 0.0)
    for idx in range(40):
        transcript.notice(f"Row {idx:02d}: transcript content")
    view = TranscriptView(transcript, theme=DARK)
    harness = Harness(view, width=width, height=12)
    view.scroll_to(0)
    frame = harness.render()
    rect = view.badge_rect()

    assert rect is not None
    assert rect.right <= width - 2
    bottom_row = frame.lines[-1]
    assert expected_text in bottom_row
    # Right breathing margin stays untouched even when the badge is visible.
    assert bottom_row[-2:] == "  "

    # Clicking the compact badge still jumps back to the tail.
    harness.click(rect.x + 1, rect.y)
    assert view.follow_tail is True
    assert view.badge_rect() is None


# -- SessionTreePage responsive layout ------------------------------------------------------------


def test_session_tree_expands_model_and_workspace_into_wide_surplus():
    now = 1_700_000_000.0
    tree = project_tree(_tree_sessions(now), current_id="0194be61-95d8-7e80-9c1b-000000000002")
    page = SessionTreePage(tree, on_cancel=lambda: None, now=now)
    page.include_history = True
    page._rebuild()

    frame = Harness(page, width=200, height=24).render()
    text = frame.text

    assert "claude-sonnet-4-5-20250929 · medium" in text
    assert "zettcode-monorepo-workspace" in text
    assert "other-very-long-workspace-name" in text
    assert all(display_width(line) == 200 for line in frame.lines)


@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("height", HEIGHTS)
def test_session_tree_renders_cleanly_across_matrix_of_widths_and_heights(width: int, height: int):
    now = 1_700_000_000.0
    tree = project_tree(_tree_sessions(now, count=55), current_id="0194be61-95d8-7e80-9c1b-000000000002")
    page = SessionTreePage(tree, on_cancel=lambda: None, now=now)
    page.include_history = True
    page._rebuild()

    frame = Harness(page, width=width, height=height).render()
    assert len(frame.lines) == height
    assert all(display_width(line) == width for line in frame.lines)

    # Legend never leaves a dangling glyph without its label.
    legend = frame.lines[2]
    assert not legend.rstrip().endswith(("?", "○", "●", "◌", "*"))
    assert "· ?  " not in legend and "· ○  " not in legend

    # At widths 100 and 120, SESSION keeps enough room to show meaningful titles.
    if width in (100, 120):
        assert page._label_width >= 30

    # At narrow width 60, the tab bar still reports compact working/total counts instead of going blank.
    if width == 60:
        assert "● 1 · 55" in frame.lines[1]
    elif width == 40:
        assert "All 55" in frame.lines[1]


def test_session_tree_inspector_falls_back_to_bare_model_and_compact_ctx():
    now = 1_700_000_000.0
    tree = project_tree(_tree_sessions(now), current_id="0194be61-95d8-7e80-9c1b-000000000002")
    page = SessionTreePage(tree, on_cancel=lambda: None, now=now)
    page.include_history = True
    page._rebuild()

    frame_100 = Harness(page, width=100, height=24).render()
    assert "ctx 16%" in frame_100.lines[-2]

    frame_80 = Harness(page, width=80, height=24).render()
    assert "claude-sonnet-4-5-20250929" in frame_80.lines[-2]


def test_session_tree_empty_state_renders_cleanly_across_widths():
    tree = project_tree([])
    for width in (120, 80, 60, 40):
        page = SessionTreePage(tree, on_cancel=lambda: None)
        frame = Harness(page, width=width, height=24).render()
        assert all(display_width(line) == width for line in frame.lines)
        assert "No active sessions" in frame.text


# -- Header & status bars responsive fitting ------------------------------------------------------


def _rich_app():
    app = build_app()
    app._session_title = "Optimize TUI shell layout, markdown tables, session tree and status bars"
    app._usage = Usage(
        input_tokens=142_500,
        output_tokens=18_200,
        cache_read_tokens=121_000,
        seconds=42.0,
        requests=8,
        context_tokens=128_000,
    )
    app._operator_pending = 2
    return app


def test_header_expands_long_title_on_wide_screens_and_avoids_workspace_stub_on_medium():
    app = _rich_app()
    workspace = str(app.agent.workspace)

    # Wide screens show the complete title without artificial 36-char truncation.
    for width in (200, 160):
        app.app.resize(width, 24)
        app.app.mount()
        canvas = app.app.render()
        header = "".join(cell.character for cell in canvas.cells[0])
        assert app._session_title in header
        assert workspace in header

    # At 100 columns, header avoids leaving an ugly `· …` stub for workspace.
    app.app.resize(100, 24)
    canvas = app.app.render()
    header_100 = "".join(cell.character for cell in canvas.cells[0])
    assert "· …" not in header_100
    assert workspace in header_100

    # At 40 columns with pending inbox badge, header keeps badge + model without mid-word effort clipping.
    app.app.resize(40, 24)
    canvas = app.app.render()
    header_40 = "".join(cell.character for cell in canvas.cells[0])
    assert "/inbox · 2 pending" in header_40
    assert "gpt-5-mini" in header_40
    assert "med…" not in header_40
    assert header_40.endswith("  ")


def test_narrow_status_bar_preserves_state_and_context_beside_compact_shortcut():
    app = _rich_app()
    app.app.resize(40, 24)
    app.app.mount()
    canvas = app.app.render()
    status = "".join(cell.character for cell in canvas.cells[-1])

    assert "● ready" in status
    assert "ctx 100.0%" in status
    assert "rea…" not in status
    assert display_width(status) == 40


@pytest.mark.parametrize("width", (30, 34, 36, 38, 40, 50, 59))
def test_narrow_status_bar_keeps_the_context_share_unclipped_for_shortcut_room(width: int):
    app = _rich_app()
    app._usage = Usage(
        input_tokens=22_000,
        output_tokens=600,
        cache_read_tokens=17_000,
        seconds=6.0,
        requests=2,
        context_tokens=64_000,
    )
    app.app.resize(width, 24)
    app.app.mount()
    status = "".join(cell.character for cell in app.app.render().cells[-1])

    assert "● ready" in status
    assert "ctx 50.0%" in status
    assert "…" not in status
    assert display_width(status) == width


def test_header_left_static_cache_invalidates_when_right_badge_changes():
    app = _rich_app()
    app.app.resize(120, 24)
    app.app.mount()
    canvas_with_badge = app.app.render()
    hdr_with_badge = "".join(cell.character for cell in canvas_with_badge.cells[0])

    app._operator_pending = 0
    canvas_without_badge = app.app.render()
    hdr_without_badge = "".join(cell.character for cell in canvas_without_badge.cells[0])

    # Removing the 22-column inbox badge frees room so significantly more of the title is revealed.
    assert len(hdr_without_badge) == len(hdr_with_badge) == 120
    assert "session tree and stat" in hdr_without_badge
    assert "session tree" not in hdr_with_badge


def test_session_tree_outlier_title_does_not_starve_model_and_workspace_on_wide_screens():
    now = 1_700_000_000.0
    sessions = [
        TreeSession(
            session_id="0194be61-95d8-7e80-9c1b-000000000001",
            title=(
                "Extremely long outlier session title that goes on and on describing a full migration "
                "across thirty microservices and multiple repositories without stopping anytime soon"
            ),
            harness="zettcode",
            workspace="/Users/dev/projects/zettcode-monorepo-workspace",
            status="working",
            active=True,
            updated_at=now - 30,
            telemetry=TreeTelemetry(
                model="claude-opus-4-6-20250929",
                effort="xhigh",
                context_tokens=142_000,
                context_window=200_000,
            ),
        ),
        TreeSession(
            session_id="0194be61-95d8-7e80-9c1b-000000000002",
            daemon_parent_session_id="0194be61-95d8-7e80-9c1b-000000000001",
            title="Short child task",
            harness="claude-code",
            workspace="/Users/dev/projects/other-very-long-workspace-name",
            status="idle",
            active=True,
            updated_at=now - 600,
            telemetry=TreeTelemetry(model="claude-sonnet-4-5-20250929", effort="medium"),
        ),
    ]
    tree = project_tree(sessions, current_id="0194be61-95d8-7e80-9c1b-000000000002")

    wide_200 = Harness(SessionTreePage(tree, on_cancel=lambda: None, now=now), width=200, height=20).render().text
    assert "claude-opus-4-6-20250929 · xhigh" in wide_200
    assert "claude-sonnet-4-5-20250929 · medium" in wide_200
    assert "zettcode-monorepo-workspace" in wide_200
    assert "other-very-long-workspace-name" in wide_200

    wide_160 = Harness(SessionTreePage(tree, on_cancel=lambda: None, now=now), width=160, height=20).render().text
    assert "claude-opus-4-6-20250929" in wide_160
    assert "claude-sonnet-4-5-20250929" in wide_160


def test_header_with_handle_avoids_dangling_stubs_across_medium_and_narrow_widths():
    app = _rich_app()
    app.messenger = type("Messenger", (), {"handle": "coord-main"})()
    workspace = str(app.agent.workspace)

    app.app.resize(120, 24)
    app.app.mount()
    hdr_120 = "".join(cell.character for cell in app.app.render().cells[0])
    assert "@coord-main" in hdr_120
    assert workspace in hdr_120

    app.app.resize(100, 24)
    hdr_100 = "".join(cell.character for cell in app.app.render().cells[0])
    assert "· …" not in hdr_100
    assert "@coord-main" in hdr_100

    app.app.resize(60, 24)
    hdr_60 = "".join(cell.character for cell in app.app.render().cells[0])
    assert "◈ zettcode …" not in hdr_60
    assert "◈ zettcode" in hdr_60
