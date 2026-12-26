"""Regression tests for `/hub` adaptive table layouts, inspector, graph density, and daemon editor geometry."""

from __future__ import annotations

from pathlib import PurePath

import pytest

from zettcode.commands import hub_graph
from zettcode.commands.hub import (
    DAEMONS,
    GRAPH,
    HISTORY,
    SESSIONS,
    SUBDAEMONS,
    TABLE_TITLE_WIDTH,
    TABLE_WORKSPACE_WIDTH,
    Daemon,
    HubData,
    HubPage,
    Peer,
    _fitted_workspace,
)
from zettcode.commands.hub_edit import DaemonEditPage, DaemonEditTarget, DaemonPatch, ModelChoice
from zettcode.commands.hub_graph import Link, Node
from zettcode.tui import Canvas, KeyEvent, Rect, TextEvent, TuiApp
from zettcode.tui.render import display_width
from zettcode.wire import HARNESS_CLAUDE_CODE, BranchCache

NOW = 1_700_000_000.0


def _render_lines(widget: HubPage | DaemonEditPage, width: int, height: int) -> list[str]:
    widget.layout(Rect(0, 0, width, height))
    canvas = Canvas(width, height)
    widget.render(canvas)
    return ["".join(cell.character for cell in row) for row in canvas.cells]


def _rich_data() -> HubData:
    peers = (
        Peer(
            handle="coordinator-orchestrator-main",
            title="Refactor TUI command panels and optimize table layout for wide screens",
            status="working",
            workspace="/Users/huchang/.zettcode/worktrees/demo/agy-tui-hub",
            session_id="0199a1b2-c3d4-7e8f-9a0b-1c2d3e4f5a6b",
            activity=NOW - 12,
            work_started_at=NOW - 185,
            started_at=NOW - 7320,
            model="claude-sonnet-4-5",
            context_tokens=270_900,
            context_window=1_000_000,
            branch_cache=BranchCache(85, 100, 12),
        ),
        Peer(
            handle="中文测试代理名称很长很长",
            title="中文标题测试：优化终端表格列宽自适应与完整展示方案",
            status="idle",
            workspace="/Users/huchang/projects/中文路径/zettcode-workspace",
            session_id="0199a1b2-c3d4-7e8f-9a0b-999999999999",
            activity=NOW - 600,
            started_at=NOW - 90_000,
            model="gpt-5.2-codex",
            context_tokens=48_000,
            context_window=200_000,
            branch_cache=BranchCache(42, 100, 5),
        ),
    )
    daemons = (
        Daemon(
            session_id="0199d100-1111-2222-3333-444444444444",
            label="tui-hub-optimizer-agent",
            name="tui-hub-optimizer-agent",
            title="Optimize /hub tables and panels to eliminate blank space and truncation",
            status="working",
            model="gemini-3-pro-preview",
            effort="high",
            workspace="/Users/huchang/.zettcode/worktrees/demo/agy-tui-hub",
            activity=NOW - 5,
            work_started_at=NOW - 65,
            started_at=NOW - 4500,
            parent_session_id="me-1",
            context_tokens=270_900,
            context_window=1_000_000,
            compaction_max_tokens=800_000,
            branch_cache=BranchCache(912, 1000, 14),
            permission="safe",
            system_prompt="You are a careful coding agent optimizing TUI layout.",
        ),
        Daemon(
            session_id="0199d200-1111-2222-3333-555555555555",
            label="中文后台任务代理名称超长测试",
            name="中文后台任务代理名称超长测试",
            title="检查表格在宽屏和窄屏下的列宽分配以及多字节字符对齐问题",
            status="idle",
            model="claude-opus-4-1",
            effort="medium",
            workspace="/Users/huchang/workspace/very-long-organization-name/zettcode-core",
            activity=NOW - 300,
            started_at=NOW - 120_000,
            parent_session_id="me-1",
            context_tokens=512_000,
            context_window=1_000_000,
            compaction_max_tokens=750_000,
            branch_cache=BranchCache(64, 100, 8),
            permission="ask",
        ),
        Daemon(
            session_id="0199d300-1111-2222-3333-666666666666",
            label="short-d",
            name="short-d",
            title="Quick fix",
            status="dead",
            model="o3",
            workspace="/w",
            activity=NOW - 86_400 * 3,
        ),
    )
    return HubData(peers=peers, daemons=daemons, stored=daemons, me_id="me-1", now=NOW)


