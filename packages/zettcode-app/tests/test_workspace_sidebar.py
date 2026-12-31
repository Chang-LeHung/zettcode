"""Headless UI and integration tests for ``WorkspaceSidebar`` and multi-session ``ZettCodeApp``."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_zettcode_app import build_app

from zettcode.app.agent.session_driver import (
    ExternalSessionDriver,
    NativeServerDriver,
    PendingApproval,
    PendingQuestion,
    SessionSink,
)
from zettcode.app.agent.workbench import TuiSessionState, WorkbenchState
from zettcode.app.agent.worker_pool import StdioTransport, WorkspaceWorkerPool
from zettcode.app.ui.widgets.workspace_sidebar import (
    _HINT_CYCLE_SECONDS,
    _HINT_HOLD_SECONDS,
    _HINT_IN_SECONDS,
    _HINT_OUT_SECONDS,
    WorkspaceSidebar,
)
from zettcode.harness import AssistantText, TurnEnd
from zettcode.tui import KeyEvent, MouseAction, MouseEvent, TextEvent
from zettcode.tui.testing import Harness


class _ScriptedStdioTransport(StdioTransport):
    def __init__(self, release: asyncio.Event, approval_gate: asyncio.Event | None = None) -> None:
        self._outbound: asyncio.Queue[bytes] = asyncio.Queue()
        self._release = release
        self._approval_gate = approval_gate
        self._prompt_req_id: int | None = None

    async def start(self) -> None:
        return None

    async def write_line(self, payload: bytes) -> None:
        req = json.loads(payload.decode("utf-8"))
        req_id = req["id"]
        params = req["params"]
        path = params["path"]
        if path == "/sessions":
            self._push({"jsonrpc": "2.0", "id": req_id, "result": {"status": 201, "body": {"id": "bg-1"}}})
        elif path == "/prompts":
            self._prompt_req_id = req_id
            asyncio.create_task(self._emit_approval_then_finish(req_id))
        elif path == "/runs/approvals":
            self._release.set()
            self._push({"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {"resolved": True}}})
        elif path.startswith("/runs/cancel"):
            self._release.set()
            self._push({"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {"cancelled": True}}})
        else:
            self._push({"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {}}})

    async def _emit_approval_then_finish(self, req_id: int) -> None:
        if self._approval_gate is not None:
            await self._approval_gate.wait()
        self._push(
            {
                "jsonrpc": "2.0",
                "method": "event",
                "params": {
                    "id": req_id,
                    "event": "event",
                    "data": {
                        "type": "approval_requested",
                        "call_id": "call-bg",
                        "command": "pytest -q",
                        "remember_supported": True,
                    },
                },
            }
        )
        await self._release.wait()
        for frame in (
            {
                "jsonrpc": "2.0",
                "method": "event",
                "params": {"id": req_id, "event": "event", "data": {"type": "text_delta", "text": "bg done"}},
            },
            {
                "jsonrpc": "2.0",
                "method": "event",
                "params": {
                    "id": req_id,
                    "event": "result",
                    "data": {"text": "bg done", "usage": {"input_tokens": 1, "output_tokens": 1}},
                },
            },
            {"jsonrpc": "2.0", "id": req_id, "result": {"status": 200}},
        ):
            self._push(frame)

    def _push(self, obj: dict[str, Any]) -> None:
        self._outbound.put_nowait((json.dumps(obj) + "\n").encode("utf-8"))

    async def read_line(self) -> bytes:
        return await self._outbound.get()

    async def close(self) -> None:
        self._release.set()
        self._outbound.put_nowait(b"")


def _canvas_text(app) -> str:
    canvas = app.app.render()
    return "\n".join("".join(cell.character for cell in row) for row in canvas.cells)


def _sidebar_footer(app) -> list[str]:
    """Return the two text rows of the sidebar's two-line footer."""
    lines = _canvas_text(app).splitlines()
    return [line.split("│", 1)[0].rstrip() for line in lines[-3:-1]]


def test_sidebar_renders_mixed_harnesses_and_collapsed_rollup(tmp_path: Path):
    repo_a = tmp_path / "alpha"
    repo_b = tmp_path / "beta"
    wb = WorkbenchState(repo_a, clock=lambda: 1_000.0)
    wb.ensure_workspace(repo_b, collapsed=True)
    wb.add_session(
        TuiSessionState(
            "s1", repo_a, title="Fix parser", status="working", turn_started_at=10.0, last_activity_at=990.0
        )
    )
    wb.add_session(
        TuiSessionState(
            "s2",
            repo_a,
            runtime_kind="external",
            harness_id="codex",
            title="Codex task",
            unread=True,
            last_activity_at=500.0,
        )
    )
    wb.add_session(
        TuiSessionState(
            "s3", repo_b, title="Blocked", status="waiting_approval", attention_since=1.0, last_activity_at=400.0
        )
    )
    wb.activate_session("s1")

    actions: list[tuple[str, object]] = []
    sidebar = WorkspaceSidebar(
        wb,
        on_activate=lambda key: actions.append(("activate", key)),
        on_new_session=lambda ws: actions.append(("new", ws)),
        on_toggle_collapse=lambda ws: actions.append(("collapse", ws)),
        on_toggle_show_all=lambda ws: actions.append(("more", ws)),
        on_toggle_pin_workspace=lambda ws: actions.append(("pin_ws", ws)),
        on_toggle_pin_session=lambda key: actions.append(("pin_sess", key)),
        on_close_session=lambda key: actions.append(("close", key)),
        on_add_workspace=lambda: actions.append(("add", None)),
        on_leave=lambda: actions.append(("leave", None)),
    )
    harness = Harness(sidebar, width=28, height=12)
    snap = harness.render()
    text = snap.text

    # Both workspaces are equally (very) active; alpha (primary, added first at 0.0) vs beta, same score -> by
    # added_at then latest activity. Live status only shows as a rollup, never as an ordering input.
    from zettcode.tui import NERD_ICONS, UNICODE_ICONS

    assert f"{NERD_ICONS.workspaces} Workspaces" in text
    assert f"1{NERD_ICONS.attention}" in text and f"1{NERD_ICONS.working}" in text
    assert f"{NERD_ICONS.chevron_right} {NERD_ICONS.folder} beta" in text
    assert f"{NERD_ICONS.chevron_down} {NERD_ICONS.folder_open} alpha" in text and "☆" not in text
    assert "Fix parser" in text
    assert "cx" in text and "[cx]" not in text
    assert "+ Add workspace" in text
    assert "Enter" in text and "n new" in text and "Shift+Tab" in text
    assert "c fold" in text and "1/" in text and "›" in text

    # Switching the app to the Unicode fallback swaps every sidebar glyph cleanly without rebuilding the widget.
    harness.app.icons = UNICODE_ICONS
    uni_text = harness.render().text
    assert f"{UNICODE_ICONS.workspaces} Workspaces" in uni_text
    assert f"{UNICODE_ICONS.chevron_right} {UNICODE_ICONS.folder} beta" in uni_text
    assert f"{UNICODE_ICONS.chevron_down} {UNICODE_ICONS.folder_open} alpha" in uni_text
    harness.app.icons = NERD_ICONS
    harness.render()
    sidebar.on_blur()
    unfocused = harness.render().text
    assert "Shift+Tab focus" in unfocused and "Ctrl+X menu" in unfocused

    # Hovering over the workspace "+" highlights and freezes ordering without changing actions.
    beta_y = next(i for i, line in enumerate(harness.render().lines) if "beta" in line)
    plus_x = harness.render().lines[beta_y].rindex("+")
    harness.dispatch(MouseEvent(x=plus_x, y=beta_y, action=MouseAction.MOVE, button=0))
    assert sidebar._hovered is True
    assert any(
        "+" in span.text and span.style.foreground == sidebar.theme.accent_bright
        for span in harness.render().styled[beta_y]
    )

    # Clicking it triggers on_new_session for beta.
    harness.dispatch(MouseEvent(x=plus_x, y=beta_y, action=MouseAction.DOWN, button=0))
    assert actions[-1] == ("new", repo_b.resolve())

    # Clicking the footer area is absorbed and does not trigger a list item above.
    prev_len = len(actions)
    harness.dispatch(MouseEvent(x=4, y=11, action=MouseAction.DOWN, button=0))
    assert len(actions) == prev_len


def test_the_header_workbench_badge_uses_the_active_icon_set(tmp_path: Path):
    from zettcode.tui import NERD_ICONS, UNICODE_ICONS, use_icons

    app = build_app()
    now = 1_700_000_000.0
    workbench = WorkbenchState(tmp_path, now=now, clock=lambda: now)
    workbench.add_session(TuiSessionState("working", tmp_path, title="Working", status="working", last_activity_at=now))
    workbench.add_session(TuiSessionState("idle", tmp_path, title="Idle", status="idle", last_activity_at=now - 60))
    app._workbench = workbench

    with use_icons(NERD_ICONS):
        nerd_badge = app._workbench_badge().text
    assert f"1{NERD_ICONS.working}" in nerd_badge

    with use_icons(UNICODE_ICONS):
        unicode_badge = app._workbench_badge().text
    assert f"1{UNICODE_ICONS.working}" in unicode_badge
    assert "⚡" not in unicode_badge


def test_flow_hint_glyphs_are_font_safe_and_keep_the_warning_and_nav_roles():
    """Normal flow hints use the set's tip glyph; alerts, interrupts, nav and commands keep their own glyphs."""
    from zettcode.app.ui.widgets.workspace_sidebar import _hint_glyph
    from zettcode.tui import NERD_ICONS, UNICODE_ICONS
    from zettcode.tui.render import display_width

    nav_labels = ("switch", "new", "jump to message", "jump msg", "scroll", "prev/next", "nav")
    for icon_set in (NERD_ICONS, UNICODE_ICONS):
        for pair in (("Ctrl+O", "fold tools"), ("Ctrl+L", "redraw"), ("Ctrl+T", "thinking")):
            tip = _hint_glyph(pair, "normal", icon_set)
            assert tip == icon_set.hint_default
            assert tip != "\uec10"
            assert display_width(tip) == 1
        for label in nav_labels:
            assert _hint_glyph(("Ctrl+X k", label), "normal", icon_set) == icon_set.chevron_right
        for pair in (("/keybinds", "rebind"), ("/help", "commands"), ("Ctrl+X", "menu")):
            assert _hint_glyph(pair, "normal", icon_set) == "⌘"
        assert _hint_glyph(("Ctrl+X !", "next alert"), "alert", icon_set) == icon_set.attention
        assert _hint_glyph(("Ctrl+C/Esc", "interrupt"), "interrupt", icon_set) == "■"


def test_sidebar_footer_renders_the_icon_sets_font_safe_hint_glyphs(tmp_path: Path):
    """The unfocused flow row paints the set's tip and chevron glyphs and never the old nf-cod-sparkle glyph."""
    from zettcode.tui import NERD_ICONS, UNICODE_ICONS

    repo = (tmp_path / "repo").resolve()
    now = [1_000.0]
    wb = WorkbenchState(repo, clock=lambda: now[0])
    sidebar = WorkspaceSidebar(
        wb,
        on_activate=lambda _key: None,
        on_new_session=lambda _ws: None,
        on_toggle_collapse=lambda _ws: None,
        on_toggle_show_all=lambda _ws: None,
        on_toggle_pin_workspace=lambda _ws: None,
        on_toggle_pin_session=lambda _key: None,
        on_close_session=lambda _key: None,
        on_add_workspace=lambda: None,
        on_leave=lambda: None,
        shortcut_hints=lambda: ((), (("Ctrl+T", "thinking"), ("Ctrl+X k", "switch"))),
        clock=lambda: now[0],
    )
    sidebar.set_keybind_hints(focus="(unbound)", toggle="(unbound)", chord="(unbound)")
    harness = Harness(sidebar, width=36, height=10, clock=lambda: now[0])
    harness.focus(None)

    nerd_text = harness.render().text
    assert f"{NERD_ICONS.hint_default} Ctrl+T thinking" in nerd_text
    assert "\uec10" not in nerd_text
    now[0] += _HINT_CYCLE_SECONDS
    assert f"{NERD_ICONS.chevron_right} Ctrl+X k switch" in harness.render().text

    harness.app.icons = UNICODE_ICONS
    now[0] += _HINT_CYCLE_SECONDS
    unicode_text = harness.render().text
    assert f"{UNICODE_ICONS.hint_default} [ ] size" in unicode_text
    assert "\uf0eb" not in unicode_text


