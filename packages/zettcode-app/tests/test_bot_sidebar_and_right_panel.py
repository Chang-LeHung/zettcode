"""Tests for PR 2: VS Code-style BOTS + WORKSPACES left sidebar and extensible right sidebar host."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from test_zettcode_app import build_app

from zettcode.app.agent.workbench import (
    MIN_MAIN_PANE_WIDTH,
    MIN_RIGHT_PANEL_WIDTH,
    MIN_SIDEBAR_WIDTH,
    BotEntry,
    TuiSessionState,
    WorkbenchState,
    load_workbench_prefs,
    native_session_key,
    resolve_sidebar_widths,
    save_workbench_prefs,
)
from zettcode.app.ui.widgets.right_sidebar import RightSidebarContainer
from zettcode.app.ui.widgets.workspace_sidebar import WorkspaceSidebar
from zettcode.plugin_api.right_panel import RightPanelContext, RightPanelProvider
from zettcode.plugin_api.sidebar import SidebarSectionItem, SidebarSectionProvider
from zettcode.session_mode import MODE_BOT, MODE_GENERAL
from zettcode.tui import (
    AnyEvent,
    Canvas,
    Constraints,
    Host,
    KeyEvent,
    MouseAction,
    MouseEvent,
    Size,
    Slot,
    Style,
    Text,
    TextArea,
    TextEvent,
    VBox,
    Widget,
    event_key,
)
from zettcode.tui.testing import Harness


class _InteractivePanelWidget(Widget):
    """Focusable dummy widget used to test RightPanelProvider mount, focus, and key routing."""

    def __init__(self, label: str) -> None:
        super().__init__()
        self.label = label
        self.keys: list[str] = []

    @property
    def focusable(self) -> bool:
        return True

    def measure(self, constraints: Constraints) -> Size:
        return constraints.constrain(Size(constraints.max_width or 24, constraints.max_height or 4))

    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            return
        canvas.draw_text(
            self.rect.x + 1,
            self.rect.y,
            self.label,
            Style(foreground=self.theme.text),
            max_width=max(1, self.rect.width - 1),
        )

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, KeyEvent):
            key = event_key(event)
            if key in ("up", "down", "enter"):
                self.keys.append(key)
                host.invalidate()
                return True
        return False


class _RecordingProvider(RightPanelProvider):
    """Configurable RightPanelProvider recording build/update/unmount lifecycle calls."""

    def __init__(
        self,
        *,
        name: str = "bot-tasks",
        title: str = "Bot Tasks",
        modes: tuple[str, ...] = (MODE_BOT,),
        auto_open: bool = True,
        priority: int = 50,
    ) -> None:
        self.name = name
        self.title = title
        self.modes = modes
        self.auto_open = auto_open
        self.priority = priority
        self.builds: list[RightPanelContext] = []
        self.updates: list[RightPanelContext] = []
        self.unmounts: list[Widget] = []
        self.last_widget: _InteractivePanelWidget | None = None

    def build(self, context: RightPanelContext) -> Widget:
        self.builds.append(context)
        widget = _InteractivePanelWidget(f"{self.title}:{context.bot_id or context.session_id}")
        self.last_widget = widget
        return widget

    def update(self, widget: Widget, context: RightPanelContext) -> None:
        self.updates.append(context)
        if isinstance(widget, _InteractivePanelWidget):
            widget.label = f"{self.title}:{context.bot_id or context.session_id}"
            widget.invalidate()

    def on_unmount(self, widget: Widget) -> None:
        self.unmounts.append(widget)


def _install_right_panels(app, providers: tuple[RightPanelProvider, ...]) -> None:
    app.agent.runtime.plugins = replace(app.agent.runtime.plugins, right_panels=providers)


async def _wait_until(predicate: Callable[[], bool]) -> None:
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout=5)


def test_resolve_sidebar_widths_preserves_main_pane_and_collapses_narrow():
    assert resolve_sidebar_widths(80, left_want=True, left_width=28, right_want=True, right_width=34) == (0, 0)
    assert resolve_sidebar_widths(120, left_want=True, left_width=28, right_want=False, right_width=34) == (28, 0)
    assert resolve_sidebar_widths(120, left_want=False, left_width=28, right_want=True, right_width=34) == (0, 34)

    # Wide terminal gives both sidebars their requested widths.
    left, right = resolve_sidebar_widths(140, left_want=True, left_width=28, right_want=True, right_width=34)
    assert (left, right) == (28, 34)
    assert 140 - left - right - 2 >= MIN_MAIN_PANE_WIDTH

    # Single left and single right sidebars each reserve 1 divider column so main stays >= MIN_MAIN_PANE_WIDTH.
    max_left, _ = resolve_sidebar_widths(96, left_want=True, left_width=60, right_want=False, right_width=34)
    assert 96 - max_left - 1 >= MIN_MAIN_PANE_WIDTH
    _, max_right = resolve_sidebar_widths(96, left_want=False, left_width=28, right_want=True, right_width=64)
    assert 96 - max_right - 1 >= MIN_MAIN_PANE_WIDTH

    # Tight terminal shrinks both proportionally down toward minimums while keeping main >= MIN_MAIN_PANE_WIDTH.
    left_t, right_t = resolve_sidebar_widths(96, left_want=True, left_width=34, right_want=True, right_width=40)
    assert left_t >= MIN_SIDEBAR_WIDTH
    assert right_t >= MIN_RIGHT_PANEL_WIDTH
    assert 96 - left_t - right_t - 2 >= MIN_MAIN_PANE_WIDTH


def test_workbench_bot_entries_prefs_and_session_deduplication(tmp_path: Path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    wb = WorkbenchState(repo, now=10.0)

    gen = TuiSessionState("native:gen-1", repo, session_id="gen-1", title="Regular task", last_activity_at=10.0)
    bot_sess = TuiSessionState(
        "native:bot-s1",
        repo,
        session_id="bot-s1",
        mode=MODE_BOT,
        bot_id="orchestrator-1",
        title="Orchestrator chat",
        status="working",
        last_activity_at=12.0,
    )
    orphan_bot_sess = TuiSessionState(
        "native:bot-orphan",
        repo,
        session_id="bot-orphan",
        mode=MODE_BOT,
        bot_id="unregistered-bot",
        title="Orphan bot chat",
        last_activity_at=11.0,
    )
    wb.add_session(gen)
    wb.add_session(bot_sess)
    wb.add_session(orphan_bot_sess)
    wb.upsert_bot(
        BotEntry(
            bot_id="orchestrator-1",
            name="Release Bot",
            workspace=repo,
            session_key=bot_sess.key,
            running_tasks=2,
            pending_tasks=1,
        )
    )
    wb.upsert_bot(BotEntry(bot_id="alpha-bot", name="Alpha Bot", workspace=repo, pinned=True))

    # Pinned bots come first, then alphabetical by name.
    assert [b.bot_id for b in wb.ordered_bots()] == ["alpha-bot", "orchestrator-1"]
    assert wb.session_for_bot("orchestrator-1") is bot_sess

    # Registered bot's session is not duplicated under WORKSPACES; unregistered bot session stays visible.
    ws_keys = [s.key for s in wb.sessions_in(repo)]
    assert "native:gen-1" in ws_keys
    assert "native:bot-orphan" in ws_keys
    assert "native:bot-s1" not in ws_keys

    # Rollup counts are cleanly split without double-counting.
    assert wb.workspaces_summary() == (0, 0, 0)
    assert wb.bots_summary() == (0, 1, 0)
    assert wb.global_summary() == (0, 1, 0)

    # Rekeying a bound draft session keeps BotEntry.session_key in sync.
    wb.rekey_session("native:bot-s1", "native:bot-s1-bound", session_id="bot-s1-bound")
    assert wb.bots["orchestrator-1"].session_key == "native:bot-s1-bound"

    # Section collapse states and right panel width persist cleanly in workspaces.json.
    prefs = tmp_path / "workspaces.json"
    wb.right_panel_width = 42
    wb.bots_section_collapsed = True
    wb.workspaces_section_collapsed = False
    save_workbench_prefs(wb, prefs)

    loaded = WorkbenchState(repo, now=20.0)
    load_workbench_prefs(loaded, prefs)
    assert loaded.right_panel_width == 42
    assert loaded.bots_section_collapsed is True
    assert loaded.workspaces_section_collapsed is False


def test_left_sidebar_renders_collapsible_bots_and_workspaces_sections(tmp_path: Path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    wb = WorkbenchState(repo, now=10.0)
    gen = TuiSessionState("native:gen-1", repo, session_id="gen-1", title="Fix bug", last_activity_at=10.0)
    bot_sess = TuiSessionState(
        "native:bot-1",
        repo,
        session_id="bot-1",
        mode=MODE_BOT,
        bot_id="b1",
        title="Main Bot",
        status="idle",
        last_activity_at=12.0,
    )
    wb.add_session(gen)
    wb.add_session(bot_sess)
    wb.upsert_bot(
        BotEntry(
            bot_id="b1",
            name="Planner",
            workspace=repo,
            session_key=bot_sess.key,
            running_tasks=2,
            pending_tasks=1,
        )
    )
    wb.activate_session(bot_sess.key)

    events: list[tuple[str, object]] = []
    sidebar = WorkspaceSidebar(
        wb,
        on_activate=lambda k: events.append(("activate", k)),
        on_new_session=lambda ws: events.append(("new_session", ws)),
        on_toggle_collapse=lambda ws: setattr(wb.workspaces[ws], "collapsed", not wb.workspaces[ws].collapsed),
        on_toggle_show_all=lambda _ws: None,
        on_toggle_pin_workspace=lambda _ws: None,
        on_toggle_pin_session=lambda _k: None,
        on_close_session=lambda _k: None,
        on_add_workspace=lambda: events.append(("add_workspace", None)),
        on_leave=lambda: events.append(("leave", None)),
        on_activate_bot=lambda bid: events.append(("activate_bot", bid)),
        on_new_bot=lambda: events.append(("new_bot", None)),
        on_toggle_pin_bot=lambda bid: events.append(("pin_bot", bid)),
    )
    h = Harness(sidebar, width=32, height=16)
    h.focus(sidebar)
    snap = h.render()
    text = snap.text

    from zettcode.tui import NERD_ICONS

    assert f"{NERD_ICONS.chevron_down} {NERD_ICONS.bots} BOTS" in text
    assert "Planner" in text and f"2{NERD_ICONS.task_running}" in text and f"1{NERD_ICONS.task_pending}" in text
    assert f"{NERD_ICONS.chevron_down} {NERD_ICONS.root_folder_open} WORKSPACES" in text
    assert "Fix bug" in text
    assert wb.sort_frozen is False  # Focused on a Bot row — never freezes workspace sort order.

    # Pressing Enter on the active Bot row invokes on_activate_bot; 'p' invokes on_toggle_pin_bot.
    h.press("enter")
    assert events[-1] == ("activate_bot", "b1")
    h.press("p")
    assert events[-1] == ("pin_bot", "b1")

    # Pressing 'left' from a Bot row jumps to BOTS section header, then 'left' collapses it and shows rollup.
    h.press("left")
    assert sidebar._selected == ("section", None, "bots")
    h.press("left")
    assert wb.bots_section_collapsed is True
    collapsed_text = h.render().text
    assert f"{NERD_ICONS.chevron_right} {NERD_ICONS.bots} BOTS" in collapsed_text
    assert f"1{NERD_ICONS.working}" in collapsed_text
    assert "Planner" not in collapsed_text

    # Clicking '+' on the BOTS section header invokes on_new_bot; clicking '+' on WORKSPACES invokes on_add_workspace.
    lines = h.render().lines
    bots_y = next(i for i, line in enumerate(lines) if "BOTS" in line)
    ws_y = next(i for i, line in enumerate(lines) if "WORKSPACES" in line)
    h.dispatch(MouseEvent(x=lines[bots_y].rindex("+"), y=bots_y, action=MouseAction.DOWN, button=0))
    assert events[-1] == ("new_bot", None)
    h.dispatch(MouseEvent(x=lines[ws_y].rindex("+"), y=ws_y, action=MouseAction.DOWN, button=0))
    assert events[-1] == ("add_workspace", None)

    # Expanding BOTS again with 'right' restores Planner.
    h.press("right")
    assert wb.bots_section_collapsed is False
    assert "Planner" in h.render().text


async def test_right_panel_auto_opens_for_bot_session_updates_and_auto_collapses(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    provider = _RecordingProvider(name="bot-tasks", title="Bot Tasks", modes=(MODE_BOT,), auto_open=True)
    _install_right_panels(app, (provider,))
    app.app.resize(130, 30)
    app.app.mount()

    # General primary session: right sidebar stays closed with zero widget mounted.
    app._sync_right_panel()
    assert app._right_panel_visible is False
    assert app._right_panel_slot_width(30) == 0
    assert provider.builds == []

    # Switching to a mode="bot" secondary session auto-opens the right sidebar!
    wb = app._ensure_workbench()
    bot_a = TuiSessionState(
        native_session_key("bot-a"),
        app.client.workspace,
        session_id="bot-a",
        mode=MODE_BOT,
        bot_id="planner",
        title="Planner",
        status="idle",
    )
    bot_b = TuiSessionState(
        native_session_key("bot-b"),
        app.client.workspace,
        session_id="bot-b",
        mode=MODE_BOT,
        bot_id="reviewer",
        title="Reviewer",
        status="idle",
    )
    wb.add_session(bot_a)
    wb.add_session(bot_b)

    app._switch_active_view(bot_a)
    assert app._right_panel_visible is True
    assert app._right_panel_shown_now() is True
    assert len(provider.builds) == 1
    assert provider.builds[0].bot_id == "planner"
    assert isinstance(app._right_panel_container, RightSidebarContainer)

    # Switching to a second Bot session reuses the mounted widget and invokes provider.update().
    app._switch_active_view(bot_b)
    assert len(provider.builds) == 1
    assert len(provider.updates) == 1
    assert provider.updates[0].bot_id == "reviewer"

    # Manual close via Ctrl+X r hides the panel for bot_b and invokes on_unmount().
    app.app.dispatch(KeyEvent(key="ctrl_x"))
    app.app.dispatch(KeyEvent(key="r"))
    assert app._right_panel_visible is False
    assert len(provider.unmounts) == 1

    # Redundant sync on the same bot_b session respects user's manual close override.
    app._sync_right_panel()
    assert app._right_panel_visible is False

    # Switching back to bot_a resets the per-session override and auto-opens again.
    app._switch_active_view(bot_a)
    assert app._right_panel_visible is True
    assert len(provider.builds) == 2

    # Switching back to the primary general session auto-collapses and calls on_unmount().
    primary = wb.sessions[app._primary_session_key]
    app._switch_active_view(primary)
    assert app._right_panel_visible is False
    assert len(provider.unmounts) == 2

    await app._stop_workbench()


async def test_right_panel_focus_isolation_divider_drag_narrow_collapse_and_commands(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    provider = _RecordingProvider(name="inspector", title="Inspector", modes=(MODE_GENERAL,), auto_open=False)
    _install_right_panels(app, (provider,))
    app.app.resize(130, 30)
    app.app.mount()

    # auto_open=False stays hidden until explicitly opened via /sidebar right.
    app._sync_right_panel()
    assert app._right_panel_visible is False
    assert app.submit("/sidebar right") is True
    if app.task is not None:
        await app.task
    assert app._right_panel_visible is True
    assert app._right_panel_focused() is True
    assert provider.last_widget is not None
    assert app.app.focused_widget() is provider.last_widget

    # Keys routed to the focused right panel widget are not stolen by composer/transcript capture bindings.
    app.app.dispatch(KeyEvent(key="down"))
    app.app.dispatch(KeyEvent(key="enter"))
    assert provider.last_widget.keys == ["down", "enter"]

    # Escape returns focus cleanly to composer without closing the panel.
    app.app.dispatch(KeyEvent(key="escape"))
    assert app.app.focused_widget() is app.composer
    assert app._right_panel_visible is True

    # Ctrl+X i focuses right panel again, and Shift+Tab returns to composer.
    app.app.dispatch(KeyEvent(key="ctrl_x"))
    app.app.dispatch(KeyEvent(key="i"))
    assert app._right_panel_focused() is True
    app.app.dispatch(KeyEvent(key="backtab"))
    assert app.app.focused_widget() is app.composer

    # Dragging the right divider updates and persists right_panel_width.
    app.app.render()
    right_divider = app._right_vrule.child
    assert right_divider is not None
    div_x = right_divider.rect.x
    app.app.dispatch(MouseEvent(x=div_x, y=6, action=MouseAction.DOWN, button=0))
    app.app.dispatch(MouseEvent(x=div_x - 6, y=6, action=MouseAction.MOVE, button=0))
    app.app.dispatch(MouseEvent(x=div_x - 6, y=6, action=MouseAction.UP, button=0))
    assert app._right_panel_width == 130 - (div_x - 6) - 1

    # Opening left sidebar keeps both visible; closing left sidebar keeps hover tracking enabled for right panel.
    app._toggle_sidebar()
    assert app._sidebar_shown_now() is True and app._right_panel_shown_now() is True
    app._toggle_sidebar()
    assert app._sidebar_shown_now() is False and app._right_panel_shown_now() is True
    assert app._sidebar_pointer_enabled is True

    # Narrow terminal collapses right panel gracefully and returns focus to composer; widening restores it.
    app._focus_right_panel()
    assert app._right_panel_focused() is True
    app.app.resize(80, 30)
    assert app._right_panel_slot_width(30) == 0
    assert app.app.focused_widget() is app.composer
    app.app.resize(130, 30)
    assert app._right_panel_slot_width(30) == app._right_panel_width

    # Context callbacks (open_modal and notify) work cleanly.
    ctx = provider.builds[0]
    ctx.notify("Task updated")
    assert "Task updated" in app._flash_text()
    ctx.open_modal(Text("Task Detail Modal"))
    assert app.app.screens.top.name == "page"
    app.close_page()

    # Clicking the close '×' button in the right panel header closes and unmounts the panel.
    app.app.render()
    container = app._right_panel_container
    assert container is not None and container._close_hitbox is not None
    cy, cx0, _ = container._close_hitbox
    app.app.dispatch(MouseEvent(x=cx0, y=cy, action=MouseAction.DOWN, button=0))
    assert app._right_panel_visible is False
    assert len(provider.unmounts) == 1

    await app._stop_workbench()


def test_right_panel_click_focuses_the_clicked_widget_instead_of_the_first():
    first = _InteractivePanelWidget("First")
    second = _InteractivePanelWidget("Second")
    body = VBox([Slot(first, size=4), Slot(second, size=4)])
    panel = RightSidebarContainer("Inspector", body, on_close=lambda: None, on_leave=lambda: None)
    harness = Harness(panel, width=32, height=12)
    harness.render()
    harness.focus(first)

    assert harness.dispatch(MouseEvent(x=second.rect.x + 1, y=second.rect.y, action=MouseAction.DOWN, button=0))
    assert harness.focused_widget() is second
    harness.press("down")
    assert second.keys == ["down"]
    assert first.keys == []


async def test_hiding_left_sidebar_does_not_take_focus_from_right_panel(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(140, 30)
    provider = _RecordingProvider(modes=(MODE_GENERAL,))
    _install_right_panels(app, (provider,))
    try:
        app._toggle_sidebar()
        app._sync_right_panel()
        app._focus_right_panel()
        assert app._sidebar_shown_now()
        focused = provider.last_widget
        assert focused is not None
        assert app.app.focused_widget() is focused

        app._toggle_sidebar()

        assert not app._sidebar_shown_now()
        assert app.app.focused_widget() is focused
        app.app.dispatch(KeyEvent(key="down"))
        assert focused.keys == ["down"]
    finally:
        await app._stop_workbench()


async def test_right_panel_fault_isolation_and_shutdown_unmount(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])

    class _BrokenMatcher(RightPanelProvider):
        name = "broken-match"
        title = "Broken"
        priority = 10

        def matches(self, context: RightPanelContext) -> bool:
            del context
            raise RuntimeError("boom in matches")

        def build(self, context: RightPanelContext) -> Widget:
            del context
            return Text("unreachable")

    fallback = _RecordingProvider(name="fallback", title="Fallback", modes=(MODE_GENERAL,), auto_open=True, priority=50)
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    _install_right_panels(app, (_BrokenMatcher(), fallback))
    app.app.resize(130, 30)
    app.app.mount()

    # Broken matcher is skipped safely and fallback provider mounts cleanly.
    app._sync_right_panel()
    assert app._right_panel_visible is True
    assert app._right_panel_provider is fallback

    # Shutdown tears down and invokes on_unmount().
    await app._stop_workbench()
    assert app._right_panel_visible is False
    assert len(fallback.unmounts) == 1


def test_right_panel_auto_opens_at_init_when_primary_session_is_bot_mode(tmp_path: Path, monkeypatch):
    import asyncio
    import json

    isolated_prefs = tmp_path / "init_workspaces.json"
    isolated_prefs.write_text(json.dumps({"version": 1, "right_panel_width": 41}), encoding="utf-8")
    monkeypatch.setattr("zettcode.app.agent.workbench.DEFAULT_WORKSPACES_FILE", isolated_prefs)
    provider = _RecordingProvider(name="bot-tasks", title="Bot Tasks", modes=(MODE_BOT,), auto_open=True)
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.agent.runtime.use_mode(MODE_BOT, bot_id="orch-1")
    _install_right_panels(app, (provider,))
    app.app.resize(130, 30)
    app.app.mount()
    app._sync_primary_workbench()

    assert app._right_panel_visible is True
    assert len(provider.builds) == 1
    assert provider.builds[0].mode == MODE_BOT
    assert provider.builds[0].bot_id == "orch-1"

    # Also verify ZettCodeApp.__init__ itself auto-opens using a fresh isolated agent and reads isolated prefs only.
    from zettcode.app.ui.app import ZettCodeApp

    fresh = build_app()
    fresh.agent.runtime.use_mode(MODE_BOT, bot_id="orch-init")
    provider_init = _RecordingProvider(name="init-panel", title="Init Panel", modes=(MODE_BOT,), auto_open=True)
    fresh.agent.runtime.plugins = replace(fresh.agent.runtime.plugins, right_panels=(provider_init,))
    app2 = ZettCodeApp(fresh.agent)
    assert app2._right_panel_visible is True
    assert app2._right_panel_width == 41
    assert len(provider_init.builds) == 1
    assert provider_init.builds[0].bot_id == "orch-init"
    asyncio.run(app2._stop_workbench())
    asyncio.run(fresh._stop_workbench())
    asyncio.run(app._stop_workbench())


async def test_right_panel_request_refresh_reentrancy_and_build_failure_suppression(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])

    class _ReentrantProvider(RightPanelProvider):
        name = "reentrant"
        title = "Reentrant"
        modes = (MODE_GENERAL,)
        auto_open = True

        def __init__(self) -> None:
            self.builds = 0
            self.updates = 0
            self.ctx: RightPanelContext | None = None

        def build(self, context: RightPanelContext) -> Widget:
            self.builds += 1
            self.ctx = context
            context.request_refresh()
            return Text("ok")

        def update(self, widget: Widget, context: RightPanelContext) -> None:
            del widget
            self.updates += 1
            self.title = f"Reentrant #{self.updates}"
            # Unconditional request_refresh() inside update() must NOT trigger an event-loop update storm,
            # while still refreshing the updated header title immediately.
            context.request_refresh()

        def on_unmount(self, widget: Widget) -> None:
            del widget
            if self.ctx is not None:
                self.ctx.request_refresh()

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    reentrant = _ReentrantProvider()
    _install_right_panels(app, (reentrant,))
    app.app.resize(130, 30)
    app.app.mount()

    # Must not recurse infinitely or double-build, and update() calling request_refresh() must not loop!
    app._sync_right_panel()
    assert reentrant.builds == 1
    app._sync_right_panel()
    assert reentrant.updates == 1
    assert app._right_panel_container is not None
    assert app._right_panel_container.title == "Reentrant #1"
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert reentrant.builds == 1
    assert reentrant.updates == 1

    # A crashing build() flashes once and stops retrying on subsequent syncs until explicit user toggle.
    class _FailingProvider(RightPanelProvider):
        name = "failing"
        title = "Failing"
        modes = (MODE_GENERAL,)
        auto_open = True

        def __init__(self) -> None:
            self.attempts = 0

        def build(self, context: RightPanelContext) -> Widget:
            del context
            self.attempts += 1
            raise RuntimeError("broken widget")

    failing = _FailingProvider()
    _install_right_panels(app, (failing,))
    app._sync_right_panel(reset_override=True)
    assert failing.attempts == 1
    assert "broken widget" in app._flash_text()
    app.flash("")
    app._sync_right_panel()
    assert failing.attempts == 1
    assert app._flash_text() == ""
    # Explicit user toggle retries once.
    app._toggle_right_panel()
    assert failing.attempts == 2

    # Shutdown while mounted must not allow on_unmount's request_refresh() to rebuild the panel!
    _install_right_panels(app, (reentrant,))
    app._sync_right_panel(reset_override=True)
    builds_before_stop = reentrant.builds
    await app._stop_workbench()
    await asyncio.sleep(0)
    assert app._right_panel_visible is False
    assert reentrant.builds == builds_before_stop


async def test_right_panel_ctrl_x_shift_r_ctrl_d_hover_body_click_and_modal_escape(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])

    class _TextAreaProvider(RightPanelProvider):
        name = "editor-panel"
        title = "Editor"
        modes = (MODE_GENERAL,)
        auto_open = True

        def __init__(self) -> None:
            self.editor: TextArea | None = None
            self.ctx: RightPanelContext | None = None

        def build(self, context: RightPanelContext) -> Widget:
            self.ctx = context
            self.editor = TextArea()
            self.editor.set_text("abcd")
            self.editor.position = 1
            return self.editor

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    provider = _TextAreaProvider()
    _install_right_panels(app, (provider,))
    app.app.resize(130, 30)
    app.app.mount()
    app._sync_right_panel()
    app.app.render()

    container = app._right_panel_container
    assert container is not None
    assert container.selects_text is False
    assert container.focusable is False  # Body has a focusable TextArea -> no redundant Tab stop.

    # Ctrl+X Shift+R (delivered as TextEvent("R")) focuses right panel rather than toggling it closed.
    app.app.dispatch(KeyEvent(key="ctrl_x"))
    app.app.dispatch(TextEvent(text="R"))
    assert app._right_panel_visible is True
    assert app._right_panel_focused() is True
    assert provider.editor is not None
    assert app.app.focused_widget() is provider.editor

    # Ctrl+D inside the right panel's TextArea leaves the app: the quit key is global, so no widget sees it first.
    exits: list[bool] = []
    app.app.exit = lambda: exits.append(True)  # type: ignore[method-assign]
    assert app._can_quit() is True
    app.app.dispatch(KeyEvent(key="ctrl_d"))
    assert exits == [True]
    assert provider.editor.text == "abcd"

    # Typing '[' inside a focused TextArea inserts '[' without resizing the right panel.
    width_before_bracket = app._right_panel_width
    app.app.dispatch(TextEvent(text="["))
    assert "[" in provider.editor.text
    assert app._right_panel_width == width_before_bracket

    # Escape inside a focused right-panel TextArea leaves the right sidebar back to composer.
    assert app._right_panel_focused() is True
    app.app.dispatch(KeyEvent(key="escape"))
    assert app._right_panel_focused() is False
    assert app.app.focused_widget() is app.composer

    # Moving pointer onto close '×' sets pointer cursor; moving down into body clears it!
    assert container._close_hitbox is not None
    cy, cx0, _ = container._close_hitbox
    app.app.dispatch(MouseEvent(x=cx0, y=cy, action=MouseAction.MOVE, button=3))
    assert container._pointer_cursor_active is True
    app.app.dispatch(MouseEvent(x=cx0, y=cy + 2, action=MouseAction.MOVE, button=3))
    assert container._pointer_cursor_active is False

    # open_modal wraps both passive Text and focusable TextArea so Escape closes them cleanly, and double close_modal is safe.
    assert provider.ctx is not None
    provider.ctx.open_modal(TextArea())
    assert app.app.screens.top.name == "page"
    assert app._right_panel_focused() is False
    # Even when a TOAST_SCREEN is painted above the modal, Escape still closes the modal cleanly.
    app.notify("Toast above modal")
    assert app.app.screens.top.name == "toast"
    app.app.dispatch(KeyEvent(key="escape"))
    assert all(layer.name != "page" for layer in app.app.screens)

    # close_modal callback is scoped & idempotent (calling twice never closes an unrelated page, and works under a toast).
    from zettcode.tui import Screen

    unrelated = Screen(Text("Unrelated"), name="page", modal=True)
    app.app.push_screen(unrelated)
    provider.ctx.open_modal(Text("Second modal"))
    app.notify("Toast above second modal")
    assert app.app.screens.top.name == "toast"
    provider.ctx.close_modal()
    assert app.app.screens.top is unrelated
    provider.ctx.close_modal()
    assert app.app.screens.top is unrelated
    app.close_page()

    # Focusable non-text panel widget supports '[' (move divider left = widen) / ']' (move divider right = narrow).
    interactive = _RecordingProvider(name="interactive", title="Interactive", modes=(MODE_GENERAL,), auto_open=True)
    _install_right_panels(app, (interactive,))
    app._sync_right_panel(reset_override=True)
    app._focus_right_panel()
    before_w = app._right_panel_width
    app.app.dispatch(TextEvent(text="["))
    assert app._right_panel_width == before_w + 2
    app.app.dispatch(TextEvent(text="]"))
    assert app._right_panel_width == before_w

    # Focusing right panel shows distinct accent bar & tinted header fill vs unfocused (without noisy text badges).
    focused_canvas = app.app.render()
    assert app._right_panel_container is not None
    r_rect = app._right_panel_container.rect
    from zettcode.tui import NERD_ICONS

    focused_header = "".join(focused_canvas.cells[r_rect.y][r_rect.x + dx].character for dx in range(r_rect.width))
    focused_bg = focused_canvas.cells[r_rect.y][r_rect.x + 2].style.background
    focused_icon_fg = focused_canvas.cells[r_rect.y][r_rect.x + 1].style.foreground
    assert focused_header.startswith(f" {NERD_ICONS.panel}")
    assert "FOCUS" not in focused_header
    app._focus_composer()
    unfocused_canvas = app.app.render()
    r_rect = app._right_panel_container.rect
    unfocused_header = "".join(unfocused_canvas.cells[r_rect.y][r_rect.x + dx].character for dx in range(r_rect.width))
    unfocused_bg = unfocused_canvas.cells[r_rect.y][r_rect.x + 2].style.background
    unfocused_icon_fg = unfocused_canvas.cells[r_rect.y][r_rect.x + 1].style.foreground
    assert not unfocused_header.startswith(("▌", "\u258e"))
    assert focused_bg != unfocused_bg
    assert focused_icon_fg != unfocused_icon_fg

    # Tight dual-sidebar terminal: sequential adjustments of left then right never jump unexpectedly,
    # and wide-screen preferences are restored once the terminal widens enough.
    wb = app._ensure_workbench()
    wb.sidebar_width = 18
    wb.right_panel_width = 52
    app._right_panel_width = 52
    app._toggle_sidebar()
    app.app.resize(100, 30)
    assert app._resolved_sidebar_widths() == (18, 36)
    # Grow left to 30 -> enters transient split (30, 24); stored prefs remain (18, 52).
    app._workbench_resize_sidebar(30)
    assert app._resolved_sidebar_widths() == (30, 24)
    assert wb.sidebar_width == 18 and wb.right_panel_width == 52
    # Shrink right by 2 -> right becomes 22 while left stays steady at 30 (no jump back to 18!).
    app._workbench_adjust_right_panel(-2)
    assert app._resolved_sidebar_widths() == (30, 22)
    assert wb.sidebar_width == 18 and wb.right_panel_width == 52
    # Grow right by 4 -> right becomes 26 and left yields cleanly to 28.
    app._workbench_adjust_right_panel(4)
    assert app._resolved_sidebar_widths() == (28, 26)
    # 1-column terminal nudge while still tight preserves the user's split instead of resetting.
    app.app.resize(101, 30)
    assert app._resolved_sidebar_widths() == (28, 26)
    # Widening back to 160 restores stored wide-screen preferences.
    app.app.resize(160, 30)
    assert app._resolved_sidebar_widths() == (18, 52)
    app._toggle_sidebar()
    app.app.resize(130, 30)

    # Passive body click moves keyboard focus into RightSidebarContainer.
    passive = _RecordingProvider(name="passive", title="Passive", modes=(MODE_GENERAL,), auto_open=True)
    passive.build = lambda ctx: Text("Read-only details")  # type: ignore[method-assign]
    _install_right_panels(app, (passive,))
    app._sync_right_panel(reset_override=True)
    app.app.focus(app.composer)
    app.app.render()
    p_container = app._right_panel_container
    assert p_container is not None and p_container.focusable is True
    app.app.dispatch(MouseEvent(x=p_container.rect.x + 2, y=p_container.rect.y + 2, action=MouseAction.DOWN, button=0))
    assert app._right_panel_focused() is True

    # Right panel width persists to workspaces.json even when left sidebar was never opened.
    app._workbench_adjust_right_panel(4)
    app._flush_resize_save()  # A resize defers its write; shutdown/focus loss flushes it too.
    loaded = WorkbenchState(app.client.workspace, now=1.0)
    load_workbench_prefs(loaded, app._workspaces_file)
    assert loaded.right_panel_width == app._right_panel_width

    # set_on_new_bot updates an already-created sidebar dynamically, enabling '+' click and 'n' on BOTS section.
    class _BotsSection(SidebarSectionProvider):
        id = "bots"
        title = "BOTS"
        priority = 10

        def items(self) -> tuple[SidebarSectionItem, ...]:
            return ()

    app.agent.runtime.plugins = replace(app.agent.runtime.plugins, sidebar_sections=(_BotsSection(),))
    new_bot_clicks: list[bool] = []
    app._toggle_sidebar()
    app.set_on_new_bot(lambda: new_bot_clicks.append(True))
    assert app._sidebar is not None and app._sidebar._on_new_bot is not None
    app.app.render()
    bots_plus = next((y, x0) for y, (x0, _x1, sid) in app._sidebar._section_action_hitboxes.items() if sid == "bots")
    app.app.dispatch(MouseEvent(x=bots_plus[1], y=bots_plus[0], action=MouseAction.DOWN, button=0))
    assert len(new_bot_clicks) == 1
    app.app.focus(app._sidebar)
    app._sidebar._selected = ("section", None, "bots")
    app.app.dispatch(TextEvent(text="n"))
    assert len(new_bot_clicks) == 2

    await app._stop_workbench()


def test_bot_fork_deduplication_unified_live_flags_and_bot_a_key(tmp_path: Path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    wb = WorkbenchState(repo, now=10.0)

    primary_bot = TuiSessionState(
        "native:bot-main",
        repo,
        session_id="bot-main",
        mode=MODE_BOT,
        bot_id="b1",
        title="Primary Bot",
        status="idle",
        last_activity_at=10.0,
    )
    forked_bot = TuiSessionState(
        "native:bot-fork",
        repo,
        session_id="bot-fork",
        mode=MODE_BOT,
        bot_id="b1",
        title="Forked Bot",
        status="idle",
        last_activity_at=11.0,
    )
    wb.add_session(primary_bot)
    wb.add_session(forked_bot)
    wb.upsert_bot(BotEntry(bot_id="b1", name="Planner", workspace=repo, session_key=primary_bot.key, status="working"))

    # Primary bot session is in BOTS (not duplicated under WORKSPACES), while forked session stays visible!
    ws_keys = [s.key for s in wb.sessions_in(repo)]
    assert "native:bot-main" not in ws_keys
    assert "native:bot-fork" in ws_keys

    # Entry status="working" with idle linked session is reflected consistently in bot_live_flags and bots_summary.
    wb.upsert_bot(BotEntry(bot_id="b-unlinked", name="Idle Bot", workspace=repo, status="idle"))
    assert set(wb.bot_sessions().keys()) == {"b1"}
    assert wb.bot_live_flags("b1") == (False, True, False)
    assert wb.bot_live_flags("b-unlinked") == (False, False, False)
    assert wb.bots_summary() == (0, 1, 0)
    assert wb.global_summary() == (0, 1, 0)

    # Pressing 'a' on BOTS section or a Bot row does not collapse workspaces.
    collapsed_all: list[bool] = []
    sidebar = WorkspaceSidebar(
        wb,
        on_activate=lambda _k: None,
        on_new_session=lambda _ws: None,
        on_toggle_collapse=lambda _ws: None,
        on_toggle_show_all=lambda _ws: None,
        on_toggle_pin_workspace=lambda _ws: None,
        on_toggle_pin_session=lambda _k: None,
        on_close_session=lambda _k: None,
        on_add_workspace=lambda: None,
        on_leave=lambda: None,
        on_collapse_all=lambda: collapsed_all.append(True),
    )
    h = Harness(sidebar, width=32, height=14)
    h.focus(sidebar)
    sidebar._selected = ("section", None, "bots")
    h.press("a")
    assert collapsed_all == []
    sidebar._selected = ("bot", repo, "b1")
    h.press("a")
    assert collapsed_all == []

    # Pinned bots persist in workspaces.json, and remove_bot clears the pin record.
    wb.bots["b1"].pinned = True
    wb.pinned_bot_ids.add("b1")
    prefs = tmp_path / "workspaces.json"
    save_workbench_prefs(wb, prefs)
    loaded = WorkbenchState(repo, now=20.0)
    load_workbench_prefs(loaded, prefs)
    assert "b1" in loaded.pinned_bot_ids
    loaded.upsert_bot(BotEntry(bot_id="b1", name="Planner", workspace=repo))
    assert loaded.bots["b1"].pinned is True
    loaded.remove_bot("b1")
    assert "b1" not in loaded.pinned_bot_ids
    loaded.upsert_bot(BotEntry(bot_id="b1", name="Planner", workspace=repo, pinned=False))
    assert loaded.bots["b1"].pinned is False


def test_sidebar_delete_and_edit_shortcuts_and_focused_bot_session_footers(tmp_path: Path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    wb = WorkbenchState(repo, now=10.0)
    gen = TuiSessionState("native:gen-1", repo, session_id="gen-1", title="Fix bug", last_activity_at=10.0)
    wb.add_session(gen)
    wb.upsert_bot(BotEntry(bot_id="b1", name="Planner", workspace=repo, running_tasks=1, pending_tasks=2))

    events: list[tuple[str, str]] = []
    sidebar = WorkspaceSidebar(
        wb,
        on_activate=lambda _k: None,
        on_new_session=lambda _ws: None,
        on_toggle_collapse=lambda _ws: None,
        on_toggle_show_all=lambda _ws: None,
        on_toggle_pin_workspace=lambda _ws: None,
        on_toggle_pin_session=lambda _k: None,
        on_close_session=lambda _k: None,
        on_delete_session=lambda key: events.append(("delete_session", key)),
        on_add_workspace=lambda: None,
        on_leave=lambda: None,
        on_new_bot=lambda: events.append(("new_bot", "")),
        on_edit_bot=lambda bid: events.append(("edit_bot", bid)),
        on_delete_bot=lambda bid: events.append(("delete_bot", bid)),
    )

    h = Harness(sidebar, width=28, height=16)
    h.focus(sidebar)

    # Select Bot row: Row 1 keeps primary actions fixed and Row 2 rotates through Bot shortcuts (edit, pin, del, split...).
    sidebar._selected = ("bot", repo, "b1")
    bot_frame = h.text()
    assert "Enter" in bot_frame and "n new" in bot_frame and "e edit" in bot_frame
    bot_pinned, bot_flow = sidebar._focused_footer_pairs(sidebar.build_rows()[1])
    assert ("n", "new") in bot_pinned
    assert ("e", "edit") in bot_flow and ("p", "pin") in bot_flow and ("d", "del") in bot_flow
    assert any(label == "split" for _, label in bot_flow)

    h.press("e")
    h.press("d")
    h.press("delete")
    assert events == [("edit_bot", "b1"), ("delete_bot", "b1"), ("delete_bot", "b1")]

    # Select Session row: Row 2 rotates through session actions (`c fold`, `i rename`, `d del`, split), and `d`/`Backspace` delete.
    events.clear()
    h_wide = Harness(sidebar, width=36, height=16)
    h_wide.focus(sidebar)
    sidebar._selected = ("session", repo, "native:gen-1")
    sess_frame = h_wide.text()
    assert "Enter" in sess_frame and "n new" in sess_frame and "c fold" in sess_frame
    session_row = next(row for row in sidebar.build_rows() if row.kind == "session")
    _, sess_flow = sidebar._focused_footer_pairs(session_row)
    assert ("c", "fold") in sess_flow and ("i", "rename") in sess_flow and ("d", "del") in sess_flow
    h_wide.press("d")
    h_wide.press("backspace")
    assert events == [("delete_session", "native:gen-1"), ("delete_session", "native:gen-1")]


async def test_workbench_delete_session_dialog_deletes_secondary_and_primary_sessions(tmp_path: Path):
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 28)
    app.app.mount()
    wb = app._ensure_workbench()
    ws = app.client.workspace.expanduser().resolve()

    deleted_calls: list[tuple[str, Path | None]] = []

    async def fake_delete(session_id: str, *, workspace: Path | None = None) -> None:
        deleted_calls.append((session_id, workspace))

    app.client.sessions.delete = fake_delete  # type: ignore[method-assign]

    # Add a secondary native session to the workbench and delete it via the confirmation dialog.
    sec_sid = "sec-del-1"
    sec_key = native_session_key(sec_sid)
    sec = TuiSessionState(
        sec_key,
        ws,
        session_id=sec_sid,
        title="Old task",
        status="idle",
        last_activity_at=10.0,
    )
    wb.add_session(sec)

    app._workbench_delete_session(sec_key)
    assert app.app.screens.top.name == "page"
    # Default button on destructive dialog is Cancel; move left to Delete before confirming.
    app.app.dispatch(KeyEvent(key="left"))
    app.app.dispatch(KeyEvent(key="enter"))
    await _wait_until(lambda: sec_key not in wb.sessions)
    assert sec_key not in wb.sessions
    assert deleted_calls == [(sec_sid, ws)]

    # Trigger delete dialog for primary session: switches to a fresh session and deletes the old session id.
    deleted_calls.clear()
    primary_key = app._primary_session_key
    assert primary_key is not None
    old_primary_sid = app.client.session.id

    app._workbench_delete_session(primary_key)
    assert app.app.screens.top.name == "page"
    app.app.dispatch(KeyEvent(key="left"))
    app.app.dispatch(KeyEvent(key="enter"))
    await _wait_until(lambda: primary_key not in wb.sessions)
    assert app.client.session.id != old_primary_sid
    assert deleted_calls == [(old_primary_sid, None)]

    # Secondary delete failure (e.g. SessionLockedError) resets session cleanly to unloaded with driver=None.
    from zettcode.sdk.errors import SessionLockedError

    async def fail_locked(_sid: str, *, workspace: Path | None = None) -> None:
        del workspace
        raise SessionLockedError("open elsewhere")

    app.client.sessions.delete = fail_locked  # type: ignore[method-assign]
    sec2 = TuiSessionState(
        native_session_key("sec-locked-2"),
        ws,
        session_id="sec-locked-2",
        title="Busy task",
        status="working",
        last_activity_at=12.0,
    )
    wb.add_session(sec2)
    await app._finish_delete_session(sec2.key)
    assert sec2.key in wb.sessions
    assert sec2.driver is None
    assert sec2.status == "unloaded"

    # Locked session is refused upfront before opening a delete confirmation dialog.
    sec2.locked = True
    app._workbench_delete_session(sec2.key)
    assert app.app.screens.top.name != "page"

    # Primary session with a running side question is refused upfront before opening a delete dialog.
    side_fut: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(10))
    app._side_task = side_fut
    try:
        app._workbench_delete_session(app._primary_session_key or "")
        assert app.app.screens.top.name != "page"
    finally:
        side_fut.cancel()
        try:
            await side_fut
        except asyncio.CancelledError:
            pass
        app._side_task = None

    await app._stop_workbench()


async def test_cold_boot_with_bots_still_discovers_workspace_sessions_when_loop_starts(tmp_path: Path, monkeypatch):
    """If sync_bot_entries builds WorkbenchState before an asyncio loop runs, opening the sidebar still scans disk."""
    from zettcode.app.agent.workbench import DiscoveredSession

    ws = (tmp_path / "other-project").resolve()
    ws.mkdir()
    discovered_calls: list[bool] = []

    def fake_discover(*, store: Path | None = None) -> list[DiscoveredSession]:
        del store
        discovered_calls.append(True)
        return [
            DiscoveredSession(
                key="native:saved-99",
                workspace=ws,
                runtime_kind="native",
                session_id="saved-99",
                harness_id=None,
                model=None,
                effort=None,
                title="Saved conversation",
                updated_at=50.0,
            )
        ]

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", fake_discover)
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(130, 30)
    app.app.mount()

    # Simulate __init__ calling sync_bot_entries BEFORE any running event loop exists.
    real_get_loop = asyncio.get_running_loop
    monkeypatch.setattr(asyncio, "get_running_loop", lambda: (_ for _ in ()).throw(RuntimeError("no loop")))
    app.sync_bot_entries([("b1", "Planner", ws, "orchestrator", None, 0, 0, False)])
    assert app._workbench is not None
    assert app._workbench.discovered is False
    assert discovered_calls == []

    # Once the event loop is running and the sidebar opens (or start_background runs), disk sessions are discovered!
    monkeypatch.setattr(asyncio, "get_running_loop", real_get_loop)
    app._toggle_sidebar()
    assert app._workbench_discovery_task is not None
    await asyncio.wait_for(app._workbench_discovery_task, 5)
    assert app._workbench.discovered is True
    assert "native:saved-99" in app._workbench.sessions
    await app._stop_workbench()


async def test_round6_bot_ownership_hidden_primary_reset_and_active_delete_races(tmp_path: Path):
    """Verify P1 #1/#2/#8/#9 and P2 #14: ownership verification, error propagation, await races, hidden-primary reset."""
    from zettcode.bots.editor import BotEditorPage
    from zettcode.sdk.errors import SessionLockedError

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(130, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    ws = app.client.workspace.expanduser().resolve()

    # 1. P1 #1: leave_deleted_bot_session MUST NOT delete an unrelated general session even if passed its session_id.
    deleted_ids: list[str] = []

    async def spy_delete(session_id: str, *, workspace: Path | None = None) -> None:
        del workspace
        deleted_ids.append(session_id)

    app.client.sessions.delete = spy_delete  # type: ignore[method-assign]
    gen_sid = "general-innocent-1"
    gen = TuiSessionState(
        native_session_key(gen_sid),
        ws,
        session_id=gen_sid,
        title="Innocent General",
        mode="general",
        bot_id=None,
        status="idle",
        last_activity_at=10.0,
    )
    wb.add_session(gen)
    wb.upsert_bot(BotEntry(bot_id="b-spoof", name="Spoof", workspace=ws, session_key=gen.key))
    # Ownership check in session_for_bot refuses the general session!
    assert wb.session_for_bot("b-spoof") is None
    err = await app.leave_deleted_bot_session("b-spoof", session_id=gen_sid, workspace=ws)
    assert err is None
    assert gen.key in wb.sessions
    assert deleted_ids == []

    # 2. P1 #8: Deleting an active secondary switches away BEFORE awaiting delete, and user switching to a 3rd session
    # during the await is NOT yanked back to primary when delete finishes.
    gate = asyncio.Event()
    started_del = asyncio.Event()

    async def gated_delete(session_id: str, *, workspace: Path | None = None) -> None:
        del session_id, workspace
        started_del.set()
        await gate.wait()

    app.client.sessions.delete = gated_delete  # type: ignore[method-assign]
    sec_a = TuiSessionState(native_session_key("sec-a"), ws, session_id="sec-a", title="Sec A", status="idle")
    sec_c = TuiSessionState(native_session_key("sec-c"), ws, session_id="sec-c", title="Sec C", status="idle")
    wb.add_session(sec_a)
    wb.add_session(sec_c)
    app._switch_active_view(sec_a)
    assert wb.active_session_key == sec_a.key

    del_task = asyncio.create_task(app._finish_delete_session(sec_a.key))
    await started_del.wait()
    # Already switched away from sec_a before delete finished!
    assert wb.active_session_key != sec_a.key
    # User switches to sec_c while sec_a is still deleting on disk.
    app._switch_active_view(sec_c)
    assert wb.active_session_key == sec_c.key
    gate.set()
    await del_task
    assert sec_a.key not in wb.sessions
    assert wb.active_session_key == sec_c.key

    # 3. P1 #9: Resetting a hidden primary while viewing sec_c MUST NOT clobber sec_c's title/usage, and must discard
    # old primary's pinned/draft state.
    app._session_title = "Sec C Custom Title"
    sec_c.title = "Sec C Custom Title"
    primary_before = app._primary_session_state()
    assert primary_before is not None
    primary_before.pinned = True
    primary_before.draft = "stale draft"
    await app._reset_primary_to_new_session(switch_to_primary=False, start_new_session=True, discard_old_state=True)
    assert wb.active_session_key == sec_c.key
    assert app._session_title == "Sec C Custom Title"
    primary_after = app._primary_session_state()
    assert primary_after is not None
    assert primary_after.pinned is False
    assert primary_after.draft == ""

    # 4. P1 #2: leave_deleted_bot_session surfaces SessionLockedError instead of silently swallowing it.
    app.client.session.set_mode("bot", bot_id="b-locked")

    async def fail_locked(
        _sid: str,
        *,
        workspace: Path | None = None,
        expected_bot_id: str | None = None,
    ) -> None:
        del workspace, expected_bot_id
        raise SessionLockedError("locked elsewhere")

    app.client.sessions.delete = fail_locked  # type: ignore[method-assign]
    err_locked = await app.leave_deleted_bot_session("b-locked", workspace=ws)
    assert err_locked is not None
    assert "locked" in err_locked.lower()

    # 4b. P2 #10: Stale discovery snapshot cannot resurrect a deleted session key (tombstone check).
    from zettcode.app.agent.workbench import DiscoveredSession

    assert sec_a.key in app._deleted_session_keys
    app._merge_discovered_sessions(
        [
            DiscoveredSession(
                key=sec_a.key,
                workspace=ws,
                runtime_kind="native",
                session_id="sec-a",
                harness_id=None,
                model=None,
                effort=None,
                title="Zombie Sec A",
                updated_at=99.0,
            )
        ]
    )
    assert sec_a.key not in wb.sessions

    # 5. P2 #14: Narrow BotEditorPage still gives custom role row 6 a non-zero editable rect.
    editor = BotEditorPage(default_workspace=ws, on_submit=lambda _d: None, on_cancel=lambda: None)
    editor._role_idx = len(editor._roles) - 1  # Custom
    h_narrow = Harness(editor, width=32, height=16)
    h_narrow.render()
    assert 6 in editor._row_rects
    assert editor._row_rects[6].width >= 4

    # 6. `x` detach on a saved secondary session releases its slot/lock while keeping it visible & unloaded in sidebar.
    sec_d = TuiSessionState(
        native_session_key("sec-detach-1"), ws, session_id="sec-detach-1", title="Detach Me", status="idle"
    )
    wb.add_session(sec_d)
    app._switch_active_view(sec_d)
    app._workbench_close_session(sec_d.key)
    await _wait_until(lambda: sec_d.status == "unloaded")
    assert sec_d.key in wb.sessions
    assert sec_d.key not in wb.hidden_keys
    assert sec_d.status == "unloaded"
    assert sec_d.driver is None
    assert wb.active_session_key == app._primary_session_key

    await app._stop_workbench()


async def test_partial_bot_delete_keeps_the_sidebar_row_until_retry(tmp_path: Path, monkeypatch):
    from zettcode.bots.tui_plugin import BotsTuiPlugin, _sync_host_bots
    from zettcode.sdk.bot_runner import BotCoordinator
    from zettcode.sdk.bot_tasks import BotTaskStore
    from zettcode.sdk.bots import BotRegistry
    from zettcode.sdk.errors import ConfigurationError
    from zettcode.sdk.worktrees import WorktreeManager

    workspace = tmp_path / "repo"
    workspace.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    coordinator = BotCoordinator(
        registry=registry,
        tasks=BotTaskStore(tmp_path / "bot-tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
        list_workers=lambda: [],
    )
    bot = coordinator.create_bot("RetryBot", workspace, bot_id="retry-bot")
    plugin = BotsTuiPlugin(coordinator_provider=lambda: coordinator)
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])

    async def fail_after_marking_deleting(bot_id: str, *, cleanup_worktrees: bool = False) -> None:
        registry.mark_deleting(bot_id)
        raise ConfigurationError("worker is still stopping")

    try:
        await _sync_host_bots(app, coordinator)
        workbench = app._ensure_workbench()
        assert workbench.bots[bot.bot_id].name == "RetryBot"

        with monkeypatch.context() as patch:
            patch.setattr(coordinator, "delete_bot", fail_after_marking_deleting)
            await plugin._run_delete_bot(app, bot.bot_id)
        assert workbench.bots[bot.bot_id].name == "RetryBot (deleting)"
        assert "worker is still stopping" in app._flash_text()

        await plugin._run_delete_bot(app, bot.bot_id)
        assert bot.bot_id not in workbench.bots
        assert "Deleted Bot 'RetryBot'" in app._flash_text()
    finally:
        await app._stop_workbench()
        await coordinator.aclose()