def test_wide_terminal_expands_title_and_workspace_past_baseline_caps() -> None:
    title = "Optimize /hub tables and panels to eliminate blank space and truncation"
    workspace = "/opt/projects/organization/very-long-workspace-name/zettcode-core"
    daemon = Daemon(
        "d-1",
        "builder",
        "idle",
        model="gpt-5",
        effort="high",
        workspace=workspace,
        title=title,
        activity=NOW - 60,
    )
    page = HubPage(HubData(daemons=(daemon,), now=NOW), on_close=lambda: None)
    page._show(DAEMONS)

    # Baseline widths stay bounded so long titles/paths do not crowd out other columns.
    assert page.table.widths[page.table.titles.index("TITLE") - 1] == TABLE_TITLE_WIDTH
    assert page.table.widths[page.table.titles.index("WORKSPACE") - 1] == TABLE_WORKSPACE_WIDTH

    # On a wide terminal with plenty of spare width, both expand to display their full values without truncation.
    rows = _render_lines(page, 220, 24)
    assert title in rows[5]
    assert workspace in rows[5]
    assert "…" not in rows[5]
    assert not any("Selected" in row for row in rows)


def test_long_workspace_stays_visible_at_200_cols_and_uses_tail_compaction() -> None:
    page = HubPage(_rich_data(), on_close=lambda: None)
    page._show(DAEMONS)

    rows = _render_lines(page, 200, 24)
    view = page._column_view()
    assert view.first == 0 and view.last == len(page.table.widths), "all 10 columns visible at 200 cols"
    assert "WORKSPACE" in rows[3]
    assert "…/demo/agy-tui-hub" in rows[5]
    assert "…/zettcode-core" in rows[6]
    assert "[/] cols" not in rows[-1]


def test_medium_width_flexes_trailing_title_instead_of_leaving_blank_void() -> None:
    page = HubPage(_rich_data(), on_close=lambda: None)
    page._show(DAEMONS)

    rows = _render_lines(page, 160, 24)
    view = page._column_view()
    visible_titles = [page.table.titles[i + 1] for i in range(view.first, view.last)]
    assert "TITLE" in visible_titles, "TITLE should flex into spare space at 160 cols rather than leaving 22 blank cols"
    assert "TITLE" in rows[3] and "▸ +2" in rows[3]
    assert "Optimize /hub" in rows[5]


def test_overflow_indicator_remains_visible_even_on_tight_exact_fit_widths() -> None:
    page = HubPage(_rich_data(), on_close=lambda: None)
    page._show(DAEMONS)

    for width in (100, 80, 60, 40):
        rows = _render_lines(page, width, 24)
        view = page._column_view()
        hidden = len(page.table.widths) - view.last
        assert hidden > 0
        marker = f"▸ +{hidden}"
        assert marker in rows[3] or marker in rows[4], f"overflow badge {marker!r} vanished at width={width}"


def test_narrow_width_60_trims_name_slightly_to_fit_ctx_column() -> None:
    page = HubPage(_rich_data(), on_close=lambda: None)
    page._show(DAEMONS)

    rows = _render_lines(page, 60, 24)
    view = page._column_view()
    visible_titles = [page.table.titles[i + 1] for i in range(view.first, view.last)]
    assert visible_titles[:2] == ["STATE", "CTX"], "CTX should fit cleanly at 60 cols instead of leaving 18 blank cols"
    assert "27.1% (270.9k)" in rows[5]


@pytest.mark.parametrize("tab", [SESSIONS, DAEMONS, SUBDAEMONS, HISTORY])
@pytest.mark.parametrize("width", [200, 160, 140, 120, 100, 80, 60, 40])
@pytest.mark.parametrize("height", [60, 40, 24, 14])
def test_hub_tables_render_cleanly_with_cjk_and_inspector_across_matrix(tab: int, width: int, height: int) -> None:
    page = HubPage(_rich_data(), on_close=lambda: None)
    page._show(tab)
    rows = _render_lines(page, width, height)
    assert len(rows) == height
    for row in rows:
        assert display_width(row) <= width
        assert "……" not in row, "clipped rows should end with one ellipsis"
    assert "NAME" in rows[3]
    assert "Esc" in rows[-1]
    # Selected row's full name and title are always reachable either in the table row or the inspector strip.
    joined = "\n".join(rows)
    assert "Selected" in joined
    if width >= 80:
        assert "Optimize /hub tables and panels" in joined or "Refactor TUI command panels" in joined

    # Moving to the CJK row exposes its full CJK name/title cleanly without misaligned borders.
    page.list.select(1)
    cjk_rows = _render_lines(page, width, height)
    cjk_joined = "\n".join(cjk_rows)
    assert "中文" in cjk_joined
    for row in cjk_rows:
        assert display_width(row) <= width
        assert "……" not in row


