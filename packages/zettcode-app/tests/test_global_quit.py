"""The quit key leaves from any focus and follows a rebinding; a right panel can hand a session to the shell."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from test_zettcode_app import _harness, build_app

from zettcode.app.ui.widgets import InputPage, bottom_panel
from zettcode.plugin_api.right_panel import RightPanelContext, RightPanelProvider
from zettcode.session_mode import MODE_GENERAL
from zettcode.tui import KeyEvent, Screen, Text, Widget


def test_quit_leaves_from_the_composer_and_the_sidebar_and_follows_a_rebinding(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app([])
    app._workspaces_file = tmp_path / "workspaces.json"
    harness = _harness(app)
    exits: list[bool] = []
    app.app.exit = lambda: exits.append(True)  # type: ignore[method-assign]

    # A draft does not hold the key back, and the composer never sees it.
    harness.write("draft")
    app.app.dispatch(KeyEvent(key="ctrl_d"))
    assert exits == [True]
    assert app.composer.text == "draft"

    # Neither does the left sidebar.
    app.app.resize(120, 30)
    app.app.mount()
    app._focus_sidebar()
    assert app._sidebar_focused() is True
    app.app.dispatch(KeyEvent(key="ctrl_d"))
    assert exits == [True, True]

    # A rebound quit key leaves from the sidebar too, and the old key no longer does.
    app.rebind_key("quit", "ctrl_q", persist=False)
    app.app.dispatch(KeyEvent(key="ctrl_d"))
    assert exits == [True, True]
    app.app.dispatch(KeyEvent(key="ctrl_q"))
    assert exits == [True, True, True]


def test_an_update_in_progress_holds_the_quit_key_back():
    app = build_app([])
    exits: list[bool] = []
    app.app.exit = lambda: exits.append(True)  # type: ignore[method-assign]
    assert app._can_quit() is True
    app._updating = True
    assert app._can_quit() is False
    app.app.dispatch(KeyEvent(key="ctrl_d"))
    assert exits == []


def test_ctrl_d_in_a_page_text_editor_deletes_forward_instead_of_quitting():
    app = build_app([])
    exits: list[bool] = []
    app.app.exit = lambda: exits.append(True)  # type: ignore[method-assign]
    page = InputPage("Name", on_submit=lambda _value: None, on_cancel=lambda: None, initial="abcd")
    app.app.push_screen(Screen(bottom_panel(page, rows=9), name="page", modal=True))

    assert app.app.focused_widget() is page.answer
    assert app._can_quit() is False
    page.answer.position = 0
    app.app.dispatch(KeyEvent(key="ctrl_d"))
    assert exits == []
    assert page.answer.text == "bcd"


def test_right_panel_open_session_dismisses_its_overlays_then_switches():
    class _Panel(RightPanelProvider):
        name = "probe"
        modes = (MODE_GENERAL,)
        auto_open = True

        def __init__(self) -> None:
            self.ctx: RightPanelContext | None = None

        def build(self, context: RightPanelContext) -> Widget:
            self.ctx = context
            return Text("panel")

    app = build_app([])
    panel = _Panel()
    app.agent.runtime.plugins = replace(app.agent.runtime.plugins, right_panels=(panel,))
    app.app.resize(130, 30)
    app.app.mount()
    app._sync_right_panel()
    app.app.render()
    assert panel.ctx is not None and panel.ctx.open_session is not None

    selected: list[str] = []
    app.select_session = lambda session_id, **kwargs: selected.append(session_id)  # type: ignore[method-assign]
    panel.ctx.open_modal(Text("modal"))
    assert app.app.screens.top.name == "page"

    panel.ctx.open_session("worker-1")
    assert selected == ["worker-1"]
    assert all(layer.name != "page" for layer in app.app.screens)


def test_right_panel_open_session_keeps_the_overlay_when_busy_and_says_why():
    class _Panel(RightPanelProvider):
        name = "probe"
        modes = (MODE_GENERAL,)
        auto_open = True

        def __init__(self) -> None:
            self.ctx: RightPanelContext | None = None

        def build(self, context: RightPanelContext) -> Widget:
            self.ctx = context
            return Text("panel")

    app = build_app([])
    panel = _Panel()
    app.agent.runtime.plugins = replace(app.agent.runtime.plugins, right_panels=(panel,))
    app.app.resize(130, 30)
    app.app.mount()
    app._sync_right_panel()
    app.app.render()
    assert panel.ctx is not None and panel.ctx.open_session is not None

    selected: list[str] = []
    app.select_session = lambda session_id, **kwargs: selected.append(session_id)  # type: ignore[method-assign]
    panel.ctx.open_modal(Text("modal"))
    assert app.app.screens.top.name == "page"

    app._busy = True
    assert panel.ctx.open_session("worker-1") is False
    assert selected == []
    assert app.app.screens.top.name == "page"
    assert "request" in app._flash_text()

    app._busy = False
    app._updating = True
    assert panel.ctx.open_session("worker-1") is False
    assert app.app.screens.top.name == "page"
    assert "update" in app._flash_text()

    app._updating = False
    assert panel.ctx.open_session("worker-1") is True
    assert selected == ["worker-1"]
    assert all(layer.name != "page" for layer in app.app.screens)


def test_ctrl_d_in_a_right_panel_modal_text_editor_deletes_forward_instead_of_quitting():
    class _Panel(RightPanelProvider):
        name = "probe"
        modes = (MODE_GENERAL,)
        auto_open = True

        def __init__(self) -> None:
            self.ctx: RightPanelContext | None = None

        def build(self, context: RightPanelContext) -> Widget:
            self.ctx = context
            return Text("panel")

    app = build_app([])
    panel = _Panel()
    app.agent.runtime.plugins = replace(app.agent.runtime.plugins, right_panels=(panel,))
    app.app.resize(130, 30)
    app.app.mount()
    app._sync_right_panel()
    app.app.render()
    assert panel.ctx is not None

    exits: list[bool] = []
    app.app.exit = lambda: exits.append(True)  # type: ignore[method-assign]
    page = InputPage("Name", on_submit=lambda _value: None, on_cancel=lambda: None, initial="abcd")
    panel.ctx.open_modal(page)
    assert app.app.screens.top.name == "page"
    app.app.focus(page.answer)
    assert app.app.focused_widget() is page.answer
    assert app._can_quit() is False
    page.answer.position = 0
    app.app.dispatch(KeyEvent(key="ctrl_d"))
    assert exits == []
    assert page.answer.text == "bcd"