async def test_round8_tui_submit_blocks_mode_restricted_commands_and_filters_daemon_worktrees(
    tmp_path: Path, monkeypatch
):
    """Round 8 regressions:
    1. `app.submit("/tasks" / "/dispatch" / "/cancel")` in a general session is blocked (never sent to model).
    2. `discover_disk_sessions` excludes daemon sessions (`is_daemon=True`, Bot task ledger daemons) and managed Bot worktrees.
    3. Cold-start `open_bot_session` on an unloaded linked session re-applies `mode="bot"`/`bot_id` after load.
    """
    from zett_agent.messages import UserMessage

    from zettcode.app.agent.workbench import (
        BotEntry,
        TuiSessionState,
        discover_disk_sessions,
        native_session_key,
    )
    from zettcode.engine.storage.store import SessionPersistenceMixin
    from zettcode.plugin_api.commands import Command, CommandResult
    from zettcode.sdk.bot_runner import BotCoordinator
    from zettcode.sdk.bot_tasks import BotTaskStore
    from zettcode.sdk.bots import BotRegistry
    from zettcode.sdk.worktrees import WorktreeManager

    isolated_prefs = tmp_path / "workspaces.json"
    monkeypatch.setattr("zettcode.app.agent.workbench.DEFAULT_WORKSPACES_FILE", isolated_prefs)

    reg = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "bot-tasks")
    coord = BotCoordinator(
        registry=reg,
        tasks=tasks,
        worktrees=WorktreeManager(tmp_path / "worktrees"),
    )
    app = build_app()
    app._workspaces_file = isolated_prefs
    monkeypatch.setattr(app, "_warm_workspace_worker", lambda _workspace: None)
    # Register Bot-scoped commands directly on the shell to test real `app.submit` mode blocking.
    app._commands = (
        *app._commands,
        *(
            Command(
                name=cmd_name,
                description="bot only",
                handler=lambda _ctx: CommandResult(notification="ran"),
                type="plugin",
                modes=(MODE_BOT,),
            )
            for cmd_name in ("/tasks", "/dispatch", "/cancel")
        ),
    )

    flashed: list[tuple[str, str]] = []
    orig_flash = app.flash

    def spy_flash(msg: str, *, level: str = "info") -> None:
        flashed.append((msg, level))
        orig_flash(msg, level=level)

    app.flash = spy_flash  # type: ignore[method-assign]
    sent_prompts: list[str] = []
    app._run_prompt = lambda text, *_a, **_kw: sent_prompts.append(text)  # type: ignore[method-assign]

    # 1. General session: /tasks, /dispatch, /cancel MUST be blocked and NEVER sent to the model.
    assert app._active_session_mode() == MODE_GENERAL
    for restricted in ("/tasks", "/dispatch Fix bug :: details", "/cancel t-1"):
        flashed.clear()
        assert app.submit(restricted) is False
        assert flashed and flashed[-1][1] == "error" and "only available in bot sessions" in flashed[-1][0]
    assert sent_prompts == []

    # 2. Daemon sessions (`is_daemon=True` or referenced in Bot task ledger) and managed Bot worktrees are filtered out.
    store_root = tmp_path / "disc-store"
    reg_root = tmp_path / "reg-root"
    reg_root.mkdir()
    disc_ws = (tmp_path / "disc-ws").resolve()
    disc_ws.mkdir()
    worktrees_root = tmp_path / "disc-worktrees"
    wt_dir = worktrees_root / "alpha" / "t1"
    wt_dir.mkdir(parents=True)

    main_store = SessionPersistenceMixin(workspace=disc_ws, root=store_root)
    await main_store.append("interactive-1", "r1", UserMessage(content="hi"))
    main_store.set_model("interactive-1", "gpt-5")
    fork_id = main_store.fork("interactive-1")
    # Round 11 #3 & Round 12 #5: An untitled, model-less `/fork` MUST remain visible (`is_fork=True`) even if its
    # `session.json` metadata is deleted and repaired purely from `data.jsonl` header!
    await main_store.append("interactive-nomodel", "r1", UserMessage(content="draft msg"))
    bare_fork_id = main_store.fork("interactive-nomodel")
    repaired_fork_id = main_store.fork("interactive-nomodel")
    (main_store.session_dir(repaired_fork_id) / "session.json").unlink(missing_ok=True)
    # Trigger header-only metadata repair and confirm `is_fork=True` survives!
    repaired_meta = main_store._metadata(repaired_fork_id)
    assert repaired_meta is not None and repaired_meta.is_fork is True
    await main_store.append(
        "subagent-explore-1",
        "r1",
        UserMessage(content="explore"),
        parent_session_id="interactive-1",
        agent_name="explore",
    )
    # Legacy subagent written before `agent_name` was stamped: has `parent_session_id` but no title/model/effort.
    await main_store.append(
        "legacy-subagent-1",
        "r1",
        UserMessage(content="legacy explore"),
        parent_session_id="interactive-1",
    )
    await main_store.append("daemon-flagged", "r1", UserMessage(content="work"))
    main_store.mark_daemon("daemon-flagged")
    await main_store.append("daemon-ledger", "r1", UserMessage(content="task"))
    ledger_tasks = BotTaskStore(tmp_path / "disc-bot-tasks")
    ledger_tasks.create_task(
        "alpha", "T", "P", task_id="t1", worktree_path=wt_dir, branch="b1", daemon_session_id="daemon-ledger"
    )

    wt_store = SessionPersistenceMixin(workspace=wt_dir, root=store_root)
    await wt_store.append("wt-daemon-1", "r1", UserMessage(content="wt"))

    discovered = discover_disk_sessions(
        store=store_root, registry_root=reg_root, bot_tasks_dir=ledger_tasks.tasks_dir, worktrees_root=worktrees_root
    )
    discovered_ids = {item.session_id for item in discovered}
    discovered_ws = {item.workspace for item in discovered}
    assert "interactive-1" in discovered_ids
    assert fork_id in discovered_ids
    assert bare_fork_id in discovered_ids
    assert repaired_fork_id in discovered_ids
    assert "subagent-explore-1" not in discovered_ids
    assert "legacy-subagent-1" not in discovered_ids
    assert "daemon-flagged" not in discovered_ids
    assert "daemon-ledger" not in discovered_ids
    assert "wt-daemon-1" not in discovered_ids
    assert wt_dir.resolve() not in discovered_ws

    # Cold-start `open_bot_session` on an unloaded linked session whose disk metadata is general keeps mode="bot".
    wb = app._ensure_workbench()
    ws2 = (tmp_path / "ws2").resolve()
    ws2.mkdir()
    ws2_store = SessionPersistenceMixin(workspace=ws2, root=app._workbench_store())
    await ws2_store.append("cold-bot-sess", "r1", UserMessage(content="previous"))
    cold_bot = coord.create_bot("ColdBot", ws2, bot_id="cold-bot")
    cold_sess = TuiSessionState(
        native_session_key("cold-bot-sess"),
        ws2,
        session_id="cold-bot-sess",
        mode=MODE_BOT,
        bot_id=cold_bot.bot_id,
        title="ColdBot",
        status="unloaded",
    )
    wb.add_session(cold_sess)
    wb.upsert_bot(BotEntry(bot_id=cold_bot.bot_id, name="ColdBot", workspace=ws2, session_key=cold_sess.key))

    async def fake_sync_lock(_sess: TuiSessionState) -> None:
        return None

    app._sync_secondary_lock = fake_sync_lock  # type: ignore[method-assign]
    await app.open_bot_session(cold_bot.bot_id, workspace=ws2, name="ColdBot", session_id="cold-bot-sess")
    assert cold_sess.mode == MODE_BOT
    assert cold_sess.bot_id == cold_bot.bot_id
    assert getattr(cold_sess.driver, "mode", None) == MODE_BOT
    assert getattr(cold_sess.driver, "bot_id", None) == cold_bot.bot_id

    # 5. Round 9 #2: Secondary external session uses ExternalInputSurface and blocks Bot/host commands.
    ext_sess = TuiSessionState(
        "ext:codex:ext-1",
        ws2,
        session_id="ext-1",
        runtime_kind="external",
        harness_id="codex",
        model="gpt-5",
        mode=MODE_GENERAL,
        title="Codex ext",
        status="idle",
    )
    wb.add_session(ext_sess)
    wb.active_session_key = ext_sess.key
    assert "/tasks" not in {c.name for c in app._input_surface().help_commands()}
    for restricted in ("/tasks", "/dispatch Fix :: details", "/cancel t-1"):
        flashed.clear()
        assert app.submit(restricted) is False
        assert flashed and flashed[-1][1] == "error" and "not available with Codex" in flashed[-1][0]

    # 6. Round 9 #3: `open_bot_session` primary-workspace resume landing on a secondary session updates its driver mode.
    app.client.workspace = disc_ws
    primary_ws = disc_ws
    sec_on_primary = TuiSessionState(
        native_session_key("resumed-sec"),
        primary_ws,
        session_id="resumed-sec",
        mode=MODE_GENERAL,
        bot_id=None,
        title="Resumed",
        status="idle",
    )
    sec_on_primary.driver = app._build_native_driver(sec_on_primary)
    assert getattr(sec_on_primary.driver, "mode", None) == MODE_GENERAL
    wb.add_session(sec_on_primary)
    bot_primary = coord.create_bot("PrimBot", primary_ws, bot_id="prim-bot")
    wb.upsert_bot(BotEntry(bot_id=bot_primary.bot_id, name="PrimBot", workspace=primary_ws))

    async def fake_resume(sid: str, **_kw: object) -> None:
        assert sid == "resumed-sec"
        wb.active_session_key = sec_on_primary.key

    app.resume_session = fake_resume  # type: ignore[method-assign]
    await app.open_bot_session(bot_primary.bot_id, workspace=primary_ws, name="PrimBot", session_id="resumed-sec")
    assert sec_on_primary.mode == MODE_BOT
    assert sec_on_primary.bot_id == bot_primary.bot_id
    assert getattr(sec_on_primary.driver, "mode", None) == MODE_BOT
    assert getattr(sec_on_primary.driver, "bot_id", None) == bot_primary.bot_id

    # 7. Round 9 #5 & Round 10 #3: Transient load error keeps session retryable AND a second open actually retries!
    import pytest

    from zettcode.sdk.errors import ConfigurationError

    ws3 = (tmp_path / "ws3").resolve()
    ws3.mkdir()
    ws3_store = SessionPersistenceMixin(workspace=ws3, root=app._workbench_store())
    await ws3_store.append("trans-sess", "r1", UserMessage(content="recoverable"))
    transient_bot = coord.create_bot("TransientBot", ws3, bot_id="trans-bot")
    wb.upsert_bot(BotEntry(bot_id=transient_bot.bot_id, name="TransientBot", workspace=ws3))
    trans_key = native_session_key("trans-sess")

    load_attempts = 0
    orig_load_unloaded = app._load_unloaded_session

    async def flaky_load_unloaded(sess: TuiSessionState) -> None:
        nonlocal load_attempts
        load_attempts += 1
        if load_attempts == 1:
            sess.status = "error"
            sess.load_not_found = False
            return
        await orig_load_unloaded(sess)

    app._load_unloaded_session = flaky_load_unloaded  # type: ignore[method-assign]
    try:
        with pytest.raises(ConfigurationError, match="please retry"):
            await app.open_bot_session(
                transient_bot.bot_id, workspace=ws3, name="TransientBot", session_id="trans-sess"
            )
        assert trans_key in wb.sessions
        assert wb.sessions[trans_key].status == "error"
        assert load_attempts == 1

        # Second open resets `status="error"` back to `"unloaded"` and retries loading successfully!
        opened_id = await app.open_bot_session(
            transient_bot.bot_id, workspace=ws3, name="TransientBot", session_id="trans-sess"
        )
        assert opened_id == "trans-sess"
        assert load_attempts == 2
        assert wb.sessions[trans_key].status == "idle"
        assert wb.sessions[trans_key].mode == MODE_BOT
        assert wb.sessions[trans_key].bot_id == transient_bot.bot_id
    finally:
        app._load_unloaded_session = orig_load_unloaded  # type: ignore[method-assign]

    # 8. Round 11 #4: `open_bot_session` on a linked secondary session with `load_not_found=True` clears stale link
    #    and falls through to create a fresh Bot draft rather than returning the missing session id.
    missing_bot = coord.create_bot("MissingBot", ws3, bot_id="missing-bot")
    missing_sess = TuiSessionState(
        native_session_key("gone-sess"),
        ws3,
        session_id="gone-sess",
        mode=MODE_BOT,
        bot_id=missing_bot.bot_id,
        title="MissingBot",
        status="error",
        load_not_found=True,
    )
    wb.add_session(missing_sess)
    wb.upsert_bot(BotEntry(bot_id=missing_bot.bot_id, name="MissingBot", workspace=ws3, session_key=missing_sess.key))

    recovered_key = await app.open_bot_session(
        missing_bot.bot_id, workspace=ws3, name="MissingBot", session_id="gone-sess"
    )
    assert recovered_key.startswith("draft:bot:missing-bot:")
    assert missing_sess.key not in wb.sessions
    assert wb.bots[missing_bot.bot_id].session_key == recovered_key

    await app._stop_workbench()
    await coord.aclose()