def test_sidebar_is_hidden_by_default_and_opens_with_alt_s_preserving_readline(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()

    snap_closed = _canvas_text(app)
    assert "Shift+Tab sidebar" in snap_closed
    assert app._sidebar_visible is False
    assert app._workbench is None  # Lazy: untouched at startup.

    # Readline Ctrl+K (kill to EOL) and Ctrl+B (backward char) remain intact in composer!
    app.composer.set_text("hello world")
    app.composer.position = 5
    app.app.dispatch(KeyEvent(key="ctrl_k"))
    assert app.composer.text == "hello"
    app.app.dispatch(KeyEvent(key="ctrl_b"))
    assert app.composer.position == 4

    # Shift+Tab (backtab) opens & focuses sidebar from composer when hidden, and toggles back.
    app.app.dispatch(KeyEvent(key="backtab"))
    assert app._sidebar_visible is True
    assert app._sidebar is not None
    assert app.app.focused_widget() is app._sidebar
    assert "+ Add workspace" in _canvas_text(app)

    # Shift+Tab from sidebar moves focus back to composer cleanly without hiding sidebar.
    app.app.dispatch(KeyEvent(key="backtab"))
    assert app._sidebar_visible is True
    assert app.app.focused_widget() is app.composer

    # Shift+Tab from composer returns focus to the open sidebar immediately.
    app.app.dispatch(KeyEvent(key="backtab"))
    assert app.app.focused_widget() is app._sidebar

    # Ctrl+\ toggles sidebar closed and restores composer focus.
    app.app.dispatch(KeyEvent(key="ctrl_backslash"))
    assert app._sidebar_visible is False
    assert app.app.focused_widget() is app.composer

    # Ctrl+X s with real terminal TextEvent("s") opens sidebar cleanly without typing into composer.
    app.app.dispatch(KeyEvent(key="ctrl_x"))
    app.app.dispatch(TextEvent(text="s"))
    assert app._sidebar_visible is True
    assert app.composer.text == "hello"
    app.app.dispatch(KeyEvent(key="ctrl_backslash"))
    assert app._sidebar_visible is False
    assert app.app.focused_widget() is app.composer


async def test_multi_session_drafts_background_approval_and_exit_confirm(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    release = asyncio.Event()
    approval_gate = asyncio.Event()
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app._worker_pool = WorkspaceWorkerPool(
        transport_factory=lambda _ws, _cfg: _ScriptedStdioTransport(release, approval_gate)
    )
    app.app.resize(120, 30)
    app.app.mount()

    # Open sidebar & create session #2 via Ctrl+X n.
    app.app.dispatch(KeyEvent(key="ctrl_backslash"))
    app.app.dispatch(KeyEvent(key="ctrl_x"))
    app.app.dispatch(KeyEvent(key="n"))
    assert app._workbench is not None
    assert len(app._workbench.sessions) == 2

    # Write draft + paste chip + image in session #2, switch to #1 (Alt+2), write draft, switch back (Alt+1).
    app.composer.set_text("draft in second [image #1]")
    app.composer.images["[image #1]"] = (b"pngbytes", "image/png")
    app.app.dispatch(KeyEvent(key="2", alt=True))
    await asyncio.sleep(0.01)
    assert app.composer.text == ""
    assert app.composer.images == {}
    app.composer.set_text("draft in first")

    app.app.dispatch(KeyEvent(key="1", alt=True))
    await asyncio.sleep(0.01)
    assert app.composer.text == "draft in second [image #1]"
    assert app.composer.images == {"[image #1]": (b"pngbytes", "image/png")}
    app.composer.images.clear()

    # Submit prompt in #2, immediately switch back to #1 while #2 runs, then let #2 request approval in background.
    assert app.submit("run tests") is True
    app.composer.clear()
    app.app.dispatch(KeyEvent(key="2", alt=True))
    await asyncio.sleep(0.01)
    approval_gate.set()
    for _ in range(30):
        s2 = next(s for s in app._workbench.sessions.values() if not s.is_primary_local)
        if s2.status == "waiting_approval":
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("secondary session did not reach waiting_approval")

    # Background approval parks without opening a modal over primary; header shows the attention rollup.
    assert app.app.screens.top is app.app.screens.base
    from zettcode.tui import NERD_ICONS

    assert f"1{NERD_ICONS.attention}" in _canvas_text(app)

    # Ctrl+D while background session is active prompts for confirmation rather than exiting immediately.
    exited = False
    original_exit = app.app.exit

    def track_exit() -> None:
        nonlocal exited
        exited = True
        original_exit()

    app.app.exit = track_exit  # type: ignore[method-assign]
    app.composer.clear()
    app.app.dispatch(KeyEvent(key="ctrl_d"))
    assert exited is False
    assert "Exit ZettCode" in _canvas_text(app)
    app.close_page()

    # Ctrl+X ! jumps directly to #2 and opens its approval panel.
    app.app.dispatch(KeyEvent(key="ctrl_x"))
    app.app.dispatch(KeyEvent(key="!"))
    await asyncio.sleep(0.02)
    assert app.app.screens.top is not app.app.screens.base
    assert "pytest -q" in _canvas_text(app)

    await app._stop_workbench()


def test_sidebar_keyboard_navigation_and_sort_freeze(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    repo_a = (tmp_path / "alpha").resolve()
    repo_b = (tmp_path / "beta").resolve()
    repo_a.mkdir()
    repo_b.mkdir()
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()

    # Open sidebar -> focuses sidebar and freezes live re-sorting.
    app.app.dispatch(KeyEvent(key="s", alt=True))
    wb = app._workbench
    sidebar = app._sidebar
    assert wb is not None and sidebar is not None
    assert wb.sort_frozen is True

    # Add a second workspace with a waiting session while sidebar is focused: beta does NOT jump ahead while frozen.
    ws_order_before = wb.ordered_workspaces()
    wb.ensure_workspace(repo_b)
    s_b = TuiSessionState(
        "sb-1", repo_b, title="Beta task", status="waiting_approval", attention_since=1.0, last_activity_at=time.time()
    )
    s_b.transcript.user_message("Start the beta task")
    wb.add_session(s_b)
    wb.add_session(TuiSessionState("sb-2", repo_b, title="Beta other", last_activity_at=time.time() - 100.0))
    assert wb.ordered_workspaces() == [*ws_order_before, repo_b]  # Anti-jitter holds while focused.

    # Escape blurs sidebar back to composer, unfreezing and applying the activity-score sort (beta on top).
    app.app.dispatch(KeyEvent(key="escape"))
    assert app.app.focused_widget() is app.composer
    assert wb.sort_frozen is False
    assert wb.ordered_workspaces()[0] == repo_b

    # Direct sidebar key navigation checks: down/left/right/p/x/enter.
    def _toggle_collapse(ws: Path) -> None:
        wb.workspaces[ws].collapsed = not wb.workspaces[ws].collapsed

    def _toggle_pin_ws(ws: Path) -> None:
        wb.workspaces[ws].pinned = not wb.workspaces[ws].pinned

    def _toggle_pin_sess(key: str) -> None:
        wb.sessions[key].pinned = not wb.sessions[key].pinned

    actions: list[tuple[str, object]] = []
    wb.activate_session("sb-1")
    widget = WorkspaceSidebar(
        wb,
        on_activate=lambda key: actions.append(("activate", key)),
        on_new_session=lambda ws: actions.append(("new", ws)),
        on_toggle_collapse=_toggle_collapse,
        on_toggle_show_all=lambda ws: actions.append(("more", ws)),
        on_toggle_pin_workspace=_toggle_pin_ws,
        on_toggle_pin_session=_toggle_pin_sess,
        on_close_session=lambda key: actions.append(("close", key)),
        on_add_workspace=lambda: actions.append(("add", None)),
        on_leave=lambda: actions.append(("leave", None)),
    )
    h = Harness(widget, width=32, height=12)
    h.focus(widget)
    assert wb.sort_frozen is True
    # Initial selection lands on active session sb-1; left moves to parent repo_b, second left collapses it.
    h.dispatch(KeyEvent(key="left"))
    h.dispatch(KeyEvent(key="left"))
    assert wb.workspaces[repo_b].collapsed is True
    h.dispatch(KeyEvent(key="right"))
    assert wb.workspaces[repo_b].collapsed is False
    # Move down onto sb-1 session, pin it with p, close it with x, activate with enter.
    h.dispatch(KeyEvent(key="down"))
    h.dispatch(KeyEvent(key="p"))
    assert wb.sessions["sb-1"].pinned is True
    h.dispatch(KeyEvent(key="x"))
    assert actions[-1] == ("close", "sb-1")
    h.dispatch(KeyEvent(key="enter"))
    assert actions[-1] == ("activate", "sb-1")


def test_sidebar_anchor_holds_selected_and_hovered_rows_while_the_rest_sorts_live(tmp_path: Path):
    now = 10_000_000.0

    def _scored(key: str, ws: Path, *, activity: float) -> TuiSessionState:
        session = TuiSessionState(key, ws, status="idle", last_activity_at=activity)
        session.transcript.user_message("work")
        return session

    repo_a = (tmp_path / "alpha").resolve()
    repo_b = (tmp_path / "beta").resolve()
    repo_c = (tmp_path / "gamma").resolve()
    wb = WorkbenchState(repo_a, now=1.0, clock=lambda: now)
    wb.ensure_workspace(repo_b, added_at=2.0)
    wb.ensure_workspace(repo_c, added_at=3.0)
    wb.add_session(TuiSessionState("b-active", repo_b, status="idle", last_activity_at=now - 1000.0))
    wb.add_session(TuiSessionState("b-older", repo_b, status="idle", last_activity_at=now - 2000.0))
    wb.activate_session("b-active")
    # With no real activity yet, added_at decides: the selected workspace (beta) sits in the middle.
    assert wb.ordered_workspaces() == [repo_c, repo_b, repo_a]

    widget = WorkspaceSidebar(
        wb,
        on_activate=lambda _k: None,
        on_new_session=lambda _ws: None,
        on_toggle_collapse=lambda ws: setattr(wb.workspaces[ws], "collapsed", not wb.workspaces[ws].collapsed),
        on_toggle_show_all=lambda ws: wb.expand_workspace_history(ws),
        on_collapse_history=lambda ws: wb.collapse_workspace_history(ws),
        on_toggle_pin_workspace=lambda _ws: None,
        on_toggle_pin_session=lambda _k: None,
        on_close_session=lambda _k: None,
        on_add_workspace=lambda: None,
        on_leave=lambda: None,
    )
    h = Harness(widget, width=32, height=14)
    h.focus(widget)
    assert wb.sort_frozen is True

    # The selected row's block keeps its place (second) while alpha and gamma re-sort live around it.
    wb.add_session(_scored("a-new", repo_a, activity=now))
    assert wb.ordered_workspaces() == [repo_a, repo_b, repo_c]

    # A newer session in beta lands below the anchored selected session instead of pushing it down.
    wb.add_session(_scored("b-new", repo_b, activity=now + 5.0))
    assert [s.key for s in wb.visible_sessions(repo_b)[0]] == ["b-active", "b-new", "b-older"]

    # Moving the highlight re-anchors the new selection (b-new, second session) where it is shown.
    h.press("down")
    assert widget._selected == ("session", repo_b, "b-new")
    wb.add_session(_scored("b-brand", repo_b, activity=now + 10.0))
    assert [s.key for s in wb.visible_sessions(repo_b)[0]] == ["b-brand", "b-new", "b-active", "b-older"]

    # Blur releases the anchor: the whole sidebar sorts live again (beta is now the busiest).
    h.focus(None)
    assert wb.sort_frozen is False
    assert wb.ordered_workspaces() == [repo_b, repo_a, repo_c]

    # Hovering a row anchors that row instead: locate alpha's workspace header dynamically below beta's sessions.
    alpha_idx = next(idx for idx, row in enumerate(widget.build_rows()) if row.identity == ("workspace", repo_a, None))
    h.mouse_move(3, alpha_idx + 1)
    assert widget._hovered is True
    assert widget.build_rows()[alpha_idx].identity == ("workspace", repo_a, None)
    assert wb.sort_frozen is True

    # Gamma's new activity overtakes alpha's live score, but the hovered alpha row stays at its place.
    wb.add_session(_scored("c-new", repo_c, activity=now))
    assert wb.ordered_workspaces() == [repo_b, repo_a, repo_c]
    assert widget.build_rows()[alpha_idx].identity == ("workspace", repo_a, None)

    # Moving the pointer onto the header (over no row) releases the anchor and alpha falls behind gamma.
    h.mouse_move(3, 0)
    assert wb.sort_frozen is False
    assert wb.ordered_workspaces() == [repo_b, repo_c, repo_a]


def test_hovering_the_add_row_keeps_the_focused_selection_anchored(tmp_path: Path):
    now = 10_000_000.0
    repo_a = (tmp_path / "alpha").resolve()
    repo_b = (tmp_path / "beta").resolve()
    wb = WorkbenchState(repo_a, now=2.0, clock=lambda: now)
    wb.ensure_workspace(repo_b, added_at=1.0)
    wb.add_session(TuiSessionState("a-active", repo_a, status="idle", last_activity_at=now - 1000.0))
    wb.activate_session("a-active")
    assert wb.ordered_workspaces() == [repo_a, repo_b]

    widget = WorkspaceSidebar(
        wb,
        on_activate=lambda _k: None,
        on_new_session=lambda _ws: None,
        on_toggle_collapse=lambda _ws: None,
        on_toggle_show_all=lambda _ws: None,
        on_collapse_history=lambda _ws: None,
        on_toggle_pin_workspace=lambda _ws: None,
        on_toggle_pin_session=lambda _k: None,
        on_close_session=lambda _k: None,
        on_add_workspace=lambda: None,
        on_leave=lambda: None,
    )
    h = Harness(widget, width=32, height=14)
    h.focus(widget)
    assert widget._selected == ("session", repo_a, "a-active")
    assert wb.sort_frozen is True

    rows = widget.build_rows()
    add_index = next(idx for idx, row in enumerate(rows) if row.kind == "add")
    h.mouse_move(3, add_index + 1)
    assert widget._hovered is True and widget._row_under_pointer() is not None
    assert widget._row_under_pointer().kind == "add"
    # The add row cannot be anchored itself, so the focused selection stays held instead of releasing.
    assert wb.sort_frozen is True

    hot = TuiSessionState("b-hot", repo_b, status="idle", last_activity_at=now)
    hot.transcript.user_message("work")
    wb.add_session(hot)
    assert wb.ordered_workspaces() == [repo_a, repo_b]


def test_sidebar_click_and_scroll_reanchor_the_row_under_the_pointer(tmp_path: Path):
    now = 10_000_000.0
    repo = (tmp_path / "repo").resolve()
    wb = WorkbenchState(repo, now=1.0, clock=lambda: now)
    for idx in range(8):
        wb.add_session(TuiSessionState(f"s{idx}", repo, status="idle", last_activity_at=now - idx * 100.0))

    widget = WorkspaceSidebar(
        wb,
        on_activate=lambda _k: None,
        on_new_session=lambda _ws: None,
        on_toggle_collapse=lambda _ws: None,
        on_toggle_show_all=lambda _ws: None,
        on_collapse_history=lambda _ws: None,
        on_toggle_pin_workspace=lambda _ws: None,
        on_toggle_pin_session=lambda _k: None,
        on_close_session=lambda _k: None,
        on_add_workspace=lambda: None,
        on_leave=lambda: None,
    )
    h = Harness(widget, width=32, height=11)
    h.focus(widget)
    h.render()
    assert wb.sort_frozen is True

    # Hovering the first session row and wheeling down moves the pointer onto s2; that row is re-anchored.
    list_y, _ = widget._list_bounds()
    s0_idx = next(idx for idx, row in enumerate(widget.build_rows()) if row.session_key == "s0")
    s0_y = list_y + s0_idx
    h.mouse_move(3, s0_y)
    hovered = widget._row_under_pointer()
    assert hovered is not None and hovered.session_key == "s0"
    h.dispatch(MouseEvent(x=3, y=s0_y, action=MouseAction.SCROLL_DOWN, button=0))
    scrolled = widget._row_under_pointer()
    assert scrolled is not None and scrolled.session_key == "s2"
    wb.add_session(TuiSessionState("s-new", repo, status="idle", last_activity_at=now + 10.0))
    assert [s.key for s in wb.visible_sessions(repo)[0]][:5] == ["s-new", "s0", "s2", "s1", "s3"]

    # Clicking the row two lines below s2 selects and anchors it (s3), even though the other rows reordered around s2.
    h.dispatch(MouseEvent(x=3, y=s0_y + 2, action=MouseAction.DOWN, button=0))
    h.dispatch(MouseEvent(x=3, y=s0_y + 2, action=MouseAction.UP, button=0))
    assert widget._selected == ("session", repo, "s3")
    wb.add_session(TuiSessionState("s-newest", repo, status="idle", last_activity_at=now + 20.0))
    assert [s.key for s in wb.visible_sessions(repo)[0]] == ["s-newest", "s-new", "s0", "s1", "s3"]


async def test_sidebar_open_before_discovery_freezes_the_discovered_order(tmp_path: Path, monkeypatch):
    import threading

    from zettcode.app.agent.workbench import DiscoveredSession, native_session_key, save_workbench_prefs

    later_added = (tmp_path / "later-added").resolve()
    later_added.mkdir()
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    primary = app.client.workspace.expanduser().resolve()
    seed = WorkbenchState(primary, now=1.0)
    seed.ensure_workspace(later_added, added_at=500.0)
    save_workbench_prefs(seed, app._workspaces_file)
    app.app.resize(120, 30)

    gate = threading.Event()
    now = time.time()
    discovered = [
        DiscoveredSession(
            key=native_session_key("disc-1"),
            session_id="disc-1",
            workspace=primary,
            runtime_kind="native",
            title="Recent work",
            harness_id=None,
            model=None,
            effort=None,
            updated_at=now,
        )
    ]

    def slow_discovery(**_):
        gate.wait(timeout=5.0)
        return list(discovered)

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", slow_discovery)

    # Open the sidebar while the disk scan is still in flight: focus requests the anchor, but it stays
    # inactive (and is not reported frozen) until the discovered scores arrive.
    app.app.dispatch(KeyEvent(key="s", alt=True))
    wb = app._workbench
    await asyncio.sleep(0.02)
    assert wb is not None and app._sidebar is not None
    assert wb.sort_frozen is False and wb.discovery_pending is True
    assert wb.ordered_workspaces() == [later_added, primary]

    # The merge snapshots the order with the discovered activity, while the sidebar still holds focus.
    gate.set()
    for _ in range(200):
        if wb.discovered:
            break
        await asyncio.sleep(0.01)
    assert wb.discovered is True and wb.sort_frozen is True
    assert wb.ordered_workspaces() == [primary, later_added]

    # Frozen from discovery on: newer activity in the other workspace does not jump under the cursor.
    for key in ("s2", "s3"):
        wb.add_session(TuiSessionState(key, later_added, session_id=key, status="unloaded", last_activity_at=now))
    assert wb.ordered_workspaces() == [primary, later_added]

    # Blurring unfreezes and applies the pending re-sort (6 vs 3).
    app.app.dispatch(KeyEvent(key="escape"))
    assert wb.sort_frozen is False
    assert wb.ordered_workspaces() == [later_added, primary]
    await app._stop_workbench()


async def test_sidebar_freeze_settles_when_discovery_scan_fails(tmp_path: Path, monkeypatch):
    def failing_discovery(**_):
        raise OSError("store unavailable")

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", failing_discovery)
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    primary = app.client.workspace.expanduser().resolve()

    app.app.dispatch(KeyEvent(key="s", alt=True))
    wb = app._workbench
    assert wb is not None and wb.discovery_pending is True and wb.sort_frozen is False
    for _ in range(200):
        if not wb.discovery_pending:
            break
        await asyncio.sleep(0.01)
    assert wb.discovery_pending is False and wb.discovered is True and wb.sort_frozen is True

    # The failed scan still settles the anchor: a later-added workspace does not jump under the cursor.
    other = tmp_path / "other"
    wb.ensure_workspace(other, added_at=time.time() + 100.0)
    assert wb.ordered_workspaces()[0] == primary
    await app._stop_workbench()


async def test_sidebar_discovery_settles_pending_when_the_merge_raises(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    primary = app.client.workspace.expanduser().resolve()

    def failing_merge(_items: Any) -> None:
        raise RuntimeError("merge failed")

    monkeypatch.setattr(app, "_merge_discovered_sessions", failing_merge)
    app.app.dispatch(KeyEvent(key="s", alt=True))
    wb = app._workbench
    assert wb is not None
    for _ in range(200):
        if not wb.discovery_pending:
            break
        await asyncio.sleep(0.01)
    assert wb.discovery_pending is False and wb.discovered is True and wb.sort_frozen is True

    # The anchor requested while discovery ran is still in force: a later-added workspace does not jump.
    other = tmp_path / "other"
    wb.ensure_workspace(other, added_at=time.time() + 100.0)
    assert wb.ordered_workspaces()[0] == primary
    await app._stop_workbench()


async def test_sidebar_discovery_cancel_settles_pending(tmp_path: Path, monkeypatch):
    import threading

    import pytest

    gate = threading.Event()

    def blocking_discovery(**_):
        gate.wait(timeout=5.0)
        return []

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", blocking_discovery)
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)

    app.app.dispatch(KeyEvent(key="s", alt=True))
    wb = app._workbench
    task = app._workbench_discovery_task
    assert wb is not None and task is not None
    await asyncio.sleep(0.02)
    assert wb.discovery_pending is True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    gate.set()
    assert wb.discovery_pending is False and wb.discovered is True
    await app._stop_workbench()


async def test_sidebar_discovery_cancel_before_it_starts_settles_pending(tmp_path: Path, monkeypatch):
    import pytest

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)

    app.app.dispatch(KeyEvent(key="s", alt=True))
    wb = app._workbench
    task = app._workbench_discovery_task
    assert wb is not None and task is not None and wb.discovery_pending is True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert wb.discovery_pending is False and wb.discovered is True
    await app._stop_workbench()


async def test_remote_sessions_list_reads_has_messages_from_the_configured_store(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    from zett_agent.messages import UserMessage

    from zettcode.app.agent.workbench import native_session_key
    from zettcode.app.ui.secondary_host import _RemoteSessions
    from zettcode.engine.storage.records import STORE_FILE
    from zettcode.engine.storage.store import SessionStore

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    store = tmp_path / "custom-sessions"
    repo = (tmp_path / "project").resolve()
    repo.mkdir()
    session_store = SessionStore(store, repo)
    await session_store.append("native-1", "req-1", UserMessage(content="hi"))
    ws_folder = next(p for p in store.iterdir() if p.is_dir())
    header_only = ws_folder / "header-only-1"
    header_only.mkdir()
    (header_only / STORE_FILE).write_text("header\n", encoding="utf-8")

    class _Worker:
        async def request(self, method: str, path: str) -> Any:
            del method, path
            return SimpleNamespace(
                body={
                    "sessions": [
                        {"id": "native-1", "updated_at": "2026-12-18T00:00:00+00:00"},
                        {"id": "header-only-1", "updated_at": "2026-12-18T00:00:00+00:00"},
                    ]
                }
            )

    class _Pool:
        def __init__(self, *, fail: bool = False) -> None:
            self._fail = fail

        async def acquire(self, _workspace: Path) -> _Worker:
            if self._fail:
                raise RuntimeError("worker unavailable")
            return _Worker()

    class _Shell:
        _background_started = False
        _worker_pool = object()

        def __init__(self, workbench: WorkbenchState, pool: _Pool) -> None:
            self._workbench = workbench
            self._pool = pool

        def _ensure_workbench(self) -> WorkbenchState:
            return self._workbench

        def _ensure_worker_pool(self) -> _Pool:
            return self._pool

        def _workbench_store(self) -> Path:
            return store

    wb = WorkbenchState(repo)
    listed = await _RemoteSessions(_Shell(wb, _Pool()), repo).list(limit=20)
    assert [info.id for info in listed] == ["native-1", "header-only-1"]
    assert wb.sessions[native_session_key("native-1")].has_messages is True
    assert (
        wb.sessions[native_session_key("native-1")].conversation_bytes
        == session_store.session_path("native-1").stat().st_size
    )
    assert wb.sessions[native_session_key("header-only-1")].has_messages is False
    assert (
        wb.sessions[native_session_key("header-only-1")].conversation_bytes == (header_only / STORE_FILE).stat().st_size
    )

    # The direct-discovery fallback also reads the configured store rather than the default one.
    fallback_wb = WorkbenchState(repo)
    fallback = await _RemoteSessions(_Shell(fallback_wb, _Pool(fail=True)), repo).list(limit=20)
    assert {info.id for info in fallback} == {"native-1", "header-only-1"}
    assert fallback_wb.sessions[native_session_key("native-1")].has_messages is True
    assert (
        fallback_wb.sessions[native_session_key("native-1")].conversation_bytes
        == session_store.session_path("native-1").stat().st_size
    )
    assert fallback_wb.sessions[native_session_key("header-only-1")].has_messages is False
    assert (
        fallback_wb.sessions[native_session_key("header-only-1")].conversation_bytes
        == (header_only / STORE_FILE).stat().st_size
    )


class _RecordingSink(SessionSink):
    def __init__(self, wb: WorkbenchState) -> None:
        self.wb = wb

    def on_changed(self, session_key: str) -> None:
        return None

    def on_status(self, session_key: str, status: Any) -> None:
        if (sess := self.wb.sessions.get(session_key)) is not None:
            sess.status = status

    def on_session_bound(self, session_key: str, session_id: str) -> None:
        if (sess := self.wb.sessions.get(session_key)) is not None:
            sess.session_id = session_id

    def on_title(self, session_key: str, title: str) -> None:
        if (sess := self.wb.sessions.get(session_key)) is not None:
            sess.title = title

    def on_usage(self, session_key: str, usage: Any) -> None:
        return None

    def on_tasks(self, session_key: str, items: tuple[tuple[str, str], ...]) -> None:
        return None

    def on_approval(self, session_key: str, request: PendingApproval | None) -> None:
        return None

    def on_question(self, session_key: str, request: PendingQuestion | None) -> None:
        return None

    def on_commands(self, harness_id: str, commands: Any) -> None:
        return None

    def on_finished(self, session_key: str, completed: bool, outcome: str, usage: Any) -> None:
        del completed, outcome, usage
        if (sess := self.wb.sessions.get(session_key)) is not None:
            sess.status = "idle"
            sess.unread = True


class _ScriptedCleanTransport(StdioTransport):
    def __init__(self, gate: asyncio.Event, name_titles: list[str | None] | None = None) -> None:
        self._outbound: asyncio.Queue[bytes] = asyncio.Queue()
        self._gate = gate
        self._name_titles = list(name_titles) if name_titles is not None else None
        self.name_calls = 0

    async def start(self) -> None:
        return None

    async def write_line(self, payload: bytes) -> None:
        req = json.loads(payload.decode("utf-8"))
        req_id = req["id"]
        path = req["params"]["path"]
        if path == "/sessions":
            self._push({"jsonrpc": "2.0", "id": req_id, "result": {"status": 201, "body": {"id": "nat-1"}}})
        elif path.startswith("/sessions/current/name"):
            title: str | None = "Auto Named"
            if self._name_titles is not None:
                title = self._name_titles[min(self.name_calls, len(self._name_titles) - 1)]
            self.name_calls += 1
            body: dict[str, Any] = {"id": "nat-1"}
            if title is not None:
                body["title"] = title
            self._push({"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": body}})
        elif path == "/prompts":
            asyncio.create_task(self._stream(req_id))
        else:
            self._push({"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {}}})

    async def _stream(self, req_id: int) -> None:
        await self._gate.wait()
        for frame in (
            {
                "jsonrpc": "2.0",
                "method": "event",
                "params": {"id": req_id, "event": "event", "data": {"type": "text_delta", "text": "native reply"}},
            },
            {
                "jsonrpc": "2.0",
                "method": "event",
                "params": {
                    "id": req_id,
                    "event": "result",
                    "data": {"text": "native reply", "usage": {"input_tokens": 1, "output_tokens": 2}},
                },
            },
            {"jsonrpc": "2.0", "id": req_id, "result": {"status": 200}},
        ):
            self._push(frame)

    def _push(self, obj: dict[str, Any]) -> None:
        self._outbound.put_nowait((json.dumps(obj) + "\n").encode("utf-8"))

    async def read_line(self) -> bytes:
        return await self._outbound.get()

    async def close(self) -> None:
        self._gate.set()
        self._outbound.put_nowait(b"")


class _FakeForegroundSession:
    def __init__(self, gate: asyncio.Event) -> None:
        self.id = "ext-codex-1"
        self._gate = gate

    async def prompt(self, prompt: Any, *, on_event: Any, **_: Any) -> TurnEnd:
        del prompt
        await self._gate.wait()
        on_event(AssistantText("codex reply"))
        return TurnEnd(text="codex reply", interrupted=False, error=None, telemetry=None)

    async def close(self) -> None:
        return None


async def test_mixed_native_and_external_concurrent_execution(tmp_path: Path):
    from zettcode.app.agent.conversation.transcript import Transcript

    ws = tmp_path.resolve()
    wb = WorkbenchState(ws)
    sink = _RecordingSink(wb)
    native_gate = asyncio.Event()
    ext_gate = asyncio.Event()
    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _ScriptedCleanTransport(native_gate))

    t_native = Transcript()
    t_ext = Transcript()
    wb.add_session(TuiSessionState("s-nat", ws, title="Native", runtime_kind="native", transcript=t_native))
    wb.add_session(
        TuiSessionState("s-ext", ws, title="Codex", runtime_kind="external", harness_id="codex", transcript=t_ext)
    )

    d_native = NativeServerDriver("s-nat", ws, t_native, pool, sink)
    d_ext = ExternalSessionDriver(
        "s-ext",
        ws,
        "codex",
        "gpt-5-codex",
        t_ext,
        sink,
        session=_FakeForegroundSession(ext_gate),  # type: ignore[arg-type]
    )

    native_task = asyncio.create_task(d_native.send_prompt("hello native"))
    ext_task = asyncio.create_task(d_ext.send_prompt("hello codex"))
    await asyncio.sleep(0.02)

    # Both native and external sessions work concurrently under the same workspace.
    assert wb.global_summary() == (0, 2, 0)
    native_gate.set()
    ext_gate.set()
    await asyncio.gather(native_task, ext_task)

    assert wb.global_summary() == (0, 0, 2)
    native_text = "\n".join(str(entry) for entry in t_native.entries)
    ext_text = "\n".join(str(entry) for entry in t_ext.entries)
    assert "native reply" in native_text and "codex reply" not in native_text
    assert "codex reply" in ext_text and "native reply" not in ext_text

    await pool.close_all()


async def test_secondary_first_prompt_names_the_session_from_the_worker(tmp_path: Path, monkeypatch):
    """A secondary native session gets a model title from its first message, not only a manual /title."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    gate = asyncio.Event()
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app._worker_pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _ScriptedCleanTransport(gate))
    app.app.resize(120, 30)
    app.app.mount()

    app.app.dispatch(KeyEvent(key="ctrl_x"))
    app.app.dispatch(KeyEvent(key="n"))
    sec = app._workbench.active_session()
    assert sec is not None and not sec.is_primary_local
    assert sec.title == "New session"

    assert app.submit("first user message") is True
    await asyncio.sleep(0.05)
    gate.set()
    if sec.title_task is not None:
        await asyncio.wait_for(sec.title_task, 2.0)
    if sec.run_task is not None:
        await asyncio.wait_for(sec.run_task, 2.0)

    assert sec.title == "Auto Named"
    await app._stop_workbench()


async def test_secondary_title_retries_at_completion_after_the_first_attempt_returns_none(tmp_path: Path, monkeypatch):
    """A failed/raced first naming attempt is retried when the turn settles."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    gate = asyncio.Event()
    transport = _ScriptedCleanTransport(gate, name_titles=[None, "Auto Named"])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app._worker_pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: transport)
    app.app.resize(120, 30)
    app.app.mount()

    app.app.dispatch(KeyEvent(key="ctrl_x"))
    app.app.dispatch(KeyEvent(key="n"))
    sec = app._workbench.active_session()
    assert sec is not None and not sec.is_primary_local

    assert app.submit("first user message") is True
    for _ in range(100):
        await asyncio.sleep(0.01)
        if transport.name_calls >= 1:
            break
    assert transport.name_calls == 1
    assert sec.auto_title_pending is True

    gate.set()
    for _ in range(200):
        await asyncio.sleep(0.01)
        if sec.title == "Auto Named":
            break

    assert sec.title == "Auto Named"
    assert transport.name_calls == 2
    assert sec.auto_title_pending is False
    await app._stop_workbench()


async def test_secondary_clear_keeps_the_session_title_and_context(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:sec-clear",
        workspace=tmp_path.resolve(),
        runtime_kind="native",
        session_id="sec-clear",
        title="Old title",
        status="idle",
    )
    sec.transcript.notice("visible turn")
    wb.add_session(sec)
    app._switch_active_view(sec)
    driver = object()
    sec.driver = driver  # type: ignore[assignment]

    assert app.submit("/clear") is True

    assert sec.session_id == "sec-clear" and sec.key == "native:sec-clear"
    assert sec.title == "Old title"
    assert sec.driver is driver, "/clear must not close the session's driver"
    assert not sec.transcript.entries
    await app._stop_workbench()
    await app._stop_workbench()


async def test_opening_sidebar_and_new_session_prewarm_worker_before_first_prompt(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    spawned: list[Path] = []
    release = asyncio.Event()

    def factory(ws: Path, _cfg: Any) -> StdioTransport:
        spawned.append(ws)
        return _ScriptedCleanTransport(release)

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app._worker_pool = WorkspaceWorkerPool(transport_factory=factory)
    app.app.resize(120, 30)
    app.app.mount()

    # Nothing spawned while sidebar stays hidden.
    assert spawned == []

    # Opening sidebar immediately pre-warms the primary workspace's stdio worker.
    app.app.dispatch(KeyEvent(key="s", alt=True))
    await asyncio.sleep(0.02)
    assert spawned == [app.client.workspace.expanduser().resolve()]

    # Clicking a sidebar item then moving the pointer idly (DECSET 1003) must NOT drag-select or resize.
    app.app.dispatch(MouseEvent(x=4, y=1, action=MouseAction.DOWN, button=0))
    app.app.dispatch(MouseEvent(x=4, y=1, action=MouseAction.UP, button=0))
    app.app.dispatch(MouseEvent(x=50, y=5, action=MouseAction.MOVE, button=3))
    assert app.app.screen_selection_text() == ""
    assert app._workbench is not None and app._workbench.sidebar_width == 28

    # Dragging the divider resizes sidebar width, updates OSC 22 pointer shape, and persists into workspaces.json.
    control_sequences: list[str] = []
    app.app.set_control_handler(control_sequences.append)
    _canvas_text(app)
    divider = app._sidebar_vrule.child
    assert divider is not None
    divider_x = divider.rect.x
    app.app.dispatch(MouseEvent(x=divider_x, y=5, action=MouseAction.MOVE, button=0))
    assert divider._hovered is True
    assert "\x1b]22;ew-resize\x1b\\" in control_sequences
    app.app.dispatch(MouseEvent(x=divider_x + 4, y=5, action=MouseAction.MOVE, button=0))
    assert divider._hovered is False
    assert control_sequences[-1] == "\x1b]22;\x1b\\"
    app.app.dispatch(MouseEvent(x=divider_x, y=5, action=MouseAction.DOWN, button=0))
    app.app.dispatch(MouseEvent(x=36, y=5, action=MouseAction.MOVE, button=0))
    app.app.dispatch(MouseEvent(x=36, y=5, action=MouseAction.UP, button=0))
    assert app._workbench is not None and app._workbench.sidebar_width == 36
    saved_width = json.loads((tmp_path / "workspaces.json").read_text(encoding="utf-8"))["sidebar_width"]
    assert saved_width == 36

    # Adding a second workspace and opening a new native draft pre-warms that workspace too and puts it on top!
    repo_b = (tmp_path / "repo-b").resolve()
    repo_b.mkdir()
    app._workbench_new_session(repo_b)
    await asyncio.sleep(0.02)
    assert repo_b in spawned
    assert app._worker_pool.get(repo_b) is not None
    app.app.dispatch(KeyEvent(key="escape"))
    assert app._workbench.ordered_workspaces()[0] == repo_b

    # Resizing terminal narrow hides sidebar, returns focus, and clears DECSET 1003h / divider state.
    if not app._sidebar_visible:
        app.app.dispatch(KeyEvent(key="ctrl_backslash"))
    assert app._sidebar_visible is True
    assert app._sidebar is not None
    list_y, _ = app._sidebar._list_bounds()
    ws_idx = next(idx for idx, row in enumerate(app._sidebar.build_rows()) if row.kind == "workspace")
    app.app.dispatch(MouseEvent(x=1, y=list_y + ws_idx, action=MouseAction.MOVE, button=3))
    assert app._sidebar._hovered is True and app._workbench.sort_frozen is True
    # Moving pointer out onto transcript clears sidebar hover & sort freeze immediately.
    app.app.dispatch(MouseEvent(x=60, y=5, action=MouseAction.MOVE, button=3))
    assert app._sidebar._hovered is False and app._workbench.sort_frozen is False

    app.app.resize(80, 30)
    assert app._sidebar_slot_width(30) == 0
    assert app.app.focused_widget() is app.composer
    assert "\x1b[?1003l\x1b[?1002h" in control_sequences
    assert divider._hovered is False and divider._dragging is False

    release.set()
    await app._stop_workbench()


def test_sidebar_incremental_more_less_and_quick_fold(tmp_path: Path):
    repo_a = (tmp_path / "alpha").resolve()
    repo_b = (tmp_path / "beta").resolve()
    wb = WorkbenchState(repo_a)
    wb.ensure_workspace(repo_b)
    for idx in range(9):
        wb.add_session(TuiSessionState(f"a{idx}", repo_a, title=f"Task {idx}", last_activity_at=float(idx)))
    wb.add_session(TuiSessionState("b0", repo_b, title="Beta task", last_activity_at=100.0))

    collapsed_all = False

    def _fold_all() -> None:
        nonlocal collapsed_all
        collapsed_all = True
        for entry in wb.workspaces.values():
            entry.collapsed = True

    sidebar = WorkspaceSidebar(
        wb,
        on_activate=lambda _k: None,
        on_new_session=lambda _ws: None,
        on_toggle_collapse=lambda ws: setattr(wb.workspaces[ws], "collapsed", not wb.workspaces[ws].collapsed),
        on_toggle_show_all=lambda ws: wb.expand_workspace_history(ws),
        on_collapse_history=lambda ws: wb.collapse_workspace_history(ws),
        on_collapse_all=_fold_all,
        on_toggle_pin_workspace=lambda _ws: None,
        on_toggle_pin_session=lambda _k: None,
        on_close_session=lambda _k: None,
        on_add_workspace=lambda: None,
        on_leave=lambda: None,
    )
    h = Harness(sidebar, width=28, height=18)
    h.focus(sidebar)
    rows = sidebar.build_rows()
    assert any(r.kind == "more" and r.hidden_count == 4 for r in rows)
    assert not any(r.kind == "less" for r in rows)

    # Trigger "+4 more" -> reveals all remaining 4 AND adds "− Show less".
    more_row = next(r for r in rows if r.kind == "more")
    sidebar._trigger_row(more_row)
    rows_expanded = sidebar.build_rows()
    assert not any(r.kind == "more" for r in rows_expanded)
    assert any(r.kind == "less" and r.workspace == repo_a for r in rows_expanded)

    # Trigger "− Show less" -> collapses back to 5 visible sessions.
    less_row = next(r for r in rows_expanded if r.kind == "less")
    sidebar._trigger_row(less_row)
    assert any(r.kind == "more" and r.hidden_count == 4 for r in sidebar.build_rows())

    # Pressing 'c' folds the selected workspace (repo_a) in one keystroke; 'a' folds all workspaces.
    h.dispatch(KeyEvent(key="down"))
    h.dispatch(KeyEvent(key="c"))
    assert wb.workspaces[repo_a].collapsed is True
    assert wb.workspaces[repo_b].collapsed is False
    h.dispatch(KeyEvent(key="a"))
    assert collapsed_all is True
    assert wb.workspaces[repo_b].collapsed is True

    # Locked sessions show [ro] badge in the sidebar.
    wb.workspaces[repo_b].collapsed = False
    wb.sessions["b0"].locked = True
    assert "[ro]" in h.render().text


async def test_secondary_session_supports_global_and_session_commands(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])

    from datetime import date, timedelta

    today = date.today()
    old_day = today - timedelta(days=40)
    stamp = f"{today.isoformat()}T00:00:00+00:00"
    old_totals = {
        "requests": 1,
        "input_tokens": 500,
        "output_tokens": 50,
        "cache_read_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 550,
        "cache_share": None,
    }
    today_totals = {
        "requests": 2,
        "input_tokens": 1300,
        "output_tokens": 130,
        "cache_read_tokens": 700,
        "cache_write_tokens": 90,
        "reasoning_tokens": 0,
        "total_tokens": 1430,
        "cache_share": 700 / 1300,
        "duration_ns": 3_000_000_000,
        "timed_output_tokens": 150,
        "timed_duration_ns": 2_000_000_000,
        "ttft_ns_sum": 1_000_000_000,
        "ttft_count": 2,
    }
    total_totals = {
        "requests": 3,
        "input_tokens": 1800,
        "output_tokens": 180,
        "cache_read_tokens": 700,
        "cache_write_tokens": 90,
        "reasoning_tokens": 0,
        "total_tokens": 1980,
        "cache_share": 700 / 1800,
        "duration_ns": 3_000_000_000,
        "timed_output_tokens": 150,
        "timed_duration_ns": 2_000_000_000,
        "ttft_ns_sum": 1_000_000_000,
        "ttft_count": 2,
    }
    days_payload = [
        {
            "day": old_day.isoformat(),
            "tokens": old_totals,
            "models": [{"model": "old-model", "tokens": old_totals}],
            "workspaces": [{"workspace": "/tmp/ws-sec", "tokens": old_totals}],
            "hours": [{"hour": 10, "tokens": 550}],
        },
        {
            "day": today.isoformat(),
            "tokens": today_totals,
            "models": [{"model": "fake-model", "tokens": today_totals}],
            "workspaces": [{"workspace": "/tmp/ws-sec", "tokens": today_totals}],
            "hours": [{"hour": 12, "tokens": 1430}],
        },
    ]
    session_payload = {
        "id": "sec-1",
        "title": "Custom Title",
        "started": "2026-12-18T00:00:00+00:00",
        "updated": "2026-12-18T00:01:00+00:00",
        "tokens": total_totals,
        "models": ["fake-model", "old-model"],
        "entries": 4,
        "workspace": "/tmp/ws-sec",
        "days": days_payload,
    }
    ledger_payload = {
        "sessions": [session_payload],
        "models": [{"model": "fake-model", "tokens": total_totals}],
        "days": days_payload,
        "total": total_totals,
    }
    global_payload = {
        "workspaces": [
            {
                "workspace": "/tmp/ws-sec",
                "sessions": 1,
                "started": stamp,
                "updated": stamp,
                "tokens": total_totals,
                "models": ["fake-model"],
                "model_totals": [{"model": "fake-model", "tokens": total_totals}],
                "days": days_payload,
            }
        ],
        "sessions": [session_payload],
        "models": [{"model": "fake-model", "tokens": total_totals}],
        "days": days_payload,
        "total": total_totals,
    }

    class _CmdTransport(StdioTransport):
        def __init__(self) -> None:
            self._outbound: asyncio.Queue[bytes] = asyncio.Queue()

        async def start(self) -> None:
            return None

        async def write_line(self, payload: bytes) -> None:
            req = json.loads(payload.decode("utf-8"))
            req_id = req["id"]
            if req.get("method") == "cancel":
                self._outbound.put_nowait(
                    (json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"cancelled": True}}) + "\n").encode("utf-8")
                )
                return
            full_path = req["params"]["path"]
            path = full_path.partition("?")[0]
            if path == "/sessions":
                body: Any = {"id": "sec-1"}
            elif path == "/sessions/current/context":
                body = {
                    "used": 1200,
                    "window": 10000,
                    "measured_by": "tokenizer",
                    "shares": [{"name": "Messages", "tokens": 1200, "items": 2}],
                }
            elif path == "/sessions/current/export":
                body = "<html><body>exported</body></html>"
            elif path == "/sessions/current/fork":
                body = {"id": "sec-fork-1", "title": "Forked Title"}
            elif path == "/sessions/current/nodes":
                body = {
                    "nodes": [
                        {
                            "id": "msg-u1",
                            "parent_id": None,
                            "message": {"role": "user", "text": "First prompt"},
                            "active": None,
                            "in_context": True,
                            "created_at": "2026-12-18T00:00:00+00:00",
                        },
                        {
                            "id": "msg-a1",
                            "parent_id": "msg-u1",
                            "message": {"role": "assistant", "text": "First answer"},
                            "active": None,
                            "in_context": True,
                            "created_at": "2026-12-18T00:00:01+00:00",
                        },
                        {
                            "id": "msg-u2",
                            "parent_id": "msg-a1",
                            "message": {"role": "user", "text": "Second prompt to rewind"},
                            "active": None,
                            "in_context": True,
                            "created_at": "2026-12-18T00:00:02+00:00",
                        },
                    ],
                    "cursor": None,
                }
            elif path == "/sessions/current/nodes/msg-u2":
                body = {
                    "id": "msg-u2",
                    "parent_id": "msg-a1",
                    "message": {"role": "user", "text": "Second prompt to rewind"},
                    "active": None,
                    "in_context": True,
                    "created_at": "2026-12-18T00:00:02+00:00",
                }
            elif path == "/sessions/current/rewind":
                body = {"changed": True}
            elif path == "/sessions/current/history":
                body = {
                    "messages": [
                        {"role": "user", "text": "First prompt"},
                        {"role": "assistant", "text": "First answer"},
                    ]
                }
            elif path == "/usage/ledger":
                body = ledger_payload
            elif path == "/usage/global":
                body = global_payload
            elif path == "/sessions/current/ask/stream":
                self._outbound.put_nowait(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "event",
                                "params": {"id": req_id, "event": "text_delta", "data": {"text": "Quick answer"}},
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )
                self._outbound.put_nowait(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "event",
                                "params": {"id": req_id, "event": "result", "data": {"text": "Quick answer"}},
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )
                body = None
            else:
                body = {"ok": True}
            self._outbound.put_nowait(
                (json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": body}}) + "\n").encode(
                    "utf-8"
                )
            )

        async def read_line(self) -> bytes:
            return await self._outbound.get()

        async def close(self) -> None:
            self._outbound.put_nowait(b"")

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app._worker_pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _CmdTransport())
    app.app.resize(120, 30)
    app.app.mount()

    app.app.dispatch(KeyEvent(key="ctrl_x"))
    app.app.dispatch(KeyEvent(key="n"))
    assert app._workbench is not None
    sec = app._workbench.active_session()
    assert sec is not None and not sec.is_primary_local
    sec.session_id = "sec-1"
    app._workbench.rekey_session(sec.key, "native:sec-1", session_id="sec-1")

    async def _wait_for(predicate: Callable[[], bool], *, timeout: float = 2.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not predicate():
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.02)

    # Global UI commands (/help, /sidebar) work natively inside a secondary session.
    assert app.submit("/help") is True
    await _wait_for(
        lambda: any(
            "**Keys**" in getattr(e, "text", "") or "**Keys**" in str(getattr(e, "markdown", ""))
            for e in sec.transcript.entries
        )
    )
    assert any(
        "**Keys**" in getattr(e, "text", "") or "**Keys**" in str(getattr(e, "markdown", ""))
        for e in sec.transcript.entries
    )
    assert app.submit("/sidebar") is True
    await _wait_for(lambda: app._sidebar_visible is True)
    assert app._sidebar_visible is True

    # /title and /context work against the secondary session via real plugin handlers (ContextPage modal!).
    from zettcode.app.ui.widgets import EffortPage, ModelPage
    from zettcode.commands.context_page import ContextPage
    from zettcode.commands.rewind import RewindPage
    from zettcode.commands.usage_page import UsagePage

    assert app.submit("/title Custom Title") is True
    await _wait_for(lambda: sec.title == "Custom Title")
    assert sec.title == "Custom Title"
    sec.model = app.client.model.name
    assert app.submit("/context") is True
    await _wait_for(lambda: isinstance(app.app.screens.top.widget, ContextPage))
    page = app.app.screens.top.widget
    assert isinstance(page, ContextPage)
    assert page.percent == 80.0
    app.app.dispatch(KeyEvent(key="left"))
    app.app.dispatch(KeyEvent(key="enter"))
    await _wait_for(lambda: sec.compact_percents.get(sec.model) == 75.0)
    assert sec.compact_percents[sec.model] == 75.0
    assert app.submit("/context") is True
    await _wait_for(lambda: isinstance(app.app.screens.top.widget, ContextPage), timeout=4.0)
    page = app.app.screens.top.widget
    assert isinstance(page, ContextPage) and page.percent == 75.0
    app.app.dispatch(KeyEvent(key="escape"))

    # /usage runs the real UsageCommand plugin against the secondary workspace worker and opens UsagePage!
    assert app.submit("/usage") is True
    await _wait_for(lambda: isinstance(app.app.screens.top.widget, UsagePage))
    page = app.app.screens.top.widget
    assert isinstance(page, UsagePage), (
        f"expected UsagePage, got {type(page).__name__}; "
        f"toast={getattr(getattr(page, 'toast', None), 'message', None)}; "
        f"transcript={[getattr(entry, 'text', '') for entry in sec.transcript.entries]}"
    )
    assert page.ledger.sessions[0].workspace == "/tmp/ws-sec"
    assert page.ledger.sessions[0].tokens.cache_write_tokens == 90
    assert page.ledger.days[-1].hours == ((12, 1430),)
    from zettcode.sdk.translation import TIME_WINDOWS

    page.window_index = [key for key, _ in TIME_WINDOWS].index("today")
    today_view = page._effective_workspace_ledger()
    assert today_view.sessions[0].tokens.input_tokens == 1300
    assert today_view.sessions[0].tokens.cache_write_tokens == 90
    assert today_view.sessions[0].models == ("fake-model",)
    assert today_view.total.input_tokens == 1300
    app.app.dispatch(KeyEvent(key="escape"))

    # /usage all loads global usage from the remote workspace worker, not from the local store.
    assert app.submit("/usage all") is True
    await _wait_for(lambda: isinstance(app.app.screens.top.widget, UsagePage))
    all_page = app.app.screens.top.widget
    assert isinstance(all_page, UsagePage)
    assert all_page.global_ledger is not None
    assert all_page.global_ledger.workspaces[0].workspace == "/tmp/ws-sec"
    assert all_page.global_ledger.total.input_tokens == 1800
    app.app.dispatch(KeyEvent(key="escape"))

    # /rewind runs the real SessionCommands.rewind plugin, opens RewindPage, rewinds, and recalls prompt text!
    def _rewind_open() -> bool:
        panel = app.app.screens.top.widget
        return (
            any(isinstance(w, RewindPage) for w in (panel, *getattr(panel, "children", ())))
            or isinstance(app.app.focused_widget(), RewindPage)
            or any(type(c).__name__ == "RewindPage" for c in getattr(panel, "children", ()))
        )

    def _cmd_idle() -> bool:
        return sec.command_task is None or sec.command_task.done()

    assert app.submit("/rewind") is True
    await _wait_for(_rewind_open)
    assert _rewind_open()
    app.app.dispatch(KeyEvent(key="enter"))
    await _wait_for(lambda: app.composer.text == "Second prompt to rewind" and _cmd_idle())
    assert app.composer.text == "Second prompt to rewind"
    app.composer.set_text("")

    # /btw streams into the shared SideAnswerPanel popup.
    assert app.submit("/btw what is this?") is True
    await _wait_for(
        lambda: app.side_answer_panel.answer is not None and "Quick answer" in app.side_answer_panel.body.markdown.text
    )
    assert app.side_answer_panel.answer is not None
    assert "Quick answer" in app.side_answer_panel.body.markdown.text
    app.app.dispatch(KeyEvent(key="escape"))
    await _wait_for(_cmd_idle)

    # /export writes standalone HTML to the requested path.
    out_html = tmp_path / "chat.html"
    assert app.submit(f"/export {out_html}") is True
    await _wait_for(lambda: out_html.exists() and out_html.read_text(encoding="utf-8") != "" and _cmd_idle())
    assert out_html.read_text(encoding="utf-8") == "<html><body>exported</body></html>"

    # /effort opens real EffortPage rail popup and plays header effort animation on selection.
    def _effort_open() -> bool:
        top = app.app.screens.top.widget
        return any(type(child).__name__ == "EffortPage" for child in top.children) or any(
            isinstance(w, EffortPage) for w in [getattr(top, "child", None)]
        )

    assert app.submit("/effort") is True
    await _wait_for(_effort_open)
    assert _effort_open()
    app.app.dispatch(KeyEvent(key="escape"))
    assert app.submit("/effort high") is True
    await _wait_for(lambda: sec.effort == "high" and app._effort_animation is not None)
    assert sec.effort == "high"
    assert app._effort_animation is not None

    # /model opens real ModelPage popup for native secondary sessions.
    def _model_open() -> bool:
        panel = app.app.screens.top.widget
        return any(isinstance(w, ModelPage) for w in (getattr(panel, "child", None), *panel.children))

    assert app.submit("/model") is True
    await _wait_for(_model_open)
    assert _model_open()
    app.app.dispatch(KeyEvent(key="escape"))

    # Any future third-party TuiPlugin command returning a custom Widget works out-of-the-box in secondary sessions!
    from zettcode.plugin_api.commands import Command, CommandContext, CommandResult
    from zettcode.tui import Text

    seen_plugin_ctx: dict[str, Any] = {}

    async def _future_plugin(ctx: CommandContext) -> CommandResult:
        host = ctx.require_host()
        seen_plugin_ctx["session_id"] = host.client.session.id
        seen_plugin_ctx["workspace"] = host.client.workspace
        seen_plugin_ctx["is_remote"] = host.is_remote
        return CommandResult(widget=Text(f"Custom Plugin Widget: {ctx.argument}"))

    app.commands = (
        *app.commands,
        Command("/myplugin", "future plugin widget", "plugin", _future_plugin, when_busy="now"),
    )
    assert app.submit("/myplugin hello") is True
    await _wait_for(lambda: isinstance(app.app.screens.top.widget, Text))
    assert seen_plugin_ctx == {"session_id": "sec-1", "workspace": sec.workspace, "is_remote": True}
    assert isinstance(app.app.screens.top.widget, Text)
    app.app.dispatch(KeyEvent(key="escape"))

    # /fork creates a new forked session in the workbench and activates it.
    assert app.submit("/fork") is True
    await _wait_for(lambda: "native:sec-fork-1" in app._workbench.sessions)
    assert "native:sec-fork-1" in app._workbench.sessions
    app._request_activate(sec.key)
    await _wait_for(lambda: app._workbench.active_session() is sec)

    # /clear clears the visible transcript while continuing the same session and context.
    sec.transcript.notice("visible sentinel")
    sec.locked = True
    assert app.submit("/clear") is True
    assert sec.session_id == "sec-1" and not sec.key.startswith("draft:")
    assert sec.locked is True
    assert not sec.transcript.entries

    await app._stop_workbench()


