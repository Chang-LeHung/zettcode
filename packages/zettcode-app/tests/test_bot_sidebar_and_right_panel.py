"""Tests for PR 2: VS Code-style BOTS + WORKSPACES left sidebar and extensible right sidebar host."""

from __future__ import annotations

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
    Style,
    Text,
    TextArea,
    TextEvent,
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

    assert "▾ BOTS" in text
    assert "Planner" in text and "2⚡" in text and "1…" in text
    assert "▾ WORKSPACES" in text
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
    assert "▸ BOTS" in collapsed_text and "1⚡" in collapsed_text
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

    import asyncio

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

    # Ctrl+D inside the right panel's TextArea deletes forward instead of quitting the app!
    assert app._can_quit_with_ctrl_d() is False
    app.app.dispatch(KeyEvent(key="ctrl_d"))
    assert provider.editor.text == "acd"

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

    # Focusable non-text panel widget supports '[' / ']' resizing via bubble_event.
    interactive = _RecordingProvider(name="interactive", title="Interactive", modes=(MODE_GENERAL,), auto_open=True)
    _install_right_panels(app, (interactive,))
    app._sync_right_panel(reset_override=True)
    app._focus_right_panel()
    before_w = app._right_panel_width
    app.app.dispatch(TextEvent(text="]"))
    assert app._right_panel_width == before_w + 2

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
    loaded = WorkbenchState(app.client.workspace, now=1.0)
    load_workbench_prefs(loaded, app._workspaces_file)
    assert loaded.right_panel_width == app._right_panel_width

    # set_on_new_bot updates an already-created sidebar dynamically, enabling '+' click and 'n' on BOTS section.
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