def test_left_sidebar_vscode_split_panes_drag_scroll_and_persistence(tmp_path: Path):
    from zettcode.app.agent.workbench import load_workbench_prefs, save_workbench_prefs

    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    wb = WorkbenchState(repo, now=100.0)
    for idx in range(6):
        wb.upsert_bot(BotEntry(bot_id=f"b{idx}", name=f"Bot {idx}", workspace=repo))
    for idx in range(6):
        wb.add_session(
            TuiSessionState(
                f"native:s{idx}",
                repo,
                session_id=f"s{idx}",
                title=f"Session {idx}",
                last_activity_at=100.0 - idx,
            )
        )
    wb.workspaces[repo].show_all_history = True

    saved_calls: list[int] = []
    sidebar = WorkspaceSidebar(
        wb,
        on_activate=lambda _k: None,
        on_new_session=lambda _ws: None,
        on_toggle_collapse=lambda _ws: None,
        on_toggle_show_all=lambda _ws: None,
        on_toggle_pin_workspace=lambda _ws: None,
        on_toggle_pin_session=lambda _k: None,
        on_close_session=lambda _k: None,
        on_add_workspace=lambda: None,
        on_leave=lambda: None,
        on_new_bot=lambda: None,
        on_section_split_end=lambda: saved_calls.append(1),
    )
    h = Harness(sidebar, width=30, height=20)
    h.focus(sidebar)
    snap = h.render()

    assert sidebar._splitter_y is not None
    initial_splitter = sidebar._splitter_y
    assert "─" * 10 in snap.lines[initial_splitter]
    # Both panes have independent scrollbars when their contents overflow their split height.
    assert sidebar._bots_scrollbar_visible is True
    assert sidebar._scrollbar_visible is True

    # Scrolling inside the BOTS pane moves only _bots_scroll_top, leaving WORKSPACES untouched.
    h.dispatch(MouseEvent(x=4, y=initial_splitter - 1, action=MouseAction.SCROLL_DOWN, button=0))
    assert sidebar._bots_scroll_top > 0
    assert sidebar._scroll_top == 0

    # Hovering and dragging the horizontal splitter sets ns-resize, moves the split, and persists on release.
    h.dispatch(MouseEvent(x=4, y=initial_splitter, action=MouseAction.MOVE, button=3))
    assert sidebar._cursor_shape == "ns-resize"
    h.dispatch(MouseEvent(x=4, y=initial_splitter, action=MouseAction.DOWN, button=0))
    h.dispatch(MouseEvent(x=4, y=initial_splitter + 3, action=MouseAction.MOVE, button=0))
    h.dispatch(MouseEvent(x=4, y=initial_splitter + 3, action=MouseAction.UP, button=0))
    h.render()
    assert sidebar._splitter_y == initial_splitter + 3
    assert wb.bots_section_ratio is not None
    assert len(saved_calls) == 1

    # Persisted split position reloads identically in a fresh WorkbenchState.
    prefs_file = tmp_path / "workspaces.json"
    save_workbench_prefs(wb, prefs_file)
    reloaded = WorkbenchState(repo, now=100.0)
    load_workbench_prefs(reloaded, prefs_file)
    assert reloaded.bots_section_ratio == wb.bots_section_ratio

    # Collapsing WORKSPACES pins its header to the bottom of the list area (VS Code accordion behavior).
    wb.workspaces_section_collapsed = True
    collapsed_snap = h.render()
    list_y, list_height = sidebar._list_bounds()
    assert "WORKSPACES" in collapsed_snap.lines[list_y + list_height - 1]
    assert sidebar._splitter_y is None