async def test_sidebar_inline_rename_with_i_esc_and_enter(tmp_path: Path, monkeypatch):
    from zettcode.tui import TextEvent

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()

    # Open sidebar (focused on active primary session).
    app.app.dispatch(KeyEvent(key="ctrl_backslash"))
    assert app._sidebar_visible is True
    assert app._sidebar is not None
    assert app._workbench is not None
    primary = app._workbench.active_session()
    assert primary is not None
    original_title = primary.title

    # Move down with TextEvent("j") and back up with TextEvent("k") to verify printable keys work.
    app.app.dispatch(TextEvent(text="j"))
    app.app.dispatch(TextEvent(text="k"))

    # Select the session row explicitly, press `i` to start inline rename.
    app._sidebar._selected = ("session", primary.workspace, primary.key)
    app.app.dispatch(TextEvent(text="i"))
    assert app._sidebar.is_renaming is True

    # Type a draft title and press Esc to cancel — title must stay unchanged and focus stays in sidebar.
    app.app.dispatch(TextEvent(text="Temp Draft"))
    app.app.dispatch(KeyEvent(key="escape"))
    assert app._sidebar.is_renaming is False
    assert primary.title == original_title
    assert app.app.focused_widget() is app._sidebar

    # Press `i` again, type a Chinese + English title, press Enter to confirm.
    app.app.dispatch(TextEvent(text="i"))
    assert app._sidebar.is_renaming is True
    app.app.dispatch(TextEvent(text="架构重构 Plan"))
    app.app.dispatch(KeyEvent(key="enter"))
    assert app._sidebar.is_renaming is False
    assert primary.title == "架构重构 Plan"
    assert app._session_title == "架构重构 Plan"

    await app._stop_workbench()


async def test_keybinds_command_panel_live_rebind_and_persistence(tmp_path: Path, monkeypatch):
    from zettcode.app.ui.widgets import KeybindsPage

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    cfg = tmp_path / "config.toml"
    cfg.write_text('[[models]]\nmodel = "fake-model"\ntoken = "k"\n', encoding="utf-8")

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    monkeypatch.setattr(type(app.client), "config_file", property(lambda _self: cfg))
    app.app.resize(120, 30)
    app.app.mount()

    # Bare printable keys and Readline keys (e.g. j, ctrl+b, ctrl+k) are rejected so composer typing is never hijacked.
    assert app.submit("/keybinds toggle_sidebar j") is True
    await asyncio.sleep(0.02)
    assert app._keybinds["toggle_sidebar"] == "ctrl_backslash"
    assert app.submit("/keybinds toggle_sidebar ctrl+b") is True
    await asyncio.sleep(0.02)
    assert app._keybinds["toggle_sidebar"] == "ctrl_backslash"

    # Rebind toggle_sidebar via `/keybinds toggle_sidebar f2`.
    assert app.submit("/keybinds toggle_sidebar f2") is True
    await asyncio.sleep(0.02)
    assert app._keybinds["toggle_sidebar"] == "f2"
    assert 'toggle_sidebar = "f2"' in cfg.read_text(encoding="utf-8")

    # Old Ctrl+\ no longer toggles sidebar; new F2 toggles it!
    app.app.dispatch(KeyEvent(key="ctrl_backslash"))
    assert app._sidebar_visible is False
    app.app.dispatch(KeyEvent(key="f2"))
    assert app._sidebar_visible is True
    app.app.dispatch(KeyEvent(key="f2"))
    assert app._sidebar_visible is False

    # Open interactive `/keybinds` panel, press Enter to capture, press Ctrl+G to bind live, then Esc to close.
    assert app.submit("/keybinds") is True
    await asyncio.sleep(0.02)
    page = app.app.focused_widget()
    assert isinstance(page, KeybindsPage)
    from zettcode.keybinds import format_keybind_keys

    expected_prev = format_keybind_keys(("ctrl_shift_left",))
    assert app._keybind_label("prev_workbench_session") == expected_prev
    assert app._keybind_label("quick_workbench") == "Ctrl+X k"
    assert app._default_keybind_label("new_workbench_session") == "Ctrl+X n"
    assert app._keybind_label("jump_attention_session") == "Ctrl+X !"
    assert "(unbound)" not in expected_prev
    rendered = Harness(app=app.app).render().text
    assert expected_prev in rendered
    assert "Ctrl+X k" in rendered
    assert "Ctrl+X n" in rendered
    assert "Ctrl+X !" in rendered
    assert "English input method" in rendered
    app.app.dispatch(KeyEvent(key="enter"))
    assert page.capturing is True
    app.app.dispatch(KeyEvent(key="g", control=True))
    assert page.capturing is False
    assert app._keybinds["toggle_sidebar"] == "ctrl_g"
    app.app.dispatch(KeyEvent(key="escape"))
    assert app.app.screens.top is app.app.screens.base

    # Ctrl+G now toggles sidebar!
    app.app.dispatch(KeyEvent(key="g", control=True))
    assert app._sidebar_visible is True

    # `/keybinds reset` restores defaults.
    assert app.submit("/keybinds reset") is True
    await asyncio.sleep(0.02)
    assert app._keybinds["toggle_sidebar"] == "ctrl_backslash"
    saved = cfg.read_text(encoding="utf-8")
    assert 'prev_workbench_session = ""' not in saved
    assert 'next_workbench_session = ""' not in saved
    assert app._bound_custom_keys["prev_workbench_session"] == ("ctrl_shift_left",)

    # An explicit unbind is written as "none" and survives a reload.
    assert app.submit("/keybinds prev_workbench_session none") is True
    await asyncio.sleep(0.02)
    assert 'prev_workbench_session = "none"' in cfg.read_text(encoding="utf-8")
    assert app._bound_custom_keys["prev_workbench_session"] == ()

    await app._stop_workbench()


async def test_secondary_plain_command_routes_to_workspace_worker_rpc(tmp_path: Path, monkeypatch):
    """A headless ``ctx.commands`` plugin command runs inside the secondary workspace's worker via ``POST /commands``."""
    from zettcode.app.agent.worker_pool import StdioReply, StdioServerError
    from zettcode.app.plugins.loader import plain_commands
    from zettcode.app.ui.widgets import DocumentPage
    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.engine.plugins.commands import TextCommandResult
    from zettcode.engine.plugins.context import PluginContext

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws_other = tmp_path / "ws-plain"
    ws_other.mkdir()

    local_calls: list[str] = []
    ctx = PluginContext(ZettCodeConfig(workspace=tmp_path, models=(ModelConfig(model="fake-model", token="k"),)))
    ctx.commands.register(
        "/wsinfo",
        "inspect workspace state",
        lambda c: (local_calls.append(c.argument), TextCommandResult(message=f"local:{c.argument}"))[1],
    )
    ctx.commands.register(
        "/onlylocal",
        "fallback command not on worker",
        lambda c: (local_calls.append(f"local:{c.argument}"), TextCommandResult(message=f"fallback:{c.argument}"))[1],
    )
    adapted = plain_commands(ctx)

    worker_requests: list[tuple[str, str, object]] = []
    opened_sessions: list[str] = []

    class FakePlainWorker:
        async def open_session(self, session_id: str) -> dict[str, object]:
            opened_sessions.append(session_id)
            return {"id": session_id, "locked": False}

        async def request(self, method: str, path: str, body: object = None) -> StdioReply:
            worker_requests.append((method, path, body))
            if method == "POST" and path == "/commands/wsinfo":
                arg = body.get("argument", "") if isinstance(body, dict) else ""
                return StdioReply(
                    status=200,
                    body={
                        "message": f"worker-msg:{arg}",
                        "notification": "from worker",
                        "markdown": f"# Worker Report\n\narg={arg}",
                    },
                )
            if method == "POST" and path == "/commands/onlylocal":
                raise StdioServerError("No plugin registered /onlylocal", status=404, code="not_found")
            return StdioReply(status=200, body={})

    fake_worker = FakePlainWorker()

    class FakePool:
        async def acquire(self, workspace: Path) -> FakePlainWorker:
            return fake_worker

        async def close_all(self) -> None:
            return None

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app._worker_pool = FakePool()  # type: ignore[assignment]
    app.commands = (*app.commands, *adapted)
    app.app.resize(120, 30)
    app.app.mount()

    secondary = TuiSessionState(
        key="native:sess-plain-1",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        session_id="sess-plain-1",
        title="Plain Test",
        status="idle",
    )
    workbench = app._ensure_workbench()
    workbench.add_session(secondary)
    app._switch_active_view(secondary)

    # `/wsinfo` routes to the worker's `POST /commands/wsinfo` with explicit `session_id` (no open_session TOCTOU).
    assert app.submit("/wsinfo beta") is True
    await asyncio.sleep(0.05)
    assert opened_sessions == []
    assert ("POST", "/commands/wsinfo", {"argument": "beta", "session_id": "sess-plain-1"}) in worker_requests
    assert local_calls == []
    assert isinstance(app.app.focused_widget(), DocumentPage)
    app.close_page()

    # When the worker answers 404, the workbench falls back smoothly to the local handler.
    assert app.submit("/onlylocal gamma") is True
    await asyncio.sleep(0.05)
    assert ("POST", "/commands/onlylocal", {"argument": "gamma", "session_id": "sess-plain-1"}) in worker_requests
    assert local_calls == ["local:gamma"]

    await app._stop_workbench()


async def test_parked_approval_keeps_focus_on_activation_and_esc_stops_secondary(tmp_path: Path, monkeypatch):
    """H1 + H4 + H6: parked approval keeps modal focus; shell-global works while busy; Esc cancels secondary."""
    from zettcode.app.agent.session_driver import PendingApproval
    from zettcode.app.ui.widgets import ApprovalPage

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws_other = tmp_path / "ws-focus"
    ws_other.mkdir()

    cancelled: list[bool] = []

    class _BusyDriver:
        session_id = "s-busy"

        async def send_prompt(self, *a, **kw) -> None:
            return None

        async def steer(self, text: str) -> str | None:
            return None

        async def cancel(self) -> bool:
            cancelled.append(True)
            return True

        async def resolve_approval(self, pending, *, approve: bool, remember: bool = False, decision=None) -> bool:
            return True

        async def resolve_question(self, pending, *, answer=None, external_answers=None) -> bool:
            return True

        async def close(self) -> None:
            return None

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()

    sec = TuiSessionState(
        key="native:s-busy",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        session_id="s-busy",
        title="Busy Session",
        status="waiting_approval",
        driver=_BusyDriver(),  # type: ignore[arg-type]
    )
    sec.pending_approval = PendingApproval(
        session_key=sec.key,
        call_id="c-1",
        command="rm -rf /tmp/demo",
        work_dir=str(ws_other),
        remember_supported=True,
        kind="native",
    )
    wb = app._ensure_workbench()
    wb.add_session(sec)

    # H1: Activating a session with a parked approval focuses ApprovalPage, NOT composer.
    await app._workbench_activate(sec.key)
    assert isinstance(app.app.focused_widget(), ApprovalPage)
    app.close_page()

    # H4: Shell-global command (/sidebar) succeeds even while secondary session is working.
    sec.pending_approval = None
    sec.status = "working"
    app._busy = True
    assert app._sidebar_visible is False
    assert app.submit("/sidebar") is True
    await asyncio.sleep(0.02)
    assert app._sidebar_visible is True

    # H6: Pressing Esc cancels the running secondary session.
    app._focus_composer()
    app.app.dispatch(KeyEvent(key="escape"))
    await asyncio.sleep(0.02)
    assert cancelled == [True]

    await app._stop_workbench()


async def test_external_draft_rekey_failure_recovery_conflict_steal_and_collapse_toggle(tmp_path: Path, monkeypatch):
    """H7 + H8 + M1 + M7 + M14 regression checks."""
    import subprocess
    import sys

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()

    # H7: External draft rekeys cleanly to ext:<harness>:<id> on bind.
    wb = app._ensure_workbench()
    ext_draft = TuiSessionState(
        key="draft:99",
        workspace=tmp_path.resolve(),
        runtime_kind="external",
        harness_id="codex",
        model="gpt-5-codex",
        title="Codex Draft",
        status="idle",
    )
    wb.add_session(ext_draft)
    app._on_driver_session_bound("draft:99", "ext-123")
    assert "draft:99" not in wb.sessions
    assert "ext:codex:ext-123" in wb.sessions
    assert wb.sessions["ext:codex:ext-123"].session_id == "ext-123"

    # H8: Failing ForegroundSession.create does NOT leave UI permanently busy.
    from zettcode.sdk.external_session import ForegroundSession

    monkeypatch.setattr(
        ForegroundSession, "create", staticmethod(lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("no binary")))
    )
    ext_fail = TuiSessionState(
        key="draft:100",
        workspace=tmp_path.resolve(),
        runtime_kind="external",
        harness_id="codex",
        model="gpt-5-codex",
        title="Failing Draft",
        status="idle",
    )
    wb.add_session(ext_fail)
    app._switch_active_view(ext_fail)
    assert app.submit("hello") is True
    await asyncio.sleep(0.05)
    assert app._busy is False
    assert ext_fail.status == "idle"
    assert any("no binary" in getattr(e, "text", "") for e in ext_fail.transcript.entries)

    # M1: Binding toggle_sidebar to ctrl_o steals/unbinds toggle_tool_display so Ctrl+O toggles sidebar.
    app.rebind_key("toggle_sidebar", "ctrl_o", persist=False)
    assert app._keybinds["toggle_sidebar"] == "ctrl_o"
    assert app._keybinds["toggle_tool_display"] == ""
    app.app.dispatch(KeyEvent(key="o", control=True))
    assert app._sidebar_visible is True

    # M7: `_workbench_collapse_all` toggles both collapse-all and expand-all.
    ws_b = tmp_path / "ws-b"
    ws_b.mkdir()
    wb.ensure_workspace(ws_b)
    app._workbench_collapse_all()
    assert all(entry.collapsed for entry in wb.workspaces.values())
    app._workbench_collapse_all()
    assert all(not entry.collapsed for entry in wb.workspaces.values())

    # M14: Importing foreground.py does not eagerly import session_driver.
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, zettcode.app.ui.foreground; assert 'zettcode.app.agent.session_driver' not in sys.modules",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert probe.returncode == 0, probe.stderr

    await app._stop_workbench()


async def test_secondary_busy_steer_followup_parity_and_external_queue(tmp_path: Path, monkeypatch):
    """Secondary native busy opens SendKindPage, falls back to follow-up on steer failure, and drains on finish."""
    from zettcode.app.ui.widgets import SendKind, SendKindPage

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws_other = tmp_path / "ws-follow"
    ws_other.mkdir()

    sent_prompts: list[str] = []
    steer_calls: list[str] = []
    steer_return: list[str | None] = [None]

    class _FakeRunningDriver:
        def __init__(self, session_key: str, *, running: bool = True) -> None:
            self.session_key = session_key
            self.session_id = "s-follow"
            self.is_running = running

        async def send_prompt(self, text: str, parts=(), **_kw) -> None:
            sent_prompts.append(text)

        async def steer(self, text: str, parts=()) -> str | None:
            steer_calls.append(text)
            return steer_return[0]

        async def cancel(self) -> bool:
            return True

        async def resolve_approval(self, *a, **kw) -> bool:
            return True

        async def resolve_question(self, *a, **kw) -> bool:
            return True

        async def close(self) -> None:
            return None

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()

    sec = TuiSessionState(
        key="native:s-follow",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        session_id="s-follow",
        title="Working Secondary",
        status="working",
        driver=_FakeRunningDriver("native:s-follow", running=True),  # type: ignore[arg-type]
    )
    wb.add_session(sec)
    app._switch_active_view(sec)

    # 1. Submitting while secondary native is working opens SendKindPage (returns False to hold draft until chosen).
    app.composer.set_text("pivot now")
    assert app.submit("pivot now") is False
    top_widgets = [w for w in app.app.screens.top.widget.children]
    assert any(isinstance(w, SendKindPage) or any(isinstance(c, SendKindPage) for c in w.children) for w in top_widgets)

    # Choose STEER when driver.steer returns None -> must fall back to follow-up queue (never lose draft!).
    app._kind_chosen(
        SendKind.STEER,
        app._follow_ups[0]
        if app._follow_ups
        else __import__("zettcode.app.ui.followups", fromlist=["FollowUp"]).FollowUp("pivot now", ("pivot now",)),
    )
    await asyncio.sleep(0.02)
    assert steer_calls == ["pivot now"]
    assert [item.text for item in sec.follow_ups] == ["pivot now"]
    assert sec.steering == []

    # 2. Starting phase queues directly as follow-up without SendKindPage.
    sec.status = "starting"
    assert app.submit("after start") is True
    assert [item.text for item in sec.follow_ups] == ["pivot now", "after start"]

    # 3. Turn completion automatically sends the first queued follow-up!
    app._on_driver_finished(sec.key, True, "Processed for 1s", None)
    await asyncio.sleep(0.02)
    assert sent_prompts == ["pivot now"]
    assert [item.text for item in sec.follow_ups] == ["after start"]

    # 4. External session busy queues directly as follow-up and sends when turn completes.
    ext_prompts: list[str] = []

    class _FakeExtDriver(_FakeRunningDriver):
        async def send_prompt(self, text: str, parts=(), **_kw) -> None:
            ext_prompts.append(text)

    ext = TuiSessionState(
        key="ext:codex:e-1",
        workspace=ws_other.resolve(),
        runtime_kind="external",
        harness_id="codex",
        model="gpt-5-codex",
        session_id="e-1",
        title="External Busy",
        status="working",
        driver=_FakeExtDriver("ext:codex:e-1", running=True),  # type: ignore[arg-type]
    )
    wb.add_session(ext)
    app._switch_active_view(ext)
    assert app.submit("ext follow up") is True
    assert [item.text for item in ext.follow_ups] == ["ext follow up"]
    app._on_driver_finished(ext.key, True, "Processed for 1s", None)
    await asyncio.sleep(0.02)
    assert ext_prompts == ["ext follow up"]

    await app._stop_workbench()


async def test_secondary_compact_shows_compaction_row_queues_when_busy_and_lock_check_avoids_open(
    tmp_path: Path, monkeypatch
):
    """/compact in secondary shows compaction row + summary, queues while busy; lock check uses GET /sessions/current."""
    from zettcode.app.agent.worker_pool import StdioReply
    from zettcode.plugin_api.entries import EntryKind

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws_other = tmp_path / "ws-compact"
    ws_other.mkdir()

    calls: list[tuple[str, str, object]] = []

    class _FakeCompactWorker:
        usable = True

        async def current_session(self, session_id: str | None = None) -> dict[str, object]:
            calls.append(("GET", f"/sessions/current?session_id={session_id}", None))
            return {"id": session_id, "locked": False}

        async def open_session(self, session_id: str) -> dict[str, object]:
            raise AssertionError("lock inspection must not call open_session")

        async def patch_settings(self, **kwargs: object) -> dict[str, object]:
            calls.append(("PATCH", "/settings", kwargs))
            return {}

        async def request(self, method: str, path: str, body: object = None, *, timeout: float | None = 60.0):
            calls.append((method, path, body))
            if path.startswith("/sessions/current/compact"):
                return StdioReply(
                    status=200,
                    body={"applied": True, "summary": "Key decisions preserved.", "compressed": 6, "kept": 2},
                )
            return StdioReply(status=200, body={})

    fake_worker = _FakeCompactWorker()

    class _FakePool:
        def get(self, workspace: Path):
            return fake_worker

        async def acquire(self, workspace: Path):
            return fake_worker

        async def close_all(self) -> None:
            return None

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app._worker_pool = _FakePool()  # type: ignore[assignment]
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()

    sec = TuiSessionState(
        key="native:s-cmp",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        session_id="s-cmp",
        title="Compact Target",
        status="idle",
    )
    wb.add_session(sec)

    # Activating calls GET /sessions/current (NOT open_session).
    await app._workbench_activate(sec.key)
    assert ("GET", "/sessions/current?session_id=s-cmp", None) in calls

    # Running /compact opens compaction entry, sends POST /sessions/current/compact, and renders summary.
    assert app.submit("/compact") is True
    await asyncio.sleep(0.05)
    assert any(method == "POST" and path == "/sessions/current/compact?session_id=s-cmp" for method, path, _ in calls)
    compactions = [e for e in sec.transcript.entries if e.kind is EntryKind.THINKING]
    assert len(compactions) == 1
    assert "Key decisions preserved." in getattr(compactions[0], "text", "")
    assert any("compressed 6 messages, kept 2" in getattr(e, "text", "") for e in sec.transcript.entries)

    # Running /compact while busy queues it instead of refusing, and drains on turn finish.
    calls.clear()
    sec.status = "working"
    assert app.submit("/compact") is True
    assert len(sec.queued_commands) == 1
    app._on_driver_finished(sec.key, True, "Processed for 1s", None)
    await asyncio.sleep(0.05)
    assert any(method == "POST" and path == "/sessions/current/compact?session_id=s-cmp" for method, path, _ in calls)

    await app._stop_workbench()


