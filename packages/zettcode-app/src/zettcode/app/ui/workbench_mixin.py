"""Multi-workspace, multi-session controller mixin facade for :class:`ZettCodeApp`.

Composes the focused workbench mixins:
- :mod:`zettcode.app.ui.workbench_sidebar` — left sidebar layout, resize, focus, pinning, navigation
- :mod:`zettcode.app.ui.workbench_discovery` — disk discovery, history pagination, size sampling, primary sync
- :mod:`zettcode.app.ui.workbench_lifecycle` — session create, open/switch, lock/reload, close/detach, delete, teardown
- :mod:`zettcode.app.ui.workbench_secondary` — secondary commands, draft/model/effort settings, remote actions
- :mod:`zettcode.app.ui.workbench_drivers` — driver construction, submission, steering/queues, inbox, sink callbacks
- :mod:`zettcode.app.ui.workbench_right_panel` — right sidebar panel hosting
- :mod:`zettcode.app.ui.workbench_bots` — bot section/session hooks
- :mod:`zettcode.app.ui.workbench_approvals` — background approval and question parking
"""

from __future__ import annotations

import logging
from pathlib import Path
from time import time as time
from typing import TYPE_CHECKING, Any

from zettcode.harness import HarnessCommand
from zettcode.plugin_api.state import TurnContext
from zettcode.sdk.types import Usage
from zettcode.session_mode import MODE_GENERAL

from ..agent.conversation.transcript import Transcript
from .workbench_approvals import WorkbenchApprovalsMixin
from .workbench_bots import WorkbenchBotsMixin
from .workbench_discovery import WorkbenchDiscoveryMixin
from .workbench_drivers import WorkbenchDriversMixin
from .workbench_lifecycle import WorkbenchLifecycleMixin
from .workbench_right_panel import WorkbenchRightPanelMixin
from .workbench_secondary import _SHELL_GLOBAL_COMMANDS as _SHELL_GLOBAL_COMMANDS
from .workbench_secondary import WorkbenchSecondaryMixin
from .workbench_sidebar import WorkbenchSidebarMixin
from .workbench_state import (
    MIN_SIDEBAR_TERMINAL_WIDTH as MIN_SIDEBAR_TERMINAL_WIDTH,
)
from .workbench_state import (
    RESIZE_SAVE_SECONDS as RESIZE_SAVE_SECONDS,
)
from .workbench_state import (
    SidebarSlotWidget as SidebarSlotWidget,
)
from .workbench_state import WorkbenchStateBase

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from ..agent.session_driver import PendingApproval, PendingQuestion, SessionSink
    from ..agent.workbench import WorkbenchState
    from ..agent.worker_pool import WorkspaceWorkerPool

logger = logging.getLogger("zettcode.terminal.workbench")


def _build_workbench_sink(host: WorkbenchMixin) -> SessionSink:
    """Create a true :class:`SessionSink` subclass lazily so ``session_driver`` stays unimported at boot."""
    from ..agent.session_driver import SessionSink

    class _Sink(SessionSink):
        def on_session_bound(self, session_key: str, session_id: str) -> None:
            host._on_driver_session_bound(session_key, session_id)

        def on_status(self, session_key: str, status: str) -> None:
            host._on_driver_status(session_key, status)

        def on_approval(self, session_key: str, pending: PendingApproval | None) -> None:
            host._on_driver_approval(session_key, pending)

        def on_question(self, session_key: str, pending: PendingQuestion | None) -> None:
            host._on_driver_question(session_key, pending)

        def on_usage(self, session_key: str, usage: Usage) -> None:
            host._on_driver_usage(session_key, usage)

        def on_external_usage(
            self, session_key: str, usage: Any, *, model: str | None = None, effort: str | None = None
        ) -> None:
            host._on_driver_external_usage(session_key, usage, model=model, effort=effort)

        def on_title(self, session_key: str, title: str, *, provisional: bool = False) -> None:
            if provisional:
                host._on_driver_title(session_key, title, provisional=True)
            else:
                host._on_driver_title(session_key, title)

        def on_finished(self, session_key: str, completed: bool, outcome: str, turn: TurnContext | None) -> None:
            host._on_driver_finished(session_key, completed, outcome, turn)

        def on_commands(
            self, harness_id: str, commands: tuple[HarnessCommand, ...], *, workspace: Path | None = None
        ) -> None:
            host._update_foreground_commands(harness_id, commands, workspace=workspace)

        def on_tasks(self, session_key: str, tasks: tuple[tuple[str, str], ...]) -> None:
            host._on_driver_tasks(session_key, tasks)

        def format_turn(self, session_key: str, turn: TurnContext) -> tuple[str, ...]:
            del session_key
            return host._workbench_turn_parts(turn)

        def on_steered(self, session_key: str, text: str) -> None:
            host._on_driver_steered(session_key, text)

        def on_steering_interrupted(self, session_key: str, text: str) -> None:
            host._on_driver_steering_interrupted(session_key, text)

        def on_permission(self, session_key: str, permission: str) -> None:
            host._on_driver_permission(session_key, permission)

        def on_changed(self, session_key: str) -> None:
            host._on_driver_changed(session_key)

    return _Sink()