def test_sidebar_splitter_drags_freely_to_single_bot_row_without_revision_churn(tmp_path: Path):
    """Splitter allows dragging BOTS down to 1 body row (zero wasted empty space) without rebuilding row model."""
    ws = tmp_path / "repo"
    ws.mkdir()
    wb = WorkbenchState(ws)
    wb.upsert_bot(BotEntry(bot_id="b1", name="zettcode-manager", workspace=ws, role="orchestrator"))
    for i in range(6):
        wb.add_session(TuiSessionState(key=f"s-{i}", workspace=ws, session_id=f"s-{i}", title=f"Sess {i}"))

    sidebar = WorkspaceSidebar(
        wb,
        on_activate=lambda _k: None,
        on_new_session=lambda _ws: None,
        on_toggle_collapse=lambda _ws: None,
        on_toggle_show_all=lambda _ws: None,
        on_toggle_pin_workspace=lambda _ws: None,
        on_toggle_pin_session=lambda _k: None,
        on_close_session=lambda _k: None,
        on_add_workspace=lambda: None,
        on_leave=lambda: None,
    )
    h = Harness(sidebar, width=32, height=50)
    h.render()
    assert sidebar._splitter_y is not None
    list_y, list_height = sidebar._list_bounds()
    bots_body_y = list_y + 1
    rev_before = wb.revision

    # Drag splitter right up below the single bot (bots_body_h == 1 -> splitter_y == bots_body_y + 1).
    start_y = sidebar._splitter_y
    h.dispatch(MouseEvent(x=5, y=start_y, action=MouseAction.DOWN, button=0))
    h.dispatch(MouseEvent(x=5, y=bots_body_y + 1, action=MouseAction.MOVE, button=0))
    h.dispatch(MouseEvent(x=5, y=bots_body_y + 1, action=MouseAction.UP, button=0))
    h.render()

    assert sidebar._splitter_y == bots_body_y + 1
    assert wb.revision == rev_before, "dragging the splitter must not churn workbench row revision"

    # Even on very tall terminals (160 rows), dragging BOTS to 1 row stays at 1 row without snapping back.
    tall_h = Harness(sidebar, width=32, height=160)
    tall_h.render()
    assert sidebar._splitter_y is not None
    tall_list_y, _ = sidebar._list_bounds()
    tall_bots_body_y = tall_list_y + 1
    tall_h.dispatch(MouseEvent(x=5, y=sidebar._splitter_y, action=MouseAction.DOWN, button=0))
    tall_h.dispatch(MouseEvent(x=5, y=tall_bots_body_y + 1, action=MouseAction.MOVE, button=0))
    tall_h.dispatch(MouseEvent(x=5, y=tall_bots_body_y + 1, action=MouseAction.UP, button=0))
    tall_h.render()
    assert sidebar._splitter_y == tall_bots_body_y + 1