async def test_sync_secondary_lock_state_probe_closed_keeps_snapshot_metadata_and_checks_local_lock(
    tmp_path: Path, monkeypatch
):
    """An open=False probe leaves the lock to the local lock file and keeps loaded snapshot metadata.

    The probe answers the opposite of the local lock in both calls, so only rechecking the local file can produce
    the asserted lock state.
    """
    from zettcode.engine.storage import LOCK_FILE
    from zettcode.engine.storage.store import SessionStore
    from zettcode.filelock import SingletonLock
    from zettcode.sdk.types import Usage

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws = (tmp_path / "ws-state").resolve()
    ws.mkdir()
    store = tmp_path / "store"
    lock = SingletonLock(SessionStore(store, ws).session_dir("s-closed") / LOCK_FILE)

    class _ClosedWorker:
        usable = True

        def __init__(self) -> None:
            self.state_calls: list[str] = []

        async def session_state(self, session_id: str) -> dict[str, object]:
            self.state_calls.append(session_id)
            return {"id": session_id, "open": False, "locked": not lock.held}

        async def current_session(self, session_id: str | None = None) -> dict[str, object]:
            raise AssertionError("a closed state probe must not fall back to current_session")

    worker = _ClosedWorker()

    class _Pool:
        def get(self, workspace: Path):
            return worker

        async def close_all(self) -> None:
            return None

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.agent.runtime.config.store = store
    app._worker_pool = _Pool()  # type: ignore[assignment]
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:s-closed",
        workspace=ws,
        runtime_kind="native",
        session_id="s-closed",
        title="Closed Probe",
        status="idle",
        mode="bot",
        bot_id="bot-snapshot",
        usage=Usage(input_tokens=11, output_tokens=3, requests=2),
    )
    wb.add_session(sec)

    assert lock.acquire() is True
    try:
        await app._sync_secondary_lock(sec)
        assert sec.locked is True
    finally:
        lock.release()
    assert sec.mode == "bot" and sec.bot_id == "bot-snapshot"
    assert sec.usage.input_tokens == 11 and sec.usage.output_tokens == 3 and sec.usage.requests == 2

    await app._sync_secondary_lock(sec)
    assert sec.locked is False
    assert sec.mode == "bot" and sec.bot_id == "bot-snapshot"
    assert sec.usage.input_tokens == 11 and sec.usage.output_tokens == 3 and sec.usage.requests == 2
    assert worker.state_calls == ["s-closed", "s-closed"]
    await app._stop_workbench()


async def test_sync_secondary_lock_state_probe_open_applies_live_metadata_and_usage(tmp_path: Path, monkeypatch):
    from zettcode.sdk.types import Usage

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws = (tmp_path / "ws-live").resolve()
    ws.mkdir()

    class _LiveWorker:
        usable = True

        def __init__(self) -> None:
            self.state_calls: list[str] = []

        async def session_state(self, session_id: str) -> dict[str, object]:
            self.state_calls.append(session_id)
            return {
                "id": session_id,
                "open": True,
                "locked": True,
                "mode": "bot",
                "bot_id": "bot-live",
                "usage": {"input_tokens": 42, "output_tokens": 5, "requests": 2},
            }

        async def current_session(self, session_id: str | None = None) -> dict[str, object]:
            raise AssertionError("current_session must not be used when the state probe answers")

    worker = _LiveWorker()

    class _Pool:
        def get(self, workspace: Path):
            return worker

        async def close_all(self) -> None:
            return None

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app._worker_pool = _Pool()  # type: ignore[assignment]
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:s-live",
        workspace=ws,
        runtime_kind="native",
        session_id="s-live",
        title="Live Probe",
        status="idle",
        mode="general",
        usage=Usage(input_tokens=1),
    )
    wb.add_session(sec)
    app._switch_active_view(sec)

    await app._sync_secondary_lock(sec)

    assert sec.locked is True
    assert sec.mode == "bot" and sec.bot_id == "bot-live"
    assert sec.usage.input_tokens == 42 and sec.usage.output_tokens == 5 and sec.usage.requests == 2
    assert app._workbench is not None and app._workbench.active_session_key == sec.key
    assert app._usage.input_tokens == 42 and app._usage.output_tokens == 5 and app._usage.requests == 2
    assert worker.state_calls == ["s-live"]
    await app._stop_workbench()


async def test_sync_secondary_lock_ignores_usage_from_another_session_id(tmp_path: Path, monkeypatch):
    from zettcode.sdk.types import Usage

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws = (tmp_path / "ws-mismatch").resolve()
    ws.mkdir()

    class _OtherWorker:
        usable = True

        async def session_state(self, session_id: str) -> dict[str, object]:
            return {
                "id": "someone-else",
                "open": True,
                "locked": False,
                "mode": "bot",
                "bot_id": "bot-other",
                "usage": {"input_tokens": 99, "output_tokens": 9, "requests": 9},
            }

    worker = _OtherWorker()

    class _Pool:
        def get(self, workspace: Path):
            return worker

        async def close_all(self) -> None:
            return None

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app._worker_pool = _Pool()  # type: ignore[assignment]
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:s-mismatch",
        workspace=ws,
        runtime_kind="native",
        session_id="s-mismatch",
        title="Mismatch Probe",
        status="idle",
        usage=Usage(input_tokens=7, output_tokens=1, requests=1),
    )
    wb.add_session(sec)
    app._switch_active_view(sec)
    before_usage = app._usage

    await app._sync_secondary_lock(sec)

    assert sec.locked is False
    assert sec.mode == "bot" and sec.bot_id == "bot-other"
    assert sec.usage.input_tokens == 7 and sec.usage.output_tokens == 1 and sec.usage.requests == 1
    assert app._usage is before_usage
    await app._stop_workbench()


@pytest.mark.parametrize("probe", ["missing", "error", "empty"])
async def test_sync_secondary_lock_falls_back_to_current_session(tmp_path: Path, monkeypatch, probe: str):
    """Older workers without a usable state probe fall back to current_session and keep applying metadata."""
    from zettcode.sdk.types import Usage

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws = (tmp_path / "ws-legacy").resolve()
    ws.mkdir()

    class _LegacyWorker:
        usable = True

        def __init__(self) -> None:
            self.current_calls: list[str | None] = []

        async def current_session(self, session_id: str | None = None) -> dict[str, object]:
            self.current_calls.append(session_id)
            return {
                "id": session_id,
                "locked": False,
                "mode": "bot",
                "bot_id": "bot-legacy",
                "usage": {"input_tokens": 21, "output_tokens": 4, "requests": 1},
            }

    class _Missing(_LegacyWorker):
        pass

    class _Raising(_LegacyWorker):
        async def session_state(self, session_id: str) -> dict[str, object]:
            raise RuntimeError("404 No route")

    class _Empty(_LegacyWorker):
        async def session_state(self, session_id: str) -> dict[str, object]:
            return {}

    worker = {"missing": _Missing, "error": _Raising, "empty": _Empty}[probe]()

    class _Pool:
        def get(self, workspace: Path):
            return worker

        async def close_all(self) -> None:
            return None

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app._worker_pool = _Pool()  # type: ignore[assignment]
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:s-legacy",
        workspace=ws,
        runtime_kind="native",
        session_id="s-legacy",
        title="Legacy Probe",
        status="idle",
        usage=Usage(input_tokens=1),
    )
    wb.add_session(sec)

    await app._sync_secondary_lock(sec)

    assert worker.current_calls == ["s-legacy"]
    assert sec.locked is False
    assert sec.mode == "bot" and sec.bot_id == "bot-legacy"
    assert sec.usage.input_tokens == 21 and sec.usage.output_tokens == 4 and sec.usage.requests == 1
    await app._stop_workbench()


async def test_sync_secondary_lock_falls_back_to_raw_request_without_current_session(tmp_path: Path, monkeypatch):
    from zettcode.app.agent.worker_pool import StdioReply
    from zettcode.sdk.types import Usage

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws = (tmp_path / "ws-raw").resolve()
    ws.mkdir()

    class _RequestOnlyWorker:
        usable = True

        def __init__(self) -> None:
            self.calls: list[tuple[str, str, object]] = []

        async def request(self, method: str, path: str, body: object = None, *, timeout: float | None = 60.0):
            self.calls.append((method, path, body))
            return StdioReply(
                status=200,
                body={
                    "id": "s-raw",
                    "locked": False,
                    "mode": "bot",
                    "bot_id": "bot-raw",
                    "usage": {"input_tokens": 33, "output_tokens": 2, "requests": 1},
                },
            )

    worker = _RequestOnlyWorker()

    class _Pool:
        def get(self, workspace: Path):
            return worker

        async def close_all(self) -> None:
            return None

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app._worker_pool = _Pool()  # type: ignore[assignment]
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:s-raw",
        workspace=ws,
        runtime_kind="native",
        session_id="s-raw",
        title="Raw Probe",
        status="idle",
        usage=Usage(input_tokens=1),
    )
    wb.add_session(sec)

    await app._sync_secondary_lock(sec)

    assert worker.calls == [("GET", "/sessions/current?session_id=s-raw", None)]
    assert sec.locked is False
    assert sec.mode == "bot" and sec.bot_id == "bot-raw"
    assert sec.usage.input_tokens == 33 and sec.usage.output_tokens == 2 and sec.usage.requests == 1
    await app._stop_workbench()


async def test_secondary_model_matching_primary_reuses_it_without_building_the_model_list(tmp_path: Path, monkeypatch):
    from zettcode.sdk.client import Client

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    primary = app.model
    assert primary is not None
    built = 0
    original = Client.models

    def counting(self):
        nonlocal built
        built += 1
        return original.fget(self)

    monkeypatch.setattr(Client, "models", property(counting))
    ws = tmp_path.resolve()

    def secondary(model: str | None) -> TuiSessionState:
        return TuiSessionState(
            key=f"native:{model or 'default'}",
            workspace=ws,
            runtime_kind="native",
            session_id="s-model",
            model=model,
        )

    matched = app._session_model_info(secondary(primary.name))
    assert matched is not None and matched.name == primary.name
    assert built == 0, "matching the primary model must not build Client.models"

    other = app._session_model_info(secondary("GPT-4o"))
    assert other is not None and other.name == "GPT-4o" and other.active is False
    assert built == 1

    fallback = app._session_model_info(secondary(None))
    assert fallback is not None and fallback.name == primary.name
    assert built == 1

    external = TuiSessionState(
        key="ext:codex:e-model",
        workspace=ws,
        runtime_kind="external",
        harness_id="codex",
        model=primary.name,
    )
    assert app._session_model_info(external) is None
    assert built == 1
    await app._stop_workbench()


async def test_secondary_plugins_command_and_runtime_config_dataclass_replace(tmp_path: Path, monkeypatch):
    """/plugins works cleanly in secondary sessions and SecondaryCommandHost.agent.runtime.config is a real dataclass."""
    import dataclasses

    from zettcode.app.ui.secondary_host import SecondaryCommandHost
    from zettcode.commands.plugins_page import PluginsPage
    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.tui import walk

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws_primary = tmp_path / "primary"
    ws_primary.mkdir()
    ws_other = tmp_path / "ws-plugins"
    ws_other.mkdir()
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[[models]]\nmodel = "fake"\ntoken = "k"\n', encoding="utf-8")
    monkeypatch.setattr("zettcode.engine.plugins.switches.config_path", lambda: cfg_file)

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.agent.runtime.config = ZettCodeConfig(
        workspace=ws_primary,
        models=(ModelConfig(model="fake", token="k"),),
        plugins_file=tmp_path / "plugins.json",
    )
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()

    sec = TuiSessionState(
        key="native:s-plg",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        session_id="s-plg",
        title="Plugin Target",
        status="working",
    )
    wb.add_session(sec)
    app._switch_active_view(sec)

    # SecondaryCommandHost exposes a real dataclass config supporting dataclasses.replace() and write-back.
    host = SecondaryCommandHost(app, sec)
    sec_cfg = host.agent.runtime.config
    assert dataclasses.is_dataclass(sec_cfg)
    assert sec_cfg.workspace == ws_other.resolve()
    toggled = dataclasses.replace(sec_cfg, subagent_enabled=not sec_cfg.subagent_enabled)
    host.agent.runtime.config = toggled
    assert app.agent.runtime.config.subagent_enabled == toggled.subagent_enabled
    assert app.agent.runtime.config.workspace != ws_other.resolve()

    # /plugins opens PluginsPage even while secondary is busy, and applying a switch does not crash.
    assert app.submit("/plugins") is True
    await asyncio.sleep(0.05)
    page = next((w for w in walk(app.app.screens.top.widget) if isinstance(w, PluginsPage)), None)
    assert page is not None
    # Toggle the first switchable row and press Enter to apply.
    page.handle(KeyEvent(key="right"), app.app)
    page.handle(KeyEvent(key="enter"), app.app)
    await asyncio.sleep(0.05)
    assert app.app.screens.top is app.app.screens.base

    await app._stop_workbench()


async def test_secondary_btw_streams_live_and_isolates_per_session_answers(tmp_path: Path, monkeypatch):
    """P2.2: Secondary /btw streams ('event', {'type': 'text_delta'}) live and isolates answers per session."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws_other = tmp_path / "ws-btw"
    ws_other.mkdir()

    gate_a = asyncio.Event()
    gate_b = asyncio.Event()
    cancelled_sids: list[str] = []

    class _FakeSideWorker:
        usable = True

        async def ask_side_question_stream(self, question: str, *, session_id: str | None = None):
            if session_id == "s-a":
                yield ("event", {"type": "text_delta", "text": "live-A "})
                await gate_a.wait()
                yield ("event", {"type": "text_delta", "text": "tail-A"})
                yield ("result", {"text": "live-A tail-A"})
            else:
                yield ("event", {"type": "text_delta", "text": "live-B"})
                await gate_b.wait()
                yield ("result", {"text": "live-B"})

        async def cancel(self, session_id: str) -> bool:
            cancelled_sids.append(session_id)
            return True

    fake_worker = _FakeSideWorker()

    class _FakePool:
        def get(self, workspace: Path):
            return fake_worker

        async def acquire(self, workspace: Path):
            return fake_worker

        async def close_all(self) -> None:
            return None

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app._worker_pool = _FakePool()  # type: ignore[assignment]
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()

    sec_a = TuiSessionState(
        key="native:s-a",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        session_id="s-a",
        title="A",
        status="idle",
    )
    sec_b = TuiSessionState(
        key="native:s-b",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        session_id="s-b",
        title="B",
        status="idle",
    )
    wb.add_session(sec_a)
    wb.add_session(sec_b)

    # Start /btw on A; verify live streaming updates panel BEFORE result arrives.
    app._switch_active_view(sec_a)
    task_a = asyncio.create_task(app._workbench_side_question(sec_a, "what is A?"))
    await asyncio.sleep(0.03)
    assert app.side_answer_panel.answer is sec_a.side_answer
    assert "live-A " in app.side_answer_panel.body.markdown.text

    # Switch to B and start /btw on B; A must NOT be cancelled when receiving its next chunk!
    app._switch_active_view(sec_b)
    assert app.side_answer_panel.answer is None
    task_b = asyncio.create_task(app._workbench_side_question(sec_b, "what is B?"))
    await asyncio.sleep(0.03)
    assert app.side_answer_panel.answer is sec_b.side_answer
    assert "live-B" in app.side_answer_panel.body.markdown.text

    gate_a.set()
    gate_b.set()
    await asyncio.gather(task_a, task_b)
    assert cancelled_sids == []
    assert sec_a.side_answer is not None and sec_a.side_answer.body == "live-A tail-A"
    assert sec_b.side_answer is not None and sec_b.side_answer.body == "live-B"

    # Switching back to A restores A's SideAnswer in the panel.
    app._switch_active_view(sec_a)
    assert app.side_answer_panel.answer is sec_a.side_answer
    assert app.side_answer_panel.body.markdown.text == "live-A tail-A"

    await app._stop_workbench()


async def test_queued_non_turn_commands_drain_sequentially_sidebar_focus_and_secondary_model_caps(
    tmp_path: Path, monkeypatch
):
    """P2.3 + P2.4 + P2.5: Queued non-turn commands drain completely; sidebar owns keys; model caps follow secondary."""
    from zettcode.app.ui.followups import FollowUp
    from zettcode.plugin_api.commands import Command, CommandResult
    from zettcode.sdk.types import ModelInfo

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws_other = tmp_path / "ws-p2"
    ws_other.mkdir()

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()

    # P2.3: Queue two non-turn commands while secondary is working; both execute after the turn ends.
    ran: list[str] = []

    async def _non_turn_cmd(ctx) -> CommandResult:
        ran.append(ctx.argument)
        return CommandResult(message=f"ran:{ctx.argument}")

    app.commands = (*app.commands, Command("/note", "record note", "plugin", _non_turn_cmd, when_busy="queue"))
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:s-q",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        session_id="s-q",
        title="Queued Sec",
        status="working",
    )
    wb.add_session(sec)
    app._switch_active_view(sec)

    assert app.submit("/note first") is True
    assert app.submit("/note second") is True
    assert len(sec.queued_commands) == 2

    app._on_driver_finished(sec.key, True, "Processed for 1s", None)
    await asyncio.sleep(0.05)
    assert ran == ["first", "second"]

    # P2.4: Sidebar focus prevents composer completions / follow-up capture bindings from stealing Down/Enter.
    sec.follow_ups.append(FollowUp("queued msg", ("queued msg",)))
    app._follow_up_selected = 0
    app.composer.set_text("/mo")
    app._refresh_completions()
    assert app.completions.visible

    app._toggle_sidebar()
    app._focus_sidebar()
    assert app.app.focused_widget() is app._sidebar
    assert app._menu_open() is False
    assert app._follow_up_chosen() is False
    assert app._run_on_enter() is False
    assert app._accept_on_enter() is False
    # Pressing Down while sidebar is focused moves sidebar selection, not composer completions.
    selected_before = app._sidebar._selected
    app.app.dispatch(KeyEvent(key="down"))
    assert app._sidebar._selected != selected_before
    assert app.composer.text == "/mo"

    # P2.5: Secondary /effort and Ctrl-V image paste validate against secondary's model, not primary's.
    app._focus_composer()
    primary_model = ModelInfo(
        name="primary-vision",
        model="primary-vision",
        provider="openai",
        context_window=128_000,
        active=True,
        multimodal=True,
        efforts=("low", "high"),
    )
    secondary_model = ModelInfo(
        name="sec-text-only",
        model="sec-text-only",
        provider="openai",
        context_window=128_000,
        active=False,
        multimodal=False,
        efforts=("medium",),
    )
    monkeypatch.setattr(type(app.client), "models", property(lambda _self: (primary_model, secondary_model)))
    monkeypatch.setattr(type(app.client), "active_model", property(lambda _self: primary_model))
    sec.model = "sec-text-only"

    # Secondary model supports "medium" (primary does NOT) and rejects "high" (primary DOES).
    assert app._workbench_set_effort(sec, "high") is False
    assert app._workbench_set_effort(sec, "medium") is True
    assert sec.effort == "medium"

    # Ctrl-V paste on secondary checks secondary_model.multimodal (False), NOT primary_model.multimodal (True).
    monkeypatch.setattr("zettcode.app.ui.keys.copy_route", lambda: "system")
    monkeypatch.setattr("zettcode.app.ui.keys.read_image", lambda: (b"png", "image/png"))
    app._attach_image(KeyEvent(key="v", control=True), app.app)
    assert app.composer.images == {}
    assert any("sec-text-only does not take images" in getattr(e, "text", "") for e in sec.transcript.entries)

    await app._stop_workbench()


async def test_secondary_hub_command_opens_hub_page_with_read_only_client_surface(tmp_path: Path, monkeypatch):
    """/hub works in secondary sessions without AttributeError on _RemoteClient.peers/traffic_graph/sessions."""
    from zettcode.app.ui.secondary_host import SecondaryCommandHost
    from zettcode.commands.hub import HubPage
    from zettcode.tui import walk

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws_other = tmp_path / "ws-hub"
    ws_other.mkdir()

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()

    sec = TuiSessionState(
        key="native:s-hub",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        session_id="s-hub",
        title="Hub Secondary",
        status="idle",
    )
    wb.add_session(sec)
    app._switch_active_view(sec)

    host = SecondaryCommandHost(app, sec)
    assert host.client.peers() == ()
    assert host.client.handle == ""
    assert isinstance(await host.client.sessions.list(limit=10, repair=False), list)
    assert host.client.sessions.open_elsewhere("s-hub") is False

    # Running /hub in the secondary session opens HubPage cleanly without error.
    assert app.submit("/hub") is True
    await asyncio.sleep(0.08)
    page = next((w for w in walk(app.app.screens.top.widget) if isinstance(w, HubPage)), None)
    assert page is not None, (
        f"expected HubPage, transcript errors: {[getattr(e, 'text', '') for e in sec.transcript.entries]}"
    )
    app.close_page()

    await app._stop_workbench()


async def test_primary_command_writes_to_primary_transcript_after_switching_to_secondary(tmp_path: Path, monkeypatch):
    """P1.2: Primary commands (slow run and /new) write to primary's transcript even if user switched to secondary."""
    from zettcode.plugin_api.commands import Command, CommandResult

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws_other = tmp_path / "ws-p12"
    ws_other.mkdir()

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()

    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_recap(_ctx) -> CommandResult:
        async def _work() -> CommandResult:
            started.set()
            await release.wait()
            return CommandResult(message="primary recap body")

        return CommandResult(intro="Recapping", run=_work())

    app.commands = (*app.commands, Command("/slowrecap", "slow recap", "plugin", _slow_recap))
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:s-p12",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        session_id="s-p12",
        title="Secondary P12",
        status="idle",
    )
    sec.transcript.notice("secondary marker")
    wb.add_session(sec)

    # Start /slowrecap on primary, then switch to secondary while it runs.
    assert app.submit("/slowrecap") is True
    await started.wait()
    app._switch_active_view(sec)
    assert app.transcript is sec.transcript

    release.set()
    assert app._task is not None
    await app._task

    assert any("primary recap body" in getattr(e, "text", "") for e in app._primary_transcript.entries)
    assert not any("primary recap body" in getattr(e, "text", "") for e in sec.transcript.entries)
    assert any("secondary marker" in getattr(e, "text", "") for e in sec.transcript.entries)

    await app._stop_workbench()