def test_inspector_omits_false_ctx_truncation_and_wraps_on_word_boundaries() -> None:
    page = HubPage(_rich_data(), on_close=lambda: None)
    page._show(DAEMONS)

    rows_160 = _render_lines(page, 160, 24)
    insp_160 = "\n".join(rows_160[-5:-1])
    assert "27.1% (270.9k) → 80%" in rows_160[5]
    assert "Ctx " not in insp_160, "CTX is already shown completely in the table row"

    rows_80 = _render_lines(page, 80, 24)
    insp_80 = "\n".join(rows_80[-5:-1])
    assert "truncatio\n" not in insp_80, "inspector should wrap on word boundaries rather than mid-word"


def test_inspector_hidden_when_all_fields_fit_or_terminal_too_short() -> None:
    short = Daemon("d-1", "short", "idle", model="o3", workspace="/w", title="ok", activity=NOW - 60)
    page = HubPage(HubData(daemons=(short,), now=NOW), on_close=lambda: None)
    page._show(DAEMONS)
    rows = _render_lines(page, 160, 24)
    assert not any("Selected" in row for row in rows)

    rich = HubPage(_rich_data(), on_close=lambda: None)
    rich._show(DAEMONS)
    short_h = _render_lines(rich, 80, 12)
    assert not any("Selected" in row for row in short_h)


def test_empty_table_tabs_display_helpful_state_message() -> None:
    page = HubPage(HubData(now=NOW), on_close=lambda: None)
    expected = {
        SESSIONS: "no running sessions",
        DAEMONS: "no daemon records",
        SUBDAEMONS: "no subdaemons",
        HISTORY: "no stored sessions",
    }
    for tab, phrase in expected.items():
        page._show(tab)
        rows = _render_lines(page, 80, 24)
        assert phrase in rows[5]
        assert "Esc" in rows[-1]


def test_fitted_workspace_preserves_tail_and_cjk_boundaries() -> None:
    assert _fitted_workspace("/work/app", 20) == "/work/app"
    compact = _fitted_workspace("/opt/org/very-long-group/zettcode-workspace", 24)
    assert display_width(compact) <= 24
    assert compact == "…/zettcode-workspace"
    cjk = _fitted_workspace("/opt/中文路径/超长子目录名称/目标项目", 16)
    assert display_width(cjk) <= 16
    assert "目标项目" in cjk
    windows = _fitted_workspace("D:\\work\\zettcode\\very-long-group\\zettcode-core", 22)
    assert display_width(windows) <= 22
    assert windows == "…\\zettcode-core"


def test_graph_uses_wider_routed_bounds_and_alternate_phase_fits_more_nodes() -> None:
    hub_graph.clear_layout_cache()
    nodes = tuple(
        Node(f"n{i}", f"agent-worker-{i:02d}-longname", "working" if i % 3 == 0 else "idle", me=(i == 0))
        for i in range(10)
    )
    links = tuple(Link("n0", f"n{i}", i + 1, (i + 1) * 3) for i in range(1, 10))
    page = HubPage(HubData(nodes=nodes, links=links, now=NOW), on_close=lambda: None)
    page._show(GRAPH)

    _render_lines(page, 200, 60)
    pic_200 = page._picture
    assert len(pic_200.nodes) == 10
    span_x = max(left + w for left, _, w in pic_200.boxes.values()) - min(left for left, _, _ in pic_200.boxes.values())
    assert span_x > 150, "graph should expand past the old 150-column cap on a 200-column terminal"

    _render_lines(page, 120, 30)
    assert len(page._picture.nodes) == 10, "alternate ring phase fits all 10 nodes at 120x30"

    _render_lines(page, 80, 24)
    assert len(page._picture.nodes) >= 6, "alternate ring phase fits at least 6 nodes at 80x24"