def test_read_entry_native_image_placement_survives_presenter_to_canvas(tmp_path: Path, monkeypatch):
    """ReadEntry picture rows preserve image_placement metadata through block_for -> TranscriptSource -> Canvas.images."""
    import struct
    import zlib

    import pytest

    from zettcode.app.agent.conversation.transcript import Transcript
    from zettcode.app.ui.widgets.transcript import TranscriptView
    from zettcode.tui import DARK, Canvas, Rect
    from zettcode.tui.render import image_rendering_available

    if not image_rendering_available():
        pytest.skip("Rust _tui_core not built")

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", 8, 4, 8, 6, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes([200, 50, 80, 255] * 8) for _ in range(4))
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    img_file = tmp_path / "shot.png"
    img_file.write_bytes(png)

    monkeypatch.setenv("ZETTCODE_IMAGE_PROTOCOL", "kitty")
    transcript = Transcript(workspace=tmp_path)
    transcript.start_tool("r1", "read_file", {"file_path": "shot.png"})
    transcript.complete_tool("r1", "Image loaded", wait=False)

    view = TranscriptView(transcript, theme=DARK)
    view.layout(Rect(0, 0, 80, 24))
    canvas = Canvas(80, 24)
    view.render(canvas)
    assert len(canvas.images) == 1
    assert canvas.images[0].cols == 8 and canvas.images[0].rows == 2

    # Expanding a tall portrait photo (>24 rows) must NEVER slice it with the tool viewport scrollbar,
    # keeping native pixel graphics active in full proportional view.
    ihdr_tall = struct.pack(">IIBBBBB", 120, 180, 8, 6, 0, 0, 0)
    raw_tall = b"".join(b"\x00" + bytes([80, 160, 220, 255] * 120) for _ in range(180))
    tall_png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr_tall)
        + chunk(b"IDAT", zlib.compress(raw_tall, 1))
        + chunk(b"IEND", b"")
    )
    tall_file = tmp_path / "portrait.png"
    tall_file.write_bytes(tall_png)
    transcript2 = Transcript(workspace=tmp_path)
    transcript2.start_tool("r2", "read_file", {"file_path": "portrait.png"})
    transcript2.complete_tool("r2", "Image loaded", wait=False)
    transcript2.toggle(transcript2.entries[-1].id)
    view2 = TranscriptView(transcript2, theme=DARK)
    view2.layout(Rect(0, 0, 120, 40))
    canvas2 = Canvas(120, 40)
    view2.render(canvas2)
    screen_text = "\n".join(canvas2.row_text(y, 0, 120) for y in range(40))
    assert "scroll wheel" not in screen_text
    assert len(canvas2.images) == 1
    assert canvas2.images[0].src_row_count == canvas2.images[0].total_rows

    # Wheel over an expanded picture must NOT be swallowed by in-place tool scrolling.
    from zettcode.presenters.presenters import ReadPresenter

    read_entry = transcript2.entries[-1]
    assert ReadPresenter().expanded_body_total(read_entry, 120, DARK) == 0

    # A corrupt .png file that falls back to long text output STILL uses the 24-row tool viewport.
    corrupt = tmp_path / "broken.png"
    corrupt.write_text("not a png")
    transcript3 = Transcript(workspace=tmp_path)
    transcript3.start_tool("r3", "read_file", {"file_path": "broken.png"})
    transcript3.complete_tool("r3", "\n".join(f"line {i}" for i in range(40)), wait=False)
    transcript3.toggle(transcript3.entries[-1].id)
    view3 = TranscriptView(transcript3, theme=DARK)
    view3.layout(Rect(0, 0, 100, 35))
    canvas3 = Canvas(100, 35)
    view3.render(canvas3)
    broken_text = "\n".join(canvas3.row_text(y, 0, 100) for y in range(35))
    assert "scroll wheel" in broken_text
    assert ReadPresenter().expanded_body_total(transcript3.entries[-1], 100, DARK) == 40