async def test_cancelling_secondary_btw_never_calls_session_wide_runs_cancel(tmp_path: Path, monkeypatch):
    """P1.3: Closing/cancelling secondary /btw closes only its own stream and never calls worker.cancel(sid)."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws_other = tmp_path / "ws-p13"
    ws_other.mkdir()

    stream_entered = asyncio.Event()
    stream_closed = asyncio.Event()
    cancel_calls: list[str] = []

    class _FakeSideWorker:
        usable = True

        async def ask_side_question_stream(self, question: str, *, session_id: str | None = None):
            stream_entered.set()
            try:
                await asyncio.Event().wait()
                yield ("result", {"text": question})
            finally:
                stream_closed.set()

        async def cancel(self, session_id: str) -> bool:
            cancel_calls.append(session_id)
            return True

    fake_worker = _FakeSideWorker()

    class _FakePool:
        def get(self, workspace: Path):
            return fake_worker

        async def acquire(self, workspace: Path):
            return fake_worker

        async def close_all(self) -> None:
            return None

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app._worker_pool = _FakePool()  # type: ignore[assignment]
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:s-p13",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        session_id="s-p13",
        title="Side Cancel",
        status="idle",
    )
    wb.add_session(sec)
    app._switch_active_view(sec)

    side_coro = asyncio.create_task(app._workbench_side_question(sec, "hold me"))
    await stream_entered.wait()
    assert sec.side_task is not None
    assert app._workbench_cancel_active() is True
    await asyncio.wait_for(side_coro, timeout=2.0)
    assert stream_closed.is_set()
    assert cancel_calls == [], "cancelling /btw must never send session-wide /runs/cancel"

    await app._stop_workbench()


async def test_secondary_external_question_batch_and_approval_protocol_parity(tmp_path: Path, monkeypatch):
    """P2.3: External multi-question batch preserves option indices; native ApprovalChoice RUN_SAFE/RUN_AUTO escalates;
    external approval uses HarnessApprovalPage and forwards ApprovalDecision directly."""
    from zettcode.app.agent.session_driver import PendingApproval, PendingQuestion
    from zettcode.app.ui.widgets.harness_approval_page import HarnessApprovalPage
    from zettcode.app.ui.widgets.live_question_page import LiveQuestionPage
    from zettcode.harness import (
        ApprovalCapability,
        ApprovalDecision,
        ApprovalRequest,
        QuestionOption,
        QuestionRequest,
        UserQuestion,
    )
    from zettcode.tui import walk

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws_other = tmp_path / "ws-p23"
    ws_other.mkdir()

    resolved_questions: list[object] = []
    resolved_approvals: list[tuple[bool, bool, object]] = []

    class _FakeDriver:
        permission: str | None = "ask"
        approvals_mode: str = "ask"
        _synced_settings = None

        async def resolve_question(self, pending, *, answer=None, external_answers=None) -> bool:
            resolved_questions.append((answer, external_answers))
            return True

        async def resolve_approval(self, pending, *, approve: bool, remember: bool = False, decision=None) -> bool:
            resolved_approvals.append((approve, remember, decision))
            return True

        async def close(self) -> None:
            return None

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()

    # 1. External multi-question batch preserves option index tuples across all questions.
    ext = TuiSessionState(
        key="ext:codex:e-q",
        workspace=ws_other.resolve(),
        runtime_kind="external",
        harness_id="codex",
        session_id="e-q",
        title="Ext Q",
        status="waiting_question",
        driver=_FakeDriver(),  # type: ignore[arg-type]
    )
    wb.add_session(ext)
    app._switch_active_view(ext)

    q_req = QuestionRequest(
        session_id="e-q",
        request_id="req-1",
        questions=(
            UserQuestion(
                title="First",
                text="Pick A or B",
                options=(QuestionOption(label="Alpha"), QuestionOption(label="Beta")),
                allow_text=False,
            ),
            UserQuestion(
                title="Second",
                text="Pick X or Y",
                options=(QuestionOption(label="Xray"), QuestionOption(label="Yankee")),
                allow_text=False,
            ),
        ),
    )
    pending_q = PendingQuestion(
        session_key=ext.key,
        call_id="req-1",
        question="First",
        options=("Alpha", "Beta"),
        kind="external",
        harness_id="codex",
        external_request=q_req,
    )
    ext.pending_question = pending_q
    app._present_pending_question(pending_q)
    await asyncio.sleep(0.02)

    app.app.render()
    page1 = next((w for w in walk(app.app.screens.top.widget) if isinstance(w, LiveQuestionPage)), None)
    assert page1 is not None
    app.app.dispatch(KeyEvent(key="enter"))
    await asyncio.sleep(0.02)

    app.app.render()
    page2 = next((w for w in walk(app.app.screens.top.widget) if isinstance(w, LiveQuestionPage)), None)
    assert page2 is not None
    app.app.dispatch(KeyEvent(key="down"))
    app.app.dispatch(KeyEvent(key="enter"))
    await asyncio.sleep(0.02)

    assert resolved_questions == [(None, ((0,), (1,)))]

    # 2. External approval uses HarnessApprovalPage and delivers ApprovalDecision.FULL directly.
    ext_approval = PendingApproval(
        session_key=ext.key,
        call_id="ap-ext",
        command="git status",
        remember_supported=True,
        kind="external",
        harness_id="claude-code",
        external_request=ApprovalRequest(
            session_id="e-q", request_id="ap-ext", action="shell", details="git status", work_dir=str(ws_other)
        ),
        external_capability=ApprovalCapability.FULL,
    )
    app._present_pending_approval(ext_approval)
    h_page = next((w for w in walk(app.app.screens.top.widget) if isinstance(w, HarnessApprovalPage)), None)
    assert h_page is not None
    h_page.on_answer(ApprovalDecision.FULL)
    await asyncio.sleep(0.02)
    assert resolved_approvals[-1] == (True, False, ApprovalDecision.FULL)

    # 3. Native secondary approval RUN_SAFE / RUN_AUTO upgrades secondary session permission.
    sec = TuiSessionState(
        key="native:s-ap",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        session_id="s-ap",
        title="Native Ap",
        status="waiting_approval",
        driver=_FakeDriver(),  # type: ignore[arg-type]
    )
    wb.add_session(sec)
    app._switch_active_view(sec)
    nat_approval = PendingApproval(
        session_key=sec.key, call_id="ap-nat", command="ls -la", remember_supported=True, kind="native"
    )
    app._present_pending_approval(nat_approval)
    from zettcode.app.ui.widgets import ApprovalChoice, ApprovalPage

    a_page = next((w for w in walk(app.app.screens.top.widget) if isinstance(w, ApprovalPage)), None)
    assert a_page is not None
    a_page.on_choice(ApprovalChoice.RUN_AUTO)
    await asyncio.sleep(0.02)
    assert sec.permission == "full"
    assert resolved_approvals[-1][0] is True

    # Ctrl-C answers a native approval with abort instead of only popping its overlay.
    ctrl_c_approval = PendingApproval(
        session_key=sec.key, call_id="ap-nat-2", command="pwd", remember_supported=True, kind="native"
    )
    app._present_pending_approval(ctrl_c_approval)
    assert isinstance(app.app.focused_widget(), ApprovalPage)
    app.app.dispatch(KeyEvent(key="c", control=True))
    await asyncio.sleep(0.02)
    assert resolved_approvals[-1][0] is False
    assert resolved_approvals[-1][2] is ApprovalDecision.DENY
    assert app.app.screens.top is app.app.screens.base

    # Ctrl-C also declines a secondary native question and closes its modal.
    native_question = PendingQuestion(
        session_key=sec.key,
        call_id="q-nat",
        question="Proceed?",
        options=("Yes", "No"),
        kind="native",
    )
    sec.pending_question = native_question
    app._present_pending_question(native_question)
    assert app.app.screens.top.name == "ask"
    app.app.dispatch(KeyEvent(key="c", control=True))
    await asyncio.sleep(0.02)
    assert resolved_questions[-1] == (None, None)
    assert app.app.screens.top is app.app.screens.base

    await app._stop_workbench()


async def test_drain_respects_active_command_task_patch_binds_sid_pins_and_btw_restore_and_command_parity(
    tmp_path: Path, monkeypatch
):
    """P2.4 + P2.5 + P2.6: Active command_task is not overwritten; PATCH binds session_id before acquire;
    saved session pins apply after discovery; primary /btw survives workbench init; bare /harness & external /clear."""
    from zettcode.app.agent.workbench import WorkbenchState, load_workbench_prefs, save_workbench_prefs
    from zettcode.app.ui.widgets.side_answer import SideAnswer
    from zettcode.plugin_api.commands import Command, CommandResult

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws_other = tmp_path / "ws-p2456"
    ws_other.mkdir()

    # P2.5 (part 1): Session pins survive save -> load into empty WorkbenchState -> later session discovery.
    prefs_file = tmp_path / "prefs.json"
    wb1 = WorkbenchState(ws_other)
    wb1.add_session(TuiSessionState(key="native:s-pin", workspace=ws_other, session_id="s-pin", pinned=True))
    save_workbench_prefs(wb1, prefs_file)

    wb2 = WorkbenchState(ws_other)
    load_workbench_prefs(wb2, prefs_file)
    assert "native:s-pin" in wb2.pinned_session_keys
    discovered = wb2.add_session(TuiSessionState(key="native:s-pin", workspace=ws_other, session_id="s-pin"))
    assert discovered.pinned is True

    # P2.5 (part 2): Primary /btw started BEFORE _ensure_workbench() survives workbench initialization.
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    pre_answer = SideAnswer(question="early btw")
    app.side_answer_panel.set_answer(pre_answer)
    wb = app._ensure_workbench()
    primary = app._primary_session_state()
    assert primary is not None and primary.side_answer is pre_answer
    app._sync_primary_workbench()
    assert app._primary_session_state().side_answer is pre_answer  # type: ignore[union-attr]

    # P2.4 (part 1): _drain_secondary_after_work does not overwrite a running command_task.
    now_gate = asyncio.Event()
    queued_ran: list[str] = []

    async def _now_cmd(_ctx) -> CommandResult:
        await now_gate.wait()
        return CommandResult(message="now done")

    async def _queued_cmd(_ctx) -> CommandResult:
        queued_ran.append("queued")
        return CommandResult(message="queued done")

    cmd_now = Command("/nowcmd", "now", "plugin", _now_cmd, when_busy="now")
    cmd_q = Command("/qcmd", "q", "plugin", _queued_cmd, when_busy="queue")
    sec = TuiSessionState(
        key="native:s-drain",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        session_id="s-drain",
        title="Drain",
        status="working",
    )
    wb.add_session(sec)
    sec.command_task = asyncio.create_task(app._execute_workbench_command(sec, cmd_now, "", "/nowcmd"))
    running_task = sec.command_task
    sec.queued_commands.append((cmd_q, "", "/qcmd"))

    app._on_driver_finished(sec.key, True, "Processed for 1s", None)
    assert sec.command_task is running_task, "active command_task must not be overwritten"
    assert queued_ran == []
    now_gate.set()
    await running_task
    await asyncio.sleep(0.03)
    assert queued_ran == ["queued"]

    # P2.4 (part 2): _workbench_patch_worker_settings captures session_id before acquire and skips if session changed.
    acquire_entered = asyncio.Event()
    acquire_release = asyncio.Event()
    patched_payloads: list[dict[str, object]] = []

    class _SlowPool:
        def get(self, _ws: Path):
            return None

        async def acquire(self, _ws: Path):
            acquire_entered.set()
            await acquire_release.wait()

            class _W:
                usable = True

                async def request(self, _m: str, _p: str, body: dict[str, object]):
                    patched_payloads.append(body)
                    return object()

            return _W()

        async def close_all(self) -> None:
            return None

    app._worker_pool = _SlowPool()  # type: ignore[assignment]
    sec.session_id = "sid-A"
    patch_task = asyncio.create_task(app._workbench_patch_worker_settings(sec, effort="high"))
    await acquire_entered.wait()
    sec.session_id = "sid-B"
    acquire_release.set()
    await patch_task
    assert patched_payloads == [], "setting patch captured for sid-A must not be sent to sid-B"

    # P2.6: Bare /harness falls through to command handler; external /clear is refused without unbinding session.
    harness_calls: list[str] = []

    async def _harness_cmd(ctx) -> CommandResult:
        harness_calls.append(ctx.argument)
        return CommandResult(message="harness browser")

    app.commands = (
        *(c for c in app.commands if c.name != "/harness"),
        Command("/harness", "browse harnesses", "builtin", _harness_cmd),
    )
    app._switch_active_view(sec)
    assert app.submit("/harness") is True
    await asyncio.sleep(0.03)
    assert harness_calls == [""]

    ext = TuiSessionState(
        key="ext:codex:e-clr",
        workspace=ws_other.resolve(),
        runtime_kind="external",
        harness_id="codex",
        session_id="e-clr",
        title="Ext Clear",
        status="idle",
    )
    wb.add_session(ext)
    app._switch_active_view(ext)
    assert app.submit("/clear") is False
    assert ext.session_id == "e-clr"
    assert ext.key == "ext:codex:e-clr"
    assert app._flash is not None and "not available with codex" in app._flash[0].lower()

    await app._stop_workbench()


async def test_primary_continue_writes_to_primary_transcript_after_switching_to_secondary(tmp_path: Path, monkeypatch):
    """Primary /continue binds its target transcript before switching to a secondary session."""
    from zettcode.sdk.session import Session

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws_other = tmp_path / "ws-continue"
    ws_other.mkdir()
    entered = asyncio.Event()
    gate = asyncio.Event()

    async def resumable(_session):
        entered.set()
        await gate.wait()
        return None

    monkeypatch.setattr(Session, "resumable", resumable, raising=False)
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()

    async def _no_frame() -> None:
        return None

    async def _blocker() -> str:
        return "There is nothing to continue."

    monkeypatch.setattr(app, "wait_for_frame", _no_frame)
    monkeypatch.setattr(app.agent, "resume_blocker", _blocker, raising=False)
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:s-continue",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        session_id="s-continue",
        title="Secondary Continue",
        status="idle",
    )
    sec.transcript.notice("secondary marker")
    wb.add_session(sec)

    task = asyncio.create_task(app.run_continue())
    await entered.wait()
    app._switch_active_view(sec)
    gate.set()
    await task

    assert any("There is nothing to continue." in getattr(e, "text", "") for e in app._primary_transcript.entries)
    assert not any("There is nothing to continue." in getattr(e, "text", "") for e in sec.transcript.entries)
    assert any("secondary marker" in getattr(e, "text", "") for e in sec.transcript.entries)
    await app._stop_workbench()


async def test_sync_primary_workbench_same_key_preserves_unrebuilt_state(tmp_path: Path, monkeypatch):
    """Rebuilding the primary workbench entry in place keeps draft, scroll, lock and queue state."""
    from zettcode.plugin_api.commands import Command, CommandResult

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    app._ensure_workbench()
    primary = app._primary_session_state()
    assert primary is not None
    pending = PendingApproval(session_key=primary.key, call_id="c1", command="ls", kind="native")
    command = Command("/q", "queued", "plugin", lambda _ctx: CommandResult())

    primary.draft = "typed draft"
    primary.scroll_top = 7
    primary.follow_tail = False
    primary.unread = True
    primary.pending_approval = pending
    primary.status = "waiting_approval"
    primary.locked = True
    primary.permission = "safe"
    primary.queued_commands.append((command, "", "/q"))

    app._sync_primary_workbench()
    updated = app._primary_session_state()
    assert updated is not None and updated is not primary
    assert updated.draft == "typed draft"
    assert updated.scroll_top == 7
    assert updated.follow_tail is False
    assert updated.unread is True
    assert updated.pending_approval is pending
    assert updated.status == "waiting_approval"
    assert updated.locked is True
    assert updated.permission == "safe"
    assert updated.queued_commands == [(command, "", "/q")]
    await app._stop_workbench()


async def test_locked_secondary_refuses_permission_and_effort_changes(tmp_path: Path, monkeypatch):
    """A read-only secondary session does not mutate local settings or PATCH a locked session."""
    import pytest

    from zettcode.app.ui.secondary_host import SecondaryCommandHost

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws_other = tmp_path / "ws-locked-settings"
    ws_other.mkdir()
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:s-locked",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        session_id="s-locked",
        title="Locked",
        status="idle",
        locked=True,
        permission="ask",
        effort="low",
    )
    wb.add_session(sec)
    app._switch_active_view(sec)

    assert app._workbench_set_effort(sec, "high") is False
    assert sec.effort == "low"
    host = SecondaryCommandHost(app, sec)
    with pytest.raises(ValueError, match="read-only"):
        host.change_permission("full")
    with pytest.raises(ValueError, match="read-only"):
        host.change_effort("high")
    assert sec.permission == "ask"
    assert sec.effort == "low"
    await app._stop_workbench()


async def test_primary_continue_completion_keeps_secondary_state_and_ask_panel(tmp_path: Path, monkeypatch):
    """Completing a background primary /continue must not clear or close secondary UI state."""
    from contextlib import asynccontextmanager

    from zettcode.app.ui.shell import ASK_SCREEN
    from zettcode.sdk.session import Session
    from zettcode.sdk.types import ResumeInfo
    from zettcode.tui import Screen, Text

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws_other = tmp_path / "ws-continue-complete"
    ws_other.mkdir()
    entered = asyncio.Event()
    gate = asyncio.Event()

    async def resumable(_session):
        return ResumeInfo("stopped", "Resuming the interrupted request.")

    @asynccontextmanager
    async def resume_stream(_session, **kwargs):
        del kwargs
        entered.set()
        await gate.wait()

        async def events():
            if False:
                yield None

        yield events()

    monkeypatch.setattr(Session, "resumable", resumable, raising=False)
    monkeypatch.setattr(Session, "resume_stream", resume_stream, raising=False)
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    monkeypatch.setattr(app, "wait_for_frame", lambda: asyncio.sleep(0))
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:s-continue-complete",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        session_id="s-continue-complete",
        title="Secondary Continue Complete",
        status="idle",
    )
    wb.add_session(sec)
    primary = app._primary_session_state()
    assert primary is not None
    primary.follow_ups_held = True
    sec.follow_ups_held = True

    task = asyncio.create_task(app.run_continue())
    await entered.wait()
    app._switch_active_view(sec)
    ask_screen = Screen(Text("secondary question"), name=ASK_SCREEN, modal=True)
    app.app.push_screen(ask_screen)
    gate.set()
    await task

    assert sec.follow_ups_held is True
    assert primary.follow_ups_held is False
    assert app.app.screens.top is ask_screen
    assert any("Resuming the interrupted request." in getattr(e, "text", "") for e in app._primary_transcript.entries)
    assert not any("Resuming the interrupted request." in getattr(e, "text", "") for e in sec.transcript.entries)
    app.app.pop_screen()
    await app._stop_workbench()


async def test_pin_toggle_flashes_and_add_workspace_is_unpinned_and_sorts_by_score_then_added(
    tmp_path: Path, monkeypatch
):
    """Pin toggles announce their state; a newly added empty workspace is unpinned and ties break by added_at."""
    from zettcode.tui import walk

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    primary = app._primary_session_state()
    assert primary is not None
    wb.workspaces[primary.workspace].added_at = 1.0

    app._workbench_toggle_pin_workspace(primary.workspace)
    assert wb.workspaces[primary.workspace].pinned is True
    assert "Pinned workspace" in (app._flash_text() or "")
    app._workbench_toggle_pin_workspace(primary.workspace)
    assert wb.workspaces[primary.workspace].pinned is False
    assert "Unpinned workspace" in (app._flash_text() or "")

    app._workbench_toggle_pin_session(primary.key)
    assert primary.pinned is True
    assert "Pinned" in (app._flash_text() or "")
    app._workbench_toggle_pin_session(primary.key)
    assert primary.pinned is False
    assert "Unpinned" in (app._flash_text() or "")

    other = tmp_path / "added-later"
    other.mkdir()
    app._workbench_prompt_add_workspace()
    page = next(widget for widget in walk(app.app.screens.top.widget) if hasattr(widget, "on_submit"))
    assert page.on_submit(str(other)) is None
    entry = wb.workspaces[other.resolve()]
    assert entry.pinned is False
    # Empty primary startup session scores 0, so the newly added empty workspace ties on score and leads by added_at.
    assert wb.workspace_score(other) == 0 and wb.workspace_score(primary.workspace) == 0
    assert wb.ordered_workspaces()[0] == other.resolve()
    # Slash commands can hold the busy flag without making the session recently active.
    primary.last_activity_at = 1234.0
    await app._run_command("/not-a-command")
    app._sync_primary_workbench()
    assert app._primary_session_state().last_activity_at == 1234.0
    await app._stop_workbench()


async def test_ctrl_shift_arrows_switch_sessions_by_default(tmp_path: Path, monkeypatch):
    """Ctrl+Shift+←/→ are registered directly and arrive as ordinary CSI modifier sequences."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    app._workbench_new_session(tmp_path)
    wb = app._workbench
    assert wb is not None

    assert app._bound_custom_keys["prev_workbench_session"] == ("ctrl_shift_left",)
    assert app._bound_custom_keys["next_workbench_session"] == ("ctrl_shift_right",)
    assert app._bound_custom_keys["jump_attention_session"] == ()
    start = wb.active_session_key

    from zettcode.tui.input import InputDecoder, translate

    left_events = InputDecoder().feed(b"\x1b[1;6D")
    assert len(left_events) == 1
    app.app.dispatch(translate(left_events[0]))
    await asyncio.sleep(0.01)
    assert wb.active_session_key != start

    right_events = InputDecoder().feed(b"\x1b[1;6C")
    assert len(right_events) == 1
    app.app.dispatch(translate(right_events[0]))
    await asyncio.sleep(0.01)
    assert wb.active_session_key == start
    await app._stop_workbench()


def test_pinned_active_session_shows_active_arrow_and_one_pin_icon(tmp_path: Path):
    wb = WorkbenchState(tmp_path)
    wb.add_session(TuiSessionState("pinned-active", tmp_path, title="Pinned active", status="idle", pinned=True))
    wb.activate_session("pinned-active")
    sidebar = WorkspaceSidebar(
        wb,
        on_activate=lambda _key: None,
        on_new_session=lambda _ws: None,
        on_toggle_collapse=lambda _ws: None,
        on_toggle_show_all=lambda _ws: None,
        on_toggle_pin_workspace=lambda _ws: None,
        on_toggle_pin_session=lambda _key: None,
        on_close_session=lambda _key: None,
        on_add_workspace=lambda: None,
        on_leave=lambda: None,
    )
    from zettcode.tui import NERD_ICONS

    text = Harness(sidebar, width=40, height=10).render().text
    row = next(line for line in text.splitlines() if "Pinned active" in line)

    assert NERD_ICONS.session_active in row and row.count(NERD_ICONS.pinned) == 1


def test_sidebar_scrollbar_hit_test_reduced_motion_glyph_header_rollup_and_selection_contrast(tmp_path: Path):
    from zettcode.tui.core.theme import DARK
    from zettcode.tui.render import contrast

    now = 1_700_000_000.0
    repo = tmp_path / "repo"
    wb = WorkbenchState(repo, now=1.0, clock=lambda: now)
    for i in range(12):
        wb.add_session(
            TuiSessionState(
                f"s{i}",
                repo,
                title="Very long working session title" if i == 0 else f"Idle {i}",
                status="working" if i == 0 else "idle",
                runtime_kind="external" if i == 0 else "native",
                harness_id="codex" if i == 0 else None,
                last_activity_at=now - (i + 1) * 86_400.0,
            )
        )
    wb.workspaces[repo.resolve()].show_all_history = True
    activated: list[str] = []
    sidebar = WorkspaceSidebar(
        wb,
        on_activate=activated.append,
        on_new_session=lambda _ws: None,
        on_toggle_collapse=lambda _ws: None,
        on_toggle_show_all=lambda _ws: None,
        on_toggle_pin_workspace=lambda _ws: None,
        on_toggle_pin_session=lambda _k: None,
        on_close_session=lambda _k: None,
        on_add_workspace=lambda: None,
        on_leave=lambda: None,
        on_collapse_all=lambda: None,
    )
    h = Harness(sidebar, width=30, height=10, theme=DARK)
    h.app.reduced_motion = True
    h.focus(sidebar)
    snap = h.render()

    # Reduced-motion working glyph keeps the title cleanly truncated without colliding with the cx badge.
    from zettcode.tui import NERD_ICONS

    work_line = next(line for line in snap.lines[1:] if NERD_ICONS.working in line)
    assert "…" in work_line and "cx" in work_line

    # Clicking the scrollbar strip scrolls the viewport instead of activating the adjacent row,
    # and the scrolled viewport stays put across subsequent renders while focused.
    assert sidebar._scrollbar_visible is True
    assert sidebar._scroll_top == 0
    h.dispatch(MouseEvent(x=29, y=6, action=MouseAction.DOWN, button=0))
    assert activated == []
    assert sidebar._scroll_top > 0
    scrolled_top = sidebar._scroll_top
    h.render()
    assert sidebar._scroll_top == scrolled_top

    # Mouse wheel while focused also scrolls without snapping back on render.
    h.dispatch(MouseEvent(x=10, y=4, action=MouseAction.SCROLL_UP, button=0))
    wheel_top = sidebar._scroll_top
    assert wheel_top < scrolled_top
    h.render()
    assert sidebar._scroll_top == wheel_top

    # A stationary pointer highlights the new row under it after scrolling, not the old row.
    def row_background(y: int) -> str | None:
        frame = h.render()
        return next(span.style.background for span in frame.styled[y] if "Idle" in span.text)

    h.dispatch(MouseEvent(x=10, y=4, action=MouseAction.MOVE, button=3))
    before = h.render().lines[4]
    h.dispatch(MouseEvent(x=10, y=4, action=MouseAction.SCROLL_DOWN, button=0))
    assert h.render().lines[4] != before
    assert row_background(4) == DARK.surface
    h.dispatch(MouseEvent(x=29, y=4, action=MouseAction.MOVE, button=3))
    assert row_background(4) != DARK.surface

    # An action on a hidden selection reveals it first without changing that row.
    h.dispatch(KeyEvent(key="enter"))
    repo_y = sidebar.row_screen_y(("workspace", repo.resolve(), None))
    assert repo_y is not None
    assert "repo" in h.render().lines[repo_y]
    assert not activated

    # Pressing anywhere in the thumb does not jump; dragging it to the bottom reaches the end.
    assert sidebar._scroll_top == 0
    h.dispatch(MouseEvent(x=29, y=repo_y, action=MouseAction.DOWN, button=0))
    assert sidebar._scroll_top == 0
    h.dispatch(MouseEvent(x=29, y=repo_y + 3, action=MouseAction.MOVE, button=0))
    h.dispatch(MouseEvent(x=29, y=repo_y + 3, action=MouseAction.UP, button=0))
    assert "+ Add workspace" in h.render().text

    # Keyboard navigation re-engages selection follow and keeps >= 4.5 contrast on DARK selection.
    h.dispatch(KeyEvent(key="down"))
    h.dispatch(KeyEvent(key="down"))
    sel_frame = h.render()
    sel_y = next(i for i, line in enumerate(sel_frame.lines) if "Idle 1" in line)
    glyph_span = next(span for span in sel_frame.styled[sel_y] if NERD_ICONS.session in span.text)
    age_span = next(span for span in sel_frame.styled[sel_y] if "2d" in span.text)
    assert contrast(glyph_span.style.foreground, DARK.selection) >= 4.5
    assert contrast(age_span.style.foreground, DARK.selection) >= 4.5

    # Narrow header falls back from "Workspaces" to "WS" so global status rollup remains visible.
    wb.sessions["s1"].status = "waiting_approval"
    wb.sessions["s2"].unread = True
    h.resize(22, 10)
    narrow_header = h.render().lines[0]
    assert (
        "WS" in narrow_header
        and f"1{NERD_ICONS.attention}" in narrow_header
        and f"1{NERD_ICONS.working}" in narrow_header
        and f"1{NERD_ICONS.session_unread}" in narrow_header
    )


async def test_drop_ask_closes_a_primary_ask_screen_even_under_a_toast():
    from zettcode.app.ui.shell import ASK_SCREEN, TOAST_SCREEN
    from zettcode.tui import Screen, Text

    app = build_app()
    screen = Screen(Text("question"), name=ASK_SCREEN, modal=True)
    app._ask_screen = screen
    app._asks = [object()]  # type: ignore[list-item]
    app.app.push_screen(screen)
    app.notify("a toast")
    assert app.app.screens.top.name == TOAST_SCREEN

    app._drop_ask()

    assert app.app.screens.top is app.app.screens.base
    await app._stop_workbench()