def test_daemon_edit_page_expands_on_wide_screens_and_wraps_pills_on_narrow_screens() -> None:
    models = (
        ModelChoice(
            "gemini-3-pro-preview-very-long-name", "g3", ("low", "medium", "high", "ultra"), "medium", 1_000_000
        ),
        ModelChoice("claude-sonnet-4-5", "cs", ("low", "high"), "high", 200_000),
    )
    title = "Optimize /hub tables and panels to eliminate blank space and truncation"
    role = "\n".join(f"Role line {i}" for i in range(1, 7))
    workspace = "/opt/org/worktrees/demo/agy-tui-hub"
    target = DaemonEditTarget(
        session_id="0199d100-1111-2222-3333-444444444444",
        label="tui-hub-optimizer-agent",
        status="idle",
        workspace=workspace,
        name="tui-hub-optimizer-agent",
        title=title,
        model="gemini-3-pro-preview-very-long-name",
        effort="high",
        permission="safe",
        system_prompt=role,
    )

    async def _noop(_patch: DaemonPatch) -> None:
        return None

    page = DaemonEditPage(target, models=models, on_save=_noop, on_close=lambda: None)

    # Wide screen: full title, full model, full workspace, and expanded multi-line role visible.
    wide = "\n".join(_render_lines(page, 160, 30))
    assert title in wide
    assert "gemini-3-pro-preview-very-long-name" in wide
    assert "1/2 · 1M ctx" in wide
    assert str(PurePath(workspace)) in wide
    for i in range(1, 7):
        assert f"Role line {i}" in wide

    # Medium 80-col screen: empty badge on Model row does not clip long model name or context metadata.
    med = "\n".join(_render_lines(page, 80, 24))
    assert "gemini-3-pro-preview-very-long-name" in med
    assert "1/2 · 1M ctx" in med

    # Narrow 40-col screen: every effort and permission option (including selected ones) wraps and stays clickable.
    narrow_lines = _render_lines(page, 40, 16)
    narrow = "\n".join(narrow_lines)
    for level in ("low", "medium", "high", "ultra"):
        assert level in narrow
    for perm in ("deny", "ask", "safe", "full"):
        assert perm in narrow
    effort_hits = {h.value for h in page._option_hits if h.key == "effort"}
    perm_hits = {h.value for h in page._option_hits if h.key == "permission"}
    assert effort_hits == {"low", "medium", "high", "ultra"}
    assert perm_hits == {"deny", "ask", "safe", "full"}


def test_wide_200_keeps_compaction_hint_alongside_flexed_workspace() -> None:
    page = HubPage(_rich_data(), on_close=lambda: None)
    page._show(DAEMONS)

    rows = _render_lines(page, 200, 24)
    view = page._column_view()
    assert view.first == 0 and view.last == len(page.table.widths)
    assert "27.1% (270.9k) → 80%" in rows[5]
    assert "…/demo/agy-tui-hub" in rows[5]
    assert "51.2% (512.0k) → 75%" in rows[6]
    assert "…/zettcode-core" in rows[6]


def test_widening_after_horizontal_scroll_backfills_left_columns() -> None:
    page = HubPage(_rich_data(), on_close=lambda: None)
    page._show(DAEMONS)
    page._columns[DAEMONS] = len(page.table.widths) - 1  # scrolled to WORKSPACE on narrow screen

    _render_lines(page, 40, 24)
    assert page._column_view().first == len(page.table.widths) - 1

    rows = _render_lines(page, 160, 24)
    view = page._column_view()
    visible = [page.table.titles[i + 1] for i in range(view.first, view.last)]
    assert view.last == len(page.table.widths)
    assert {"MODEL", "TITLE", "HARNESS", "WORKSPACE"} <= set(visible)
    assert "WORKSPACE" in rows[3] and "TITLE" in rows[3]


def test_trailing_title_flexes_on_history_120_and_scrolled_daemons_100() -> None:
    page = HubPage(_rich_data(), on_close=lambda: None)
    page._show(HISTORY)
    hist_rows = _render_lines(page, 120, 24)
    assert "TITLE" in hist_rows[3] and "▸ +2" in hist_rows[3]
    assert "Optimize /hu" in hist_rows[5]

    page._show(DAEMONS)
    page._columns[DAEMONS] = 3  # UPTIME, LAST, MODEL + flexed TITLE
    scrolled_rows = _render_lines(page, 100, 24)
    assert "TITLE" in scrolled_rows[3] and "▸ +2" in scrolled_rows[3]
    assert "Optimize /hub" in scrolled_rows[5]