def test_pinned_tier4_session_is_not_displaced_by_unpinned_anchor(tmp_path: Path):
    """An unpinned anchored Tier 4 session never hides a pinned session or exceeds the Tier 4 cap."""
    from zettcode.app.agent.workbench import normalize_workspace

    ws = tmp_path / "repo"
    ws.mkdir()
    wb = WorkbenchState(ws)
    wb.workspaces[normalize_workspace(ws)].history_limit = 2
    pinned_a = TuiSessionState(key="p1", workspace=ws, session_id="p1", title="Pin 1", pinned=True, last_activity_at=10)
    pinned_b = TuiSessionState(key="p2", workspace=ws, session_id="p2", title="Pin 2", pinned=True, last_activity_at=9)
    unpinned_new1 = TuiSessionState(key="u3", workspace=ws, session_id="u3", title="New 1", last_activity_at=8)
    unpinned_new2 = TuiSessionState(key="u2", workspace=ws, session_id="u2", title="New 2", last_activity_at=7)
    unpinned_old = TuiSessionState(key="u1", workspace=ws, session_id="u1", title="Old", last_activity_at=1)
    for s in (pinned_a, pinned_b, unpinned_new1, unpinned_new2, unpinned_old):
        wb.add_session(s)
    wb.set_sort_anchor("u1")
    visible, hidden = wb.visible_sessions(ws, cap=2)
    keys = [s.key for s in visible]
    assert "p1" in keys and "p2" in keys
    assert len(keys) == 4  # 2 pinned (Tier 3) + 2 Tier 4 (cap preserved!)
    assert hidden == 1