async def test_unbinding_a_default_empty_action_removes_aliases_and_conflicts_scan_aliases(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()

    assert app._bound_custom_keys["prev_workbench_session"] == ("ctrl_shift_left",)
    app.rebind_key("prev_workbench_session", "none", persist=False)
    assert app._bound_custom_keys["prev_workbench_session"] == ()
    assert app._keys_for_action("prev_workbench_session") == ()

    app.reset_keybinds(persist=False)
    assert app._bound_custom_keys["prev_workbench_session"] == ("ctrl_shift_left",)

    app.rebind_key("toggle_sidebar", "ctrl_shift_left", persist=False)
    assert app._keybinds["prev_workbench_session"] == ""
    assert app._bound_custom_keys["prev_workbench_session"] == ()
    assert app._bound_custom_keys["toggle_sidebar"] == ("ctrl_shift_left",)
    await app._stop_workbench()


async def test_resetting_a_default_unbinds_another_action_holding_it(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()

    app.rebind_key("prev_workbench_session", "ctrl_g", persist=False)
    app.rebind_key("toggle_sidebar", "ctrl_shift_left", persist=False)
    assert app._bound_custom_keys["toggle_sidebar"] == ("ctrl_shift_left",)

    assert app.reset_key("prev_workbench_session", persist=False) is None

    assert app._bound_custom_keys["prev_workbench_session"] == ("ctrl_shift_left",)
    assert app._bound_custom_keys["toggle_sidebar"] == ()
    assert "toggle_sidebar" in app._unbound_keybinds
    await app._stop_workbench()


def test_keybinds_panel_reset_surfaces_an_unsaved_change():
    from zettcode.app.ui.widgets import KeybindsPage
    from zettcode.tui.testing import Harness

    page = KeybindsPage(
        {},
        on_change=lambda _action, _key: None,
        on_reset_all=lambda: None,
        on_cancel=lambda: None,
        on_reset=lambda _action: "disk full",
    )
    harness = Harness(page, width=100, height=30)
    harness.render()
    harness.press("r")

    assert "Reset" in page._note and "not saved: disk full" in page._note


async def test_legacy_empty_keybind_entries_do_not_unbind_default_aliases(tmp_path: Path):
    """Empty strings written by an older reset mean default; only an explicit none unbinds."""
    from test_zettcode_app import FakeClient, FakeConfig, FakeRuntime, rows_and_commands

    from zettcode.app import ZettCodeApp
    from zettcode.app.agent.agent import TerminalAgent

    empty = {
        "next_workbench_session": "",
        "prev_workbench_session": "",
        "jump_attention_session": "",
        "new_workbench_session": "",
        "quick_workbench": "",
    }
    runtime = FakeRuntime(
        FakeClient([]),
        plugins=rows_and_commands(),
        config=FakeConfig(keybinds=empty, keybinds_unbound=frozenset()),
    )
    app = ZettCodeApp(TerminalAgent(runtime))
    assert app._bound_custom_keys["prev_workbench_session"] == ("ctrl_shift_left",)
    assert app._bound_custom_keys["next_workbench_session"] == ("ctrl_shift_right",)
    assert app._bound_custom_keys["jump_attention_session"] == ()
    await app._stop_workbench()

    explicit = FakeRuntime(
        FakeClient([]),
        plugins=rows_and_commands(),
        config=FakeConfig(
            keybinds={"prev_workbench_session": ""},
            keybinds_unbound=frozenset({"prev_workbench_session"}),
        ),
    )
    app = ZettCodeApp(TerminalAgent(explicit))
    assert app._bound_custom_keys["prev_workbench_session"] == ()
    await app._stop_workbench()


async def test_primary_completion_retries_title_while_a_titled_secondary_is_visible(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app(hold=True)
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    calls: list[tuple[str, str | None]] = []

    async def fake_title(session_id: str, *, question: str | None = None) -> str | None:
        calls.append((session_id, question))
        if len(calls) == 1:
            return None
        return "Retried Primary Title"

    app.agent.title_session = fake_title
    assert app.submit("hello") is True
    for _ in range(100):
        await asyncio.sleep(0.01)
        if calls:
            break
    assert calls == [("session-0001", "hello")]
    await asyncio.sleep(0.01)

    wb = app._ensure_workbench()
    sec = TuiSessionState(
        "native:sec-visible",
        tmp_path.resolve(),
        runtime_kind="native",
        session_id="sec-visible",
        title="Secondary Visible",
        status="idle",
    )
    wb.add_session(sec)
    app._switch_active_view(sec)
    assert app._session_title == "Secondary Visible"

    app.agent.runtime.client.released.set()
    await asyncio.wait_for(app.task, 2.0)
    for _ in range(100):
        await asyncio.sleep(0.01)
        if len(calls) >= 2:
            break

    assert calls == [("session-0001", "hello"), ("session-0001", "hello")]
    primary = app._primary_session_state()
    assert primary is not None and primary.title == "Retried Primary Title"
    await app._stop_workbench()


async def test_primary_completion_retries_title_after_switching_back_to_untitled_primary(tmp_path: Path, monkeypatch):
    from zettcode.wording import UNTITLED_SESSION

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app(hold=True)
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    calls: list[tuple[str, str | None]] = []

    async def fake_title(session_id: str, *, question: str | None = None) -> str | None:
        calls.append((session_id, question))
        return None if len(calls) == 1 else "Retried After Switch"

    app.agent.title_session = fake_title
    assert app.submit("hello") is True
    for _ in range(100):
        await asyncio.sleep(0.01)
        if calls:
            break
    assert calls == [("session-0001", "hello")]

    wb = app._ensure_workbench()
    primary = app._primary_session_state()
    assert primary is not None
    sec = TuiSessionState(
        "native:sec-away",
        tmp_path.resolve(),
        runtime_kind="native",
        session_id="sec-away",
        title="Secondary Away",
        status="idle",
    )
    wb.add_session(sec)
    app._switch_active_view(sec)
    app._switch_active_view(primary)
    assert app._session_title == UNTITLED_SESSION

    app.agent.runtime.client.released.set()
    await asyncio.wait_for(app.task, 2.0)
    for _ in range(100):
        await asyncio.sleep(0.01)
        if len(calls) >= 2:
            break

    assert calls == [("session-0001", "hello"), ("session-0001", "hello")]
    updated = app._primary_session_state()
    assert updated is not None and updated.title == "Retried After Switch"
    await app._stop_workbench()


async def test_duplicate_activation_of_an_unloaded_session_shares_one_load(tmp_path: Path, monkeypatch):
    """Two activations before the history read ends must not build two drivers for the same row."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    ws = tmp_path.resolve()
    sec = TuiSessionState(
        key="native:s-unloaded",
        workspace=ws,
        runtime_kind="native",
        session_id="s-unloaded",
        title="Unloaded",
        status="unloaded",
    )
    wb.add_session(sec)

    calls: list[str] = []
    gate = asyncio.Event()

    async def slow_load(session: TuiSessionState) -> None:
        calls.append(session.key)
        await gate.wait()
        session.status = "idle"

    monkeypatch.setattr(app, "_load_unloaded_session", slow_load)
    first = asyncio.create_task(app._workbench_activate(sec.key))
    await asyncio.sleep(0)
    second = asyncio.create_task(app._workbench_activate(sec.key))
    await asyncio.sleep(0)
    assert calls == [sec.key], "the second activation must join the in-flight load"
    gate.set()
    await asyncio.gather(first, second)
    assert calls == [sec.key]
    assert sec.status == "idle"
    await app._stop_workbench()


async def test_primary_resume_routes_to_an_open_secondary_instead_of_replacing_it(tmp_path: Path, monkeypatch):
    """Resuming a live secondary from primary must switch to that entry, not install a duplicate primary state."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    primary = app._primary_session_state()
    assert primary is not None
    ws = tmp_path.resolve()
    secondary = TuiSessionState(
        key="native:live-secondary",
        workspace=ws,
        runtime_kind="native",
        session_id="live-secondary",
        title="Live Secondary",
        status="idle",
    )
    wb.add_session(secondary)
    app._switch_active_view(secondary)
    app._switch_active_view(primary)
    before_session = app.client.session.id

    await app.resume_session("live-secondary")

    assert app._workbench is not None and app._workbench.active_session_key == secondary.key
    assert app.transcript is secondary.transcript
    assert app._workbench.sessions[secondary.key] is secondary
    assert app.client.session.id == before_session
    await app._stop_workbench()


async def test_secondary_model_switch_clamps_effort_and_worker_reply_updates_driver(tmp_path: Path, monkeypatch):
    """Switching a secondary to a model with lower effort limits must not leave a stale high effort on send."""
    from dataclasses import replace

    from zett_agent.model import ReasoningEffort

    from zettcode.app.agent.conversation.transcript import Transcript
    from zettcode.app.agent.worker_pool import StdioReply

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    wide = replace(
        app.agent.active_model,
        model="wide",
        display_model=None,
        reasoning_efforts=(ReasoningEffort.LOW, ReasoningEffort.MEDIUM, ReasoningEffort.HIGH),
    )
    narrow = replace(
        app.agent.active_model,
        model="narrow",
        display_model=None,
        reasoning_efforts=(ReasoningEffort.LOW, ReasoningEffort.MEDIUM),
    )
    app.agent.runtime.config = replace(app.agent.runtime.config, models=(wide, narrow))
    app.agent.runtime.active_model = wide
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    ws = tmp_path.resolve()
    driver = NativeServerDriver(
        "native:s-eff",
        ws,
        Transcript(),
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        session_id="s-eff",
        model="wide",
        effort="high",
    )
    session = TuiSessionState(
        key="native:s-eff",
        workspace=ws,
        runtime_kind="native",
        session_id="s-eff",
        model="wide",
        effort="high",
        driver=driver,
    )
    wb.add_session(session)
    app._switch_active_view(session)

    assert app._workbench_set_model(session, "narrow") is True
    assert session.effort == "medium" and driver.effort == "medium"

    class _Worker:
        async def request(self, method: str, path: str, body: object = None) -> StdioReply:
            return StdioReply(status=200, body={"effort": "low", "model": {"name": "narrow", "compact_percent": 65}})

    class _Pool:
        async def acquire(self, workspace: Path) -> _Worker:
            return _Worker()

        def get(self, workspace: Path) -> None:
            return None

        async def close_all(self) -> None:
            return None

    app._worker_pool = _Pool()  # type: ignore[assignment]
    session.effort = "high"
    driver.effort = "high"
    await app._workbench_patch_worker_settings(session, model="narrow")
    assert session.effort == "low" and driver.effort == "low"
    assert session.compact_percents["narrow"] == 65.0
    session.driver = None
    await app._stop_workbench()


async def test_switching_away_from_a_long_draft_preserves_its_image_attachment(tmp_path: Path, monkeypatch):
    """Restoring a saved draft must keep its image chips instead of wrapping the whole draft in a paste chip."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    primary = app._primary_session_state()
    assert primary is not None
    ws = tmp_path.resolve()
    secondary = TuiSessionState(
        key="native:s-draft",
        workspace=ws,
        runtime_kind="native",
        session_id="s-draft",
        title="Draft",
    )
    wb.add_session(secondary)
    app._switch_active_view(secondary)
    app.composer.attach_image(b"image-bytes", "image/png")
    app.composer._insert("x" * 600)
    assert any(isinstance(part, tuple) for part in app.composer.parts())

    app._switch_active_view(primary)
    app._switch_active_view(secondary)

    after = app.composer.parts()
    assert any(isinstance(part, tuple) and part == (b"image-bytes", "image/png") for part in after)
    await app._stop_workbench()


async def test_a_plain_plugin_command_on_an_untouched_draft_binds_a_session_first(tmp_path: Path, monkeypatch):
    """A worker-side plugin command must not fall back to another session when its draft has no id yet."""
    from zettcode.app.agent.worker_pool import StdioReply
    from zettcode.app.plugins.loader import plain_commands
    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.engine.plugins.commands import TextCommandResult
    from zettcode.engine.plugins.context import PluginContext

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    ws_other = tmp_path / "ws-draft"
    ws_other.mkdir()
    ctx = PluginContext(ZettCodeConfig(workspace=tmp_path, models=(ModelConfig(model="fake-model", token="k"),)))
    ctx.commands.register(
        "/wsinfo",
        "inspect workspace state",
        lambda c: TextCommandResult(message=f"worker:{c.argument}"),
    )
    adapted = plain_commands(ctx)
    created: list[bool] = []
    closed: list[str] = []
    worker_requests: list[tuple[str, str, object]] = []

    class _DraftWorker:
        async def new_session(self, *, pin: bool = False) -> str:
            created.append(pin)
            return "sess-bound-1"

        async def close_session(self, session_id: str) -> bool:
            closed.append(session_id)
            return True

        async def request(self, method: str, path: str, body: object = None) -> StdioReply:
            worker_requests.append((method, path, body))
            return StdioReply(status=200, body={"message": "bound"})

    worker = _DraftWorker()

    class _Pool:
        async def acquire(self, workspace: Path) -> _DraftWorker:
            return worker

        def get(self, workspace: Path) -> _DraftWorker:
            return worker

        async def close_all(self) -> None:
            return None

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app._worker_pool = _Pool()  # type: ignore[assignment]
    app.commands = (*app.commands, *adapted)
    app.app.resize(120, 30)
    app.app.mount()
    draft = TuiSessionState(
        key="draft:1",
        workspace=ws_other.resolve(),
        runtime_kind="native",
        title="New session",
        status="idle",
    )
    workbench = app._ensure_workbench()
    workbench.add_session(draft)
    app._switch_active_view(draft)

    assert app.submit("/wsinfo beta") is True
    await asyncio.sleep(0.05)

    assert created == [True]
    assert ("POST", "/commands/wsinfo", {"argument": "beta", "session_id": "sess-bound-1"}) in worker_requests
    assert draft.session_id == "sess-bound-1"
    assert workbench.active_session_key == "native:sess-bound-1"
    app._workbench_close_session(draft.key)
    await asyncio.sleep(0.05)
    assert closed == ["sess-bound-1"], "closing a driverless native row must release its pinned worker slot"
    await app._stop_workbench()


async def test_a_late_compact_percent_reply_stays_bound_to_its_model(tmp_path: Path, monkeypatch):
    """A slow threshold reply for model A must not overwrite the cached threshold for model B."""
    from zettcode.app.agent.worker_pool import StdioReply
    from zettcode.app.ui.secondary_host import _RemoteClient

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    first_model, second_model = app.client.models[0].name, app.client.models[1].name
    gates = {55: asyncio.Event(), 65: asyncio.Event()}
    started = {55: asyncio.Event(), 65: asyncio.Event()}
    payloads: list[dict[str, object]] = []

    class _Worker:
        async def request(self, method: str, path: str, body: object = None) -> StdioReply:
            payloads.append(dict(body))  # type: ignore[arg-type]
            percent = int(body["compact_percent"])  # type: ignore[index]
            started[percent].set()
            await gates[percent].wait()
            name = first_model if percent == 55 else second_model
            return StdioReply(status=200, body={"model": {"name": name, "compact_percent": percent}})

    class _Pool:
        async def acquire(self, workspace: Path) -> _Worker:
            return _Worker()

        def get(self, workspace: Path) -> None:
            return None

        async def close_all(self) -> None:
            return None

    app._worker_pool = _Pool()  # type: ignore[assignment]
    wb = app._ensure_workbench()
    session = TuiSessionState(
        key="native:s-race",
        workspace=tmp_path.resolve(),
        runtime_kind="native",
        session_id="s-race",
        model=first_model,
    )
    wb.add_session(session)
    app._switch_active_view(session)

    _RemoteClient(app, session).use_compact_percent(55)
    await started[55].wait()
    session.model = second_model
    _RemoteClient(app, session).use_compact_percent(65)
    await started[65].wait()
    gates[65].set()
    await asyncio.sleep(0.02)
    assert session.compact_percents[second_model] == 65.0
    gates[55].set()
    await asyncio.sleep(0.02)
    assert session.compact_percents[first_model] == 55.0
    assert session.compact_percents[second_model] == 65.0
    assert _RemoteClient(app, session).model.compact_percent == 65.0
    assert payloads == [
        {"compact_percent": 55, "session_id": "s-race", "model": first_model},
        {"compact_percent": 65, "session_id": "s-race", "model": second_model},
    ]
    await app._stop_workbench()


async def test_primary_resume_loads_an_unloaded_sidebar_row_before_switching(tmp_path: Path, monkeypatch):
    """A saved row discovered in the sidebar must have its history loaded, not show an empty placeholder."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    primary = app._primary_session_state()
    assert primary is not None
    loads: list[str] = []

    from zettcode.app.agent.workbench import NativeSessionSnapshot
    from zettcode.sdk.types import Usage

    def load_snapshot(workspace: Path, session_id: str, **kwargs: object):
        loads.append(session_id)
        return NativeSessionSnapshot(transcript=app._new_secondary_transcript(), usage=Usage())

    monkeypatch.setattr("zettcode.app.agent.workbench.load_native_session_snapshot", load_snapshot)
    monkeypatch.setattr(app, "_build_native_driver", lambda session: None)
    row = TuiSessionState(
        key="native:saved-unloaded",
        workspace=tmp_path.resolve(),
        runtime_kind="native",
        session_id="saved-unloaded",
        title="Saved",
        status="unloaded",
    )
    wb.add_session(row)
    app._switch_active_view(primary)
    await app.resume_session("saved-unloaded")
    assert loads == ["saved-unloaded"]
    assert row.status == "idle"
    assert app._workbench is not None and app._workbench.active_session_key == row.key
    assert app.transcript is row.transcript
    await app._stop_workbench()


async def test_an_invalid_secondary_model_is_rejected_and_a_failed_patch_rolls_back(tmp_path: Path, monkeypatch):
    """An invalid model must not be left in session/driver state to break the next prompt."""
    from zettcode.app.agent.conversation.transcript import Transcript

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    ws = tmp_path.resolve()
    first_model, second_model = app.client.models[0].name, app.client.models[1].name
    driver = NativeServerDriver(
        "native:s-bad",
        ws,
        Transcript(),
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        session_id="s-bad",
        model=first_model,
    )
    session = TuiSessionState(
        key="native:s-bad",
        workspace=ws,
        runtime_kind="native",
        session_id="s-bad",
        model=first_model,
        driver=driver,
    )
    wb.add_session(session)
    app._switch_active_view(session)

    assert app._workbench_set_model(session, "no-such-model") is False
    assert session.model == first_model and driver.model == first_model

    class _FailingWorker:
        async def request(self, method: str, path: str, body: object = None) -> object:
            raise RuntimeError("worker rejected model")

    class _Pool:
        async def acquire(self, workspace: Path) -> _FailingWorker:
            return _FailingWorker()

        def get(self, workspace: Path) -> None:
            return None

        async def close_all(self) -> None:
            return None

    app._worker_pool = _Pool()  # type: ignore[assignment]
    assert app._workbench_set_model(session, second_model) is True
    await asyncio.sleep(0.02)
    assert session.model == first_model and driver.model == first_model
    session.driver = None
    await app._stop_workbench()


async def test_a_compact_reply_for_a_different_model_is_not_cached_under_the_requested_one(tmp_path: Path, monkeypatch):
    """Even with a target model request, a worker reply naming another model must not poison the cache."""
    from zettcode.app.agent.worker_pool import StdioReply

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    first_model, second_model = app.client.models[0].name, app.client.models[1].name

    class _Worker:
        async def request(self, method: str, path: str, body: object = None) -> StdioReply:
            return StdioReply(status=200, body={"model": {"name": first_model, "compact_percent": 55}})

    class _Pool:
        async def acquire(self, workspace: Path) -> _Worker:
            return _Worker()

        def get(self, workspace: Path) -> None:
            return None

        async def close_all(self) -> None:
            return None

    app._worker_pool = _Pool()  # type: ignore[assignment]
    wb = app._ensure_workbench()
    session = TuiSessionState(
        key="native:s-mismatch",
        workspace=tmp_path.resolve(),
        runtime_kind="native",
        session_id="s-mismatch",
        model=second_model,
        compact_percents={second_model: 70.0},
    )
    wb.add_session(session)
    app._switch_active_view(session)
    await app._workbench_apply_compact_percent(
        session,
        55,
        model_key=second_model,
        model_id="gpt-5-mini",
        seq=1,
        previous=70.0,
    )
    assert session.compact_percents[second_model] == 70.0
    await app._stop_workbench()


async def test_renaming_a_hidden_primary_does_not_overwrite_the_visible_secondary_title(tmp_path: Path, monkeypatch):
    """The async primary rename must not assign the shared title while a secondary is on screen."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    primary = app._primary_session_state()
    assert primary is not None
    secondary = TuiSessionState(
        key="native:s-visible",
        workspace=tmp_path.resolve(),
        runtime_kind="native",
        session_id="s-visible",
        title="Visible Secondary",
        status="idle",
    )
    wb.add_session(secondary)
    app._switch_active_view(secondary)

    async def rename(title: str) -> str:
        return title

    app.client.session.rename = rename  # type: ignore[method-assign]
    app._workbench_rename_session(primary.key, "Hidden Primary Renamed")
    await asyncio.sleep(0.02)
    assert primary.title == "Hidden Primary Renamed"
    assert app._session_title == "Visible Secondary"
    await app._stop_workbench()


async def test_external_draft_can_select_a_catalog_model_when_native_models_exist(tmp_path: Path, monkeypatch):
    """The external model picker's ids are not native model names and must not be validated against them."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    draft = TuiSessionState(
        key="ext:claude-code:draft",
        workspace=tmp_path.resolve(),
        runtime_kind="external",
        harness_id="claude-code",
        model="sonnet",
        status="idle",
    )
    wb.add_session(draft)
    app._switch_active_view(draft)

    assert app._workbench_set_model(draft, "opus") is True
    assert draft.model == "opus"
    await app._stop_workbench()


async def test_a_saved_secondary_with_a_removed_model_builds_a_driver_without_the_obsolete_override(
    tmp_path: Path, monkeypatch
):
    """Discovery may remember a model the configuration no longer offers; the driver must not send it."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    session = TuiSessionState(
        key="native:s-removed-model",
        workspace=tmp_path.resolve(),
        runtime_kind="native",
        session_id="s-removed-model",
        model="model-that-was-removed",
        effort="high",
        status="idle",
    )
    wb.add_session(session)
    driver = app._build_native_driver(session)
    assert session.model is None and session.effort is None
    assert driver.model is None and driver.effort is None
    session.driver = None
    await app._stop_workbench()


async def test_secondary_external_history_pages_older_events(tmp_path: Path, monkeypatch):
    """Opening a saved external row through the workbench must load older pages on scroll, like primary."""
    from zettcode.app.agent.workbench import external_session_key
    from zettcode.harness import Prompt
    from zettcode.sdk import external_session

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setattr("zettcode.app.ui.sessions.FOREGROUND_REPLAY_LIMIT", 2)
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    workspace = tmp_path.resolve()
    session_id = "00112233-4455-6677-8899-aabbccddeeff"
    journal = external_session._journal(workspace, session_id)
    journal.initialize(session_id, "scripted", "fixed", foreground=True)
    turn = journal.begin(Prompt("old question"), sender="User", via="user", group=None)
    journal.append(turn, "end", text="old answer")
    turn = journal.begin(Prompt("recent question"), sender="User", via="user", group=None)
    journal.append(turn, "end", text="recent answer")
    wb = app._ensure_workbench()
    row = TuiSessionState(
        key=external_session_key("scripted", session_id),
        workspace=workspace,
        runtime_kind="external",
        session_id=session_id,
        harness_id="scripted",
        model="fixed",
        title="External saved",
        status="unloaded",
    )
    wb.add_session(row)
    await app._workbench_activate(row.key)
    assert row.external_older is not None
    initial = " ".join(str(getattr(entry, "text", "")) for entry in app.transcript.entries)
    assert "recent question" in initial and "old question" not in initial

    app.view.scroll_to(0)
    app._load_older_foreground()
    task = row.external_history_task
    assert task is not None
    await asyncio.wait_for(task, 2)
    loaded = " ".join(str(getattr(entry, "text", "")) for entry in app.transcript.entries)
    assert "old question" in loaded and "old answer" in loaded
    assert "recent question" in loaded and "recent answer" in loaded
    assert row.external_older is None
    await app._stop_workbench()


async def test_file_mentions_complete_from_the_secondary_workspace(tmp_path: Path, monkeypatch):
    """The `@` completion surface follows the visible secondary's workspace, not the launch workspace."""
    from zettcode.files import FileMentions
    from zettcode.mentions import MentionRegistry

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    first = tmp_path / "workspace-a"
    second = tmp_path / "workspace-b"
    first.mkdir()
    second.mkdir()
    (first / "only-a.txt").write_text("a", encoding="utf-8")
    (second / "only-b.txt").write_text("b", encoding="utf-8")
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.mentions = MentionRegistry((FileMentions(first),))
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:s-mentions",
        workspace=second.resolve(),
        runtime_kind="native",
        session_id="s-mentions",
        title="Second workspace",
        status="idle",
    )
    wb.add_session(sec)
    app._switch_active_view(sec)

    tokens = [item.value for item in app._input_surface().mention_items("only-")]
    assert tokens == ["@only-b.txt"]
    assert app._mentions_for_workspace(second.resolve()).expand_token("@only-b.txt") is not None
    assert app._mentions_for_workspace(second.resolve()).expand_token("@only-a.txt") is None
    await app._stop_workbench()


async def test_secondary_codex_compact_goes_to_the_vendor_not_the_native_handler(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="ext:codex:x",
        workspace=tmp_path.resolve(),
        runtime_kind="external",
        harness_id="codex",
        model="gpt",
        session_id="00112233-4455-6677-8899-aabbccddeeff",
        status="idle",
    )
    wb.add_session(sec)
    app._switch_active_view(sec)
    sent: list[str] = []
    monkeypatch.setattr(
        app, "_workbench_submit_secondary_prompt", lambda session, text, *a, **k: sent.append(text) or True
    )

    assert app._workbench_run_command(sec, "/compact") is True
    assert sent == ["/compact"]
    await app._stop_workbench()


async def test_primary_clear_does_not_clear_a_visible_secondary(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:s-vis", workspace=tmp_path.resolve(), runtime_kind="native", session_id="s-vis", status="idle"
    )
    sec.transcript.notice("secondary sentinel")
    wb.add_session(sec)
    app._primary_transcript.notice("primary sentinel")
    app._switch_active_view(sec)

    await app._run_command("/clear")

    assert any("secondary sentinel" in getattr(e, "text", "") for e in sec.transcript.entries)
    assert not any("primary sentinel" in getattr(e, "text", "") for e in app._primary_transcript.entries)
    await app._stop_workbench()


async def test_switching_to_old_native_session_displays_context_and_cache_hit(tmp_path: Path, monkeypatch):
    """Activating an unloaded persisted native session restores branch usage and shows % cached on the status line."""
    from zett_agent.messages import AssistantMessage, UserMessage
    from zett_agent.model import ModelUsage

    from zettcode.app.agent.workbench import native_session_key
    from zettcode.engine.storage.store import SessionStore

    store = tmp_path / "store"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    session_store = SessionStore(store, workspace)
    await session_store.append("old-native", "r1", UserMessage(content="remember this"))
    await session_store.append(
        "old-native",
        "r1",
        AssistantMessage(content="remembered"),
        usage=ModelUsage(input_tokens=20_000, output_tokens=500, cache_read_tokens=16_000),
    )

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    monkeypatch.setattr(app, "_workbench_store", lambda: store)
    app.app.resize(140, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    row = TuiSessionState(
        key=native_session_key("old-native"),
        workspace=workspace.resolve(),
        runtime_kind="native",
        session_id="old-native",
        title="Old session",
        status="unloaded",
    )
    wb.add_session(row)
    expected_bytes = session_store.session_path("old-native").stat().st_size

    await app._workbench_activate(row.key)

    assert row.usage.requests == 1
    assert row.usage.cache_hit_rate == 0.8
    assert row.conversation_bytes == expected_bytes
    assert app._usage.cache_hit_rate == 0.8
    status_line = "".join(span.text for span in app._status_left().spans)
    assert "80.0% cached" in status_line
    assert "ctx" in status_line
    await app._stop_workbench()


async def test_switching_to_old_external_session_displays_context_and_cache_hit(tmp_path: Path, monkeypatch):
    """Activating an unloaded external session restores ExternalUsage and renders ctx + % cached on the status line."""
    from zettcode.app.agent.workbench import external_session_key
    from zettcode.daemon.external_usage import ExternalUsage
    from zettcode.harness import Prompt, TurnTelemetry
    from zettcode.sdk import external_session

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(140, 30)
    app.app.mount()
    workspace = tmp_path.resolve()
    session_id = "00112233-4455-6677-8899-aabbccdde001"
    journal = external_session._journal(workspace, session_id)
    journal.initialize(session_id, "scripted", "fixed", foreground=True)
    saved_usage = ExternalUsage().observe(
        TurnTelemetry(
            model="fixed",
            input_tokens=10_000,
            output_tokens=400,
            cached_input_tokens=7_500,
            context_tokens=10_000,
            context_window=200_000,
            generation_seconds=4.0,
            requests=2,
        )
    )
    turn = journal.begin(Prompt("earlier"), sender="User", via="user", group=None)
    journal.append(turn, "end", text="done", usage=saved_usage.to_wire())
    expected_bytes = journal.path.stat().st_size

    wb = app._ensure_workbench()
    row = TuiSessionState(
        key=external_session_key("scripted", session_id),
        workspace=workspace,
        runtime_kind="external",
        session_id=session_id,
        harness_id="scripted",
        model="fixed",
        title="Old external",
        status="unloaded",
    )
    wb.add_session(row)

    await app._workbench_activate(row.key)

    assert row.external_usage is not None
    assert row.conversation_bytes == expected_bytes
    assert row.external_usage.cache is not None
    assert row.external_usage.cache.rate == 0.75
    assert (row.external_usage.output_rate, row.external_usage.requests) == (100.0, 2)
    ctx = app._shell_context()
    assert ctx.activity.external_usage is not None
    assert ctx.activity.external_usage[2] == 0.75
    assert ctx.activity.external_speed == 100.0
    status_line = "".join(span.text for span in app._status_left().spans)
    assert "75.0% cached" in status_line
    assert "100 tok/s" in status_line
    await app._stop_workbench()


def test_sidebar_footer_keeps_focus_and_session_keys_fixed_while_the_rest_slides(tmp_path: Path, monkeypatch):
    """The lower-left footer keeps labels visible at default width and transitions flow hints calmly."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    app.app.dispatch(KeyEvent(key="backtab"))  # open and focus the sidebar
    app.app.dispatch(KeyEvent(key="backtab"))  # focus the composer, leave the sidebar open
    assert app._sidebar_visible is True and app.app.focused_widget() is app.composer
    sidebar = app._sidebar
    assert sidebar is not None
    now = [1_000.0]
    app.app.clock = lambda: now[0]

    pinned, flow = _sidebar_footer(app)
    width = sidebar.rect.width
    assert width == 28
    assert "Shift+Tab focus" in pinned and "^⇧←/→ nav" in pinned
    assert "Shift+Tab" not in flow and "^⇧←/→" not in flow
    assert "⌘ Ctrl+X menu" in flow and "1/" in flow and flow.rstrip().endswith("›")
    assert app._status_right().text == "", "the lower-left footer owns the shortcuts while the sidebar is shown"

    # Enriched sidebar hints include thinking, image attach, /keybinds, and /help.
    _p, enriched_flow = app._sidebar_shortcut_hints()
    enriched_labels = {lbl for _, lbl in enriched_flow}
    assert {"thinking", "paste img", "rebind", "commands"} <= enriched_labels

    # During the calm hold, the flow hint stays steady and does not spin the 60fps animation token.
    now[0] = 1_000.0 + _HINT_HOLD_SECONDS * 0.5
    pinned_hold, flow_hold = _sidebar_footer(app)
    assert pinned_hold == pinned and flow_hold == flow
    assert sidebar._hint_animating is False

    # During the brief outgoing drift, the hint shifts left and activates the animation token.
    now[0] = 1_000.0 + _HINT_HOLD_SECONDS + _HINT_OUT_SECONDS * 0.6
    pinned_out, flow_out = _sidebar_footer(app)
    assert pinned_out == pinned
    assert sidebar._hint_animating is True
    assert "Ctrl+X menu" in flow_out and "⌘" not in flow_out

    # During the brief incoming ease-out glide, the next hint enters from a right offset with faded opacity.
    now[0] = 1_000.0 + _HINT_HOLD_SECONDS + _HINT_OUT_SECONDS + _HINT_IN_SECONDS * 0.15
    canvas_in = app.app.render()
    flow_y = sidebar.rect.bottom - 1
    flow_in = "".join(canvas_in.cells[flow_y][sidebar.rect.x + dx].character for dx in range(width))
    assert sidebar._hint_animating is True
    assert "2/" in flow_in and flow_in.startswith("   "), "incoming hint starts shifted right"

    # Once the transition lands, the next hint rests steadily at the left margin and releases the animation token.
    now[0] = 1_000.0 + _HINT_CYCLE_SECONDS + 0.05
    pinned_next, flow_next = _sidebar_footer(app)
    assert pinned_next == pinned
    assert sidebar._hint_animating is False
    assert "2/" in flow_next and "Ctrl+X menu" not in flow_next

    # A wider sidebar expands the fixed row to full key names and full labels.
    app._workbench.sidebar_width = 60
    app.app.resize(160, 30)
    pinned_wide, _ = _sidebar_footer(app)
    assert "Shift+Tab focus" in pinned_wide and "Ctrl+Shift+←/→ prev/next" in pinned_wide
    assert sidebar.rect.width > width

    # Focusing the sidebar keeps the primary action row fixed and rotates context-aware sidebar keys on Row 2.
    app._workbench.sidebar_width = 28
    app.app.resize(120, 30)
    app.app.dispatch(KeyEvent(key="backtab"))
    assert app.app.focused_widget() is app._sidebar
    focused_top, focused_bottom = _sidebar_footer(app)
    assert "Enter" in focused_top and "n new" in focused_top and "Shift+Tab" in focused_top
    assert "c fold" in focused_bottom and "1/" in focused_bottom and "›" in focused_bottom
    now[0] += _HINT_CYCLE_SECONDS + 0.05
    _, focused_next = _sidebar_footer(app)
    assert "2/" in focused_next and "p pin" in focused_next
    # Clicking Row 2 while focused steps through the rotating sidebar shortcuts without losing focus.
    app.app.dispatch(MouseEvent(action=MouseAction.DOWN, x=sidebar.rect.x + 2, y=sidebar.rect.bottom - 1, button=0))
    assert app.app.focused_widget() is app._sidebar
    _, focused_step3 = _sidebar_footer(app)
    assert "3/" in focused_step3 and "i rename" in focused_step3
    # Option+Up/Down (alt+up/down) adjusts the Bots/Workspaces split when both sections are visible and focused.
    from dataclasses import replace as _replace

    from zettcode.app.agent.workbench import BotEntry
    from zettcode.plugin_api.sidebar import SidebarSectionItem, SidebarSectionProvider

    class _SplitBotsSection(SidebarSectionProvider):
        id = "bots"
        title = "BOTS"
        priority = 10

        def items(self) -> tuple[SidebarSectionItem, ...]:
            return ()

    app.agent.runtime.plugins = _replace(app.agent.runtime.plugins, sidebar_sections=(_SplitBotsSection(),))
    app._workbench.upsert_bot(BotEntry(bot_id="b-split", name="SplitBot", workspace=app.client.workspace))
    _sidebar_footer(app)
    app.app.dispatch(KeyEvent(key="down", alt=True))
    ratio_after_down = app._workbench.bots_section_ratio
    assert ratio_after_down is not None
    app.app.dispatch(KeyEvent(key="up", alt=True))
    assert app._workbench.bots_section_ratio is not None
    assert app._workbench.bots_section_ratio < ratio_after_down

    # A short terminal (1-row footer) while focused renders cleanly without error.
    app.app.resize(120, 8)
    short_focused = _canvas_text(app).splitlines()[-2].split("┃", 1)[0]
    assert "Enter" in short_focused
    app.app.resize(120, 30)

    # Hiding the sidebar hands the rotating hint slot back to the status line.
    app.root.shortcut_index = 0
    app.app.dispatch(KeyEvent(key="ctrl_backslash"))
    assert app._sidebar_visible is False
    assert "jump to message" in app._status_right().text


def test_sidebar_footer_steps_between_hints_with_reduced_motion(tmp_path: Path, monkeypatch):
    """Reduced motion keeps the fixed row, steps whole hints, and allows click stepping without focus steal."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    app.app.reduced_motion = True
    app.app.dispatch(KeyEvent(key="backtab"))
    app.app.dispatch(KeyEvent(key="backtab"))
    sidebar = app._sidebar
    assert sidebar is not None

    pinned, flow = _sidebar_footer(app)
    assert "Shift+Tab focus" in pinned and "Ctrl+X menu" in flow and "1/" in flow and flow.rstrip().endswith("›")
    app.root.shortcut_index = 1
    _, flow_next = _sidebar_footer(app)
    assert "2/" in flow_next and "Ctrl+X menu" not in flow_next
    assert sidebar._hint_animating is False

    # Clicking Row 2 under reduced motion steps to hint #3 without stealing composer focus.
    app.app.dispatch(MouseEvent(action=MouseAction.DOWN, x=sidebar.rect.x + 2, y=sidebar.rect.bottom - 1, button=0))
    assert app.app.focused_widget() is app.composer
    _, flow_clicked = _sidebar_footer(app)
    assert "3/" in flow_clicked

    # Multi-urgent click stepping under reduced motion stays deterministic even across > _HINT_HOLD_SECONDS gaps.
    now = [1_000.0]
    app.app.clock = lambda: now[0]
    pinned_h, sliding_h = app._sidebar_shortcut_hints()
    sidebar._shortcut_hints = lambda: (
        pinned_h,
        (("Ctrl+X !", "next alert"), ("F2", "next alert"), *sliding_h),
    )
    _, urgent_1 = _sidebar_footer(app)
    assert "next alert" in urgent_1 and "1/2 ›" in urgent_1
    app.app.dispatch(MouseEvent(action=MouseAction.DOWN, x=sidebar.rect.x + 2, y=sidebar.rect.bottom - 1, button=0))
    _, urgent_2 = _sidebar_footer(app)
    assert "F2 next alert" in urgent_2 and "2/2 ›" in urgent_2
    now[0] += _HINT_HOLD_SECONDS + 1.0
    app.app.dispatch(MouseEvent(action=MouseAction.DOWN, x=sidebar.rect.x + 2, y=sidebar.rect.bottom - 1, button=0))
    _, urgent_back = _sidebar_footer(app)
    assert "next alert" in urgent_back and "1/2 ›" in urgent_back

    # An interrupt hint steps through the same whole-hint rotation under reduced motion, in the error tone.
    app.root.shortcut_index = 1
    sidebar._hint_manual_step = 0
    sidebar._shortcut_hints = lambda: (pinned_h, (("Ctrl+C/Esc", "interrupt"), *sliding_h))
    canvas = app.app.render()
    content_y, content_rows, _ = sidebar._footer_bounds()
    flow_y = content_y + 1 if content_rows >= 2 else content_y
    cells = canvas.cells[flow_y][sidebar.rect.x : sidebar.rect.x + sidebar.rect.width]
    row = "".join(cell.character for cell in cells)
    assert "Ctrl+C/Esc" in row
    assert any(cell.style.foreground == app.app.theme.error for cell in cells)
    app.app.close()


def test_sidebar_single_row_footer_keeps_the_fixed_prefix_ahead_of_the_flowing_hint(tmp_path: Path, monkeypatch):
    """A short terminal gives the sidebar one footer row: fixed keys first, hint in spare room, urgent preempts."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 8)
    app.app.mount()
    app.app.dispatch(KeyEvent(key="backtab"))
    app.app.dispatch(KeyEvent(key="backtab"))
    assert app.app.focused_widget() is app.composer
    sidebar = app._sidebar
    assert sidebar is not None

    narrow = _canvas_text(app).splitlines()[-2].split("│", 1)[0].rstrip()
    assert "Shift+Tab focus" in narrow and "^⇧←/→ nav" in narrow
    assert "…" not in narrow

    app._workbench.sidebar_width = 60
    app.app.resize(160, 8)
    wide = _canvas_text(app).splitlines()[-2].split("│", 1)[0]
    assert "Shift+Tab focus" in wide and "Ctrl+Shift+←/→ prev/next" in wide and "Ctrl+X menu" in wide

    # An alert still preempts even a 1-row footer so the user always sees an attention jump;
    # a directly supplied interrupt hint is a regular flow hint now, so it does not replace or
    # freeze the fixed prefix.
    app._workbench.sidebar_width = 28
    app.app.resize(120, 8)
    pinned, sliding = app._sidebar_shortcut_hints()
    sidebar._shortcut_hints = lambda: (pinned, (("Ctrl+X !", "next alert"), *sliding))
    urgent_row = _canvas_text(app).splitlines()[-2].split("│", 1)[0]
    assert "next alert" in urgent_row

    # At a width where only the compact key fits beside the fixed prefix, the interrupt hint is the
    # flowing tip in the error tone (its label dropped, its tone kept), and the fixed prefix stays in place.
    app._workbench.sidebar_width = 53
    app.app.resize(120, 8)
    app.root.shortcut_index = 1  # menu is the first flow hint; interrupt is the second
    sidebar._shortcut_hints = lambda: (pinned, (("Ctrl+C/Esc", "interrupt"), *sliding))
    canvas = app.app.render()
    row_cells = canvas.cells[canvas.height - 2][sidebar.rect.x : sidebar.rect.x + sidebar.rect.width]
    row = "".join(cell.character for cell in row_cells)
    assert "Shift+Tab focus" in row
    assert "^C/Esc" in row, "the interrupt hint is shown as the compact key flowing tip"
    assert "interrupt" not in row and "stop" not in row, "its label is dropped, its tone is kept"
    assert row_cells[row.index("^C/Esc")].style.foreground == app.app.theme.error
    app.app.close()


def test_sidebar_one_row_footer_passes_the_flow_hints_tone_to_the_painter(tmp_path: Path, monkeypatch):
    """A one-row footer passes the chosen flow hint's semantic tone through to the painter."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 8)
    app.app.mount()
    app.app.dispatch(KeyEvent(key="backtab"))
    app.app.dispatch(KeyEvent(key="backtab"))
    sidebar = app._sidebar
    assert sidebar is not None
    sidebar._hint_chord = sidebar._hint_toggle = sidebar._hint_focus = ""
    sidebar._shortcut_hints = lambda: ((), (("Ctrl+C/Esc", "interrupt"),))

    painted: list[tuple[tuple[tuple[str, str], ...], tuple[str, ...] | None]] = []
    real = sidebar._paint_hint_line

    def spy(canvas, x, y, width, pairs, **kwargs):
        painted.append((tuple(pairs), kwargs.get("tones")))
        return real(canvas, x, y, width, pairs, **kwargs)

    monkeypatch.setattr(sidebar, "_paint_hint_line", spy)
    _canvas_text(app)

    assert ((("Ctrl+C/Esc", "interrupt"),), ("interrupt",)) in painted
    app.app.close()


def test_sidebar_fixed_hints_follow_custom_keybinds(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    app.app.dispatch(KeyEvent(key="backtab"))
    app.app.dispatch(KeyEvent(key="backtab"))
    app._keybinds["toggle_sidebar_focus"] = "ctrl_g"
    app._keybinds["prev_workbench_session"] = "ctrl_j"
    app._keybinds["next_workbench_session"] = "ctrl_k"

    pinned, flow = _sidebar_footer(app)
    assert "Ctrl+G focus" in pinned and "Ctrl+J/K nav" in pinned
    assert "Shift+Tab" not in pinned and "Ctrl+Shift" not in pinned
    assert "Ctrl+G" not in flow


async def test_sidebar_slide_animation_runs_only_while_the_footer_is_unfocused_and_stops_on_close(
    tmp_path: Path, monkeypatch
):
    from zettcode.tui import Screen, Text

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    now = [1_000.0]
    app.app.clock = lambda: now[0]
    app.app.dispatch(KeyEvent(key="backtab"))  # open and focus the sidebar
    sidebar = app._sidebar
    assert sidebar is not None
    token = sidebar._hint_token
    assert token not in app.app.scheduler.animations

    app.app.dispatch(KeyEvent(key="backtab"))  # blur: begins in calm hold (timer scheduled, 60fps token idle)
    _canvas_text(app)
    assert token not in app.app.scheduler.animations
    assert sidebar._hint_timer is not None
    assert sidebar.on_tick() is False

    # Entering the short transition window activates the animation token and repaints on frame change.
    now[0] += _HINT_HOLD_SECONDS + 0.04
    _canvas_text(app)
    assert token in app.app.scheduler.animations
    assert sidebar.on_tick() is False, "no repaint when clock has not advanced to a new visual frame"
    now[0] += 0.04
    assert sidebar.on_tick() is True, "transition frame changed"
    _canvas_text(app)
    assert sidebar.on_tick() is False

    # Advance to hint #2, then push a modal page: pauses animation AND preserves phase across modal duration.
    now[0] += _HINT_IN_SECONDS + 0.2
    _, flow_at_2 = _sidebar_footer(app)
    assert "2/" in flow_at_2
    page = app.app.push_screen(Screen(Text("covering page"), name="page", modal=True))
    _canvas_text(app)
    assert token not in app.app.scheduler.animations, "a covering page pauses the animation"
    assert sidebar._hint_timer is None
    assert app._status_right().text.strip() != "", "a covered footer no longer takes the status line's keys slot"
    now[0] += 30.0
    app.root.shortcut_index += 5
    app.app.pop_screen()
    _, flow_after_modal = _sidebar_footer(app)
    assert app.app.screens.top is not page
    assert "2/" in flow_after_modal, "phase is preserved across covering modal pages instead of restarting"

    # Window blur pauses animation/timer and preserves phase across blur duration.
    app.app.window_focused = False
    _canvas_text(app)
    assert token not in app.app.scheduler.animations
    assert sidebar._hint_timer is None
    now[0] += 30.0
    app.app.window_focused = True
    _, flow_after_blur = _sidebar_footer(app)
    assert "2/" in flow_after_blur, "phase is preserved across window blur"

    # Shrinking height to footer_rows == 0 releases timers and animations cleanly.
    app.app.resize(120, 3)
    _canvas_text(app)
    assert token not in app.app.scheduler.animations
    assert sidebar._hint_timer is None
    app.app.resize(120, 30)
    _canvas_text(app)

    # Focusing the sidebar resets and starts its own calm hold timer for context-aware rotating hints.
    app.app.dispatch(KeyEvent(key="backtab"))
    _canvas_text(app)
    assert token not in app.app.scheduler.animations
    assert sidebar._hint_timer is not None
    now[0] += _HINT_HOLD_SECONDS + 0.04
    _canvas_text(app)
    assert token in app.app.scheduler.animations

    # Hiding the sidebar stops animation and timer immediately.
    app.app.dispatch(KeyEvent(key="ctrl_backslash"))
    assert token not in app.app.scheduler.animations
    assert sidebar._hint_timer is None

    app.app.dispatch(KeyEvent(key="backtab"))  # open and focus
    _canvas_text(app)
    assert sidebar._hint_timer is not None

    app.app.close()
    assert token not in app.app.scheduler.animations
    assert sidebar._hint_timer is None


def test_sidebar_footer_rescues_a_pinned_key_that_the_fixed_row_cannot_fit(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    now = [1_000.0]
    app.app.clock = lambda: now[0]
    app.app.resize(120, 30)
    app.app.mount()
    app.app.dispatch(KeyEvent(key="backtab"))
    app.app.dispatch(KeyEvent(key="backtab"))

    # At MIN_SIDEBAR_WIDTH (18), compact keys keep both pinned keys on row 1 without losing either.
    app._workbench.sidebar_width = 18
    app.app.request_layout()
    pinned_narrow, flow_narrow = _sidebar_footer(app)
    assert app._sidebar is not None and app._sidebar.rect.width == 18
    assert "⇧Tab" in pinned_narrow and "^⇧←/→" in pinned_narrow
    assert "Ctrl+X menu" in flow_narrow

    # Focused sidebar keeps sensible labels at 36 cols (never cryptic bare `c`) and preserves exit key at 18 cols.
    session_top = (("c", "fold"), ("p", "pin"), ("i", "rename"), ("x", "close"), ("↑↓", ""))
    fitted_36 = WorkspaceSidebar._fit_focused_pairs(session_top, 36)
    assert ("c", "fold") in fitted_36 and ("c", "") not in fitted_36
    bottom_18 = WorkspaceSidebar._fit_focused_pairs(
        (("Enter", "open"), ("n", "new"), ("Shift+Tab", "")), 18, preserve_last=True
    )
    assert any(k in ("Shift+Tab", "⇧Tab") for k, _ in bottom_18)

    # When pinned keys genuinely exceed the fixed row's budget, overflow keys are rescued into the flow.
    pinned_pairs = (("SuperLongFocusKey", "focus"), ("AnotherVeryLongKey", "prev/next"))
    fixed, kept = WorkspaceSidebar._fit_fixed_pairs(pinned_pairs, 20)
    assert kept == 1 and fixed == (("SuperLongFocusKey", ""),)
    rescued = app._sidebar._rescue_dropped_pinned(pinned_pairs, kept, (("Ctrl+X", "menu"),), 20)
    assert rescued[0][0] == "AnotherVeryLongKey"
    app.app.close()


def test_sidebar_footer_never_advertises_unbound_keys_and_fills_full_dock(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    app.app.dispatch(KeyEvent(key="backtab"))
    app.app.dispatch(KeyEvent(key="backtab"))
    sidebar = app._sidebar
    assert sidebar is not None
    app._keybinds["toggle_sidebar_focus"] = ""
    app._keybinds["toggle_sidebar"] = ""
    app._keybinds["workbench_chord"] = ""
    app._sync_sidebar_keybind_hints()

    pinned, flow = _sidebar_footer(app)
    assert "(unbound)" not in pinned and "(unbound)" not in flow
    assert "(unbound)" not in _canvas_text(app)

    # Even with empty fixed row (fallback mode), both footer content rows carry the surface dock fill.
    sidebar._shortcut_hints = None
    canvas = app.app.render()
    assert canvas.cells[sidebar.rect.bottom - 2][sidebar.rect.x].style.background == app.app.theme.surface
    assert canvas.cells[sidebar.rect.bottom - 1][sidebar.rect.x].style.background == app.app.theme.surface
    pinned, flow = _sidebar_footer(app)
    assert "(unbound)" not in pinned and "(unbound)" not in flow
    assert "/keybinds rebind" in " ".join((pinned, flow))

    app.app.dispatch(KeyEvent(key="backtab"))
    assert "(unbound)" not in _canvas_text(app)
    app.app.close()


def test_sidebar_sliding_phase_survives_a_hint_list_change(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    now = [1_000.0]
    app.app.clock = lambda: now[0]
    app.app.resize(120, 30)
    app.app.mount()
    app.app.dispatch(KeyEvent(key="backtab"))
    app.app.dispatch(KeyEvent(key="backtab"))
    sidebar = app._sidebar
    assert sidebar is not None
    _sidebar_footer(app)
    now[0] = 1_000.0 + _HINT_CYCLE_SECONDS + 0.1
    _, flow_before = _sidebar_footer(app)
    assert "2/" in flow_before and "Ctrl+X menu" not in flow_before
    started = sidebar._hint_scroll_start
    sidebar.set_keybind_hints(focus="Shift+Tab", toggle="Ctrl+\\", chord="Ctrl+X")
    assert sidebar._hint_scroll_start == started, "changing keybind hints does not restart the cycle"
    pinned, sliding = app._sidebar_shortcut_hints()
    sidebar._shortcut_hints = lambda: (pinned, (*sliding, ("F9", "custom")))

    now[0] += 0.1
    _, flow_after = _sidebar_footer(app)
    assert sidebar._hint_scroll_start == started
    assert flow_after.split()[0] == flow_before.split()[0], "a new hint at the end does not restart at hint 1"
    app.app.close()


async def test_sidebar_footer_flow_is_the_same_while_working(tmp_path: Path, monkeypatch):
    """Working rotates the sidebar footer on the idle hints minus exit; interrupt stays in status hints."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    app.app.dispatch(KeyEvent(key="backtab"))
    app.app.dispatch(KeyEvent(key="backtab"))
    sidebar = app._sidebar
    assert sidebar is not None

    idle_pinned, idle_flow = app._sidebar_shortcut_hints()
    assert "interrupt" not in {label for _, label in idle_flow}
    gate = asyncio.Event()
    task = asyncio.create_task(gate.wait())
    app._busy = True
    app._task = task
    try:
        working_pinned, working_flow = app._sidebar_shortcut_hints()
        assert working_pinned == idle_pinned
        assert "interrupt" not in {label for _, label in working_flow}
        assert set(working_flow) <= set(idle_flow), "only keys available while idle (Ctrl+D exit) leave the flow"
        assert any("interrupt" in text for text in app._status_shortcuts())
        _, _, flow_pairs = sidebar._inactive_hint_groups()
        fitting = WorkspaceSidebar._fitting_flow_hints(
            flow_pairs, sidebar.rect.width, reserve_pager=len(flow_pairs) > 1
        )
        _, flow_row = _sidebar_footer(app)
        assert "Ctrl+C" not in flow_row
        assert f"1/{len(fitting)} ›" in flow_row, "interrupt does not add a pager slot while working"
        assert sidebar._hint_urgent_active is False
        assert sidebar._hint_timer is not None, "the footer keeps cycling while a request runs"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        app._busy = False
        app._task = None
        app.app.close()


async def test_sidebar_footer_flows_the_interrupt_hint_and_preempts_urgent_alerts(tmp_path: Path, monkeypatch):
    """An interrupt hint is one flowing tip (error tone); urgent alerts preempt and pause the flow phase."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    now = [1_000.0]
    app.app.clock = lambda: now[0]
    app.app.resize(120, 30)
    app.app.mount()
    app.app.dispatch(KeyEvent(key="backtab"))
    app.app.dispatch(KeyEvent(key="backtab"))
    sidebar = app._sidebar
    assert sidebar is not None

    # Advance to hint #2 in the normal flow so we can verify phase survives a long urgent turn.
    _sidebar_footer(app)
    now[0] = 1_000.0 + _HINT_CYCLE_SECONDS + 0.2
    _, flow_normal = _sidebar_footer(app)
    assert "2/" in flow_normal

    # A directly supplied interrupt hint stays in the flow rotation: at its turn it is painted in the
    # error tone with the pager and a scheduled cycle wake instead of freezing the footer on Ctrl+C/Esc.
    pinned, sliding = app._sidebar_shortcut_hints()
    sidebar._shortcut_hints = lambda: (pinned, (("Ctrl+C/Esc", "interrupt"), *sliding))
    canvas = app.app.render()
    flow_y = sidebar.rect.bottom - 1
    flow_row = "".join(canvas.cells[flow_y][sidebar.rect.x + dx].character for dx in range(sidebar.rect.width))
    assert "Ctrl+C/Esc" in flow_row and "2/" in flow_row
    assert canvas.cells[flow_y][sidebar.rect.x + 1].style.foreground == app.app.theme.error
    assert sidebar._hint_urgent_active is False
    assert sidebar._hint_animating is False
    assert sidebar._hint_timer is not None, "the flow keeps cycling while a request runs"

    # A single alert still preempts immediately in the warning tone without a pager.
    sidebar._shortcut_hints = lambda: (pinned, (("Ctrl+X !", "next alert"), *sliding))
    canvas = app.app.render()
    flow_row = "".join(canvas.cells[flow_y][sidebar.rect.x + dx].character for dx in range(sidebar.rect.width))
    assert "next alert" in flow_row
    assert "1/" not in flow_row and "2/" not in flow_row
    assert canvas.cells[flow_y][sidebar.rect.x + 1].style.foreground == app.app.theme.warning
    assert sidebar._hint_animating is False

    # Two simultaneous alerts schedule a wake timer, hover-freeze, and click-cycle.
    sidebar._shortcut_hints = lambda: (
        pinned,
        (("Ctrl+X !", "next alert"), ("F2", "next alert"), *sliding),
    )
    canvas = app.app.render()
    assert sidebar._hint_timer is not None
    now[0] += _HINT_HOLD_SECONDS + 0.1
    canvas = app.app.render()
    flow_row = "".join(canvas.cells[flow_y][sidebar.rect.x + dx].character for dx in range(sidebar.rect.width))
    assert "F2" in flow_row and "next alert" in flow_row and "2/2 ›" in flow_row
    assert canvas.cells[flow_y][sidebar.rect.x + 1].style.foreground == app.app.theme.warning

    # Hovering keeps urgent hint #2 frozen rather than snapping back to hint #1.
    app.app.dispatch(MouseEvent(action=MouseAction.MOVE, x=sidebar.rect.x + 2, y=flow_y, button=3))
    now[0] += _HINT_HOLD_SECONDS * 2
    _, flow_hovered_urgent = _sidebar_footer(app)
    assert "next alert" in flow_hovered_urgent

    # Clicking Row 2 during urgent mode cycles urgent hints without stealing composer focus
    # and gives the newly shown urgent hint a full hold window after unhovering.
    app.app.dispatch(MouseEvent(action=MouseAction.DOWN, x=sidebar.rect.x + 2, y=flow_y, button=0))
    assert app.app.focused_widget() is app.composer
    _, flow_clicked_urgent = _sidebar_footer(app)
    assert "Ctrl+X" in flow_clicked_urgent
    app.app.dispatch(MouseEvent(action=MouseAction.MOVE, x=sidebar.rect.right + 10, y=flow_y, button=3))
    now[0] += _HINT_HOLD_SECONDS * 0.5
    _, flow_urgent_held = _sidebar_footer(app)
    assert "Ctrl+X" in flow_urgent_held, "stepped urgent hint gets a full fresh hold window"

    # Even after a long urgent run (20 s), clearing urgent restores regular hint #2 cleanly.
    now[0] += 20.0
    sidebar._shortcut_hints = lambda: (pinned, sliding)
    _, flow_resumed = _sidebar_footer(app)
    assert "2/" in flow_resumed

    # Even when compacted to key-only, the interrupt hint retains its semantic tone.
    compact_interrupt = WorkspaceSidebar._fit_flow_hint(("Ctrl+C/Esc", "interrupt"), 7)
    assert compact_interrupt is not None and compact_interrupt.tone == "interrupt"
    app.app.close()


def test_sidebar_footer_hover_pauses_and_click_steps_without_stealing_focus(tmp_path: Path, monkeypatch):
    """Hovering lifts the row, snaps mid-transition cleanly, shows pointer cursor; clicking steps without focus steal."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    now = [1_000.0]
    app.app.clock = lambda: now[0]
    app.app.resize(120, 30)
    app.app.mount()
    app.app.dispatch(KeyEvent(key="backtab"))
    app.app.dispatch(KeyEvent(key="backtab"))
    sidebar = app._sidebar
    assert sidebar is not None and app.app.focused_widget() is app.composer

    _, flow1 = _sidebar_footer(app)
    assert "⌘ Ctrl+X menu" in flow1 and "1/" in flow1 and flow1.rstrip().endswith("›")
    flow_y = sidebar.rect.bottom - 1

    # Move pointer over the flow row mid-transition: snaps to a clean settled hint and highlights the row + pager.
    now[0] += _HINT_HOLD_SECONDS + _HINT_OUT_SECONDS * 0.5
    app.app.dispatch(MouseEvent(action=MouseAction.MOVE, x=sidebar.rect.x + 2, y=flow_y, button=3))
    canvas_hover = app.app.render()
    flow_paused = "".join(canvas_hover.cells[flow_y][sidebar.rect.x + dx].character for dx in range(sidebar.rect.width))
    assert "⌘ Ctrl+X menu" in flow_paused, "hovering mid-transition snaps to crisp settled text"
    assert canvas_hover.cells[flow_y][sidebar.rect.x].style.background == app.app.theme.surface_alt
    assert canvas_hover.cells[flow_y][sidebar.rect.right - 2].style.foreground == app.app.theme.accent_bright
    assert sidebar._pointer_cursor_active is True
    assert sidebar._hint_animating is False

    # Time passing while hovered does not advance the hint.
    now[0] += _HINT_CYCLE_SECONDS * 3
    _, flow_still_paused = _sidebar_footer(app)
    assert flow_still_paused.strip() == flow_paused.strip()

    # Clicking the flow row steps immediately to hint #2 without stealing focus from the composer.
    app.app.dispatch(MouseEvent(action=MouseAction.DOWN, x=sidebar.rect.x + 2, y=flow_y, button=0))
    assert app.app.focused_widget() is app.composer
    _, flow2 = _sidebar_footer(app)
    assert "2/" in flow2 and "Ctrl+X menu" not in flow2

    # Leaving the footer resets the pointer cursor and resumes the clock cleanly.
    app.app.dispatch(MouseEvent(action=MouseAction.MOVE, x=sidebar.rect.right + 10, y=flow_y, button=3))
    assert sidebar._pointer_cursor_active is False
    now[0] += _HINT_CYCLE_SECONDS + 0.1
    _, flow3 = _sidebar_footer(app)
    assert "3/" in flow3

    # Clicking during the incoming half of transition 3 -> 4 (while hint #4 is already gliding in) jumps to #5.
    now[0] += _HINT_HOLD_SECONDS + _HINT_OUT_SECONDS + _HINT_IN_SECONDS * 0.5
    _sidebar_footer(app)
    app.app.dispatch(MouseEvent(action=MouseAction.DOWN, x=sidebar.rect.x + 2, y=flow_y, button=0))
    _, flow_jumped = _sidebar_footer(app)
    assert "5/" in flow_jumped
    app.app.close()


def test_sidebar_footer_compacts_verbose_flow_hints_monotonically():
    """Long hints compact cleanly in narrow sidebars and never drop labels monotonically when widened."""
    fitted_24 = WorkspaceSidebar._fitting_hints((("Option+↑/↓", "jump to message"),), 24)
    assert fitted_24 == (("Option+↑/↓", "jump msg"),)
    fitted_18 = WorkspaceSidebar._fitting_hints((("Option+↑/↓", "jump to message"),), 18)
    assert fitted_18 == (("⌥↑/↓", "jump msg"),)
    # Widening from 20 -> 24 with reserve_pager=True must never drop PgUp/PgDn's label.
    pool = tuple((f"Ctrl+X {i}", f"act{i}") for i in range(9)) + (("PgUp/PgDn", "scroll"),)
    at_24 = dict(WorkspaceSidebar._fitting_hints(pool, 24, reserve_pager=True))
    assert at_24.get("PgUp/PgDn") == "scroll"


def test_status_line_keeps_its_keys_when_the_sidebar_has_no_footer_rows(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 3)
    app.app.mount()
    app.app.dispatch(KeyEvent(key="backtab"))
    app.app.dispatch(KeyEvent(key="backtab"))
    _canvas_text(app)

    assert app._sidebar_shown_now() is True
    assert app._sidebar is not None and app._sidebar.footer_visible() is False
    assert app._status_right().text.strip() != "", "without a footer the status line still advertises shortcuts"
    app.app.close()


def test_sidebar_footer_hides_status_keys_but_keeps_plugin_segments(tmp_path: Path, monkeypatch):
    from test_zettcode_app import rows_and_commands

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    plugins = rows_and_commands(extra=(("status", "right", lambda _context: "plug-status"),))
    app = build_app(plugins=plugins)
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    app.app.dispatch(KeyEvent(key="backtab"))
    app.app.dispatch(KeyEvent(key="backtab"))

    right = app._status_right().text
    assert "plug-status" in right
    assert "jump to message" not in right
    app.app.close()


def test_sidebar_hint_slicing_and_edge_fade_handle_wide_and_combining_glyphs():
    from zettcode.tui import Span, Style

    # Wide glyph straddling left edge leaves a blank cell; wide glyph overflowing right stops across spans.
    spans = (Span("a界b", Style()), Span("c", Style()))
    assert "".join(span.text for span in WorkspaceSidebar._slice_hint_spans(spans, 2, 4)) == " bc"
    overflow_spans = (Span("a界", Style()), Span("x", Style()))
    assert "".join(span.text for span in WorkspaceSidebar._slice_hint_spans(overflow_spans, 0, 2)) == "a"
    # Combining mark after left-edge wide padding is not attached to the padding space.
    comb_spans = (Span("界\u0301a", Style()),)
    assert "".join(span.text for span in WorkspaceSidebar._slice_hint_spans(comb_spans, 1, 3)) == " a"
    # Edge fade keeps combining marks glued to their base glyph and preserves style flags.
    faded = WorkspaceSidebar._fade_edge_spans(
        (Span("ae\u0301", Style(foreground="#ffffff", background="#2d353b", bold=True)),),
        background="#2d353b",
        fade_left=False,
        fade_right=True,
    )
    assert [s.text for s in faded] == ["a", "e\u0301"]
    assert faded[-1].style.foreground != "#ffffff" and faded[-1].style.bold is True


def test_keybinds_page_captures_complex_option_command_and_multi_modifier_combos():
    from zettcode.app.ui.widgets.keybinds_page import KeybindsPage

    captured: list[tuple[str, str]] = []
    page = KeybindsPage(
        {},
        on_change=lambda action, key: captured.append((action, key)),
        on_reset_all=lambda: None,
        on_cancel=lambda: None,
    )
    harness = Harness(page, width=90, height=20)
    # Enter capture mode on toggle_sidebar and press Option+Cmd+S.
    harness.app.dispatch(KeyEvent(key="enter"))
    assert page.capturing is True
    harness.app.dispatch(KeyEvent(key="s", alt=True, meta=True))
    assert page.capturing is False
    assert captured[-1] == ("toggle_sidebar", "alt_meta_s")

    # Capture Ctrl+Option+Shift+Cmd+K and Option+Cmd+-.
    harness.app.dispatch(KeyEvent(key="enter"))
    harness.app.dispatch(KeyEvent(key="ctrl_k", alt=True, shift=True, meta=True))
    assert captured[-1] == ("toggle_sidebar", "ctrl_alt_shift_meta_k")

    harness.app.dispatch(KeyEvent(key="enter"))
    harness.app.dispatch(KeyEvent(key="-", alt=True, meta=True))
    assert captured[-1] == ("toggle_sidebar", "alt_meta_-")

    # macOS Option-composed text gives an actionable terminal-configuration hint instead of failing silently.
    harness.app.dispatch(KeyEvent(key="enter"))
    harness.app.dispatch(TextEvent(text="ß"))
    assert page.capturing is True
    assert "Kitty keyboard protocol" in page._note


def test_complex_option_command_shortcut_dispatches_end_to_end_from_raw_kitty_bytes(tmp_path: Path, monkeypatch):
    """Rebinding ``toggle_sidebar`` to ``Option+Cmd+S`` triggers live from raw Kitty ``CSI 223::115;11u`` bytes."""
    from zettcode.tui.input.bridge import translate
    from zettcode.tui.input.decoder import InputDecoder

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    app.rebind_key("toggle_sidebar", "Option+Cmd+S", persist=False)
    assert app._sidebar_visible is False

    events = [translate(ev) for ev in InputDecoder().feed(b"\x1b[223::115;11u")]
    assert len(events) == 1
    app.app.dispatch(events[0])
    assert app._sidebar_visible is True
    app.app.close()


def test_sidebar_footer_overlapping_hover_and_urgent_pause_does_not_double_shift_and_clears_pointer_cursor(
    tmp_path: Path, monkeypatch
):
    """Overlapping hover + urgent pauses preserve exact phase, and focus/modal clears the pointer cursor."""
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    now = [1_000.0]
    app.app.clock = lambda: now[0]
    app.app.resize(120, 30)
    app.app.mount()
    app.app.dispatch(KeyEvent(key="backtab"))
    app.app.dispatch(KeyEvent(key="backtab"))
    sidebar = app._sidebar
    assert sidebar is not None
    flow_y = sidebar.rect.bottom - 1

    # Start at t=1000, hover at t=1001, urgent starts at t=1002, unhover at t=1005, urgent clears at t=1008.
    _sidebar_footer(app)
    assert sidebar._hint_scroll_start == 1_000.0
    now[0] = 1_001.0
    app.app.dispatch(MouseEvent(action=MouseAction.MOVE, x=sidebar.rect.x + 2, y=flow_y, button=3))
    assert sidebar._pointer_cursor_active is True

    pinned, sliding = app._sidebar_shortcut_hints()
    now[0] = 1_002.0
    sidebar._shortcut_hints = lambda: (pinned, (("Ctrl+X !", "next alert"), *sliding))
    _sidebar_footer(app)

    now[0] = 1_005.0
    app.app.dispatch(MouseEvent(action=MouseAction.MOVE, x=sidebar.rect.right + 10, y=flow_y, button=3))
    assert sidebar._pointer_cursor_active is False

    now[0] = 1_008.0
    sidebar._shortcut_hints = lambda: (pinned, sliding)
    _sidebar_footer(app)
    # Saved elapsed time must be exactly 1.0s (not negative / shifted into the future).
    assert sidebar._hint_scroll_start == 1_007.0

    # Hovering Row 1 and clicking it focuses the sidebar AND clears the pointer cursor cleanly.
    row1_y = sidebar.rect.bottom - 2
    app.app.dispatch(MouseEvent(action=MouseAction.MOVE, x=sidebar.rect.x + 2, y=row1_y, button=3))
    assert sidebar._pointer_cursor_active is True
    app.app.dispatch(MouseEvent(action=MouseAction.DOWN, x=sidebar.rect.x + 2, y=row1_y, button=0))
    assert app.app.focused_widget() is sidebar
    assert sidebar._pointer_cursor_active is False
    app.app.close()


async def test_discovery_merge_and_load_more_seed_conversation_bytes(tmp_path: Path, monkeypatch):
    from zettcode.app.agent.workbench import DiscoveredSession, native_session_key

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    wb = app._ensure_workbench()
    primary = app._primary_session_state()
    assert primary is not None
    primary.conversation_bytes = None
    primary.title = "Live title"
    primary.last_activity_at = 1234.0
    primary.activity_estimated = False
    sid = primary.session_id or "session-0001"

    other = (tmp_path / "other").resolve()
    other.mkdir()
    primary_item = DiscoveredSession(
        key=primary.key,
        session_id=sid,
        workspace=primary.workspace,
        runtime_kind="native",
        title="Disk title",
        harness_id=None,
        model=None,
        effort=None,
        updated_at=2222.0,
        has_messages=True,
        conversation_bytes=5 * 1024 * 1024,
    )
    other_item = DiscoveredSession(
        key=native_session_key("new-1"),
        session_id="new-1",
        workspace=other,
        runtime_kind="native",
        title="Other",
        harness_id=None,
        model=None,
        effort=None,
        updated_at=time.time(),
        has_messages=True,
        conversation_bytes=200 * 1024,
    )
    app._merge_discovered_sessions([primary_item, other_item])

    # Matching primary row gets the discovered size without overwriting live title/activity.
    assert primary.conversation_bytes == 5 * 1024 * 1024
    assert primary.title == "Live title" and primary.last_activity_at == 1234.0
    assert wb.sessions[native_session_key("new-1")].conversation_bytes == 200 * 1024

    # A known live sample is not overwritten by a later discovery merge.
    primary.conversation_bytes = 999
    app._merge_discovered_sessions(
        [
            DiscoveredSession(
                key=primary.key,
                session_id=sid,
                workspace=primary.workspace,
                runtime_kind="native",
                title="Disk title",
                harness_id=None,
                model=None,
                effort=None,
                updated_at=3333.0,
                has_messages=True,
                conversation_bytes=777,
            )
        ]
    )
    assert primary.conversation_bytes == 999

    # A copied session id in another workspace or runtime must not enrich this row.
    primary.conversation_bytes = None
    primary.last_activity_at = 1234.0
    primary.activity_estimated = False
    app._merge_discovered_sessions(
        [
            DiscoveredSession(
                key=primary.key,
                session_id=sid,
                workspace=other,
                runtime_kind="native",
                title="Elsewhere",
                harness_id=None,
                model=None,
                effort=None,
                updated_at=4444.0,
                has_messages=True,
                conversation_bytes=4 * 1024 * 1024,
            ),
            DiscoveredSession(
                key=primary.key,
                session_id=sid,
                workspace=primary.workspace,
                runtime_kind="external",
                title="Wrong runtime",
                harness_id="codex",
                model=None,
                effort=None,
                updated_at=5555.0,
                has_messages=True,
                conversation_bytes=3 * 1024 * 1024,
            ),
        ]
    )
    assert primary.conversation_bytes is None and primary.last_activity_at == 1234.0

    # A startup placeholder timestamp is replaced when discovery supplies the stored one.
    primary.activity_estimated = True
    primary.last_activity_at = 9999.0
    app._merge_discovered_sessions(
        [
            DiscoveredSession(
                key=primary.key,
                session_id=sid,
                workspace=primary.workspace,
                runtime_kind="native",
                title="Disk title",
                harness_id=None,
                model=None,
                effort=None,
                updated_at=2222.0,
                has_messages=True,
                conversation_bytes=5 * 1024 * 1024,
            )
        ]
    )
    assert primary.conversation_bytes == 5 * 1024 * 1024
    assert primary.last_activity_at == 2222.0 and primary.activity_estimated is False

    def fake_discover(workspace: Path, **kwargs: object):
        del kwargs
        return [
            DiscoveredSession(
                key=native_session_key("paged-1"),
                session_id="paged-1",
                workspace=workspace,
                runtime_kind="native",
                title="Paged",
                harness_id=None,
                model=None,
                effort=None,
                updated_at=time.time(),
                has_messages=True,
                conversation_bytes=600 * 1024,
            )
        ], False

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_workspace_sessions", fake_discover)
    app._load_more_workspace_sessions(other)
    for _ in range(200):
        if native_session_key("paged-1") in wb.sessions:
            break
        await asyncio.sleep(0.01)
    assert wb.sessions[native_session_key("paged-1")].conversation_bytes == 600 * 1024

    # Scoring and painting use the cached sample and never run a new stat.
    def forbidden(*args: object, **kwargs: object) -> int | None:
        raise AssertionError("size stat during scoring/painting")

    monkeypatch.setattr("zettcode.app.agent.workbench.native_session_bytes", forbidden)
    monkeypatch.setattr("zettcode.app.agent.workbench.external_session_bytes", forbidden)
    monkeypatch.setattr("zettcode.app.agent.workbench._file_size", forbidden)
    app.app.resize(120, 30)
    app.app.dispatch(KeyEvent(key="ctrl_backslash"))
    assert app._sidebar_visible is True
    assert wb.ordered_workspaces()
    _canvas_text(app)
    await app._stop_workbench()


async def test_secondary_turn_settlement_refreshes_bytes_and_guards_stale_and_failed_samples(
    tmp_path: Path, monkeypatch
):
    import threading

    from zett_agent.messages import UserMessage

    from zettcode.app.agent.workbench import native_session_key
    from zettcode.engine.storage.store import SessionStore

    store = tmp_path / "store"
    ws = (tmp_path / "ws").resolve()
    ws.mkdir()
    session_store = SessionStore(store, ws)
    await session_store.append("s-refresh", "r1", UserMessage(content="x" * 700_000))
    actual_size = session_store.session_path("s-refresh").stat().st_size
    assert actual_size >= 512 * 1024

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    monkeypatch.setattr(app, "_workbench_store", lambda: store)
    app.app.resize(120, 30)
    wb = app._ensure_workbench()
    row = TuiSessionState(
        key=native_session_key("s-refresh"),
        workspace=ws,
        runtime_kind="native",
        session_id="s-refresh",
        title="Refresh",
        status="working",
        turn_started_at=time.time() - 1.0,
        last_activity_at=time.time() - 1.0,
        conversation_bytes=30 * 1024,
    )
    wb.add_session(row)

    app._on_driver_finished(row.key, True, "done", None)
    for _ in range(200):
        if row.conversation_bytes == actual_size:
            break
        await asyncio.sleep(0.01)
    assert row.conversation_bytes == actual_size

    # A sample that returns after a newer turn started must not overwrite the row.
    started = threading.Event()
    release = threading.Event()

    def slow_bytes(workspace: Path, session_id: str, **kwargs: object) -> int:
        del workspace, session_id, kwargs
        started.set()
        release.wait(timeout=2.0)
        return 8 * 1024 * 1024

    monkeypatch.setattr("zettcode.app.agent.workbench.native_session_bytes", slow_bytes)
    row.conversation_bytes = 12345
    row.last_activity_at = 111.0
    app._refresh_conversation_bytes(row)
    for _ in range(200):
        if started.is_set():
            break
        await asyncio.sleep(0.01)
    row.last_activity_at = 222.0
    release.set()
    await asyncio.sleep(0.05)
    assert row.conversation_bytes == 12345

    # A failed stat leaves the known size intact; a later successful sample updates it.
    monkeypatch.setattr("zettcode.app.agent.workbench.native_session_bytes", lambda *args, **kwargs: None)
    row.conversation_bytes = 23456
    row.last_activity_at = 333.0
    app._refresh_conversation_bytes(row)
    await asyncio.sleep(0.05)
    assert row.conversation_bytes == 23456

    monkeypatch.setattr("zettcode.app.agent.workbench.native_session_bytes", lambda *args, **kwargs: 6 * 1024 * 1024)
    row.last_activity_at = 444.0
    app._refresh_conversation_bytes(row)
    for _ in range(200):
        if row.conversation_bytes == 6 * 1024 * 1024:
            break
        await asyncio.sleep(0.01)
    assert row.conversation_bytes == 6 * 1024 * 1024
    await app._stop_workbench()


async def test_primary_session_seeds_bytes_from_disk_preserves_on_same_key_rebuild_and_refreshes_on_turn_settlement(
    tmp_path: Path, monkeypatch
):
    from zett_agent.messages import UserMessage

    from zettcode.engine.storage.store import SessionStore

    store = tmp_path / "store"
    ws = (tmp_path / "ws").resolve()
    ws.mkdir()
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.agent.runtime.config.workspace = ws
    app.client.workspace = ws
    monkeypatch.setattr(app, "_workbench_store", lambda: store)
    sid = app.client.session.id
    session_store = SessionStore(store, ws)
    await session_store.append(sid, "r1", UserMessage(content="x" * 700_000))
    seeded_size = session_store.session_path(sid).stat().st_size
    assert seeded_size >= 512 * 1024

    app.app.resize(120, 30)
    app._ensure_workbench()
    primary = app._primary_session_state()
    assert primary is not None and primary.workspace == ws
    assert primary.conversation_bytes == seeded_size

    # A same-key rebuild keeps the known sample without probing disk state again.
    probes: list[str] = []

    def forbidden_probe(*args: object, **kwargs: object) -> tuple[int, float] | None:
        del args, kwargs
        probes.append("disk_state")
        raise AssertionError("same-key rebuild must not probe the conversation file")

    def forbidden_bytes(*args: object, **kwargs: object) -> int | None:
        del args, kwargs
        probes.append("bytes")
        raise AssertionError("same-key rebuild must not probe conversation bytes")

    monkeypatch.setattr("zettcode.app.agent.workbench.native_session_disk_state", forbidden_probe)
    monkeypatch.setattr("zettcode.app.agent.workbench.native_session_bytes", forbidden_bytes)
    app._sync_primary_workbench()
    rebuilt = app._primary_session_state()
    assert rebuilt is not None and rebuilt is not primary
    assert rebuilt.conversation_bytes == seeded_size
    assert probes == []

    # A foreground turn settlement refreshes the sample; an idle busy transition does not.
    calls: list[str] = []

    def fake_bytes(workspace: Path, session_id: str, **kwargs: object) -> int:
        del workspace, kwargs
        calls.append(session_id)
        return 7 * 1024 * 1024

    monkeypatch.setattr("zettcode.app.agent.workbench.native_session_bytes", fake_bytes)
    rebuilt.conversation_bytes = 30 * 1024
    rebuilt.turn_started_at = time.time()
    rebuilt.last_activity_at = rebuilt.turn_started_at
    app._set_busy(False)
    for _ in range(200):
        if rebuilt.conversation_bytes == 7 * 1024 * 1024:
            break
        await asyncio.sleep(0.01)
    assert rebuilt.conversation_bytes == 7 * 1024 * 1024 and calls == [sid]

    rebuilt.conversation_bytes = 30 * 1024
    rebuilt.turn_started_at = None
    app._set_busy(False)
    await asyncio.sleep(0.05)
    assert rebuilt.conversation_bytes == 30 * 1024 and calls == [sid]
    await app._stop_workbench()


async def test_restored_primary_uses_saved_activity_and_large_old_log_does_not_outrank_recent_small(
    tmp_path: Path, monkeypatch
):
    import os
    from datetime import datetime, timezone

    import pytest
    from zett_agent.messages import UserMessage

    from zettcode.engine.storage.metadata import SESSION_METADATA_FILE, read_session_metadata, write_session_metadata
    from zettcode.engine.storage.store import SessionStore

    fixed_now = 1_700_000_000.0
    old_time = fixed_now - 14.0 * 86_400.0
    store = tmp_path / "store"
    ws = (tmp_path / "ws").resolve()
    ws.mkdir()
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.agent.runtime.config.workspace = ws
    app.client.workspace = ws
    monkeypatch.setattr(app, "_workbench_store", lambda: store)
    sid = app.client.session.id
    session_store = SessionStore(store, ws)
    await session_store.append(sid, "r1", UserMessage(content="x" * (4 * 1024 * 1024 + 100)))
    data_path = session_store.session_path(sid)
    meta_path = session_store.session_dir(sid) / SESSION_METADATA_FILE
    metadata = read_session_metadata(meta_path, sid)
    assert metadata is not None
    old_dt = datetime.fromtimestamp(old_time, tz=timezone.utc)
    assert write_session_metadata(meta_path, metadata.model_copy(update={"created_at": old_dt, "updated_at": old_dt}))
    os.utime(data_path, (old_time, old_time))
    app.transcript.user_message("earlier conversation")
    monkeypatch.setattr("zettcode.app.ui.workbench_mixin.time", lambda: fixed_now)

    app.app.resize(120, 30)
    wb = app._ensure_workbench()
    primary = app._primary_session_state()
    assert primary is not None
    assert primary.conversation_bytes == data_path.stat().st_size
    assert primary.last_activity_at == pytest.approx(old_time, abs=1.0)
    assert primary.activity_estimated is False and primary.turn_started_at is None
    assert wb.workspace_score(primary.workspace, now=primary.last_activity_at) == pytest.approx(2.5)

    recent = (tmp_path / "recent").resolve()
    wb.ensure_workspace(recent, added_at=fixed_now)
    wb.add_session(
        TuiSessionState(
            "recent-1",
            recent,
            session_id="recent-1",
            status="unloaded",
            last_activity_at=fixed_now - 60.0,
            conversation_bytes=30 * 1024,
        )
    )
    assert wb.workspace_score(primary.workspace, now=fixed_now) == 0.0
    order = wb.ordered_workspaces(now=fixed_now)
    assert order.index(recent) < order.index(primary.workspace)
    await app._stop_workbench()


async def test_sidebar_opens_with_timezone_naive_saved_metadata(tmp_path: Path, monkeypatch):
    import os
    from datetime import datetime

    import pytest
    from zett_agent.messages import UserMessage

    from zettcode.app.agent.workbench import load_native_session_snapshot, native_session_key
    from zettcode.engine.storage.metadata import SESSION_METADATA_FILE, read_session_metadata, write_session_metadata
    from zettcode.engine.storage.store import SessionStore

    store = tmp_path / "store"
    ws = (tmp_path / "ws").resolve()
    ws.mkdir()
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.agent.runtime.config.workspace = ws
    app.client.workspace = ws
    monkeypatch.setattr(app, "_workbench_store", lambda: store)
    sid = app.client.session.id
    session_store = SessionStore(store, ws)

    def make_naive(session_id: str, file_time: float) -> Path:
        meta_path = session_store.session_dir(session_id) / SESSION_METADATA_FILE
        metadata = read_session_metadata(meta_path, session_id)
        assert metadata is not None
        assert write_session_metadata(
            meta_path, metadata.model_copy(update={"updated_at": datetime(2023, 11, 1, 12, 0, 0)})
        )
        data_path = session_store.session_path(session_id)
        os.utime(data_path, (file_time, file_time))
        return data_path

    await session_store.append(sid, "r1", UserMessage(content="primary hello"))
    primary_data = make_naive(sid, 1_699_000_000.0)
    await session_store.append("healthy-1", "r1", UserMessage(content="healthy hello"))
    await session_store.append("naive-2", "r1", UserMessage(content="naive secondary hello"))
    naive_data = make_naive("naive-2", 1_698_500_000.0)

    app.app.resize(120, 30)
    app.app.dispatch(KeyEvent(key="ctrl_backslash"))
    assert app._sidebar_visible is True
    _canvas_text(app)
    wb = app._workbench
    assert wb is not None
    for _ in range(200):
        if wb.discovered:
            break
        await asyncio.sleep(0.01)
    assert wb.discovered is True
    assert native_session_key(sid) in wb.sessions
    assert native_session_key("healthy-1") in wb.sessions
    assert native_session_key("naive-2") in wb.sessions

    primary = app._primary_session_state()
    assert primary is not None
    assert primary.conversation_bytes == primary_data.stat().st_size
    assert primary.last_activity_at == pytest.approx(1_699_000_000.0, abs=1.0)
    naive_row = wb.sessions[native_session_key("naive-2")]
    assert naive_row.conversation_bytes == naive_data.stat().st_size
    assert naive_row.last_activity_at == pytest.approx(1_698_500_000.0, abs=1.0)

    snapshot = await asyncio.to_thread(load_native_session_snapshot, ws, "naive-2", store=store)
    assert snapshot.updated_at == pytest.approx(1_698_500_000.0, abs=1.0)
    await app._workbench_activate(native_session_key("naive-2"))
    assert naive_row.status == "idle"
    assert any("naive secondary hello" in getattr(entry, "text", "") for entry in naive_row.transcript.entries)
    await app._stop_workbench()


async def test_first_foreground_prompt_with_workbench_open_rekeys_primary_and_samples_journal(
    tmp_path: Path, monkeypatch
):
    from contextlib import asynccontextmanager

    from zettcode.app.ui.foreground import ForegroundChoice
    from zettcode.harness import Capabilities, Conversation, Harness, HarnessDescriptor, TurnEnd
    from zettcode.sdk import external_session
    from zettcode.sdk.harnesses import ExternalBackend

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])

    class ScriptedTurn(Conversation):
        resume_handle = "scripted-handle"

        async def turn(self, prompt: object) -> object:
            del prompt
            yield AssistantText("external reply")
            yield TurnEnd()

    class ScriptedHarness(Harness):
        id = "scripted"
        title = "Scripted"
        capabilities = Capabilities(resume=True, select_model=True)

        @asynccontextmanager
        async def open(self, options: object):
            del options
            yield ScriptedTurn()

    descriptor = HarnessDescriptor("scripted", "Scripted", ScriptedHarness.capabilities)
    backend = ExternalBackend(descriptor, lambda: ScriptedHarness())
    monkeypatch.setattr(external_session, "external_backends", lambda: {"scripted": backend})

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    wb = app._ensure_workbench()
    app._use_foreground(ForegroundChoice("scripted", "Scripted", "fixed", "fixed"))
    draft = app._primary_session_state()
    assert draft is not None and draft.key == "primary:external-draft"

    assert app.submit("hello") is True
    await asyncio.wait_for(app.task, 5.0)
    session = app._foreground_session
    assert session is not None
    key = f"ext:scripted:{session.id}"
    row = wb.sessions.get(key)
    assert row is not None and app._primary_session_key == key
    assert row.session_id == session.id and row.turn_started_at is None
    journal = external_session._journal(session.workspace, session.id)
    expected_size = journal.path.stat().st_size
    for _ in range(200):
        if row.conversation_bytes == expected_size:
            break
        await asyncio.sleep(0.01)
    assert row.conversation_bytes == expected_size and row.conversation_bytes > 0
    await app._stop_workbench()


async def test_startup_discovery_uses_the_configured_store(tmp_path: Path, monkeypatch):
    import threading

    from zett_agent.messages import UserMessage

    from zettcode.app.agent import workbench as workbench_module
    from zettcode.app.agent.workbench import DiscoveredSession, native_session_key
    from zettcode.engine.storage.store import SessionStore

    configured_store = tmp_path / "configured"
    other_store = tmp_path / "other"
    ws = (tmp_path / "ws").resolve()
    ws.mkdir()
    sid = "session-0001"
    configured_session = SessionStore(configured_store, ws)
    await configured_session.append(sid, "r1", UserMessage(content="c" * 700_000))
    configured_size = configured_session.session_path(sid).stat().st_size
    other_session = SessionStore(other_store, ws)
    await other_session.append(sid, "r1", UserMessage(content="o" * 100))
    other_size = other_session.session_path(sid).stat().st_size
    assert configured_size > 64 * 1024 and other_size < configured_size

    gate = threading.Event()
    seen: list[dict[str, object]] = []

    def spy(**kwargs: object) -> list[DiscoveredSession]:
        seen.append(kwargs)
        gate.wait(timeout=5.0)
        size = configured_size if kwargs.get("store") == configured_store else other_size
        return [
            DiscoveredSession(
                key=native_session_key(sid),
                session_id=sid,
                workspace=ws,
                runtime_kind="native",
                title="Stored",
                harness_id=None,
                model=None,
                effort=None,
                updated_at=1_700_000_000.0,
                has_messages=True,
                conversation_bytes=size,
            )
        ]

    monkeypatch.setattr(workbench_module, "discover_disk_sessions", spy)
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.agent.runtime.config.workspace = ws
    app.client.workspace = ws
    monkeypatch.setattr(app, "_workbench_store", lambda: configured_store)
    app.app.resize(120, 30)
    wb = app._ensure_workbench()
    primary = app._primary_session_state()
    assert primary is not None
    primary.conversation_bytes = None
    primary.last_activity_at = 1_700_000_000.0
    primary.activity_estimated = False

    gate.set()
    for _ in range(200):
        if wb.discovered:
            break
        await asyncio.sleep(0.01)
    assert wb.discovered is True
    assert seen and seen[0].get("store") == configured_store
    assert primary.conversation_bytes == configured_size
    await app._stop_workbench()


def test_page_up_and_down_still_scroll_the_transcript_with_the_sidebar_focused(tmp_path: Path, monkeypatch):
    """PageUp/PageDown belong to the shell's scroll bindings, not the sidebar, and must bubble to them.

    The sidebar returns before building rows for the keys it does not own, so the dispatch stays
    cheap while the transcript still scrolls a page per key press.
    """
    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 30)
    app.app.mount()
    for index in range(80):
        app.transcript.notice(f"transcript line {index}")
    app._toggle_sidebar()
    sidebar = app._sidebar
    assert sidebar is not None
    app.app.focus(sidebar)
    assert app.app.focused_widget() is sidebar
    app.app.render()
    start_top = app.view.top
    assert app.view.follow_tail is True

    builds: list[int] = []
    real_build_rows = sidebar.build_rows
    monkeypatch.setattr(sidebar, "build_rows", lambda: (builds.append(1), real_build_rows())[1])

    assert app.app.dispatch(KeyEvent(key="page_up")) is True
    assert app.view.top < start_top
    assert builds == []
    assert app.app.focused_widget() is sidebar

    assert app.app.dispatch(KeyEvent(key="page_down")) is True
    assert builds == []
    app.app.close()


def test_sidebar_body_cache_checks_all_rows_and_footer_clears_wide_glyphs_and_resolve_panes_checks_identity(
    tmp_path: Path, monkeypatch
):
    """Regression: multi-row uniform_bg check, footer wide-glyph clearing, and _resolve_panes object identity."""
    from zettcode.app.ui.widgets.workspace_sidebar import SidebarRow
    from zettcode.tui import Canvas, Rect, Style
    from zettcode.tui.render import display_width

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(120, 20)
    app.app.mount()
    app._toggle_sidebar()
    sidebar = app._sidebar
    assert sidebar is not None
    sidebar.layout(Rect(1, 0, 28, 16))

    # 1. _resolve_panes must compare object identity (`is`), not bare `id()` + `len()`.
    rows = sidebar.build_rows()
    list_y, list_h = sidebar._list_bounds()
    res1 = sidebar._resolve_panes(rows, list_y, list_h)
    # Build a distinct list of equal length with different content; _resolve_panes must NOT return stale res1.
    alt_rows = [SidebarRow("add", section_id="workspaces") for _ in rows]
    res2 = sidebar._resolve_panes(alt_rows, list_y, list_h)
    assert res2 is not res1
    assert len(res2[5]) == len(alt_rows)

    # 2. _body_canvas_cache must reject hitting when a non-first row has a different background.
    warm = Canvas(40, 16, _use_rust=False)
    warm.fill(0, 0, 40, 16, Style(background="#111111"))
    sidebar.render(warm)
    assert sidebar._body_canvas_cache is not None

    mixed_bg = Canvas(40, 16, _use_rust=False)
    mixed_bg.fill(0, 0, 40, 16, Style(background="#111111"))
    mixed_bg.fill(0, 10, 40, 1, Style(background="#552222"))  # row 10 is inside body [0, 13) with row_uniform=True!
    sidebar.render(mixed_bg)
    mixed_fresh = Canvas(40, 16, _use_rust=False)
    mixed_fresh.fill(0, 0, 40, 16, Style(background="#111111"))
    mixed_fresh.fill(0, 10, 40, 1, Style(background="#552222"))
    sidebar._body_canvas_cache = None
    sidebar._footer_canvas_cache = None
    sidebar.render(mixed_fresh)
    assert mixed_bg.cells == mixed_fresh.cells
    assert any(cell.style.background == "#552222" for cell in mixed_bg.cells[10][1:29])

    # 3. _paint_footer cache hit must clear straddling wide glyphs at both x and x + width.
    sidebar._hint_animating = False
    f_warm = Canvas(40, 16, _use_rust=False)
    sidebar.render(f_warm)
    assert sidebar._footer_canvas_cache is not None

    f_wide = Canvas(40, 16, _use_rust=False)
    for y in range(16):
        f_wide.draw_text(0, y, "中文" * 18)  # wide glyphs straddling x=1 (0,1) and fx1=29 (28,29)
    sidebar.render(f_wide)
    for y, row in enumerate(f_wide.cells):
        col = 0
        while col < len(row):
            cell = row[col]
            assert not cell.continuation, f"orphan continuation at ({col}, {y})"
            span = 0
            while col + span + 1 < len(row) and row[col + span + 1].continuation:
                span += 1
            w = display_width(cell.character)
            assert span == (w - 1 if w > 1 else 0), f"broken wide glyph at ({col}, {y})"
            col += span + 1

    app.app.close()


async def test_sidebar_footer_cache_restarts_hint_timer_after_rapid_pause_and_resume(tmp_path: Path, monkeypatch):
    """Rapid pause+resume between renders must bypass the footer cache and restart ``_hint_timer``."""
    from zettcode.tui import Canvas, Rect

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    now = 100.0
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.clock = lambda: now
    app.app.resize(120, 24)
    app.app.mount()
    app._toggle_sidebar()
    sidebar = app._sidebar
    assert sidebar is not None
    sidebar.layout(Rect(0, 0, 28, 20))

    # First render initializes the carousel clock, hint pool, and wake timer.
    sidebar.render(Canvas(40, 20, _use_rust=False))
    assert sidebar._slides_hints() is True
    assert len(sidebar._hint_scroll_hints) > 1
    assert sidebar._hint_timer is not None

    # Second render warms the footer cache during the calm hold phase.
    now += 0.2
    sidebar.render(Canvas(40, 20, _use_rust=False))
    assert sidebar._footer_canvas_cache is not None
    assert sidebar._hint_timer is not None

    # Rapid pause + resume cancels `_hint_timer` without changing `footer_key`.
    sidebar._pause_hint_cycle(snap=True)
    assert sidebar._hint_timer is None
    now += 0.05
    sidebar._resume_hint_cycle()
    assert sidebar._hint_pause_at is None
    assert sidebar._hint_timer is None

    # Next render must bypass the footer cache and reschedule `_hint_timer`.
    sidebar.render(Canvas(40, 20, _use_rust=False))
    assert sidebar._hint_timer is not None
    sidebar._cancel_hint_timer()
    app.app.close()
