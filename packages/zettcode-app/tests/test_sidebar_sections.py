"""Tests for SidebarSectionProvider registration, bots-disabled hiding, and custom plugin sections."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest
from test_zettcode_app import build_app

from zettcode.app.agent.workbench import BotEntry, TuiSessionState, WorkbenchState
from zettcode.app.plugins.loader import load_terminal_plugins, terminal_context
from zettcode.app.ui.widgets.workspace_sidebar import WorkspaceSidebar
from zettcode.bots.tui_plugin import BotsSidebarSectionProvider, BotsTuiPlugin
from zettcode.config import ZettCodeConfig
from zettcode.plugin_api import (
    PluginContext,
    SidebarSectionContext,
    SidebarSectionItem,
    SidebarSectionProvider,
    TuiPlugin,
    require_tui,
)
from zettcode.tui import NERD_ICONS, MouseAction, MouseEvent
from zettcode.tui.testing import Harness


class _BookmarksSection(SidebarSectionProvider):
    """Custom third-party left-sidebar section provider used for plugin integration tests."""

    def __init__(
        self,
        *,
        section_id: str = "bookmarks",
        title: str = "BOOKMARKS",
        priority: int = 40,
        icon: str = "★",
        items: list[SidebarSectionItem] | None = None,
        can_create: bool = True,
        can_edit: bool = True,
        can_delete: bool = True,
        can_pin: bool = True,
        empty_action_label: str = "New bookmark",
    ) -> None:
        self.id = section_id
        self.title = title
        self.priority = priority
        self.icon = icon
        self.empty_action_label = empty_action_label
        self._can_create = can_create
        self._can_edit = can_edit
        self._can_delete = can_delete
        self._can_pin = can_pin
        self._items: list[SidebarSectionItem] = list(items) if items is not None else []
        self.events: list[tuple[str, object]] = []
        self.refreshes: list[SidebarSectionContext] = []

    @property
    def can_create(self) -> bool:
        return self._can_create

    @property
    def can_edit(self) -> bool:
        return self._can_edit

    @property
    def can_delete(self) -> bool:
        return self._can_delete

    @property
    def can_pin(self) -> bool:
        return self._can_pin

    def items(self) -> Sequence[SidebarSectionItem]:
        return tuple(self._items)

    def on_activate(self, item_id: str, context: SidebarSectionContext) -> None:
        self.events.append(("activate", item_id))
        context.request_refresh()

    def on_new(self, context: SidebarSectionContext) -> None:
        self.events.append(("new", context.host is not None))
        context.request_refresh()

    def on_edit(self, item_id: str, context: SidebarSectionContext) -> None:
        self.events.append(("edit", item_id))
        context.request_refresh()

    def on_delete(self, item_id: str, context: SidebarSectionContext) -> None:
        self.events.append(("delete", item_id))
        self._items = [item for item in self._items if item.id != item_id]
        context.request_refresh()

    def on_toggle_pin(self, item_id: str, context: SidebarSectionContext) -> None:
        self.events.append(("pin", item_id))
        self._items = [replace(item, pinned=not item.pinned) if item.id == item_id else item for item in self._items]
        context.request_refresh()

    def on_refresh(self, context: SidebarSectionContext) -> None:
        self.refreshes.append(context)


def _sidebar(
    wb: WorkbenchState,
    *,
    section_providers: Sequence[SidebarSectionProvider] | None = None,
    events: list[tuple[str, object]] | None = None,
) -> WorkspaceSidebar:
    sink = events if events is not None else []
    return WorkspaceSidebar(
        wb,
        on_activate=lambda k: sink.append(("activate", k)),
        on_new_session=lambda ws: sink.append(("new_session", ws)),
        on_toggle_collapse=lambda ws: setattr(wb.workspaces[ws], "collapsed", not wb.workspaces[ws].collapsed),
        on_toggle_show_all=lambda _ws: None,
        on_toggle_pin_workspace=lambda _ws: None,
        on_toggle_pin_session=lambda _k: None,
        on_close_session=lambda _k: None,
        on_add_workspace=lambda: sink.append(("add_workspace", None)),
        on_leave=lambda: sink.append(("leave", None)),
        on_collapse_all=lambda: sink.append(("collapse_all", None)),
        section_providers=section_providers,
    )


def test_tui_groups_register_sidebar_section_validates_and_sorts_by_priority(tmp_path: Path):
    config = ZettCodeConfig(models=(), workspace=tmp_path)
    ctx = terminal_context(config, name="test-plugin")
    tui = require_tui(ctx)

    with pytest.raises(ValueError, match="SidebarSectionProvider"):
        tui.register_sidebar_section("not-a-provider")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="lowercase slug"):
        tui.register_sidebar_section(_BookmarksSection(section_id="Bad Name"))

    with pytest.raises(ValueError, match="reserved"):
        tui.register_sidebar_section(_BookmarksSection(section_id="workspaces"))

    with pytest.raises(ValueError, match="non-empty string"):
        tui.register_sidebar_section(_BookmarksSection(section_id="empty", title="   "))

    with pytest.raises(ValueError, match="integer"):
        tui.register_sidebar_section(_BookmarksSection(section_id="badprio", priority=True))  # type: ignore[arg-type]

    first = _BookmarksSection(section_id="bookmarks", priority=50)
    assert tui.register_sidebar_section(first) is first
    assert tui.sidebar_sections == (first,)

    with pytest.raises(ValueError, match="already registered"):
        tui.register_sidebar_section(_BookmarksSection(section_id="bookmarks", priority=60))


def test_terminal_loader_merges_sorts_and_rejects_duplicate_sidebar_sections(tmp_path: Path):
    low = _BookmarksSection(section_id="alpha", title="ALPHA", priority=10)
    high = _BookmarksSection(section_id="zeta", title="ZETA", priority=50)
    duplicate = _BookmarksSection(section_id="alpha", title="ALPHA DUP", priority=20)

    class _PluginHigh(TuiPlugin):
        name = "plugin-high"

        def activate(self, ctx: PluginContext) -> None:
            require_tui(ctx).register_sidebar_section(high)

    class _PluginLow(TuiPlugin):
        name = "plugin-low"

        def activate(self, ctx: PluginContext) -> None:
            require_tui(ctx).register_sidebar_section(low)

    class _PluginDup(TuiPlugin):
        name = "plugin-dup"

        def activate(self, ctx: PluginContext) -> None:
            require_tui(ctx).register_sidebar_section(duplicate)

    bundle = load_terminal_plugins(
        ZettCodeConfig(models=(), workspace=tmp_path),
        entry_points=(),
        builtins=(_PluginHigh, _PluginLow, _PluginDup),
    )

    assert [section.id for section in bundle.sidebar_sections] == ["alpha", "zeta"]
    assert any("plugin-dup" in msg and "sidebar section alpha is already registered" in msg for msg in bundle.failures)


def test_disabling_bots_hides_all_bot_ui_from_workspace_sidebar_and_shell(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    wb = WorkbenchState(repo, now=10.0)
    wb.add_session(TuiSessionState("native:s1", repo, session_id="s1", title="Fix login", last_activity_at=10.0))
    # Even if stale BotEntry records exist, an empty section_providers tuple hides all Bot chrome.
    wb.upsert_bot(BotEntry(bot_id="b1", name="Hidden Bot", workspace=repo))

    sidebar = _sidebar(wb, section_providers=())
    h = Harness(sidebar, width=32, height=16)
    h.focus(sidebar)
    snap = h.render()
    text = snap.text

    assert "WORKSPACES" in text
    assert "Fix login" in text
    assert "BOTS" not in text
    assert "Hidden Bot" not in text
    assert sidebar._splitter_y is None
    assert [row.kind for row in sidebar.build_rows()] == ["section", "workspace", "session", "add"]
    assert sidebar.build_rows()[0].session_key == "workspaces"

    # Inside ZettCodeApp with no bots sidebar section provider registered (bots-ui disabled):
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 24)
    app._toggle_sidebar()
    assert app._sidebar is not None
    app._workbench.upsert_bot(BotEntry(bot_id="stale", name="GhostBot", workspace=app.client.workspace))
    app.app.render()
    rows = app._sidebar.build_rows()
    assert all(row.kind not in ("bot", "add_bot") for row in rows)
    assert all(not (row.kind == "section" and row.session_key == "bots") for row in rows)
    assert app._sidebar._splitter_y is None


def test_custom_plugin_sidebar_section_renders_and_handles_keyboard_and_mouse_actions(tmp_path: Path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    wb = WorkbenchState(repo, now=10.0)
    wb.add_session(TuiSessionState("native:s1", repo, session_id="s1", title="Main session", last_activity_at=10.0))

    section = _BookmarksSection(
        items=[
            SidebarSectionItem(
                id="doc-1",
                label="Architecture",
                badge="2",
                active=True,
                pinned=True,
                status="idle",
                secondary="docs/",
            ),
            SidebarSectionItem(
                id="doc-2",
                label="Release Checklist",
                status="attention",
            ),
        ]
    )
    events: list[tuple[str, object]] = []
    sidebar = _sidebar(wb, section_providers=(section,), events=events)
    h = Harness(sidebar, width=36, height=18)
    h.focus(sidebar)
    snap = h.render()
    text = snap.text

    assert len(section.refreshes) == 1
    assert "BOOKMARKS" in text
    assert "Architecture" in text
    assert "Release Checklist" in text
    assert "WORKSPACES" in text
    assert "Main session" in text
    assert "BOTS" not in text

    # Clicking '+' on the BOOKMARKS header triggers provider.on_new.
    header_y = next(i for i, line in enumerate(snap.lines) if "BOOKMARKS" in line)
    plus_x0, _plus_x1, sec_id = sidebar._section_action_hitboxes[header_y]
    assert sec_id == "bookmarks"
    h.dispatch(MouseEvent(x=plus_x0, y=header_y, action=MouseAction.DOWN, button=0))
    assert section.events[-1] == ("new", False)

    # Selecting the first plugin item and triggering Enter / e / p / d / n / a.
    sidebar._selected = ("plugin_item", None, "bookmarks:doc-1")
    h.press("enter")
    assert section.events[-1] == ("activate", "doc-1")
    h.press("e")
    assert section.events[-1] == ("edit", "doc-1")
    h.press("p")
    assert section.events[-1] == ("pin", "doc-1")
    h.press("n")
    assert section.events[-1] == ("new", False)
    h.press("a")
    assert ("collapse_all", None) not in events

    # Pressing 'left' from a plugin item jumps to its section header; 'left' again collapses it and shows rollup.
    h.press("left")
    assert sidebar._selected == ("section", None, "bookmarks")
    h.press("left")
    collapsed_text = h.render().text
    assert f"{NERD_ICONS.chevron_right} ★ BOOKMARKS" in collapsed_text
    assert f"1{NERD_ICONS.attention}" in collapsed_text
    assert "Architecture" not in collapsed_text

    # Expanding again with 'right' and deleting both items reveals the empty create action row.
    h.press("right")
    assert "Architecture" in h.render().text
    sidebar._selected = ("plugin_item", None, "bookmarks:doc-1")
    h.press("d")
    assert section.events[-1] == ("delete", "doc-1")
    sidebar._selected = ("plugin_item", None, "bookmarks:doc-2")
    h.press("delete")
    assert section.events[-1] == ("delete", "doc-2")
    empty_text = h.render().text
    assert "+ New bookmark" in empty_text


def test_bots_tui_plugin_registers_sidebar_section_and_shell_exposes_formal_host_hooks(tmp_path: Path):
    bundle = load_terminal_plugins(
        ZettCodeConfig(models=(), workspace=tmp_path),
        entry_points=(),
        builtins=(BotsTuiPlugin,),
    )
    assert any(isinstance(sec, BotsSidebarSectionProvider) and sec.id == "bots" for sec in bundle.sidebar_sections)

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    assert app.screen_height == 30
    assert app.top_modal is app.app.screens.top
    assert app.session_store_root == app.client.config.store

    # Enabling the bots section provider on ZettCodeApp restores the BOTS section in the left sidebar.
    bots_provider = next(sec for sec in bundle.sidebar_sections if sec.id == "bots")
    app.agent.runtime.plugins = replace(app.agent.runtime.plugins, sidebar_sections=(bots_provider,))
    app._toggle_sidebar()
    assert app._sidebar is not None
    app._workbench.upsert_bot(BotEntry(bot_id="b1", name="Planner", workspace=app.client.workspace))
    rows = app._sidebar.build_rows()
    assert any(row.kind == "section" and row.session_key == "bots" for row in rows)
    assert any(row.kind == "bot" and row.session_key == "b1" for row in rows)


def test_multiple_custom_sections_share_height_hide_split_hint_with_bots_and_guard_scrollbar(tmp_path: Path):
    """Two expanded custom sections do not starve each other, bots+custom hides split hint, and scrollbar clicks ignore rows."""
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    wb = WorkbenchState(repo, now=10.0)
    wb.add_session(TuiSessionState("native:s1", repo, session_id="s1", title="Main session", last_activity_at=10.0))
    wb.upsert_bot(BotEntry(bot_id="b1", name="Planner", workspace=repo))

    first = _BookmarksSection(
        section_id="sec-a",
        title="ALPHA",
        priority=10,
        items=[SidebarSectionItem(id=f"a-{i}", label=f"Alpha {i}") for i in range(12)],
    )
    second = _BookmarksSection(
        section_id="sec-b",
        title="BETA",
        priority=20,
        items=[SidebarSectionItem(id=f"b-{i}", label=f"Beta {i}") for i in range(12)],
    )
    bots_provider = _BookmarksSection(section_id="bots", title="BOTS", priority=0)
    sidebar = _sidebar(wb, section_providers=(bots_provider, first, second))
    h = Harness(sidebar, width=32, height=20)
    h.render()

    rows = sidebar.build_rows()
    bots_header, bots_items, custom_sections, _ws_header, ws_items = sidebar._split_rows(rows)
    list_y, list_height = sidebar._list_bounds()
    layout = sidebar._pane_layout(list_y, list_height, bots_header, bots_items, custom_sections, ws_items)

    # Both custom sections receive visible rows instead of the first starving the second.
    assert len(layout.custom_panes) == 2
    assert layout.custom_panes[0].body_h > 0
    assert layout.custom_panes[1].body_h > 0
    assert layout.splitter_y is None

    # Split-resize hint is omitted when bots coexists with custom sections (splitter disabled).
    _pinned, flow = sidebar._focused_footer_pairs(bots_header)
    assert sidebar._split_hint() not in flow

    # Clicking or hovering the custom pane's scrollbar column must not activate the underlying row.
    pane0 = layout.custom_panes[0]
    assert len(pane0.items) > pane0.body_h
    scrollbar_x = sidebar.rect.right - 1
    row_y = pane0.body_y
    sidebar._pointer_pos = (scrollbar_x, row_y)
    assert sidebar._row_under_pointer() is None
    h.dispatch(MouseEvent(x=scrollbar_x, y=row_y, action=MouseAction.DOWN, button=0))
    assert first.events == []
