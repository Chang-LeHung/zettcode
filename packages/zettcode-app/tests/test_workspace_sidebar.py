"""Headless UI and integration tests for ``WorkspaceSidebar`` and multi-session ``ZettCodeApp``."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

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
from zettcode.app.ui.widgets.workspace_sidebar import WorkspaceSidebar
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


def test_sidebar_renders_mixed_harnesses_and_collapsed_rollup(tmp_path: Path):
    repo_a = tmp_path / "alpha"
    repo_b = tmp_path / "beta"
    wb = WorkbenchState(repo_a)
    wb.ensure_workspace(repo_b, collapsed=True)
    wb.add_session(TuiSessionState("s1", repo_a, title="Fix parser", status="working", turn_started_at=10.0))
    wb.add_session(
        TuiSessionState(
            "s2",
            repo_a,
            runtime_kind="external",
            harness_id="codex",
            title="Codex task",
            unread=True,
            last_activity_at=5.0,
        )
    )
    wb.add_session(TuiSessionState("s3", repo_b, title="Blocked", status="waiting_approval", attention_since=1.0))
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

    # beta has waiting_approval, so it sorts above alpha even though collapsed.
    assert "▸ beta" in text and "1!" in text and "[+]" in text
    assert "▾ alpha" in text
    assert "Fix parser" in text
    assert "[cx]" in text
    assert "+ Add workspace" in text
    assert "c fold" in text and "Shift+Tab" in text
    sidebar.on_blur()
    assert "Drag bar" in harness.render().text

    # Hovering over [+] highlights and freezes ordering without changing actions.
    harness.dispatch(MouseEvent(x=26, y=0, action=MouseAction.MOVE, button=0))
    assert sidebar._hovered is True and sidebar._hover_row == 0 and sidebar._hover_new is True

    # Clicking [+] on row 0 triggers on_new_session for beta.
    harness.dispatch(MouseEvent(x=26, y=0, action=MouseAction.DOWN, button=0))
    assert actions[-1] == ("new", repo_b.resolve())

    # Clicking the footer area is absorbed and does not trigger a list item above.
    prev_len = len(actions)
    harness.dispatch(MouseEvent(x=4, y=10, action=MouseAction.DOWN, button=0))
    assert len(actions) == prev_len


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

    # Background approval parks without opening a modal over primary; header shows 1!.
    assert app.app.screens.top is app.app.screens.base
    assert "1!" in _canvas_text(app)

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
    s_b = TuiSessionState("sb-1", repo_b, title="Beta task", status="waiting_approval", attention_since=1.0)
    wb.add_session(s_b)
    assert wb.ordered_workspaces() == [*ws_order_before, repo_b]  # Anti-jitter holds while focused.

    # Escape blurs sidebar back to composer, unfreezing and applying priority sort (beta on top).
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
    def __init__(self, gate: asyncio.Event) -> None:
        self._outbound: asyncio.Queue[bytes] = asyncio.Queue()
        self._gate = gate

    async def start(self) -> None:
        return None

    async def write_line(self, payload: bytes) -> None:
        req = json.loads(payload.decode("utf-8"))
        req_id = req["id"]
        path = req["params"]["path"]
        if path == "/sessions":
            self._push({"jsonrpc": "2.0", "id": req_id, "result": {"status": 201, "body": {"id": "nat-1"}}})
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
    app.app.dispatch(MouseEvent(x=1, y=3, action=MouseAction.MOVE, button=3))
    assert app._sidebar is not None and app._sidebar._hovered is True and app._workbench.sort_frozen is True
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
                body = {
                    "sessions": [
                        {
                            "id": "sec-1",
                            "title": "Custom Title",
                            "started": "2026-12-18T00:00:00+00:00",
                            "updated": "2026-12-18T00:01:00+00:00",
                            "tokens": {"requests": 2, "input_tokens": 500, "output_tokens": 120},
                            "models": ["fake-model"],
                            "entries": 4,
                        }
                    ],
                    "models": [
                        {"model": "fake-model", "tokens": {"requests": 2, "input_tokens": 500, "output_tokens": 120}}
                    ],
                    "days": [
                        {"day": "2026-12-18", "tokens": {"requests": 2, "input_tokens": 500, "output_tokens": 120}}
                    ],
                    "total": {"requests": 2, "input_tokens": 500, "output_tokens": 120},
                }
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

    # Global UI commands (/help, /sidebar) work natively inside a secondary session.
    assert app.submit("/help") is True
    await asyncio.sleep(0.02)
    assert any(
        "**Keys**" in getattr(e, "text", "") or "**Keys**" in str(getattr(e, "markdown", ""))
        for e in sec.transcript.entries
    )
    assert app.submit("/sidebar") is True
    await asyncio.sleep(0.02)
    assert app._sidebar_visible is True

    # /title and /context work against the secondary session via real plugin handlers (ContextPage modal!).
    from zettcode.app.ui.widgets import ContextPage, EffortPage, ModelPage
    from zettcode.commands.rewind import RewindPage
    from zettcode.commands.usage_page import UsagePage

    assert app.submit("/title Custom Title") is True
    await asyncio.sleep(0.02)
    assert sec.title == "Custom Title"
    assert app.submit("/context") is True
    await asyncio.sleep(0.02)
    assert isinstance(app.app.screens.top.widget, ContextPage)
    app.app.dispatch(KeyEvent(key="escape"))

    # /usage runs the real UsageCommand plugin against the secondary workspace worker and opens UsagePage!
    assert app.submit("/usage") is True
    await asyncio.sleep(0.02)
    assert isinstance(app.app.screens.top.widget, UsagePage)
    app.app.dispatch(KeyEvent(key="escape"))

    # /rewind runs the real SessionCommands.rewind plugin, opens RewindPage, rewinds, and recalls prompt text!
    assert app.submit("/rewind") is True
    await asyncio.sleep(0.02)
    rewind_panel = app.app.screens.top.widget
    rewind_widgets = [w for w in (rewind_panel, *getattr(rewind_panel, "children", ())) if isinstance(w, RewindPage)]
    assert (
        rewind_widgets
        or isinstance(app.app.focused_widget(), RewindPage)
        or any(type(c).__name__ == "RewindPage" for c in getattr(rewind_panel, "children", ()))
    )
    app.app.dispatch(KeyEvent(key="enter"))
    await asyncio.sleep(0.05)
    assert app.composer.text == "Second prompt to rewind"
    app.composer.set_text("")

    # /btw streams into the shared SideAnswerPanel popup.
    assert app.submit("/btw what is this?") is True
    await asyncio.sleep(0.03)
    assert app.side_answer_panel.answer is not None
    assert "Quick answer" in app.side_answer_panel.body.markdown.text
    app.app.dispatch(KeyEvent(key="escape"))

    # /export writes standalone HTML to the requested path.
    out_html = tmp_path / "chat.html"
    assert app.submit(f"/export {out_html}") is True
    await asyncio.sleep(0.02)
    assert out_html.read_text(encoding="utf-8") == "<html><body>exported</body></html>"

    # /effort opens real EffortPage rail popup and plays header effort animation on selection.
    assert app.submit("/effort") is True
    await asyncio.sleep(0.02)
    top = app.app.screens.top.widget
    assert any(type(child).__name__ == "EffortPage" for child in top.children) or any(
        isinstance(w, EffortPage) for w in [getattr(top, "child", None)]
    )
    app.app.dispatch(KeyEvent(key="escape"))
    assert app.submit("/effort high") is True
    await asyncio.sleep(0.02)
    assert sec.effort == "high"
    assert app._effort_animation is not None

    # /model opens real ModelPage popup for native secondary sessions.
    assert app.submit("/model") is True
    await asyncio.sleep(0.02)
    model_panel = app.app.screens.top.widget
    assert any(isinstance(w, ModelPage) for w in (getattr(model_panel, "child", None), *model_panel.children))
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
    await asyncio.sleep(0.02)
    assert seen_plugin_ctx == {"session_id": "sec-1", "workspace": sec.workspace, "is_remote": True}
    assert isinstance(app.app.screens.top.widget, Text)
    app.app.dispatch(KeyEvent(key="escape"))

    # /fork creates a new forked session in the workbench and activates it.
    assert app.submit("/fork") is True
    await asyncio.sleep(0.02)
    assert "native:sec-fork-1" in app._workbench.sessions
    app._request_activate(sec.key)
    await asyncio.sleep(0.02)

    # /clear rekeys a bound native session back into a draft key and unlocks composer.
    sec.locked = True
    assert app.submit("/clear") is True
    assert sec.session_id is None and sec.key.startswith("draft:") and sec.locked is False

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


async def test_secondary_plugins_command_and_runtime_config_dataclass_replace(tmp_path: Path, monkeypatch):
    """/plugins works cleanly in secondary sessions and SecondaryCommandHost.agent.runtime.config is a real dataclass."""
    import dataclasses

    from zettcode.app.ui.secondary_host import SecondaryCommandHost
    from zettcode.app.ui.widgets import PluginsPage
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
    assert any("not available with codex" in getattr(e, "text", "") for e in ext.transcript.entries)

    await app._stop_workbench()