class WorkbenchMixin(
    WorkbenchSidebarMixin,
    WorkbenchDiscoveryMixin,
    WorkbenchLifecycleMixin,
    WorkbenchSecondaryMixin,
    WorkbenchDriversMixin,
    WorkbenchRightPanelMixin,
    WorkbenchBotsMixin,
    WorkbenchApprovalsMixin,
    WorkbenchStateBase,
):
    """Multi-workspace sidebar, concurrent session pool, and background alert routing."""

    def _init_workbench(self, *, workspaces_file: Path | None = None) -> None:
        """Initialize empty placeholders with zero extra imports or I/O at startup."""
        self._workbench = None
        self._worker_pool = None
        self._sidebar = None
        self._sidebar_slot = SidebarSlotWidget()
        self._sidebar_vrule = SidebarSlotWidget()
        self._sidebar_visible = False
        self._right_panel_slot = SidebarSlotWidget()
        self._right_vrule = SidebarSlotWidget()
        self._right_panel_visible = False
        self._right_panel_user_override = None
        self._right_panel_width = 34
        self._right_panel_width_dirty = False
        self._right_panel_prefs_loaded = False
        self._resize_save_timer = None
        self._resize_save_pending = False
        self._resize_focus_watched = False
        self._dual_split_widths = None
        self._left_sidebar_was_shown = False
        self._right_panel_was_shown = False
        self._right_panel_provider = None
        self._right_panel_widget = None
        self._right_panel_container = None
        self._right_panel_modals = []
        self._right_panel_session_identity = None
        self._right_panel_pinned_name = None
        self._right_panel_syncing = False
        self._right_panel_failed_key = None
        self._workbench_stopped = False
        self._on_new_bot_callback = None
        self._on_edit_bot_callback = None
        self._on_delete_bot_callback = None
        self._on_activate_bot_callback = None
        self._on_toggle_pin_bot_callback = None
        self._on_bot_session_bound_callback = None
        self._on_session_deleted_callback = None
        self._relay_interceptors = []
        self._messaging_live_listeners = []
        self._workbench_cleanups = []
        self._workbench_async_cleanups = []
        self._workbench_startup_callbacks = []
        self._primary_session_key = None
        self._primary_running = False
        self._primary_transcript = self._transcript
        self._workspaces_file = workspaces_file
        self._workbench_discovery_task = None
        self._workbench_inbox_workers = {}
        self._bot_host_tasks = {}
        self._workbench_draft_seq = 0
        self._workbench_activate_seq = 0
        self._workbench_loaded_limits = {}
        self._workbench_quit_confirming = False
        self._workbench_sink = None
        self._sidebar_pointer_enabled = False
        self._pending_delete_keys = set()
        self._deleted_session_keys = set()
        self._pending_external_renames = {}

    def _workbench_store(self) -> Path:
        from zettcode.paths import DEFAULT_STORE

        configured = getattr(getattr(self.agent.runtime, "config", None), "store", None)
        return configured if isinstance(configured, Path) else DEFAULT_STORE

    def _new_secondary_transcript(self, workspace: Path | None = None) -> Transcript:
        max_entries = getattr(getattr(self.agent.runtime, "config", None), "transcript_max_entries", None)
        kwargs: dict[str, Any] = {"presenters": self._primary_transcript.presenters, "workspace": workspace}
        if isinstance(max_entries, int) and max_entries > 0:
            kwargs["max_entries"] = max_entries
        return Transcript(**kwargs)

    def _visible_is_primary(self) -> bool:
        if self._workbench is None or self._primary_session_key is None:
            return True
        return self._workbench.active_session_key in (None, self._primary_session_key)

    def _active_session_mode(self) -> str:
        """Return the active conversation's session mode (``"general"`` or ``"bot"``)."""
        if self._workbench is not None and not self._visible_is_primary():
            active = self._workbench.active_session()
            if active is not None:
                return active.mode or MODE_GENERAL
        return getattr(self.client.session, "mode", MODE_GENERAL) or MODE_GENERAL

    def _ensure_workbench(self) -> WorkbenchState:
        """Lazily construct ``WorkbenchState`` and register the primary in-process session."""
        if self._workbench is not None:
            if not self._workbench.discovered:
                self._start_workbench_discovery()
            return self._workbench
        from ..agent.workbench import (
            DEFAULT_WORKSPACES_FILE,
            WorkbenchState,
            load_workbench_prefs,
        )

        now = self._now()
        workbench = WorkbenchState(self.client.workspace, now=now)
        prefs_path = self._workspaces_file or DEFAULT_WORKSPACES_FILE
        load_workbench_prefs(workbench, prefs_path)
        if self._right_panel_width_dirty:
            workbench.right_panel_width = self._right_panel_width
        else:
            self._right_panel_width = workbench.right_panel_width
        self._right_panel_prefs_loaded = True

        primary = self._build_primary_session_state(workbench, now=now)
        self._primary_session_key = primary.key
        workbench.add_session(primary)
        workbench.activate_session(primary.key)
        self._workbench = workbench
        self._start_workbench_discovery()
        return workbench

    def _ensure_worker_pool(self) -> WorkspaceWorkerPool:
        if self._worker_pool is None:
            from ..agent.worker_pool import WorkspaceWorkerPool

            cfg = getattr(self.client, "config_file", None)
            if not isinstance(cfg, Path) or not cfg.is_file():
                fallback = getattr(self.agent.runtime.config, "config_file", None)
                cfg = fallback if isinstance(fallback, Path) and fallback.is_file() else None
            self._worker_pool = WorkspaceWorkerPool(
                config_path=cfg,
                permission="session",
                on_worker_started=self._attach_inbox_watch,
            )
        return self._worker_pool

    def _ensure_sink(self) -> SessionSink:
        if self._workbench_sink is None:
            self._workbench_sink = _build_workbench_sink(self)
        return self._workbench_sink

    def _save_workbench(self) -> None:
        self._discard_resize_save()
        if self._workbench is None:
            return
        from ..agent.workbench import DEFAULT_WORKSPACES_FILE, save_workbench_prefs

        try:
            save_workbench_prefs(self._workbench, self._workspaces_file or DEFAULT_WORKSPACES_FILE)
        except OSError as error:
            logger.debug("workbench.save_failed: %s", error)

    def _invalidate_workbench(self) -> None:
        if self._workbench is not None:
            # Anything the shell changes by hand (a title, a status, a pin) is a row change too; the
            # state's own hooks observe most writes, and this covers whatever they cannot see.
            self._workbench.touch()
        if self._sidebar is not None:
            self._sidebar.invalidate()
        self.app.invalidate()

    def _warm_workspace_worker(self, workspace: Path) -> None:
        """Pre-warm the workspace's stdio worker behind the UI without affecting cold boot or bare tests."""
        if not self._background_started and self._worker_pool is None:
            return
        self._ensure_worker_pool().warm(workspace)