def test_model_page_ctrl_u_clears_query_and_bound_picker_ignores_typing(tmp_path: Path):
    """Ctrl+U clears ModelPage search query; bound single-harness pickers do not capture hidden queries."""
    from types import SimpleNamespace

    from zettcode.app.ui.foreground import ForegroundChoice
    from zettcode.app.ui.widgets.model_page import ModelPage
    from zettcode.sdk.types import ModelInfo
    from zettcode.tui import KeyEvent, TextEvent

    models = (
        ModelInfo(
            name="DeepSeek-Flash",
            model="deepseek-flash",
            api="chat",
            provider="deepseek",
            context_window=128_000,
            multimodal=False,
            efforts=("low", "medium", "high"),
            active=True,
        ),
        ModelInfo(
            name="Claude-Opus",
            model="claude-opus",
            api="anthropic",
            provider="anthropic",
            context_window=200_000,
            multimodal=True,
            efforts=("low", "medium", "high"),
            active=False,
        ),
    )
    client = SimpleNamespace(models=models)

    page = ModelPage(client, on_select=lambda _: None, on_cancel=lambda: None)
    h = Harness(page, width=80, height=16)
    h.render()
    h.dispatch(TextEvent(text="opus"))
    assert page.query == "opus" and len(page.list.items) == 1
    h.dispatch(KeyEvent(key="ctrl_u"))
    assert page.query == "" and len(page.list.items) == 2

    choice = ForegroundChoice("codex", "Codex", "codex:gpt-5", "GPT-5")
    bound_page = ModelPage(
        client,
        external=(choice,),
        current=choice,
        bound=True,
        on_select=lambda _: None,
        on_cancel=lambda: None,
    )
    hb = Harness(bound_page, width=80, height=16)
    hb.render()
    hb.dispatch(TextEvent(text="xyz"))
    assert bound_page.query == "" and len(bound_page.list.items) == 1