def test_daemon_edit_narrow_model_picker_and_locked_multiline_role() -> None:
    models = (
        ModelChoice(
            "gemini-3-pro-preview-very-long-model-name",
            "g3-pro",
            ("low", "medium", "high", "ultra"),
            "medium",
            1_000_000,
        ),
        ModelChoice("claude-sonnet-4-6-20260101", "cs46", ("low", "high"), "high", 200_000),
        ModelChoice("gpt-5.3-codex-turbo", "g53", ("minimal", "low", "medium", "high", "max"), "medium", 400_000),
    )

    async def _noop(_patch: DaemonPatch) -> None:
        return None

    # Narrow 40-col model picker omits metadata instead of chopping model names to 8 chars.
    picker = DaemonEditPage(
        DaemonEditTarget("0199d1", "agent", "idle", model="gemini-3-pro-preview-very-long-model-name"),
        models=models,
        on_save=_noop,
        on_close=lambda: None,
    )
    picker._open_model_picker()
    picker_text = "\n".join(_render_lines(picker, 40, 12))
    assert "claude-sonnet-4-6-20260101" in picker_text
    assert "gpt-5.3-codex-turbo" in picker_text
    assert "Filter configured models" in picker_text

    # Locked external daemon keeps full "Claude Code fixed" badge and wraps multiline Role across allocated rows.
    locked = DaemonEditPage(
        DaemonEditTarget(
            session_id="0199c1",
            label="claude-reviewer",
            status="idle",
            harness=HARNESS_CLAUDE_CODE,
            harness_title="Claude Code",
            name="claude-reviewer",
            title="Reviewing PR #521",
            model="claude-opus-4-1",
            effort="high",
            permission="deny",
            system_prompt="Locked line one.\nLocked line two.\nLocked line three.",
        ),
        models=models,
        on_save=_noop,
        on_close=lambda: None,
    )
    locked_text = "\n".join(_render_lines(locked, 100, 24))
    assert "Claude Code fixed" in locked_text
    assert "Claude Code fix…" not in locked_text
    assert "Locked line one." in locked_text
    assert "Locked line two." in locked_text
    assert "Locked line three." in locked_text


def test_filter_to_a_fitting_row_drops_the_inspector_and_restores_the_list_height() -> None:
    page = HubPage(_rich_data(), on_close=lambda: None)
    page._show(DAEMONS)
    rows = _render_lines(page, 200, 24)
    assert any("Selected" in row for row in rows)
    assert page.list.rect.height == 14

    page._set_query("short")
    rows = _render_lines(page, 200, 24)
    assert not any("Selected" in row for row in rows)
    assert page.list.rect.height == 18
    assert "short-d" in rows[5]


def test_daemon_edit_keeps_bounds_stable_while_dirty_and_keeps_caret_at_end() -> None:
    models = (ModelChoice("gemini-3-pro", "g3", ("low", "medium", "high", "ultra"), "medium", 1_000_000),)

    async def _noop(_patch: DaemonPatch) -> None:
        return None

    stopped = DaemonEditPage(
        DaemonEditTarget(
            session_id="0199c2",
            label="stopped",
            status="dead",
            workspace="/opt/org/worktrees/demo/agy-tui-hub",
            name="stopped",
            title="Stopped daemon title",
            model="gemini-3-pro",
            effort="medium",
            permission="safe",
            system_prompt="Role line.",
        ),
        models=models,
        on_save=_noop,
        on_close=lambda: None,
    )
    _render_lines(stopped, 80, 24)
    before = (stopped.name_editor.rect, stopped.title_editor.rect, stopped.role_editor.rect)
    stopped.name_editor.set_text("renamed")
    _render_lines(stopped, 80, 24)
    assert (stopped.name_editor.rect, stopped.title_editor.rect, stopped.role_editor.rect) == before

    running = DaemonEditPage(
        DaemonEditTarget(
            session_id="0199c3",
            label="worker",
            status="idle",
            name="worker",
            title="Working daemon",
            model="gemini-3-pro",
            effort="medium",
            permission="safe",
            system_prompt="Role line.",
        ),
        models=models,
        on_save=_noop,
        on_close=lambda: None,
    )
    running._focus_field("effort")
    clean = _render_lines(running, 60, 24)
    running.capture_event(KeyEvent(key="right"))
    dirty = _render_lines(running, 60, 24)
    assert next(i for i, row in enumerate(dirty) if "Permission" in row) == next(
        i for i, row in enumerate(clean) if "Permission" in row
    ), "editing effort must not reshuffle fields below it"
    assert next(i for i, row in enumerate(dirty) if "Role" in row) == next(
        i for i, row in enumerate(clean) if "Role" in row
    )

    titled = DaemonEditPage(
        DaemonEditTarget(
            session_id="0199c4",
            label="writer",
            status="idle",
            name="writer",
            title="First words of a very long title that later words continue beyond the field",
            model="gemini-3-pro",
            effort="medium",
            permission="safe",
            system_prompt="Role line.",
        ),
        models=models,
        on_save=_noop,
        on_close=lambda: None,
    )
    app = TuiApp(titled, width=100, height=24)
    app.mount()
    try:
        assert titled.name_editor.focused
        unfocused = "\n".join(_render_lines(titled, 100, 24))
        assert "First words of a very long title" in unfocused, "the unfocused title shows its start, not its tail"
        assert app.dispatch(KeyEvent(key="tab"))
        assert titled.title_editor.focused
        assert titled.title_editor.position == len(titled.title_editor.text)
        assert app.dispatch(TextEvent(text="!"))
        assert titled.title_editor.text.endswith("!")
    finally:
        titled.unmount()


