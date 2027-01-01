"""Shared state surface and slot widget for the workbench controller mixins.

:class:`~zettcode.app.ui.workbench_mixin.WorkbenchMixin` is split by concern across
focused mixins (``workbench_right_panel``, ``workbench_bots``, ``workbench_approvals``,
and ``workbench_mixin``). This module holds their shared attribute annotations and
cross-mixin method signatures — the same pattern :class:`ShellState` uses for the shell —
so each mixin type-checks cleanly on its own without circular imports.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from pathlib import Path
from time import time
from typing import TYPE_CHECKING, Any, Literal

from zettcode.tui import Canvas, Constraints, Rect, Screen, Size, Widget

from .shell import ShellState

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.plugin_api.right_panel import RightPanelContext, RightPanelProvider
    from zettcode.sdk.types import Usage

    from ..agent.conversation.transcript import Transcript
    from ..agent.session_driver import PendingApproval, PendingQuestion, SessionSink
    from ..agent.workbench import TuiSessionState, WorkbenchState
    from ..agent.worker_pool import WorkspaceWorkerPool
    from .widgets.right_sidebar import RightSidebarContainer
    from .widgets.workspace_sidebar import WorkspaceSidebar

MIN_SIDEBAR_TERMINAL_WIDTH = 96

#: Seconds after the last sidebar or right-panel resize step before the widths are written to ``workspaces.json``.
#: A held ``[``/``]`` or a divider drag changes the width every step; the in-memory widths move immediately and one
#: write after the steps stop persists the last one. Drag end, panel teardown, focus loss and shutdown flush it.
RESIZE_SAVE_SECONDS = 0.25


class SidebarSlotWidget(Widget):
    """Lightweight placeholder until a sidebar or divider widget is lazily constructed."""

    def __init__(self) -> None:
        super().__init__()
        self.child: Widget | None = None

    @property
    def children(self) -> tuple[Widget, ...]:
        return () if self.child is None else (self.child,)

    def set_child(self, widget: Widget | None) -> None:
        previous = self.child
        if previous is widget:
            return
        if previous is not None:
            if self._mounted:
                previous.unmount()
            previous.parent = None
            previous.app = None
        self.child = widget
        if widget is not None:
            widget.parent = self
            widget.app = self.app
            if self._mounted:
                widget.mount()
        self.request_layout()

    def measure(self, constraints: Constraints) -> Size:
        if self.child is None:
            return constraints.constrain(Size(0, 0))
        return self.child.measure(constraints)

    def layout(self, rect: Rect) -> None:
        super().layout(rect)
        if self.child is not None:
            self.child.layout(rect)

    def render(self, canvas: Canvas) -> None:
        if self.child is not None and not self.rect.empty:
            self.child.render(canvas)

    def cursor(self):
        return None if self.child is None else self.child.cursor()


class WorkbenchStateBase(ShellState):
    """Shared workbench attributes and cross-mixin signatures."""

    _workbench: WorkbenchState | None
    _worker_pool: WorkspaceWorkerPool | None
    _sidebar: WorkspaceSidebar | None
    _sidebar_slot: SidebarSlotWidget
    _sidebar_vrule: SidebarSlotWidget
    _sidebar_visible: bool
    _right_panel_slot: SidebarSlotWidget
    _right_vrule: SidebarSlotWidget
    _right_panel_visible: bool
    _right_panel_user_override: bool | None
    _right_panel_width: int
    _right_panel_width_dirty: bool
    _right_panel_prefs_loaded: bool
    _resize_save_timer: asyncio.TimerHandle | None
    _resize_save_pending: bool
    _resize_focus_watched: bool
    _dual_split_widths: tuple[int, int, int] | None
    _left_sidebar_was_shown: bool
    _right_panel_was_shown: bool
    _right_panel_provider: RightPanelProvider | None
    _right_panel_widget: Widget | None
    _right_panel_container: RightSidebarContainer | None
    _right_panel_modals: list[Screen]
    _right_panel_session_identity: tuple[str, str, str | None] | None
    _right_panel_pinned_name: str | None
    _right_panel_syncing: bool
    _right_panel_failed_key: tuple[str, str, str, str | None] | None
    _workbench_stopped: bool
    _on_new_bot_callback: Callable[[], None] | None
    _on_edit_bot_callback: Callable[[str], None] | None
    _on_delete_bot_callback: Callable[[str], None] | None
    _on_activate_bot_callback: Callable[[str], None] | None
    _on_toggle_pin_bot_callback: Callable[[str, bool], None] | None
    _on_bot_session_bound_callback: Callable[[str, str], None] | None
    _on_session_deleted_callback: Callable[[str, Path], None] | None
    _relay_interceptors: list[Callable[[str, str], bool]]
    _messaging_live_listeners: list[Callable[[], None]]
    _workbench_cleanups: list[Callable[[], None]]
    _workbench_async_cleanups: list[Callable[[], Any]]
    _workbench_startup_callbacks: list[Callable[[], None]]
    _primary_session_key: str | None
    _primary_running: bool
    _primary_transcript: Transcript
    _workspaces_file: Path | None
    _workbench_discovery_task: asyncio.Task[None] | None
    _workbench_inbox_workers: dict[Path, Any]
    _bot_host_tasks: dict[str, asyncio.Task[None]]
    _workbench_draft_seq: int
    _workbench_activate_seq: int
    _workbench_loaded_limits: dict[Path, int]
    _workbench_quit_confirming: bool
    _workbench_sink: SessionSink | None
    _sidebar_pointer_enabled: bool
    _pending_delete_keys: set[str]
    _deleted_session_keys: set[str]
    _pending_external_renames: dict[str, tuple[Path, str, str]]

    def _is_secondary_zero_turn_draft(self, session: TuiSessionState | None) -> bool:
        raise NotImplementedError

    def _flush_pending_external_rename(self, session_id: str | None) -> None:
        raise NotImplementedError

    async def _flush_pending_external_rename_async(self, session_id: str | None) -> bool:
        raise NotImplementedError

    def _workbench_store(self) -> Path:
        raise NotImplementedError

    def _ensure_workbench(self) -> WorkbenchState:
        raise NotImplementedError

    def _ensure_worker_pool(self) -> WorkspaceWorkerPool:
        raise NotImplementedError

    def _save_workbench(self) -> None:
        raise NotImplementedError

    def _invalidate_workbench(self) -> None:
        raise NotImplementedError

    def _focus_composer(self) -> None:
        raise NotImplementedError

    def _sync_pointer_hover_tracking(self) -> None:
        raise NotImplementedError

    def _clear_right_panel_pointer_ui(self) -> None:
        raise NotImplementedError

    def _resolved_sidebar_widths(self) -> tuple[int, int]:
        raise NotImplementedError

    def _sidebar_shown_now(self) -> bool:
        raise NotImplementedError

    def _right_panel_shown_now(self) -> bool:
        raise NotImplementedError

    def _schedule_resize_save(self, *, right_panel: bool = False) -> None:
        raise NotImplementedError

    def _flush_resize_save(self) -> None:
        raise NotImplementedError

    def _discard_resize_save(self) -> None:
        raise NotImplementedError

    def _sync_sidebar_pointer_state(self, event: Any, host: Any) -> None:
        raise NotImplementedError

    def _active_session_mode(self) -> str:
        raise NotImplementedError

    def _sync_primary_workbench(
        self,
        *,
        title: str | None = None,
        usage: Usage | None = None,
        discard_old_state: bool = False,
    ) -> None:
        raise NotImplementedError

    def _start_workbench_discovery(self) -> None:
        raise NotImplementedError

    def _switch_active_view(self, target: TuiSessionState) -> None:
        raise NotImplementedError

    def _request_activate(self, session_key: str) -> None:
        raise NotImplementedError

    async def _workbench_activate(self, session_key: str) -> None:
        raise NotImplementedError

    def _new_secondary_transcript(self, workspace: Path | None = None) -> Transcript:
        raise NotImplementedError

    def _build_native_driver(self, session: TuiSessionState) -> Any:
        raise NotImplementedError

    def _ensure_inbox_watch(self, workspace: Path) -> None:
        raise NotImplementedError

    def _sync_right_panel(self, *, reset_override: bool = False) -> None:
        raise NotImplementedError

    def _teardown_right_panel(self, *, clear_override: bool = False) -> None:
        raise NotImplementedError

    def _toggle_right_panel(self) -> None:
        raise NotImplementedError

    def _close_right_panel(self) -> None:
        raise NotImplementedError

    def _open_needs_you(
        self,
        *,
        tab: Literal["pending", "history"] | None = None,
        toggle: bool = False,
    ) -> None:
        raise NotImplementedError

    def _needs_you_summary(self) -> Any:
        raise NotImplementedError

    def _get_needs_you_provider(self) -> RightPanelProvider:
        raise NotImplementedError

    def _ensure_right_panel_prefs(self) -> None:
        raise NotImplementedError

    def _active_right_panel_context(self) -> RightPanelContext:
        raise NotImplementedError

    def _match_right_panel(self, context: RightPanelContext) -> RightPanelProvider | None:
        raise NotImplementedError

    def _clear_primary_pending(self) -> None:
        raise NotImplementedError

    def _present_pending_approval(self, pending: PendingApproval) -> None:
        raise NotImplementedError

    def _present_pending_question(self, pending: PendingQuestion) -> None:
        raise NotImplementedError

    async def _present_external_question_batch(self, session: TuiSessionState, pending: PendingQuestion) -> None:
        raise NotImplementedError

    def _workbench_toggle_section(self, section: Literal["bots", "workspaces"]) -> None:
        raise NotImplementedError

    def _save_current_view_state(self) -> None:
        raise NotImplementedError

    def _warm_workspace_worker(self, workspace: Path) -> None:
        raise NotImplementedError

    def _session_is_closing(self, session: TuiSessionState) -> bool:
        raise NotImplementedError

    async def _cleanup_removed_session(self, removed: TuiSessionState) -> None:
        raise NotImplementedError

    def _set_busy(self, busy: bool) -> None:
        raise NotImplementedError

    def _refresh_completions(self, *, keep_selection: bool = False) -> None:
        raise NotImplementedError

    def _reset_foreground_draft(self) -> None:
        raise NotImplementedError

    def _sync_messaging(self) -> None:
        raise NotImplementedError

    def _sync_follow_ups(self) -> None:
        raise NotImplementedError

    async def _stop_primary_side_answer(self) -> None:
        raise NotImplementedError

    def _clear_primary_side_answer(self) -> asyncio.Task[None] | None:
        raise NotImplementedError

    @staticmethod
    def _now() -> float:
        """Read the shared workbench clock so tests monkeypatching ``workbench_mixin.time`` affect all mixins."""
        mod = sys.modules.get("zettcode.app.ui.workbench_mixin")
        clock = getattr(mod, "time", None) if mod is not None else None
        return float(clock()) if callable(clock) else time()

    @staticmethod
    def _min_sidebar_terminal_width() -> int:
        """Read ``MIN_SIDEBAR_TERMINAL_WIDTH`` via ``workbench_mixin`` so monkeypatches propagate across mixins."""
        mod = sys.modules.get("zettcode.app.ui.workbench_mixin")
        value = getattr(mod, "MIN_SIDEBAR_TERMINAL_WIDTH", None) if mod is not None else None
        return value if type(value) is int else MIN_SIDEBAR_TERMINAL_WIDTH
