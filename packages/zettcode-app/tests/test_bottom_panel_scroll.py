"""Tests for scrolling the main transcript while a bottom panel is open."""

from __future__ import annotations

from pathlib import Path

from zettcode.app.agent.agent import TerminalAgent
from zettcode.app.ui import ZettCodeApp
from zettcode.app.ui.widgets.right_sidebar import RightPanelModalHost
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.plugin_api.panels import bottom_panel
from zettcode.tui import KeyEvent, MouseAction, MouseEvent, Screen, Text, Widget, centered


class _ScrollablePanel(Widget):
    """Bottom-panel stand-in that records wheel events landing inside it."""

    def __init__(self) -> None:
        super().__init__()
        self.scrolls: list[MouseAction] = []

    @property
    def focusable(self) -> bool:
        return True

    def handle(self, event, host) -> bool:
        del host
        if isinstance(event, MouseEvent) and event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN):
            self.scrolls.append(event.action)
            return True
        return False


def _shell(tmp_path: Path) -> ZettCodeApp:
    config = ZettCodeConfig(
        workspace=tmp_path,
        models=(ModelConfig(model="fake-model", token="k"),),
        skills_enabled=False,
        mcp_enabled=False,
    )
    shell = ZettCodeApp(TerminalAgent.preview(config), auto_theme=False)
    for index in range(60):
        shell.transcript.notice(f"conversation line {index}")
    shell.app.resize(80, 30)
    shell.app.mount()
    shell.app.layout()
    return shell


def test_main_transcript_scrolls_above_an_open_bottom_panel(tmp_path: Path) -> None:
    shell = _shell(tmp_path)
    shell.view.scroll_end()
    shell.app.render()
    tail_top = shell.view.top
    assert tail_top > 0

    panel = _ScrollablePanel()
    shell.app.push_screen(Screen(bottom_panel(panel, rows=10), name="page", modal=True))
    shell.app.layout()
    assert panel.rect.y == 20

    # Wheel up over the visible transcript area (y=5, above the bottom panel) scrolls the transcript.
    shell.app.dispatch(MouseEvent(x=10, y=5, action=MouseAction.SCROLL_UP))
    assert shell.view.top < tail_top
    assert panel.scrolls == []

    # Wheel down over the visible transcript area scrolls it back toward the tail.
    scrolled_top = shell.view.top
    shell.app.dispatch(MouseEvent(x=10, y=5, action=MouseAction.SCROLL_DOWN))
    assert shell.view.top > scrolled_top
    assert panel.scrolls == []

    # Wheel events inside the bottom panel itself (y=25) stay in the panel and do not move the transcript.
    before_panel_scroll = shell.view.top
    shell.app.dispatch(MouseEvent(x=10, y=25, action=MouseAction.SCROLL_UP))
    assert panel.scrolls == [MouseAction.SCROLL_UP]
    assert shell.view.top == before_panel_scroll

    # Keyboard focus remains trapped on the modal bottom panel.
    assert shell.app.focused_widget() is panel
    shell.app.dispatch(KeyEvent(key="y"))
    assert shell.app.focused_widget() is panel


def test_right_panel_modal_host_bottom_panel_passes_backdrop_scroll_and_scrim_blocks(tmp_path: Path) -> None:
    shell = _shell(tmp_path)
    shell.view.scroll_end()
    shell.app.render()
    tail_top = shell.view.top

    panel = _ScrollablePanel()
    wrapped = RightPanelModalHost(bottom_panel(panel, rows=10), on_close=lambda: None)
    shell.app.push_screen(Screen(wrapped, name="page", modal=True))
    shell.app.layout()

    shell.app.dispatch(MouseEvent(x=10, y=5, action=MouseAction.SCROLL_UP))
    assert shell.view.top < tail_top

    # A dimmed scrim confirmation dialog on top blocks scrolling the transcript behind it.
    top_before_scrim = shell.view.top
    shell.app.push_screen(Screen(centered(Text("Confirm?"), scrim=True), name="confirm", modal=True))
    shell.app.layout()
    shell.app.dispatch(MouseEvent(x=1, y=1, action=MouseAction.SCROLL_UP))
    assert shell.view.top == top_before_scrim


def test_escape_closes_bottom_panel_with_toast_instead_of_jumping_scrolled_transcript(tmp_path: Path) -> None:
    shell = _shell(tmp_path)
    shell.view.scroll_end()
    shell.app.render()
    tail_top = shell.view.top

    closed: list[str] = []

    def close_modal() -> None:
        closed.append("closed")
        while len(shell.app.screens) > 1:
            shell.app.pop_screen()

    panel = _ScrollablePanel()
    wrapped = RightPanelModalHost(bottom_panel(panel, rows=10), on_close=close_modal)
    shell.app.push_screen(Screen(wrapped, name="page", modal=True))
    shell.notify("copied", level="info")
    shell.app.layout()

    # Scroll the transcript up behind the open bottom panel + toast.
    shell.app.dispatch(MouseEvent(x=10, y=5, action=MouseAction.SCROLL_UP))
    assert shell.view.scrolled_up is True
    assert shell.view.top < tail_top

    # Escape must close the modal rather than letting capture-phase scroll_end steal Escape.
    shell.app.dispatch(KeyEvent(key="escape"))
    assert closed == ["closed"]
    assert shell.view.scrolled_up is True


def test_real_approval_bottom_panel_allows_transcript_scroll_and_traps_clicks(tmp_path: Path) -> None:
    from zettcode.app.ui.widgets import ApprovalChoice, ApprovalPage

    shell = _shell(tmp_path)
    shell.view.scroll_end()
    shell.app.render()
    tail_top = shell.view.top

    decisions: list[ApprovalChoice] = []
    long_command = "\n".join(f"echo step {index}" for index in range(20))
    page = ApprovalPage(
        command=long_command,
        on_choice=decisions.append,
    )
    shell.app.push_screen(Screen(bottom_panel(page, rows=12), name="page", modal=True))
    shell.app.layout()
    shell.app.render()
    assert page.rect.y == 18

    # Wheel over the uncovered transcript scrolls the transcript without deciding or scrolling the approval preview.
    shell.app.dispatch(MouseEvent(x=10, y=5, action=MouseAction.SCROLL_UP))
    assert shell.view.top < tail_top
    assert decisions == []
    assert page._command_offset == 0

    # Wheel inside the approval panel scrolls its command preview without moving the transcript.
    scrolled_top = shell.view.top
    shell.app.dispatch(MouseEvent(x=10, y=22, action=MouseAction.SCROLL_DOWN))
    assert page._command_offset > 0
    assert shell.view.top == scrolled_top

    # Click over the transcript stays trapped by the modal layer.
    shell.app.dispatch(MouseEvent(x=10, y=5, action=MouseAction.DOWN))
    assert shell.app.focused_widget() is page
    assert decisions == []