def test_locked_role_clipping_ends_with_a_single_ellipsis() -> None:
    async def _noop(_patch: DaemonPatch) -> None:
        return None

    # An unbroken token wraps to lines exactly as wide as the preview, where the old cut added its own ellipsis
    # after the truncated line already ended in one.
    for prompt in (" ".join(["word"] * 60), "x" * 200):
        locked = DaemonEditPage(
            DaemonEditTarget(
                session_id="0199c5",
                label="claude-worker",
                status="idle",
                harness=HARNESS_CLAUDE_CODE,
                harness_title="Claude Code",
                system_prompt=prompt,
            ),
            models=(),
            on_save=_noop,
            on_close=lambda: None,
        )
        text = "\n".join(_render_lines(locked, 40, 24))
        assert "…" in text
        assert "……" not in text


def test_narrow_cjk_packed_inspector_row_clips_with_a_single_ellipsis() -> None:
    daemon = Daemon(
        session_id="0199d400-1111-2222-3333-777777777777",
        label="中文",
        name="中文",
        title="中文标题名称",
        status="idle",
        model="o3",
        workspace="/Users/huchang/workspace/very-long-organization-name/zettcode-core",
        activity=NOW - 5,
    )
    page = HubPage(HubData(daemons=(daemon,), now=NOW), on_close=lambda: None)
    page._show(DAEMONS)
    rows = _render_lines(page, 20, 14)
    joined = "\n".join(rows)
    assert "Selected" in joined
    assert "Title 中文标题…" in joined
    assert "……" not in joined
    for row in rows:
        assert display_width(row) <= 20


def test_notice_only_history_tab_does_not_reserve_blank_inspector_strip() -> None:
    page = HubPage(HubData(stored=(), offline_cut=True, now=NOW), on_close=lambda: None)
    page._show(HISTORY)
    assert page.list.selected == -1
    assert len(page.list.items) == 1 and page.list.items[0].disabled

    rows = _render_lines(page, 40, 24)
    assert page.list.rect.height == 18
    assert not any("Selected" in row for row in rows)


def test_ultra_narrow_width_does_not_reserve_unrendered_inspector_strip() -> None:
    page = HubPage(_rich_data(), on_close=lambda: None)
    page._show(DAEMONS)

    for width in (10, 11):
        rows = _render_lines(page, width, 24)
        assert page.list.rect.height == 18, f"width={width} (room={width - 4} < 8) must not reserve an empty inspector"
        assert not any("Selected" in row for row in rows)

    rows_12 = _render_lines(page, 12, 24)
    assert page.list.rect.height == 14, "width=12 (room=8) renders the inspector cleanly"
    assert any("─" in row for row in rows_12[19:23])


def test_fitted_workspace_collapses_windows_home_case_insensitively_and_preserves_posix_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import Path

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: "C:\\Users\\Alice"))
    assert _fitted_workspace("c:\\Users\\Alice\\repo", 12) == "~\\repo"
    assert _fitted_workspace("c:/users/alice/repo", 12) == "~/repo"
    assert _fitted_workspace("c:\\Users\\Alice", 8) == "~"
    # Adjacent prefix must not collapse to ~2.
    assert not _fitted_workspace("c:\\Users\\Alice2\\repo", 12).startswith("~")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: "/home/Alice"))
    assert _fitted_workspace("/home/Alice/repo", 12) == "~/repo"
    assert not _fitted_workspace("/home/alice/repo", 12).startswith("~")