def test_panel_command_descriptions_and_subcommand_completion_footer(tmp_path: Path):
    """Panel-opening commands advertise opening a panel and hint Enter in their subcommand popup."""
    from zettcode.tui.testing import Harness

    app = build_app()
    by_name = {cmd.name: cmd for cmd in app.commands}
    for name in ("/model", "/effort", "/config", "/resume", "/plugins", "/usage", "/context", "/hub", "/keybinds"):
        assert name in by_name and "opens a panel" in by_name[name].description, name

    h = Harness(app.root, width=100, height=28)
    app.app.mount()
    app.composer.set_text("/model ")
    app._refresh_completions()
    assert "Enter runs /model (opens panel)" in app.completions.footer
    assert "Enter runs /model (opens panel)" in h.render().text


async def test_fast_native_session_snapshot_preserves_compaction_rows(tmp_path: Path):
    """Loading a native session with compaction checkpoints restores them even when _session_core is present."""
    from zett_agent.extensions.compaction import CompactedMessage
    from zett_agent.messages import AssistantMessage, UserMessage

    from zettcode.app.agent.workbench import load_native_session_snapshot
    from zettcode.engine.storage.store import SessionStore

    ws = tmp_path / "ws"
    ws.mkdir()
    store_root = tmp_path / "sessions"
    store = SessionStore(store_root, ws)
    sid = "sess-compact-fast"
    await store.append(sid, "r1", UserMessage(content="turn 1"))
    a1 = await store.append(sid, "r1", AssistantMessage(content="answer 1"))
    await store.checkpoint(sid, CompactedMessage(content="Compacted summary text"), a1, 0)
    await store.append(sid, "r2", UserMessage(content="turn 2"))
    await store.append(sid, "r2", AssistantMessage(content="answer 2"))

    snap = load_native_session_snapshot(ws, sid, store=store_root)
    assert any(getattr(e, "title", "") == "Compacting" for e in snap.transcript.entries)
    assert any("Context compacted" in getattr(e, "text", "") for e in snap.transcript.entries)


async def test_secondary_external_allows_shell_global_and_refuses_inplace_external_bot_new(tmp_path: Path, monkeypatch):
    """Secondary external sessions keep shell-global commands and never fake an in-place reset on external Bots."""
    from zettcode.session_mode import MODE_BOT

    ws = tmp_path / "other"
    ws.mkdir()
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(100, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    assert wb is not None

    ext = TuiSessionState(
        key="ext:codex:b-ext",
        workspace=ws,
        runtime_kind="external",
        harness_id="codex",
        session_id="b-ext",
        mode=MODE_BOT,
        bot_id="bot-1",
        title="Ext Bot",
        status="idle",
    )
    ext.transcript.user_message("keep me")
    wb.add_session(ext)
    app._switch_active_view(ext)

    # Shell-global commands like /sidebar must still execute on secondary external sessions (P1-2).
    assert app.submit("/sidebar left") is True

    # In-place Bot /new on an external harness must refuse cleanly without clearing local transcript (P1-3).
    assert app.submit("/new") is True
    await asyncio.sleep(0.05)
    assert any("keep me" in getattr(e, "text", "") for e in ext.transcript.entries)
    assert app._flash is not None and "Cannot reset an external" in app._flash[0]
    await app._stop_workbench()
