"""Multi-workspace, multi-session controller mixin for :class:`ZettCodeApp`."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from time import time
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import quote, urlencode

from zettcode.error_text import describe_error
from zettcode.harness import ApprovalDecision, HarnessCommand, QuestionAnswer
from zettcode.keybinds import format_keybind
from zettcode.modes import approval_mode_for_permission
from zettcode.plugin_api.right_panel import RightPanelContext, RightPanelProvider
from zettcode.plugin_api.state import Activity, TurnContext
from zettcode.presenters.text import terminal_safe
from zettcode.prompt import PromptPart, carries_image, mention_parts
from zettcode.sdk.events import ApprovalRequested, QuestionAsked
from zettcode.sdk.types import Usage
from zettcode.session_mode import MODE_BOT, MODE_GENERAL
from zettcode.tui import (
    SEPARATOR,
    Anchor,
    Canvas,
    ConfirmAction,
    ConfirmDialog,
    Constraints,
    FocusEvent,
    Overlay,
    OverlaySlot,
    Rect,
    Screen,
    Size,
    Span,
    Style,
    TextLine,
    Widget,
    centered,
    current_icons,
)
from zettcode.wording import UNTITLED_SESSION

from ..agent.conversation.transcript import Transcript
from .shell import APPROVAL_ROWS, ASK_SCREEN, PAGE_SCREEN, TOAST_SCREEN, ShellState
from .widgets import ApprovalChoice, ApprovalPage, AskUserPage, InputPage, bottom_panel
from .widgets.welcome import WELCOME

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from ..agent.session_driver import PendingApproval, PendingQuestion, SessionSink
    from ..agent.workbench import DiscoveredSession, TuiSessionState, WorkbenchState
    from ..agent.worker_pool import WorkspaceWorkerPool
    from .followups import FollowUp
    from .foreground import ForegroundChoice
    from .widgets.right_sidebar import RightSidebarContainer
    from .widgets.workspace_sidebar import WorkspaceSidebar

logger = logging.getLogger("zettcode.terminal.workbench")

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

        def on_title(self, session_key: str, title: str) -> None:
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


_SHELL_GLOBAL_COMMANDS = frozenset(
    {
        "/theme",
        "/pet",
        "/statusline",
        "/keybinds",
        "/config",
        "/plugins",
        "/sidebar",
        "/inbox",
        "/quit",
        "/exit",
    }
)


class WorkbenchMixin(ShellState):
    """Multi-workspace sidebar, concurrent session pool, and background alert routing."""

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
    _workbench_draft_seq: int
    _workbench_activate_seq: int
    _workbench_loaded_limits: dict[Path, int]
    _workbench_quit_confirming: bool
    _workbench_sink: SessionSink | None
    _sidebar_pointer_enabled: bool
    _pending_delete_keys: set[str]
    _deleted_session_keys: set[str]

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
        self._workbench_draft_seq = 0
        self._workbench_activate_seq = 0
        self._workbench_loaded_limits = {}
        self._workbench_quit_confirming = False
        self._workbench_sink = None
        self._sidebar_pointer_enabled = False
        self._pending_delete_keys = set()
        self._deleted_session_keys = set()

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

    def _sync_pointer_hover_tracking(self) -> None:
        """Keep terminal hover tracking on while a sidebar or scrolled-up transcript controls are active."""
        view = getattr(self, "view", None)
        scrolled_up = bool(view is not None and view.scrolled_up)
        want_hover = self._sidebar_shown_now() or self._right_panel_shown_now() or scrolled_up
        if want_hover:
            if not self._sidebar_pointer_enabled:
                self._sidebar_pointer_enabled = True
                self.app.set_hover_tracking(True)
        else:
            self.app.set_pointer_shape(None)
            self._sidebar_pointer_enabled = False
            self.app.set_hover_tracking(False)

    def _clear_sidebar_pointer_ui(self) -> None:
        if self._sidebar is not None:
            focused = self.app.focused_widget()
            self._sidebar.clear_interaction_state()
            if focused is self._sidebar:
                self.app.focus(self.composer)
        divider = self._sidebar_vrule.child
        if divider is not None:
            reset = getattr(divider, "reset_interaction", None)
            if reset is not None:
                reset()
        self.app.set_pointer_shape(None)
        self._sync_pointer_hover_tracking()

    def _clear_right_panel_pointer_ui(self) -> None:
        if self._right_panel_container is not None:
            focused = self.app.focused_widget()
            self._right_panel_container.clear_interaction_state()
            if self._right_panel_container.contains_widget(focused):
                self.app.focus(self.composer)
        divider = self._right_vrule.child
        if divider is not None:
            reset = getattr(divider, "reset_interaction", None)
            if reset is not None:
                reset()
        self.app.set_pointer_shape(None)
        self._sync_pointer_hover_tracking()

    def _resolved_sidebar_widths(self) -> tuple[int, int]:
        if not self._sidebar_visible and not self._right_panel_visible:
            return 0, 0
        from ..agent.workbench import DEFAULT_SIDEBAR_WIDTH, MIN_MAIN_PANE_WIDTH, resolve_sidebar_widths

        right_want = self._right_panel_visible and self._right_panel_container is not None
        left_width = self._workbench.sidebar_width if self._workbench is not None else DEFAULT_SIDEBAR_WIDTH
        right_width = self._workbench.right_panel_width if self._workbench is not None else self._right_panel_width
        if self._dual_split_widths is not None:
            exit_avail, split_left, split_right = self._dual_split_widths
            avail = self.app.width - 2 - MIN_MAIN_PANE_WIDTH
            if (
                self._sidebar_visible
                and right_want
                and self.app.width >= MIN_SIDEBAR_TERMINAL_WIDTH
                and avail < exit_avail
            ):
                return resolve_sidebar_widths(
                    self.app.width,
                    left_want=True,
                    left_width=split_left,
                    right_want=True,
                    right_width=split_right,
                    min_terminal_width=MIN_SIDEBAR_TERMINAL_WIDTH,
                )
            self._dual_split_widths = None

        return resolve_sidebar_widths(
            self.app.width,
            left_want=self._sidebar_visible,
            left_width=left_width,
            right_want=right_want,
            right_width=right_width,
            min_terminal_width=MIN_SIDEBAR_TERMINAL_WIDTH,
        )

    def _sidebar_shown_now(self) -> bool:
        return self._resolved_sidebar_widths()[0] > 0

    def _right_panel_shown_now(self) -> bool:
        return self._resolved_sidebar_widths()[1] > 0

    def _sidebar_slot_width(self, _height: int) -> int:
        left, _ = self._resolved_sidebar_widths()
        if left <= 0:
            if self._left_sidebar_was_shown:
                self._left_sidebar_was_shown = False
                self._clear_sidebar_pointer_ui()
            return 0
        self._left_sidebar_was_shown = True
        self._sync_pointer_hover_tracking()
        return left

    def _vrule_slot_width(self, _height: int) -> int:
        return 1 if self._resolved_sidebar_widths()[0] > 0 else 0

    def _right_vrule_slot_width(self, _height: int) -> int:
        return 1 if self._resolved_sidebar_widths()[1] > 0 else 0

    def _right_panel_slot_width(self, _height: int) -> int:
        _, right = self._resolved_sidebar_widths()
        if right <= 0:
            if self._right_panel_was_shown:
                self._right_panel_was_shown = False
                self._clear_right_panel_pointer_ui()
            return 0
        self._right_panel_was_shown = True
        self._sync_pointer_hover_tracking()
        return right

    def _visible_is_primary(self) -> bool:
        if self._workbench is None or self._primary_session_key is None:
            return True
        return self._workbench.active_session_key in (None, self._primary_session_key)

    def _active_workbench_draft(self) -> TuiSessionState | None:
        """Return the visible secondary workbench draft (no bound native or vendor session), if any."""
        workbench = self._workbench
        active = workbench.active_session() if workbench is not None else None
        if active is None or active.is_primary_local or active.session_id is not None:
            return None
        return active

    def _draft_model_choices(self) -> tuple[ForegroundChoice, ...]:
        """Return the cached native-plus-harness catalog shared by foreground and workbench drafts."""
        catalog = getattr(self, "_foreground_catalog", None)
        if catalog:
            return catalog
        from .foreground import foreground_choices

        return foreground_choices()

    def _workbench_draft_choice(self, session: TuiSessionState) -> ForegroundChoice | None:
        """Return the harness choice shown as current for an external draft, if any."""
        if session.runtime_kind != "external" or not session.harness_id or not session.model:
            return None
        argument = f"{session.harness_id}:{session.model}"
        choice = next((item for item in self._draft_model_choices() if item.argument == argument), None)
        if choice is not None:
            return choice
        from zettcode.sdk.harnesses import external_backends

        from .foreground import ForegroundChoice

        backend = external_backends().get(session.harness_id)
        title = backend.title if backend is not None else session.harness_id
        return ForegroundChoice(session.harness_id, title, session.model, session.model)

    def _workbench_apply_external_choice(self, session: TuiSessionState, choice: ForegroundChoice) -> None:
        """Bind an unbound workbench draft to one harness model; nothing is written until its first prompt."""
        from .foreground import codex_workspace_write_supported

        previous = session.model if session.runtime_kind == "external" else None
        session.runtime_kind = "external"
        session.harness_id = choice.harness
        session.model = choice.model
        session.effort = None
        session.driver = None
        session.collaboration_mode = "default"
        session.workspace_write = choice.harness == "codex" and codex_workspace_write_supported()
        if previous != choice.model:
            session.transcript.model_changed(previous or "", choice.model)
        self.flash(f"Draft switched to {choice.title} · {choice.model}", level="success")
        self.app.invalidate()
        self._invalidate_workbench()

    def _workbench_apply_native_choice(self, session: TuiSessionState, model_name: str) -> bool:
        """Bind an unbound workbench draft back to a configured native ZettCode model."""
        if self.client.models and not any(
            item.name == model_name or item.model == model_name for item in self.client.models
        ):
            names = ", ".join(item.name for item in self.client.models)
            self.flash(f"Unknown model {model_name!r}; choose from {names}", level="error")
            return False
        if session.runtime_kind == "external":
            session.runtime_kind = "native"
            session.harness_id = None
            session.effort = None
            session.workspace_write = False
            session.collaboration_mode = "default"
            session.driver = None
        return self._workbench_set_model(session, model_name)

    def _workbench_apply_draft_model_argument(self, session: TuiSessionState, argument: str) -> bool:
        from zettcode.sdk.harnesses import external_backends

        from .foreground import ForegroundChoice

        argument = argument.strip()
        if not argument:
            return False
        if ":" in argument:
            harness, _, model = argument.partition(":")
            backend = external_backends().get(harness)
            if backend is not None:
                model = model.strip()
                if not model or any(char.isspace() for char in model):
                    self.flash(f"Choose a {backend.title} model as {harness}:<model>", level="error")
                    return False
                choice = next((item for item in self._draft_model_choices() if item.argument == argument), None)
                if choice is None:
                    choice = ForegroundChoice(harness, backend.title, model, model)
                self._workbench_apply_external_choice(session, choice)
                return True
        if any(item.name == argument or item.model == argument for item in self.client.models):
            return self._workbench_apply_native_choice(session, argument)
        if session.runtime_kind == "external" and session.harness_id and not any(char.isspace() for char in argument):
            return self._workbench_set_model(session, argument)
        self.flash(f"Unknown model {argument!r}", level="error")
        return False

    def _workbench_draft_model_command(self, session: TuiSessionState, argument: str) -> bool:
        """Offer native models and every installed harness model for an unbound workbench draft."""
        if argument:
            return self._workbench_apply_draft_model_argument(session, argument)
        from .secondary_host import SecondaryCommandHost
        from .widgets import ModelPage

        start = getattr(self, "_start_model_discovery", None)
        if callable(start):
            start(retry=True)
        choices = self._draft_model_choices()
        current = self._workbench_draft_choice(session)

        def choose_native(name: Any) -> None:
            self.close_page()
            self._workbench_apply_native_choice(session, name.name)

        def choose_external(choice: ForegroundChoice) -> None:
            self.close_page()
            self._workbench_apply_external_choice(session, choice)

        page = ModelPage(
            SecondaryCommandHost(self, session).client,
            on_select=choose_native,
            on_cancel=self.close_page,
            external=choices,
            on_external=choose_external,
            current=current,
            bound=False,
        )
        self.app.push_screen(Screen(bottom_panel(page, rows=12), name=PAGE_SCREEN, modal=True))
        return True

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

        now = time()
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

    def _build_primary_session_state(
        self,
        workbench: WorkbenchState,
        *,
        now: float,
        title: str | None = None,
        usage: Usage | None = None,
    ) -> TuiSessionState:
        from ..agent.workbench import (
            TuiSessionState,
            external_session_disk_state,
            external_session_key,
            native_session_disk_state,
            native_session_key,
        )

        ws = self.client.workspace.expanduser().resolve()
        primary_visible = self._visible_is_primary()

        def seeded(existing: TuiSessionState | None, saved: tuple[int, float] | None) -> tuple[float, int | None, bool]:
            if existing is not None:
                last, size, estimated = (
                    existing.last_activity_at,
                    existing.conversation_bytes,
                    existing.activity_estimated,
                )
                if saved is not None:
                    if size is None:
                        size = saved[0]
                    if estimated:
                        last, estimated = saved[1], False
                return last, size, estimated
            if saved is not None:
                return saved[1], saved[0], False
            return now, None, True

        if self._foreground_choice is not None:
            fg_id = self._foreground_session.id if self._foreground_session is not None else None
            key = (
                external_session_key(self._foreground_choice.harness, fg_id)
                if fg_id is not None
                else "primary:external-draft"
            )
            existing_ext = workbench.sessions.get(key)
            saved_ext = (
                external_session_disk_state(ws, fg_id)
                if fg_id is not None
                and (existing_ext is None or existing_ext.conversation_bytes is None or existing_ext.activity_estimated)
                else None
            )
            last_activity_at, conversation_bytes, activity_estimated = seeded(existing_ext, saved_ext)
            resolved_title = (
                title
                if title is not None
                else (self._session_title if primary_visible else (existing_ext.title if existing_ext else None))
                or self._foreground_choice.title
            )
            return TuiSessionState(
                key=key,
                workspace=ws,
                runtime_kind="external",
                session_id=fg_id,
                harness_id=self._foreground_choice.harness,
                model=self._foreground_model or self._foreground_choice.model,
                effort=self._foreground_effort,
                title=resolved_title,
                transcript=self._primary_transcript,
                follow_ups=self._follow_ups if primary_visible else (existing_ext.follow_ups if existing_ext else []),
                follow_up_selected=self._follow_up_selected
                if primary_visible
                else (existing_ext.follow_up_selected if existing_ext else None),
                follow_ups_held=self._follow_ups_held
                if primary_visible
                else (existing_ext.follow_ups_held if existing_ext else False),
                editing_slot=self._editing_slot
                if primary_visible
                else (existing_ext.editing_slot if existing_ext else None),
                steering=self._steering if primary_visible else (existing_ext.steering if existing_ext else []),
                steering_meta=self._steering_meta
                if primary_visible
                else (existing_ext.steering_meta if existing_ext else []),
                steering_sent=self._steering_sent
                if primary_visible
                else (existing_ext.steering_sent if existing_ext else 0),
                tasks=existing_ext.tasks if existing_ext is not None else (),
                pinned=existing_ext.pinned if existing_ext is not None else (key in workbench.pinned_session_keys),
                side_answer=self.side_answer_panel.answer
                if primary_visible
                else (existing_ext.side_answer if existing_ext is not None else None),
                status="working" if self._primary_running else "idle",
                turn_started_at=(existing_ext.turn_started_at if existing_ext is not None else now)
                if self._turn_running
                else None,
                last_activity_at=last_activity_at,
                conversation_bytes=conversation_bytes,
                activity_estimated=activity_estimated,
                is_primary_local=True,
            )
        sid = self.client.session.id
        key = native_session_key(sid)
        existing = workbench.sessions.get(key)
        saved = (
            native_session_disk_state(ws, sid, store=self._workbench_store())
            if existing is None or existing.conversation_bytes is None or existing.activity_estimated
            else None
        )
        last_activity_at, conversation_bytes, activity_estimated = seeded(existing, saved)
        resolved_title = (
            title
            if title is not None
            else (
                self._session_title
                if primary_visible
                else (existing.title if existing is not None else UNTITLED_SESSION)
            )
            or (existing.title if existing is not None else UNTITLED_SESSION)
        )
        resolved_usage = (
            usage
            if usage is not None
            else (self._usage if primary_visible else (existing.usage if existing else Usage()))
        )
        return TuiSessionState(
            key=key,
            workspace=ws,
            runtime_kind="native",
            session_id=sid,
            model=self.model.name if self.model is not None else None,
            effort=self.client.effort,
            mode=getattr(self.client.session, "mode", MODE_GENERAL),
            bot_id=getattr(self.client.session, "bot_id", None),
            title=resolved_title,
            transcript=self._primary_transcript,
            follow_ups=self._follow_ups if primary_visible else (existing.follow_ups if existing else []),
            follow_up_selected=self._follow_up_selected
            if primary_visible
            else (existing.follow_up_selected if existing else None),
            follow_ups_held=self._follow_ups_held
            if primary_visible
            else (existing.follow_ups_held if existing else False),
            editing_slot=self._editing_slot if primary_visible else (existing.editing_slot if existing else None),
            steering=self._steering if primary_visible else (existing.steering if existing else []),
            steering_meta=self._steering_meta if primary_visible else (existing.steering_meta if existing else []),
            steering_sent=self._steering_sent if primary_visible else (existing.steering_sent if existing else 0),
            tasks=existing.tasks if existing is not None else (),
            usage=resolved_usage,
            pinned=existing.pinned if existing is not None else (key in workbench.pinned_session_keys),
            side_answer=self.side_answer_panel.answer
            if primary_visible
            else (existing.side_answer if existing is not None else None),
            status="working" if self._primary_running else "idle",
            turn_started_at=(existing.turn_started_at if existing is not None else now) if self._turn_running else None,
            last_activity_at=last_activity_at,
            conversation_bytes=conversation_bytes,
            activity_estimated=activity_estimated,
            is_primary_local=True,
        )

    def _primary_session_state(self) -> TuiSessionState | None:
        if self._workbench is None or self._primary_session_key is None:
            return None
        return self._workbench.sessions.get(self._primary_session_key)

    def _sync_primary_workbench(
        self,
        *,
        title: str | None = None,
        usage: Usage | None = None,
        discard_old_state: bool = False,
    ) -> None:
        """Keep the in-process primary session entry synchronized after /new, /resume, /fork, or /model."""
        workbench = self._workbench
        if workbench is None or self._primary_session_key is None:
            self._sync_right_panel()
            return
        old = workbench.sessions.get(self._primary_session_key)
        updated = self._build_primary_session_state(workbench, now=time(), title=title, usage=usage)
        if old is not None:
            if not discard_old_state:
                updated.pinned = old.pinned
                updated.draft = old.draft
                updated.draft_images = old.draft_images
                updated.draft_pastes = old.draft_pastes
                updated.follow_ups = old.follow_ups
                updated.follow_up_selected = old.follow_up_selected
                updated.follow_ups_held = old.follow_ups_held
                updated.editing_slot = old.editing_slot
                updated.steering = old.steering
                updated.steering_meta = old.steering_meta
                updated.steering_sent = old.steering_sent
                updated.side_answer = old.side_answer
                updated.scroll_top = old.scroll_top
                updated.follow_tail = old.follow_tail
                if self._turn_running and old.turn_started_at is not None:
                    updated.turn_started_at = old.turn_started_at
                    updated.last_activity_at = old.last_activity_at
                    updated.activity_estimated = False
            if updated.key == old.key and not discard_old_state:
                updated.unread = old.unread
                updated.sticky_tier2 = old.sticky_tier2
                updated.attention_since = old.attention_since
                updated.pending_approval = old.pending_approval
                updated.pending_question = old.pending_question
                if old.pending_approval is not None or old.pending_question is not None:
                    updated.status = old.status
                updated.queued_commands = old.queued_commands
                updated.locked = old.locked
                updated.permission = old.permission
                updated.effective_permission = old.effective_permission
                updated.outcome = old.outcome
                updated.last_turn = old.last_turn
                if usage is None:
                    updated.usage = old.usage
            elif updated.key != old.key:
                del workbench.sessions[old.key]
                workbench.pinned_session_keys.discard(old.key)
                if workbench.active_session_key == old.key:
                    workbench.active_session_key = updated.key
        workbench.sessions[updated.key] = updated
        workbench.hidden_keys.discard(updated.key)
        self._primary_session_key = updated.key
        self._sync_right_panel()
        self._invalidate_workbench()

    def _clear_primary_pending(self) -> None:
        workbench = self._workbench
        if workbench is None or self._primary_session_key is None:
            return
        if (primary := workbench.sessions.get(self._primary_session_key)) is not None:
            if primary.pending_approval is not None or primary.pending_question is not None:
                if (
                    primary.pending_approval is not None
                    and primary.pending_approval.external_future is not None
                    and not primary.pending_approval.external_future.done()
                ):
                    from zettcode.harness import ApprovalDecision

                    primary.pending_approval.external_future.set_result(ApprovalDecision.DENY)
                if (
                    primary.pending_question is not None
                    and primary.pending_question.external_future is not None
                    and not primary.pending_question.external_future.done()
                ):
                    primary.pending_question.external_future.set_result(None)
                primary.pending_approval = None
                primary.pending_question = None
                primary.attention_since = None
                if not self._primary_running:
                    primary.status = "idle"
                self._invalidate_workbench()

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

    def _ensure_sidebar(self) -> WorkspaceSidebar:
        workbench = self._ensure_workbench()
        if self._sidebar is None:
            from .widgets.workspace_sidebar import SidebarDivider, WorkspaceSidebar

            self._sidebar = WorkspaceSidebar(
                workbench,
                on_activate=self._request_activate,
                on_new_session=self._workbench_new_session,
                on_toggle_collapse=self._workbench_toggle_collapse,
                on_toggle_show_all=self._workbench_toggle_show_all,
                on_toggle_pin_workspace=self._workbench_toggle_pin_workspace,
                on_toggle_pin_session=self._workbench_toggle_pin_session,
                on_close_session=self._workbench_close_session,
                on_delete_session=self._workbench_delete_session,
                on_add_workspace=self._workbench_prompt_add_workspace,
                on_leave=self._focus_composer,
                on_collapse_history=self._workbench_collapse_history,
                on_collapse_all=self._workbench_collapse_all,
                on_resize=self._workbench_adjust_sidebar,
                on_rename_session=self._workbench_rename_session,
                on_activate_bot=self._workbench_activate_bot,
                on_new_bot=self._on_new_bot_callback,
                on_edit_bot=self._on_edit_bot_callback,
                on_delete_bot=self._on_delete_bot_callback,
                on_toggle_section=self._workbench_toggle_section,
                on_toggle_pin_bot=self._workbench_toggle_pin_bot,
                on_section_split_end=self._save_workbench,
                shortcut_hints=getattr(self, "_sidebar_shortcut_hints", None),
                shortcut_index=lambda: getattr(getattr(self, "root", None), "shortcut_index", 0),
            )
            self._sidebar_slot.set_child(self._sidebar)
            sync_hints = getattr(self, "_sync_sidebar_keybind_hints", None)
            if callable(sync_hints):
                sync_hints()
            self._sidebar_vrule.set_child(
                SidebarDivider(
                    on_drag=self._workbench_resize_sidebar,
                    on_drag_end=self._save_workbench,
                    is_focused=lambda: self._sidebar is not None and self.app.focused_widget() is self._sidebar,
                )
            )
        return self._sidebar

    def _sync_sidebar_pointer_state(self, event: Any, host: Any) -> None:
        """Clear sidebar/divider hover when pointer leaves them, and cancel pending chord on click."""
        from zettcode.tui import MouseAction, MouseEvent

        if not isinstance(event, MouseEvent):
            return
        if event.action is MouseAction.DOWN:
            self._workbench_chord = False
        if event.action is MouseAction.MOVE:
            if self._sidebar is not None and not self._sidebar.rect.contains(event.x, event.y):
                self._sidebar.clear_hover(host)
            divider = self._sidebar_vrule.child
            if divider is not None and not divider.rect.contains(event.x, event.y):
                clear = getattr(divider, "clear_hover", None)
                if clear is not None:
                    clear(host)
            if self._right_panel_container is not None and not self._right_panel_container.rect.contains(
                event.x, event.y
            ):
                self._right_panel_container.clear_hover(host)
            right_divider = self._right_vrule.child
            if right_divider is not None and not right_divider.rect.contains(event.x, event.y):
                clear = getattr(right_divider, "clear_hover", None)
                if clear is not None:
                    clear(host)
            view = getattr(self, "view", None)
            if view is not None and not view.rect.contains(event.x, event.y):
                clear = getattr(view, "clear_hover", None)
                if clear is not None:
                    clear(host)

    def _workbench_resize_sidebar(self, target_width: int) -> None:
        workbench = self._ensure_workbench()
        from ..agent.workbench import (
            MIN_MAIN_PANE_WIDTH,
            MIN_RIGHT_PANEL_WIDTH,
            MIN_SIDEBAR_WIDTH,
            clamp_sidebar_width,
        )

        term_w = getattr(self.app, "width", 120)
        shown_left, shown_right = self._resolved_sidebar_widths()
        if shown_right > 0:
            avail = term_w - 2 - MIN_MAIN_PANE_WIDTH
            max_left = max(MIN_SIDEBAR_WIDTH, avail - MIN_RIGHT_PANEL_WIDTH)
            new_left = max(MIN_SIDEBAR_WIDTH, min(clamp_sidebar_width(target_width, term_w), max_left))
            right_pref = workbench.right_panel_width
            if self._dual_split_widths is not None:
                if shown_right == right_pref and new_left + right_pref <= avail:
                    self._dual_split_widths = None
                    clamped = new_left
                else:
                    new_right = min(shown_right, max(MIN_RIGHT_PANEL_WIDTH, avail - new_left))
                    exit_avail = max(self._dual_split_widths[0], avail + 1)
                    if self._dual_split_widths != (exit_avail, new_left, new_right):
                        self._dual_split_widths = (exit_avail, new_left, new_right)
                        self.app.request_layout()
                        self._invalidate_workbench()
                    return
            elif new_left + right_pref > avail:
                new_right = max(MIN_RIGHT_PANEL_WIDTH, avail - new_left)
                exit_avail = max(workbench.sidebar_width + right_pref, new_left + right_pref)
                self._dual_split_widths = (exit_avail, new_left, new_right)
                self.app.request_layout()
                self._invalidate_workbench()
                return
            else:
                clamped = new_left
        else:
            self._dual_split_widths = None
            clamped = clamp_sidebar_width(target_width, term_w)
        if workbench.sidebar_width != clamped or shown_left != clamped:
            workbench.sidebar_width = clamped
            self.app.request_layout()
            self._invalidate_workbench()

    def _workbench_adjust_sidebar(self, delta: int) -> None:
        workbench = self._ensure_workbench()
        shown_left = self._resolved_sidebar_widths()[0]
        base = shown_left if shown_left > 0 else workbench.sidebar_width
        self._workbench_resize_sidebar(base + delta)
        if self._dual_split_widths is None:
            self._schedule_resize_save()

    def _schedule_resize_save(self, *, right_panel: bool = False) -> None:
        """Coalesce the preference write a sidebar or right-panel resize step would otherwise do.

        Repeated `[`/`]` keys or drag steps change the width every step; the in-memory widths move at once and
        one atomic write after the steps stop persists the last one. A caller with no running event loop (headless
        tests) flushes immediately, and drag end, panel teardown, focus loss and shutdown call
        :meth:`_flush_resize_save` so a last width is never lost.
        """
        if self._dual_split_widths is not None:
            return
        if right_panel:
            workbench = self._ensure_workbench()
            workbench.right_panel_width = self._right_panel_width
        elif self._workbench is None:
            return
        self._resize_save_pending = True
        self._watch_resize_save_focus()
        timer, self._resize_save_timer = self._resize_save_timer, None
        if timer is not None:
            timer.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._flush_resize_save()
            return
        self._resize_save_timer = loop.call_later(RESIZE_SAVE_SECONDS, self._on_resize_save_timer)

    def _watch_resize_save_focus(self) -> None:
        """Flush a pending width save when the window loses focus, installing the listener once."""
        if self._resize_focus_watched:
            return
        app = getattr(self, "app", None)
        if app is None:
            return
        self._resize_focus_watched = True

        def _flush_on_blur(event: object) -> None:
            if isinstance(event, FocusEvent) and not event.focused:
                self._flush_resize_save()

        app.add_listener(_flush_on_blur)

    def _on_resize_save_timer(self) -> None:
        """Write the widths of the last resize step once the quiet period ran out."""
        self._resize_save_timer = None
        self._flush_resize_save()

    def _discard_resize_save(self) -> None:
        """Cancel a pending resize save without writing."""
        timer, self._resize_save_timer = self._resize_save_timer, None
        if timer is not None:
            timer.cancel()
        self._resize_save_pending = False

    def _flush_resize_save(self) -> None:
        """Write the widths of the last resize step now, cancelling the pending write.

        A pending save always names the widths the workbench already holds, and a later dual-split step
        leaves those stored preferences untouched, so entering a dual split must not drop it: the last
        valid width is still written.
        """
        pending, self._resize_save_pending = self._resize_save_pending, False
        timer, self._resize_save_timer = self._resize_save_timer, None
        if timer is not None:
            timer.cancel()
        if not pending or self._workbench is None:
            return
        self._save_workbench()

    def _ensure_right_panel_prefs(self) -> None:
        if self._right_panel_prefs_loaded:
            return
        self._right_panel_prefs_loaded = True
        if self._workbench is not None:
            self._right_panel_width = self._workbench.right_panel_width
            return
        if self._right_panel_width_dirty:
            return
        from ..agent.workbench import DEFAULT_WORKSPACES_FILE, load_right_panel_width

        saved = load_right_panel_width(self._workspaces_file or DEFAULT_WORKSPACES_FILE)
        if saved is not None:
            self._right_panel_width = saved

    def _save_right_panel_prefs(self) -> None:
        if self._dual_split_widths is not None:
            return
        workbench = self._ensure_workbench()
        workbench.right_panel_width = self._right_panel_width
        self._save_workbench()

    def _workbench_resize_right_panel(self, divider_x: int) -> None:
        from ..agent.workbench import (
            DEFAULT_SIDEBAR_WIDTH,
            MIN_MAIN_PANE_WIDTH,
            MIN_RIGHT_PANEL_WIDTH,
            MIN_SIDEBAR_WIDTH,
            clamp_right_panel_width,
        )

        term_w = getattr(self.app, "width", 120)
        target_width = term_w - divider_x - 1
        shown_left, shown_right = self._resolved_sidebar_widths()
        if shown_left > 0:
            avail = term_w - 2 - MIN_MAIN_PANE_WIDTH
            max_right = max(MIN_RIGHT_PANEL_WIDTH, avail - MIN_SIDEBAR_WIDTH)
            new_right = max(MIN_RIGHT_PANEL_WIDTH, min(clamp_right_panel_width(target_width, term_w), max_right))
            left_pref = self._workbench.sidebar_width if self._workbench is not None else DEFAULT_SIDEBAR_WIDTH
            right_pref = self._workbench.right_panel_width if self._workbench is not None else self._right_panel_width
            if self._dual_split_widths is not None:
                if shown_left == left_pref and left_pref + new_right <= avail:
                    self._dual_split_widths = None
                    clamped = new_right
                else:
                    new_left = min(shown_left, max(MIN_SIDEBAR_WIDTH, avail - new_right))
                    exit_avail = max(self._dual_split_widths[0], avail + 1)
                    if self._dual_split_widths != (exit_avail, new_left, new_right):
                        self._dual_split_widths = (exit_avail, new_left, new_right)
                        self.app.request_layout()
                        self.app.invalidate()
                    return
            elif left_pref + new_right > avail:
                new_left = max(MIN_SIDEBAR_WIDTH, avail - new_right)
                exit_avail = max(left_pref + right_pref, left_pref + new_right)
                self._dual_split_widths = (exit_avail, new_left, new_right)
                self.app.request_layout()
                self.app.invalidate()
                return
            else:
                clamped = new_right
        else:
            self._dual_split_widths = None
            clamped = clamp_right_panel_width(target_width, term_w)
        if self._right_panel_width != clamped or shown_right != clamped:
            self._right_panel_width = clamped
            self._right_panel_width_dirty = True
            if self._workbench is not None:
                self._workbench.right_panel_width = clamped
            self.app.request_layout()
            self.app.invalidate()

    def _workbench_adjust_right_panel(self, delta: int) -> None:
        shown_right = self._resolved_sidebar_widths()[1]
        base = (
            shown_right
            if shown_right > 0
            else (self._workbench.right_panel_width if self._workbench is not None else self._right_panel_width)
        )
        term_w = getattr(self.app, "width", 120)
        target_x = term_w - (base + delta) - 1
        self._workbench_resize_right_panel(target_x)
        self._schedule_resize_save(right_panel=True)

    def _registered_right_panels(self) -> tuple[RightPanelProvider, ...]:
        raw = getattr(self.agent, "plugin_right_panels", ())
        return tuple(raw) if raw else ()

    def _close_right_panel_modal(self, screen: Screen | None = None) -> None:
        self._right_panel_modals = [s for s in self._right_panel_modals if s in self.app.screens]
        target = screen if screen is not None else (self._right_panel_modals[-1] if self._right_panel_modals else None)
        if target is None:
            return
        top_interactive = next((layer for layer in reversed(self.app.screens) if layer.interactive), None)
        if top_interactive is not target:
            return
        while (
            len(self.app.screens) > 1
            and self.app.screens.top is not target
            and self.app.screens.top.name == TOAST_SCREEN
        ):
            self.app.pop_screen()
        if self.app.screens.top is not target:
            return
        self._right_panel_modals = [s for s in self._right_panel_modals if s is not target]
        self.app.pop_screen()
        self.app.request_layout()

    def _right_panel_open_modal(self, widget: Widget) -> None:
        from .widgets.right_sidebar import RightPanelModalHost

        screen_holder: list[Screen] = []
        wrapped = RightPanelModalHost(
            widget,
            on_close=lambda: self._close_right_panel_modal(screen_holder[0] if screen_holder else None),
        )
        screen = Screen(wrapped, name=PAGE_SCREEN, modal=True)
        screen_holder.append(screen)
        self._right_panel_modals.append(screen)
        self.app.push_screen(screen)
        self.app.invalidate()

    def _right_panel_notify(self, message: str) -> None:
        self.flash(message, level="info")

    def _right_panel_open_session(self, session_id: str) -> bool:
        """Switch to a session a right-panel plugin asked for, closing its overlays only when the switch starts.

        Returns whether the switch was accepted; a request in flight or an update installing on disk refuses it
        and says why, leaving the panel's detail overlay open.
        """
        if self._updating:
            self.flash("Cannot switch sessions while an update is in progress", level="info")
            return False
        if self._busy:
            self.flash("Cannot switch sessions while a request is running", level="info")
            return False
        while self._right_panel_modals:
            remaining = len(self._right_panel_modals)
            self._close_right_panel_modal()
            if len(self._right_panel_modals) == remaining:
                break
        self.select_session(session_id)
        return True

    def _right_panel_request_refresh(self) -> None:
        if self._workbench_stopped:
            return
        if self._right_panel_syncing:
            if self._right_panel_container is not None and self._right_panel_provider is not None:
                self._right_panel_container.set_title(
                    self._right_panel_provider.title or self._right_panel_provider.name
                )
            self.app.request_layout()
            self.app.invalidate()
            return
        context = self._active_right_panel_context()
        identity = (context.session_id, context.mode, context.bot_id)
        if identity != self._right_panel_session_identity or self._right_panel_widget is None:
            self._sync_right_panel()
            return
        if self._right_panel_container is not None and self._right_panel_provider is not None:
            self._right_panel_container.set_title(self._right_panel_provider.title or self._right_panel_provider.name)
        self.app.request_layout()
        self.app.invalidate()

    def _active_right_panel_context(self) -> RightPanelContext:
        if self._visible_is_primary() or self._workbench is None or self._workbench.active_session() is None:
            workspace = self.client.workspace.expanduser().resolve()
            if self._foreground_choice is not None:
                fg_id = getattr(self._foreground_session, "id", None)
                session_id = fg_id if isinstance(fg_id, str) and fg_id else "primary:external-draft"
                mode = MODE_GENERAL
                bot_id = None
            else:
                session = getattr(self.client, "session", None)
                session_id = getattr(session, "id", "") or ""
                mode = getattr(session, "mode", MODE_GENERAL) or MODE_GENERAL
                bot_id = getattr(session, "bot_id", None)
        else:
            active = self._workbench.active_session()
            assert active is not None
            session_id = active.session_id or active.key
            mode = active.mode or MODE_GENERAL
            bot_id = active.bot_id
            workspace = active.workspace
        return RightPanelContext(
            session_id=session_id,
            mode=mode,
            bot_id=bot_id,
            workspace=workspace,
            open_modal=self._right_panel_open_modal,
            notify=self._right_panel_notify,
            request_refresh=self._right_panel_request_refresh,
            close_modal=self._close_right_panel_modal,
            open_session=self._right_panel_open_session,
        )

    def _match_right_panel(self, context: RightPanelContext) -> RightPanelProvider | None:
        for provider in self._registered_right_panels():
            try:
                if provider.matches(context):
                    return provider
            except Exception as error:  # noqa: BLE001 - isolate buggy plugin matchers
                logger.warning(
                    "right_panel.match_failed",
                    extra={"panel": getattr(provider, "name", ""), "reason": str(error)},
                )
        return None

    def _teardown_right_panel(self, *, clear_override: bool = False) -> None:
        self._flush_resize_save()
        provider, widget, container = (
            self._right_panel_provider,
            self._right_panel_widget,
            self._right_panel_container,
        )
        was_focused = container is not None and container.contains_widget(self.app.focused_widget())
        self._right_panel_provider = None
        self._right_panel_widget = None
        self._right_panel_container = None
        self._right_panel_visible = False
        self._right_panel_was_shown = False
        self._dual_split_widths = None
        if clear_override:
            self._right_panel_user_override = None
            self._right_panel_failed_key = None
        self._right_panel_slot.set_child(None)
        self._right_vrule.set_child(None)
        self.app.set_pointer_shape(None)
        if provider is not None and widget is not None:
            prev_syncing = self._right_panel_syncing
            self._right_panel_syncing = True
            try:
                provider.on_unmount(widget)
            except Exception as error:  # noqa: BLE001 - isolate buggy plugin cleanup
                logger.warning(
                    "right_panel.unmount_failed",
                    extra={"panel": getattr(provider, "name", ""), "reason": str(error)},
                )
            finally:
                self._right_panel_syncing = prev_syncing
        if was_focused:
            self.app.focus(self.composer)
        self._sync_pointer_hover_tracking()
        self.app.request_layout()
        self.app.invalidate()

    def _sync_right_panel(self, *, reset_override: bool = False) -> None:
        """Select, mount, refresh, or hide the plugin-supplied right sidebar for the active session."""
        if self._workbench_stopped or self._right_panel_syncing:
            return
        self._right_panel_syncing = True
        try:
            context = self._active_right_panel_context()
            identity = (context.session_id, context.mode, context.bot_id)
            if reset_override or identity != self._right_panel_session_identity:
                self._right_panel_session_identity = identity
                self._right_panel_user_override = None
                self._right_panel_failed_key = None

            matched = self._match_right_panel(context)
            if matched is None:
                if self._right_panel_visible or self._right_panel_widget is not None:
                    self._teardown_right_panel()
                return

            want_open = (
                self._right_panel_user_override
                if self._right_panel_user_override is not None
                else bool(matched.auto_open)
            )
            if not want_open:
                if self._right_panel_visible or self._right_panel_widget is not None:
                    self._teardown_right_panel()
                return

            fail_key = (matched.name, context.session_id, context.mode, context.bot_id)
            if self._right_panel_failed_key == fail_key:
                return

            if matched is self._right_panel_provider and self._right_panel_widget is not None:
                self._right_panel_visible = True
                try:
                    matched.update(self._right_panel_widget, context)
                except Exception as error:  # noqa: BLE001 - isolate buggy plugin updates
                    logger.warning(
                        "right_panel.update_failed",
                        extra={"panel": getattr(matched, "name", ""), "reason": str(error)},
                    )
                if self._right_panel_container is not None:
                    self._right_panel_container.set_title(matched.title or matched.name)
                self._sync_pointer_hover_tracking()
                self.app.request_layout()
                self.app.invalidate()
                return

            if self._right_panel_widget is not None:
                self._teardown_right_panel()

            try:
                body = matched.build(context)
            except Exception as error:  # noqa: BLE001 - isolate buggy plugin build
                self._right_panel_failed_key = fail_key
                self._right_panel_user_override = False
                logger.warning(
                    "right_panel.build_failed",
                    extra={"panel": getattr(matched, "name", ""), "reason": str(error)},
                )
                self.flash(f"Could not open panel {matched.name}: {describe_error(error)}", level="error")
                return

            from .widgets.right_sidebar import RightSidebarContainer
            from .widgets.workspace_sidebar import SidebarDivider

            self._ensure_right_panel_prefs()
            container = RightSidebarContainer(
                title=matched.title or matched.name,
                body=body,
                on_close=self._close_right_panel,
                on_leave=self._focus_composer,
                on_resize=self._workbench_adjust_right_panel,
            )
            self._right_panel_provider = matched
            self._right_panel_widget = body
            self._right_panel_container = container
            self._right_panel_visible = True
            self._right_panel_slot.set_child(container)
            self._right_vrule.set_child(
                SidebarDivider(
                    on_drag=self._workbench_resize_right_panel,
                    on_drag_end=self._save_right_panel_prefs,
                    is_focused=self._right_panel_focused,
                )
            )
            self._sync_pointer_hover_tracking()
            self.app.request_layout()
            self.app.invalidate()
        finally:
            self._right_panel_syncing = False

    def _close_right_panel(self) -> None:
        """Close the right sidebar for the current session until toggled or switching sessions."""
        self._right_panel_user_override = False
        self._teardown_right_panel()

    def _toggle_right_panel(self) -> None:
        """Toggle the plugin-supplied right sidebar panel (``Ctrl+X r`` or ``/sidebar right``)."""
        if self._right_panel_visible:
            self._close_right_panel()
            return
        context = self._active_right_panel_context()
        matched = self._match_right_panel(context)
        if matched is None:
            self.flash("No right panel available for this session", level="info")
            return
        if self.app.width < MIN_SIDEBAR_TERMINAL_WIDTH:
            self.flash(f"Terminal too narrow for right panel (< {MIN_SIDEBAR_TERMINAL_WIDTH} cols)", level="info")
            return
        self._right_panel_session_identity = (context.session_id, context.mode, context.bot_id)
        self._right_panel_failed_key = None
        self._right_panel_user_override = True
        self._sync_right_panel()
        if self._right_panel_shown_now() and self._right_panel_container is not None:
            self.app.focus(self._right_panel_container.focus_target())
            self.app.invalidate()

    def set_on_new_bot(self, callback: Callable[[], None] | None) -> None:
        """Register or clear the handler invoked by the left sidebar's ``BOTS`` ``+`` / ``+ New bot`` action."""
        self._on_new_bot_callback = callback
        if self._sidebar is not None:
            self._sidebar.set_on_new_bot(callback)

    def set_on_edit_bot(self, callback: Callable[[str], None] | None) -> None:
        """Register or clear the handler invoked when pressing ``e`` on a Bot row in the left sidebar."""
        self._on_edit_bot_callback = callback
        if self._sidebar is not None:
            self._sidebar.set_on_edit_bot(callback)

    def set_on_delete_bot(self, callback: Callable[[str], None] | None) -> None:
        """Register or clear the handler invoked when pressing ``d`` or ``Delete`` on a Bot row in the left sidebar."""
        self._on_delete_bot_callback = callback
        if self._sidebar is not None:
            self._sidebar.set_on_delete_bot(callback)

    def set_on_bot_session_bound(self, callback: Callable[[str, str], None] | None) -> None:
        """Register or clear a callback invoked when a cross-workspace Bot draft binds its real server session id."""
        self._on_bot_session_bound_callback = callback

    def set_on_session_deleted(self, callback: Callable[[str, Path], None] | None) -> None:
        """Register or clear a callback notified after a session is deleted so linked Bot records stay clean."""
        self._on_session_deleted_callback = callback

    def add_workbench_async_cleanup(self, callback: Callable[[], Any]) -> None:
        """Register an async teardown callback awaited when the shell stops the workbench."""
        self._workbench_async_cleanups.append(callback)

    def add_workbench_startup(self, callback: Callable[[], None]) -> None:
        """Register a callback to run once the event loop is active (or immediately if already started)."""
        if self._background_started:
            with contextlib.suppress(Exception):
                callback()
            return
        self._workbench_startup_callbacks.append(callback)

    def _run_workbench_startup(self) -> None:
        """Start deferred workbench discovery and plugin startup hooks once the asyncio loop is running."""
        if self._workbench is not None and not self._workbench.discovered:
            self._start_workbench_discovery()
        callbacks, self._workbench_startup_callbacks = self._workbench_startup_callbacks, []
        for callback in callbacks:
            with contextlib.suppress(Exception):
                callback()

    def _primary_is_busy(self) -> bool:
        side = getattr(self, "_side_task", None)
        return bool(
            getattr(self.client, "busy", False)
            or getattr(self, "_turn_running", False)
            or (side is not None and not side.done())
        )

    def is_bot_session_busy(self, bot_id: str) -> bool:
        """Return whether the Bot's conversation currently has an active turn or side question in flight."""
        if getattr(self.client.session, "bot_id", None) == bot_id and self._primary_is_busy():
            return True
        workbench = self._workbench
        if workbench is not None:
            linked = workbench.session_for_bot(bot_id)
            if linked is not None and (
                linked.is_live or (linked.side_task is not None and not linked.side_task.done())
            ):
                return True
        return False

    def bot_session_client(self, bot_id: str) -> Any | None:
        """Return the client of the Bot's conversation when this shell holds it as its own primary session.

        A Bot conversation loaded as a secondary session runs in its workspace's server process, which hosts it
        with its own coordinator; only the primary one is this shell's to dispatch from.
        """
        if getattr(self, "_foreground_choice", None) is not None:
            # The visible conversation is an external foreground session; the native Bot session is not on screen
            # or registered with the broker, so it is not this shell's to host right now.
            return None
        from zettcode.session_mode import MODE_BOT

        session = self.client.session
        if getattr(session, "mode", None) != MODE_BOT or getattr(session, "bot_id", None) != bot_id:
            return None
        if getattr(session, "locked", False):
            return None
        if not getattr(self, "_messaging_live", False):
            # Without a line to the broker this shell can neither dispatch nor receive a worker's reply, so its
            # Bot tasks wait for a host instead of being launched into a send that must fail.
            return None
        messenger = getattr(self, "messenger", None)
        if messenger is None or not getattr(messenger, "connected", False):
            return None
        registered = getattr(getattr(messenger, "client", None), "session", None)
        if registered is None or getattr(registered, "session_id", None) != getattr(session, "id", None):
            return None
        return self.client

    async def leave_deleted_bot_session(
        self,
        bot_id: str,
        *,
        session_id: str | None = None,
        workspace: Path | None = None,
    ) -> str | None:
        """Detach, switch away from, and delete a deleted Bot's verified session.

        Returns an error description if the Bot's session could not be removed from disk (never silently swallowing
        busy/locked/IO errors), or ``None`` when cleanup completed cleanly.
        """
        from zettcode.sdk.bots import verify_bot_session_ownership
        from zettcode.sdk.errors import ConfigurationError, SessionBusyError, SessionLockedError, SessionNotFoundError
        from zettcode.session_mode import MODE_BOT

        from ..agent.workbench import native_session_key

        workbench = self._workbench
        expected_ws = workspace.expanduser().resolve() if workspace is not None else None
        store_root = getattr(getattr(getattr(self.client, "_agent", None), "runtime", None), "persistence", None)
        root_path = getattr(store_root, "root", None)

        def _is_owned_loaded(sess: TuiSessionState) -> bool:
            if sess.runtime_kind != "native" or sess.mode != MODE_BOT or sess.bot_id != bot_id:
                return False
            if expected_ws is not None and sess.workspace.expanduser().resolve() != expected_ws:
                return False
            return True

        # Prefer the exact bound session_id from the deleted BotRecord when present so an unrelated session in the
        # same workspace with a stale bot_id is never targeted by mistake.
        linked: TuiSessionState | None = None
        if workbench is not None:
            if session_id:
                cand = workbench.sessions.get(native_session_key(session_id))
                if cand is not None and _is_owned_loaded(cand):
                    linked = cand
            else:
                cand = workbench.session_for_bot(bot_id)
                if cand is not None and _is_owned_loaded(cand):
                    linked = cand

        if linked is not None and not linked.is_primary_local and workbench is not None:
            # A turn can start between the plugin's busy check and this point: a loaded secondary is then preserved
            # exactly as the primary is, instead of being cancelled and deleted under the reader.
            live_tasks = (linked.run_task, linked.side_task, linked.command_task)
            if linked.is_working or any(task is not None and not task.done() for task in live_tasks):
                self._sync_right_panel(reset_override=True)
                self._invalidate_workbench()
                return "Bot session is busy; finish or cancel its turn to delete it"
            sid = linked.session_id or session_id
            ws = linked.workspace.expanduser().resolve()
            was_active = workbench.active_session_key == linked.key
            self._pending_delete_keys.add(linked.key)
            # Switch away BEFORE awaiting cleanup/delete so no submission can race into the dying session or primary.
            if was_active and self._primary_session_key is not None:
                if (primary := workbench.sessions.get(self._primary_session_key)) is not None:
                    self._switch_active_view(primary)
            delete_error: str | None = None
            try:
                removed = workbench.remove_session(linked.key, hide_only=False)
                workbench.hidden_keys.discard(linked.key)
                workbench.pinned_session_keys.discard(linked.key)
                if removed is not None:
                    await self._cleanup_removed_session(removed)
                if sid:
                    owned_on_disk = await asyncio.to_thread(
                        verify_bot_session_ownership, ws, sid, bot_id, root=root_path
                    )
                    if owned_on_disk:
                        try:
                            await self._delete_native_session_on_disk(
                                sid, ws, suppress_missing=True, expected_bot_id=bot_id
                            )
                        except (ConfigurationError, SessionBusyError, SessionLockedError, OSError) as error:
                            delete_error = describe_error(error)
                if delete_error is None:
                    self._deleted_session_keys.add(linked.key)
                elif removed is not None:
                    # Keep the still-on-disk session visible as unloaded so the user can retry deleting it later.
                    removed.status = "unloaded"
                    removed.driver = None
                    workbench.add_session(removed)
            finally:
                self._pending_delete_keys.discard(linked.key)
            self._save_workbench()
            self._sync_right_panel(reset_override=True)
            self._invalidate_workbench()
            return delete_error

        primary_ws = self.client.workspace.expanduser().resolve()
        primary_matches_id = session_id is None or self.client.session.id == session_id
        if (
            primary_matches_id
            and getattr(self.client.session, "mode", None) == MODE_BOT
            and getattr(self.client.session, "bot_id", None) == bot_id
            and (expected_ws is None or primary_ws == expected_ws)
        ):
            old_sid = self.client.session.id
            if self._primary_is_busy():
                self._sync_right_panel(reset_override=True)
                self._invalidate_workbench()
                return "Bot session is busy; finish or cancel its turn to delete it"
            was_primary_visible = self._visible_is_primary()
            before_act_seq = self._workbench_activate_seq
            before_epoch = getattr(self.client, "_session_epoch", 0)
            deleted_switched = False
            delete_error = None
            try:
                await self.client.sessions.delete(old_sid, expected_bot_id=bot_id)
                deleted_switched = True
            except SessionNotFoundError:
                deleted_switched = False
            except (ConfigurationError, SessionBusyError, SessionLockedError, OSError) as error:
                delete_error = describe_error(error)
            if delete_error is None:
                self._deleted_session_keys.add(native_session_key(old_sid))
                # Only reset primary if no concurrent user action already switched primary during the await,
                # and never yank focus back to primary if the user switched views while deletion awaited.
                after_epoch = getattr(self.client, "_session_epoch", 0)
                still_target = self.client.session.id == old_sid or (
                    deleted_switched and after_epoch == before_epoch + 1
                )
                if still_target:
                    keep_focus = was_primary_visible and self._workbench_activate_seq == before_act_seq
                    await self._reset_primary_to_new_session(
                        switch_to_primary=keep_focus,
                        start_new_session=not deleted_switched,
                        discard_old_state=True,
                    )
            else:
                self._sync_right_panel(reset_override=True)
                self._invalidate_workbench()
            return delete_error

        # Disk-only Bot session not loaded in workbench: verify strict ownership atomically under session locks.
        if session_id and expected_ws is not None:
            owned = await asyncio.to_thread(
                verify_bot_session_ownership, expected_ws, session_id, bot_id, root=root_path
            )
            if not owned:
                return None
            try:
                await self._delete_native_session_on_disk(
                    session_id, expected_ws, suppress_missing=True, expected_bot_id=bot_id
                )
                self._deleted_session_keys.add(native_session_key(session_id))
            except (ConfigurationError, SessionBusyError, SessionLockedError, OSError) as error:
                return describe_error(error)
        return None

    async def _delete_native_session_on_disk(
        self,
        session_id: str,
        workspace: Path,
        *,
        suppress_missing: bool = False,
        expected_bot_id: str | None = None,
    ) -> None:
        from zettcode.sdk.errors import SessionLockedError, SessionNotFoundError

        from ..agent.worker_pool import StdioServerError

        worker = self._worker_pool.get(workspace) if self._worker_pool is not None else None
        if worker is not None and worker.usable and expected_bot_id is None:
            try:
                ok = await worker.delete_session(session_id)
                if not ok and not suppress_missing:
                    raise SessionNotFoundError(f"Unknown session: {session_id}")
                return
            except StdioServerError as error:
                if error.status == 404 or error.code == "not_found":
                    if suppress_missing:
                        return
                    raise SessionNotFoundError(str(error)) from error
                if error.status in (409, 423) or error.code in ("busy", "locked", "session_busy", "session_locked"):
                    raise SessionLockedError(str(error)) from error
                if error.code != "transport":
                    raise OSError(str(error)) from error
                # Only fall back to direct store delete when the worker transport itself is down.
        try:
            if expected_bot_id is not None:
                await self.client.sessions.delete(session_id, workspace=workspace, expected_bot_id=expected_bot_id)
            else:
                await self.client.sessions.delete(session_id, workspace=workspace)
        except SessionNotFoundError:
            if not suppress_missing:
                raise

    async def _reset_primary_to_new_session(
        self,
        *,
        switch_to_primary: bool = True,
        start_new_session: bool = True,
        discard_old_state: bool = True,
    ) -> None:
        """Start (or adopt) a fresh general primary session and reset primary transcript, side answer, and queue state.

        When the primary session is currently hidden behind an active secondary session, never mutate visible shell
        globals (``_session_title``, ``_usage``, ``_follow_ups``, ``_steering``, composer) that belong to the secondary.
        Any foreground conversation is left first: a fresh native session is never bound to its vendor conversation.
        """
        if (
            getattr(self, "_foreground_choice", None) is not None
            or getattr(self, "_foreground_session", None) is not None
        ):
            self._reset_foreground_draft()
        elif start_new_session:
            self._harness_draft = True
        stop_side = getattr(self, "_stop_primary_side_answer", None)
        if callable(stop_side):
            await stop_side()
        title_task = getattr(self, "_title_task", None)
        if title_task is not None and not title_task.done():
            title_task.cancel()
        if start_new_session:
            self.client.sessions.new()
        self._primary_transcript.clear()
        self._primary_transcript.welcome(WELCOME)
        primary_visible = self._visible_is_primary()
        if primary_visible:
            self._session_title = self.client.session.title
            self._usage = self.client.usage
            self._follow_ups.clear()
            self._follow_up_selected = None
            self._follow_ups_held = False
            self._editing_slot = None
            self._steering.clear()
            self._steering_meta.clear()
            self._steering_sent = 0
            sync_fu = getattr(self, "_sync_follow_ups", None)
            if callable(sync_fu):
                sync_fu()
            steering_widget = getattr(self, "steering", None)
            if steering_widget is not None and hasattr(steering_widget, "set_messages"):
                steering_widget.set_messages(())
            if discard_old_state and hasattr(self.composer, "clear"):
                self.composer.clear()
            if hasattr(self.composer, "_hits"):
                self.composer._hits = None
            self.view.scroll_end()
            self.view.clear_selection()
            self._sync_primary_workbench(discard_old_state=discard_old_state)
        else:
            if (primary := self._primary_session_state()) is not None:
                primary.follow_ups.clear()
                primary.follow_up_selected = None
                primary.follow_ups_held = False
                primary.editing_slot = None
                primary.steering.clear()
                primary.steering_meta.clear()
                primary.steering_sent = 0
                primary.follow_tail = True
                primary.scroll_top = 0
            # Update only the hidden primary state without clobbering visible secondary globals.
            self._sync_primary_workbench(
                title=self.client.session.title,
                usage=self.client.usage,
                discard_old_state=discard_old_state,
            )
        visible_changed = primary_visible
        if (
            switch_to_primary
            and self._workbench is not None
            and self._primary_session_key is not None
            and not self._visible_is_primary()
            and (primary := self._workbench.sessions.get(self._primary_session_key)) is not None
        ):
            self._switch_active_view(primary)
            visible_changed = True
        if primary_visible or switch_to_primary:
            self._sync_lock()
            self._refresh_tasks()
        self._save_workbench()
        # The reader's close override is reset only when the visible conversation becomes the new primary: a
        # secondary that stays on screen keeps the right panel as its reader left it.
        self._sync_right_panel(reset_override=visible_changed)
        self._invalidate_workbench()

    def set_on_activate_bot(self, callback: Callable[[str], None] | None) -> None:
        """Register or clear the handler invoked when clicking a Bot row that has no active session yet."""
        self._on_activate_bot_callback = callback

    def set_on_toggle_pin_bot(self, callback: Callable[[str, bool], None] | None) -> None:
        """Register or clear a callback notified when the user pins/unpins a Bot from the left sidebar."""
        self._on_toggle_pin_bot_callback = callback

    def add_relay_interceptor(self, callback: Callable[[str, str], bool]) -> Callable[[], None]:
        """Register a non-blocking broker message interceptor checked before entering the session relay queue.

        Return ``True`` when the message was consumed by the interceptor and should not enter the relay queue.
        """
        self._relay_interceptors.append(callback)

        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._relay_interceptors.remove(callback)

        return _remove

    def add_messaging_live_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register a callback run when this shell's broker connection comes up (and again after a reconnect)."""
        self._messaging_live_listeners.append(callback)

        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._messaging_live_listeners.remove(callback)

        return _remove

    def add_workbench_cleanup(self, callback: Callable[[], None]) -> None:
        """Register a teardown callback run when the shell stops the workbench."""
        self._workbench_cleanups.append(callback)

    def sync_bot_entries(self, bots: Sequence[tuple[str, str, Path, str, str | None, int, int, bool]]) -> None:
        """Synchronize registered Bot definitions and live task counts into the left sidebar's ``BOTS`` section.

        Each tuple is ``(bot_id, name, workspace, role, session_id, running_tasks, pending_tasks, pinned)``.
        """
        from ..agent.workbench import BotEntry, SessionStatus, native_session_key

        if getattr(self, "app", None) is None:
            return
        if self._workbench is None and not bots:
            return
        workbench = self._ensure_workbench()
        incoming_ids: set[str] = set()
        for bot_id, name, workspace, role, session_id, running_tasks, pending_tasks, pinned in bots:
            incoming_ids.add(bot_id)
            session_key: str | None = None
            if session_id:
                cand_key = native_session_key(session_id)
                cand = workbench.sessions.get(cand_key)
                if cand is not None and workbench._is_owned_by_bot(cand, bot_id, workspace):
                    session_key = cand_key
            if session_key is None:
                existing = workbench.bots.get(bot_id)
                if (
                    existing is not None
                    and existing.session_key is not None
                    and (prev := workbench.sessions.get(existing.session_key)) is not None
                    and workbench._is_owned_by_bot(prev, bot_id, workspace)
                ):
                    session_key = existing.session_key
            status: SessionStatus = "working" if running_tasks > 0 else "idle"
            if pinned:
                workbench.pinned_bot_ids.add(bot_id)
            else:
                workbench.pinned_bot_ids.discard(bot_id)
            workbench.upsert_bot(
                BotEntry(
                    bot_id=bot_id,
                    name=name,
                    workspace=workspace,
                    role=role,
                    session_key=session_key,
                    status=status,
                    running_tasks=running_tasks,
                    pending_tasks=pending_tasks,
                    pinned=pinned,
                )
            )
        for stale_id in list(workbench.bots):
            if stale_id not in incoming_ids:
                workbench.remove_bot(stale_id)
        self._invalidate_workbench()

    async def _ensure_secondary_bot_mode(self, session: TuiSessionState, bot_id: str) -> None:
        """Re-apply ``mode="bot"`` and ``bot_id`` on a secondary session, its driver, and its worker after load."""
        from zettcode.session_mode import MODE_BOT

        from ..agent.session_driver import NativeServerDriver

        session.mode = MODE_BOT
        session.bot_id = bot_id
        if isinstance(session.driver, NativeServerDriver):
            session.driver.mode = MODE_BOT
            session.driver.bot_id = bot_id
        if session.session_id and self._worker_pool is not None:
            worker = self._worker_pool.get(session.workspace)
            if worker is not None and worker.usable:
                with contextlib.suppress(Exception):
                    await worker.set_session_mode(session.session_id, MODE_BOT, bot_id=bot_id)

    async def open_bot_session(
        self,
        bot_id: str,
        *,
        workspace: Path | None = None,
        name: str | None = None,
        session_id: str | None = None,
    ) -> str:
        """Open or create the persistent ``mode="bot"`` conversation for ``bot_id`` in its workspace."""
        from zettcode.sdk.errors import ConfigurationError, SessionBusyError, SessionNotFoundError
        from zettcode.session_mode import MODE_BOT, MODE_GENERAL

        from ..agent.workbench import TuiSessionState, native_session_key

        workbench = self._ensure_workbench()
        primary_ws = self.client.workspace.expanduser().resolve()
        target_ws = workspace.expanduser().resolve() if workspace is not None else primary_ws

        linked = workbench.session_for_bot(bot_id)
        if linked is not None:
            linked_ws = linked.workspace.expanduser().resolve()
            if linked_ws == target_ws:
                linked.mode = MODE_BOT
                linked.bot_id = bot_id
                if linked.is_primary_local:
                    if self.client.session.mode != MODE_BOT or self.client.session.bot_id != bot_id:
                        self.client.session.set_mode(MODE_BOT, bot_id=bot_id)
                elif linked.session_id and self._worker_pool is not None:
                    worker = self._worker_pool.get(target_ws)
                    if worker is not None and worker.usable:
                        with contextlib.suppress(Exception):
                            await worker.set_session_mode(linked.session_id, MODE_BOT, bot_id=bot_id)
                if linked.status == "error" and not linked.load_not_found:
                    linked.status = "unloaded"
                    if linked.load_task is not None and linked.load_task.done():
                        linked.load_task = None
                await self._workbench_activate(linked.key)
                if not linked.is_primary_local and linked.status == "error" and linked.load_not_found:
                    # Linked session no longer exists on disk: discard stale entry and fall through to create fresh.
                    workbench.remove_session(linked.key, hide_only=False)
                    if bot_id in workbench.bots:
                        workbench.bots[bot_id].session_key = None
                    if session_id == linked.session_id:
                        session_id = None
                else:
                    if not linked.is_primary_local and linked.key in workbench.sessions and linked.status != "error":
                        # Re-assert Bot mode after `_load_unloaded_session` so stale disk metadata cannot revert it.
                        await self._ensure_secondary_bot_mode(linked, bot_id)
                    elif not linked.is_primary_local and linked.status == "error" and not linked.load_not_found:
                        self._sync_right_panel(reset_override=True)
                        self._invalidate_workbench()
                        raise ConfigurationError(
                            f"Could not load Bot session {linked.session_id or linked.key}; please retry"
                        )
                    self._sync_right_panel(reset_override=True)
                    self._invalidate_workbench()
                    return linked.session_id or linked.key
            # Bot workspace changed via `/bot edit --workspace`: detach old-workspace session & reset its stale Bot link.
            linked.mode = MODE_GENERAL
            linked.bot_id = None
            driver = cast(Any, linked.driver)
            if driver is not None and hasattr(driver, "mode"):
                # A secondary driver that has not opened yet would otherwise re-assert the old Bot on its first prompt.
                driver.mode = MODE_GENERAL
                driver.bot_id = None
                driver._synced_settings = None
            if linked.is_primary_local:
                with contextlib.suppress(Exception):
                    self.client.session.set_mode(MODE_GENERAL, bot_id=None)
            elif linked.session_id and self._worker_pool is not None:
                old_worker = self._worker_pool.get(linked_ws)
                if old_worker is not None and old_worker.usable:
                    with contextlib.suppress(Exception):
                        await old_worker.set_session_mode(linked.session_id, MODE_GENERAL, bot_id=None)
            if bot_id in workbench.bots:
                workbench.bots[bot_id].session_key = None

        if target_ws != primary_ws:
            entry = workbench.ensure_workspace(target_ws, added_at=time())
            entry.collapsed = False
            if session_id:
                cand_key = native_session_key(session_id)
                existing = workbench.sessions.get(cand_key)
                if existing is None or existing.workspace.expanduser().resolve() != target_ws:
                    # Register as unloaded so `_workbench_activate` actually loads persisted conversation history.
                    existing = TuiSessionState(
                        key=cand_key,
                        workspace=target_ws,
                        session_id=session_id,
                        runtime_kind="native",
                        mode=MODE_BOT,
                        bot_id=bot_id,
                        model=entry.default_model or (self.model.name if self.model is not None else None),
                        title=name or bot_id,
                        transcript=self._new_secondary_transcript(),
                        status="unloaded",
                        last_activity_at=time(),
                    )
                    workbench.add_session(existing)
                existing.mode = MODE_BOT
                existing.bot_id = bot_id
                if bot_id in workbench.bots:
                    workbench.bots[bot_id].session_key = existing.key
                # Ensure the worker/server session also records mode="bot" so `_sync_secondary_lock` keeps it.
                if (
                    self._worker_pool is not None
                    and (worker := self._worker_pool.get(target_ws)) is not None
                    and worker.usable
                ):
                    with contextlib.suppress(Exception):
                        await worker.set_session_mode(session_id, MODE_BOT, bot_id=bot_id)
                if existing.status == "error" and not existing.load_not_found:
                    # Reset transient load error back to unloaded so re-opening retries loading from disk.
                    existing.status = "unloaded"
                    if existing.load_task is not None and existing.load_task.done():
                        existing.load_task = None
                await self._workbench_activate(existing.key)
                if existing.key in workbench.sessions and existing.status != "error":
                    await self._ensure_secondary_bot_mode(existing, bot_id)
                    self._sync_right_panel(reset_override=True)
                    self._invalidate_workbench()
                    return existing.session_id or existing.key
                if existing.key in workbench.sessions and existing.status == "error" and not existing.load_not_found:
                    # Preserve transient I/O or worker errors as retryable instead of discarding disk history.
                    self._sync_right_panel(reset_override=True)
                    self._invalidate_workbench()
                    raise ConfigurationError(f"Could not load Bot session {session_id}; please retry")
                # Stale/missing session on disk: discard and fall through to creating a fresh Bot session.
                workbench.remove_session(existing.key, hide_only=False)
                if bot_id in workbench.bots:
                    workbench.bots[bot_id].session_key = None

            self._workbench_draft_seq += 1
            key = f"draft:bot:{bot_id}:{self._workbench_draft_seq}"
            transcript = self._new_secondary_transcript()
            transcript.welcome(WELCOME)
            model = entry.default_model or (self.model.name if self.model is not None else None)
            session = TuiSessionState(
                key=key,
                workspace=target_ws,
                session_id=None,
                runtime_kind="native",
                mode=MODE_BOT,
                bot_id=bot_id,
                model=model,
                title=name or bot_id,
                transcript=transcript,
                status="idle",
                last_activity_at=time(),
            )
            workbench.add_session(session)
            if bot_id in workbench.bots:
                workbench.bots[bot_id].session_key = session.key
            self._warm_workspace_worker(target_ws)
            self._save_workbench()
            self._switch_active_view(session)
            self._focus_composer()
            self._sync_right_panel(reset_override=True)
            self._invalidate_workbench()
            return session.session_id or session.key

        # Bot targets the primary workspace: refuse switching the primary client while a turn or side question runs.
        if self._primary_is_busy():
            raise SessionBusyError("Cannot switch to a Bot session while a turn is in progress")

        stop_side = getattr(self, "_stop_primary_side_answer", None)
        if callable(stop_side):
            await stop_side()

        # Leave any active external foreground session so the primary Bot session is never bound to it.
        if self._foreground_choice is not None:
            leave_fg = getattr(self, "_leave_foreground", None)
            if callable(leave_fg):
                leave_fg()
            else:
                self._foreground_choice = None
                self._foreground_session = None

        if session_id:
            resumed = False
            try:
                await self.resume_session(session_id, allow_foreground=True)
                resumed = True
            except (SessionNotFoundError, FileNotFoundError, LookupError):
                resumed = False
            if resumed:
                if self.client.session.id == session_id:
                    # The resumed session is the primary one — shown, or hidden behind a secondary that stays on
                    # screen: it is the primary that becomes the Bot's, never the unrelated secondary.
                    self.client.session.set_mode(MODE_BOT, bot_id=bot_id)
                    self._sync_primary_workbench()
                    if bot_id in workbench.bots and self._primary_session_key is not None:
                        workbench.bots[bot_id].session_key = self._primary_session_key
                    self._sync_right_panel(reset_override=True)
                    self._invalidate_workbench()
                    return self.client.session.id
                active = workbench.active_session()
                if active is not None and active.session_id == session_id:
                    await self._ensure_secondary_bot_mode(active, bot_id)
                    if bot_id in workbench.bots:
                        workbench.bots[bot_id].session_key = active.key
                    self._sync_right_panel(reset_override=True)
                    self._invalidate_workbench()
                    return active.session_id or active.key

        self.client.sessions.new(mode=MODE_BOT, bot_id=bot_id)
        if name:
            with contextlib.suppress(Exception):
                await self.client.session.rename(name)
        await self._reset_primary_to_new_session(switch_to_primary=True, start_new_session=False)
        if name:
            self._session_title = name
        if (
            self._primary_session_key is not None
            and (primary_state := workbench.sessions.get(self._primary_session_key)) is not None
        ):
            primary_state.title = name or primary_state.title
            if bot_id in workbench.bots:
                workbench.bots[bot_id].session_key = self._primary_session_key
        self._save_workbench()
        self._sync_right_panel(reset_override=True)
        self._invalidate_workbench()
        return self.client.session.id

    def _right_panel_focused(self) -> bool:
        """Return whether keyboard focus currently sits inside the right sidebar."""
        container = self._right_panel_container
        if container is None or not self._right_panel_visible:
            return False
        return container.contains_widget(self.app.focused_widget())

    def _focus_right_panel(self) -> None:
        """Focus the right sidebar panel (opening it if available) or return focus to composer."""
        if self._right_panel_focused():
            self._focus_composer()
            return
        if not self._right_panel_visible:
            self._toggle_right_panel()
            return
        if not self._right_panel_shown_now() or self._right_panel_container is None:
            self.flash(f"Terminal too narrow for right panel (< {MIN_SIDEBAR_TERMINAL_WIDTH} cols)", level="info")
            return
        self.app.focus(self._right_panel_container.focus_target())
        self.app.invalidate()

    def _workbench_toggle_section(self, section: Literal["bots", "workspaces"]) -> None:
        workbench = self._ensure_workbench()
        if section == "bots":
            workbench.bots_section_collapsed = not workbench.bots_section_collapsed
        else:
            workbench.workspaces_section_collapsed = not workbench.workspaces_section_collapsed
        self._save_workbench()
        self._invalidate_workbench()

    def _workbench_toggle_pin_bot(self, bot_id: str) -> None:
        workbench = self._ensure_workbench()
        if (bot := workbench.bots.get(bot_id)) is not None:
            bot.pinned = not bot.pinned
            if bot.pinned:
                workbench.pinned_bot_ids.add(bot_id)
            else:
                workbench.pinned_bot_ids.discard(bot_id)
            if self._on_toggle_pin_bot_callback is not None:
                with contextlib.suppress(Exception):
                    self._on_toggle_pin_bot_callback(bot_id, bot.pinned)
            self._save_workbench()
            self._invalidate_workbench()

    def _workbench_activate_bot(self, bot_id: str) -> None:
        workbench = self._ensure_workbench()
        linked = workbench.session_for_bot(bot_id)
        if linked is not None and not (linked.status == "error" and linked.load_not_found):
            self._request_activate(linked.key)
            return
        # A linked session whose file is gone goes through `open_bot_session`, which discards the stale entry and
        # starts a fresh conversation instead of showing the same "not found" transcript again.
        if self._on_activate_bot_callback is not None:
            self._on_activate_bot_callback(bot_id)
            return
        if (bot := workbench.bots.get(bot_id)) is not None:
            self.flash(f"Bot {bot.name} has no active conversation yet", level="info")

    def _save_workbench(self) -> None:
        self._discard_resize_save()
        if self._workbench is None:
            return
        from ..agent.workbench import DEFAULT_WORKSPACES_FILE, save_workbench_prefs

        try:
            save_workbench_prefs(self._workbench, self._workspaces_file or DEFAULT_WORKSPACES_FILE)
        except OSError as error:
            logger.debug("workbench.save_failed: %s", error)

    def _start_workbench_discovery(self) -> None:
        workbench = self._workbench
        if workbench is None or workbench.discovered:
            return
        if self._workbench_discovery_task is not None and not self._workbench_discovery_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _scan() -> None:
            from ..agent.workbench import discover_disk_sessions

            try:
                items = await asyncio.to_thread(discover_disk_sessions, store=self._workbench_store())
                self._merge_discovered_sessions(items)
            except asyncio.CancelledError:
                # A cancelled scan must not leave pending state behind if this workbench is reused.
                workbench.finish_discovery()
                self._invalidate_workbench()
                raise
            except Exception:  # noqa: BLE001 - a failed scan or merge must not leave discovery pending forever
                logger.exception("workbench.discovery_failed")
                workbench.finish_discovery()
                self._invalidate_workbench()

        def _settle(_task: asyncio.Task[None]) -> None:
            if workbench.discovery_pending:
                # Cancelled or failed before the coroutine reached its handlers: still settle discovery.
                workbench.finish_discovery()
                self._invalidate_workbench()

        workbench.discovery_pending = True
        task = loop.create_task(_scan())
        task.add_done_callback(_settle)
        self._workbench_discovery_task = task

    @staticmethod
    def _seed_from_discovered(existing: TuiSessionState, item: DiscoveredSession) -> None:
        """Enrich an existing row from discovery only when it names the same saved session."""
        if (
            existing.workspace != item.workspace
            or existing.runtime_kind != item.runtime_kind
            or existing.session_id != item.session_id
        ):
            return
        if existing.conversation_bytes is None and item.conversation_bytes is not None:
            existing.conversation_bytes = item.conversation_bytes
        if existing.mode == MODE_GENERAL and item.mode != MODE_GENERAL:
            existing.mode = item.mode
        if existing.bot_id is None and item.bot_id is not None:
            existing.bot_id = item.bot_id
        if existing.activity_estimated:
            existing.last_activity_at = item.updated_at
            existing.activity_estimated = False

    def _merge_discovered_sessions(self, items: list[DiscoveredSession]) -> None:
        workbench = self._workbench
        if workbench is None:
            return
        from ..agent.workbench import TuiSessionState

        for item in items:
            if item.key in self._deleted_session_keys:
                continue
            if item.has_more_on_disk:
                workbench.ensure_workspace(item.workspace).has_more_on_disk = True
            existing = workbench.sessions.get(item.key)
            if existing is not None:
                self._seed_from_discovered(existing, item)
                continue
            if item.key in workbench.hidden_keys:
                continue
            workbench.add_session(
                TuiSessionState(
                    key=item.key,
                    workspace=item.workspace,
                    runtime_kind=item.runtime_kind,
                    session_id=item.session_id,
                    harness_id=item.harness_id,
                    model=item.model,
                    effort=item.effort,
                    mode=item.mode,
                    bot_id=item.bot_id,
                    title=item.title,
                    status="unloaded",
                    last_activity_at=item.updated_at,
                    has_messages=item.has_messages,
                    conversation_bytes=item.conversation_bytes,
                )
            )
        workbench.finish_discovery()
        self._invalidate_workbench()

    def _invalidate_workbench(self) -> None:
        if self._workbench is not None:
            # Anything the shell changes by hand (a title, a status, a pin) is a row change too; the
            # state's own hooks observe most writes, and this covers whatever they cannot see.
            self._workbench.touch()
        if self._sidebar is not None:
            self._sidebar.invalidate()
        self.app.invalidate()

    def _refresh_conversation_bytes(self, session: TuiSessionState) -> None:
        """Schedule one best-effort conversation-file size sample after a turn settles.

        The stat runs off the event loop and is applied only when the same session and settlement
        are still current, so a late sample can never overwrite a newer turn or another session.
        A failed or missing stat leaves the last known size intact.
        """
        session_id = session.session_id
        if session_id is None:
            return
        workspace = session.workspace
        key = session.key
        runtime_kind = session.runtime_kind
        expected_activity = session.last_activity_at
        store = self._workbench_store()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _sample() -> None:
            from ..agent.workbench import external_session_bytes, native_session_bytes

            try:
                if runtime_kind == "external":
                    size = await asyncio.to_thread(external_session_bytes, workspace, session_id)
                else:
                    size = await asyncio.to_thread(native_session_bytes, workspace, session_id, store=store)
            except Exception:  # noqa: BLE001 - a size sample must never surface into the UI
                logger.debug("workbench.size_sample_failed", extra={"session": session_id})
                return
            if size is None:
                return
            workbench = self._workbench
            if workbench is None:
                return
            current = workbench.sessions.get(key)
            if (
                current is None
                or current.session_id != session_id
                or current.runtime_kind != runtime_kind
                or current.last_activity_at != expected_activity
            ):
                return
            if current.conversation_bytes == size:
                return
            current.conversation_bytes = size
            self._invalidate_workbench()

        loop.create_task(_sample())

    def _focus_composer(self) -> None:
        self.app.focus(self.composer)
        self.app.invalidate()

    def _warm_workspace_worker(self, workspace: Path) -> None:
        """Pre-warm the workspace's stdio worker behind the UI without affecting cold boot or bare tests."""
        if not self._background_started and self._worker_pool is None:
            return
        self._ensure_worker_pool().warm(workspace)

    def _focus_sidebar(self) -> None:
        """Open the sidebar if closed and move keyboard focus into it (``Shift+Tab``)."""
        if not self._sidebar_visible:
            self._toggle_sidebar()
            return
        sidebar = self._ensure_sidebar()
        if not self._sidebar_shown_now():
            self.flash(f"Terminal too narrow for sidebar (< {MIN_SIDEBAR_TERMINAL_WIDTH} cols)", level="info")
            return
        self.app.focus(sidebar)
        self.app.invalidate()

    def _toggle_sidebar_focus(self) -> None:
        """Toggle focus cleanly between the sidebars and the composer (``Shift+Tab``)."""
        if self._right_panel_focused():
            self._focus_composer()
            return
        if self._sidebar_visible and self._sidebar is not None and self.app.focused_widget() is self._sidebar:
            self._focus_composer()
            return
        self._focus_sidebar()

    def _toggle_sidebar(self) -> None:
        """Toggle the left workspace/session sidebar (``Ctrl+\\`` or ``Ctrl+X s``)."""
        if not self._sidebar_visible:
            sidebar = self._ensure_sidebar()
            if self.app.width < MIN_SIDEBAR_TERMINAL_WIDTH:
                self.flash(f"Terminal too narrow for sidebar (< {MIN_SIDEBAR_TERMINAL_WIDTH} cols)", level="info")
                return
            self._sidebar_visible = True
            self.app.set_hover_tracking(True)
            active = self._ensure_workbench().active_session()
            self._warm_workspace_worker(active.workspace if active is not None else self.client.workspace)
            self.app.request_layout()
            self.app.focus(sidebar)
            self.app.invalidate()
            return
        self._sidebar_visible = False
        self._clear_sidebar_pointer_ui()
        self.app.request_layout()
        # Focus goes back to the composer only when the right panel does not hold it: a reader typing there keeps typing.
        if not self._right_panel_focused():
            self.app.focus(self.composer)
        self.app.invalidate()

    def _workbench_toggle_collapse(self, workspace: Path) -> None:
        workbench = self._ensure_workbench()
        if (entry := workbench.workspaces.get(workspace)) is not None:
            entry.collapsed = not entry.collapsed
            self._save_workbench()
            self._invalidate_workbench()

    def _workbench_collapse_all(self) -> None:
        workbench = self._ensure_workbench()
        any_expanded = any(not entry.collapsed for entry in workbench.workspaces.values())
        target_collapsed = True if any_expanded else False
        changed = False
        for entry in workbench.workspaces.values():
            if entry.collapsed != target_collapsed:
                entry.collapsed = target_collapsed
                changed = True
        if changed:
            self._save_workbench()
        self._invalidate_workbench()

    def _workbench_toggle_show_all(self, workspace: Path) -> None:
        workbench = self._ensure_workbench()
        workbench.expand_workspace_history(workspace)
        entry = workbench.workspaces.get(workspace)
        _, hidden = workbench.visible_sessions(workspace)
        if entry is not None and entry.has_more_on_disk and hidden == 0:
            self._load_more_workspace_sessions(workspace)
        self._invalidate_workbench()

    def _load_more_workspace_sessions(self, workspace: Path) -> None:
        workbench = self._ensure_workbench()
        from ..agent.workbench import HISTORY_PAGE_STEP, MAX_DISCOVERED_SESSIONS_PER_WORKSPACE, normalize_workspace

        norm_ws = normalize_workspace(workspace)
        prev_limit = self._workbench_loaded_limits.get(
            norm_ws, max(MAX_DISCOVERED_SESSIONS_PER_WORKSPACE, len(workbench.sessions_in(norm_ws)))
        )
        target_limit = prev_limit + HISTORY_PAGE_STEP * 2
        self._workbench_loaded_limits[norm_ws] = target_limit

        async def _load() -> None:
            from ..agent.workbench import TuiSessionState, discover_workspace_sessions

            items, more = await asyncio.to_thread(
                discover_workspace_sessions, workspace, store=self._workbench_store(), limit=target_limit
            )
            entry = workbench.workspaces.get(workspace)
            if entry is not None:
                entry.has_more_on_disk = more
            for item in items:
                if item.key in self._deleted_session_keys:
                    # A scan that was already running must not bring back a session deleted in the meantime.
                    continue
                existing = workbench.sessions.get(item.key)
                if existing is not None:
                    self._seed_from_discovered(existing, item)
                    continue
                if item.key in workbench.hidden_keys:
                    continue
                workbench.add_session(
                    TuiSessionState(
                        key=item.key,
                        workspace=item.workspace,
                        runtime_kind=item.runtime_kind,
                        session_id=item.session_id,
                        harness_id=item.harness_id,
                        model=item.model,
                        effort=item.effort,
                        mode=item.mode,
                        bot_id=item.bot_id,
                        title=item.title,
                        status="unloaded",
                        last_activity_at=item.updated_at,
                        has_messages=item.has_messages,
                        conversation_bytes=item.conversation_bytes,
                    )
                )
            self._invalidate_workbench()

        try:
            asyncio.get_running_loop().create_task(_load())
        except RuntimeError:
            pass

    def _workbench_collapse_history(self, workspace: Path) -> None:
        workbench = self._ensure_workbench()
        workbench.collapse_workspace_history(workspace)
        self._save_workbench()
        self._invalidate_workbench()

    def _workbench_toggle_pin_workspace(self, workspace: Path) -> None:
        workbench = self._ensure_workbench()
        if (entry := workbench.workspaces.get(workspace)) is not None:
            entry.pinned = not entry.pinned
            icon = "★" if entry.pinned else "☆"
            state = "Pinned" if entry.pinned else "Unpinned"
            self.flash(f"{icon} {state} workspace {entry.label}", level="success" if entry.pinned else "info")
            self._save_workbench()
            self._invalidate_workbench()

    def _workbench_toggle_pin_session(self, session_key: str) -> None:
        workbench = self._ensure_workbench()
        if (session := workbench.sessions.get(session_key)) is not None:
            session.pinned = not session.pinned
            if session.pinned:
                workbench.pinned_session_keys.add(session_key)
            else:
                workbench.pinned_session_keys.discard(session_key)
            icon = "★" if session.pinned else "☆"
            state = "Pinned" if session.pinned else "Unpinned"
            self.flash(f"{icon} {state} {session.title}", level="success" if session.pinned else "info")
            self._save_workbench()
            self._invalidate_workbench()

    def _workbench_prompt_add_workspace(self) -> None:
        def _add(raw: str) -> str | None:
            candidate = raw.strip()
            if not candidate:
                return "Enter a workspace directory path."
            path = Path(candidate).expanduser()
            if not path.is_dir():
                return f"Not a directory: {candidate}"
            self.close_page()
            workbench = self._ensure_workbench()
            entry = workbench.ensure_workspace(path, added_at=time())
            self._warm_workspace_worker(path)
            self._save_workbench()
            self.flash(f"Added workspace {entry.label}", level="success")
            self._invalidate_workbench()
            return None

        page = InputPage(
            "Add workspace directory",
            placeholder="/path/to/project",
            on_submit=_add,
            on_cancel=self.close_page,
        )
        self.app.push_screen(Screen(bottom_panel(page, rows=8), name=PAGE_SCREEN, modal=True))

    def _workbench_new_session(self, workspace: Path | None = None) -> None:
        """Open a fresh draft session in ``workspace`` (inheriting default harness/model)."""
        workbench = self._ensure_workbench()
        active = workbench.active_session()
        target_ws = workspace or (active.workspace if active is not None else self.client.workspace)
        norm_ws = target_ws.expanduser().resolve()
        foreground_bound = (
            getattr(self, "_foreground_choice", None) is not None
            or getattr(self, "_foreground_session", None) is not None
        )
        if foreground_bound:
            # A foreground conversation is bound to its one vendor conversation. Creating a new
            # session leaves it (its journal stays resumable) and opens an unbound primary draft.
            # A hidden primary can still be running its foreground turn while another view is shown.
            if self.client.busy or self._busy or self._primary_is_busy() or self._primary_running:
                self.flash("Wait for the current turn to finish before starting a new session", level="info")
                return
            was_primary_visible = self._visible_is_primary()
            self._reset_foreground_draft()
            self.client.sessions.new()
            self._primary_transcript.clear()
            self._primary_transcript.welcome(WELCOME)
            if was_primary_visible:
                self._session_title = self.client.session.title
                self._usage = self.client.usage
                if hasattr(self.composer, "clear"):
                    self.composer.clear()
                self.view.scroll_end()
                self.view.clear_selection()
            self._sync_primary_workbench(title=self.client.session.title or UNTITLED_SESSION, usage=self.client.usage)
            self._refresh_tasks()
            active = workbench.active_session()
            if active is not None:
                target_ws = workspace or active.workspace
                norm_ws = target_ws.expanduser().resolve()
        entry = workbench.ensure_workspace(norm_ws, added_at=time())
        entry.collapsed = False

        from ..agent.workbench import TuiSessionState

        self._workbench_draft_seq += 1
        key = f"draft:{self._workbench_draft_seq}"
        harness = entry.default_harness
        runtime_kind = "external" if harness else "native"
        model = entry.default_model or (self.model.name if (not harness and self.model is not None) else None)
        transcript = self._new_secondary_transcript()
        transcript.welcome(WELCOME)
        session = TuiSessionState(
            key=key,
            workspace=norm_ws,
            runtime_kind=runtime_kind,  # type: ignore[arg-type]
            harness_id=harness,
            model=model,
            title="New session",
            transcript=transcript,
            status="idle",
            last_activity_at=time(),
        )
        workbench.add_session(session)
        if runtime_kind == "native":
            self._warm_workspace_worker(norm_ws)
        self._save_workbench()
        self._switch_active_view(session)
        self._focus_composer()

    def _save_current_view_state(self) -> None:
        workbench = self._workbench
        if workbench is None:
            return
        current = workbench.active_session()
        if current is None:
            return
        current.draft = self.composer.text
        current.draft_images = dict(self.composer.images)
        current.draft_pastes = dict(self.composer.pastes)
        current.follow_ups = self._follow_ups
        current.follow_up_selected = self._follow_up_selected
        current.follow_ups_held = self._follow_ups_held
        current.editing_slot = self._editing_slot
        current.steering = self._steering
        current.steering_meta = self._steering_meta
        current.steering_sent = self._steering_sent
        current.side_answer = self.side_answer_panel.answer
        current.scroll_top = self.view.top
        current.follow_tail = self.view.follow_tail
        current.title = self._session_title or current.title
        if current.is_primary_local:
            current.usage = self._usage

    def _switch_active_view(self, target: TuiSessionState) -> None:
        self._workbench_activate_seq += 1
        workbench = self._ensure_workbench()
        self._save_current_view_state()
        workbench.activate_session(target.key)
        self._transcript = target.transcript
        self.view.set_transcript(target.transcript)
        self.view.follow_tail = target.follow_tail
        if not target.follow_tail:
            self.view.scroll_to(target.scroll_top)
        else:
            self.view.scroll_end()
        self.composer.restore_draft(target.draft, images=target.draft_images, pastes=target.draft_pastes)
        self.composer.locked = self.client.session.locked if target.is_primary_local else target.locked
        self._session_title = target.title
        self._usage = target.usage
        self.panel.set_tasks(target.tasks)
        self._busy = self._primary_running if target.is_primary_local else target.is_working
        self._follow_ups = target.follow_ups
        self._follow_up_selected = target.follow_up_selected
        self._follow_ups_held = target.follow_ups_held
        self._editing_slot = target.editing_slot
        self._steering = target.steering
        self._steering_meta = target.steering_meta
        self._steering_sent = target.steering_sent
        self.follow_ups.set_messages(
            [item.text for item in self._follow_ups],
            self._follow_up_selected,
            held=not self._busy,
        )
        self.steering.set_messages(self._steering)
        self.side_answer_panel.set_answer(target.side_answer)
        self._activity = Activity.RUNNING if self._busy else Activity.READY
        self.app.scheduler.animate("activity", active=self._busy)
        self.composer._hits = None
        self._refresh_completions()
        self._sync_right_panel()
        self.app.request_layout()
        self._invalidate_workbench()

        if target.pending_approval is not None:
            if target.pending_approval.native_event is not None:
                event = target.pending_approval.native_event
                target.pending_approval = None
                target.status = "working" if self._primary_running else "idle"
                self._approval_requested(event)
            else:
                self._present_pending_approval(target.pending_approval)
        elif target.pending_question is not None:
            if target.pending_question.native_event is not None:
                q_event = target.pending_question.native_event
                target.pending_question = None
                target.status = "working" if self._primary_running else "idle"
                self._ask_requested(q_event)
            else:
                self._present_pending_question(target.pending_question)
        elif target.is_primary_local and not self._primary_running:
            self._start_next_command()

    def _park_primary_approval(self, event: ApprovalRequested) -> None:
        workbench = self._ensure_workbench()
        if self._primary_session_key is None:
            return
        session = workbench.sessions.get(self._primary_session_key)
        if session is None:
            return
        from ..agent.session_driver import PendingApproval

        session.pending_approval = PendingApproval(
            session_key=session.key,
            call_id=event.call_id,
            command=event.command,
            work_dir=event.work_dir,
            remember_supported=event.remember_supported,
            kind="native",
            native_event=event,
        )
        session.status = "waiting_approval"
        session.attention_since = time()
        self.flash(f"Approval needed in {session.title} (Ctrl+X ! to jump)", level="info")
        self._invalidate_workbench()

    def _park_primary_question(self, event: QuestionAsked) -> None:
        workbench = self._ensure_workbench()
        if self._primary_session_key is None:
            return
        session = workbench.sessions.get(self._primary_session_key)
        if session is None:
            return
        from ..agent.session_driver import PendingQuestion

        session.pending_question = PendingQuestion(
            session_key=session.key,
            call_id=event.call_id,
            question=event.question,
            options=event.options,
            allow_multiple=event.allow_multiple,
            kind="native",
            native_event=event,
        )
        session.status = "waiting_question"
        session.attention_since = time()
        self.flash(f"Question waiting in {session.title} (Ctrl+X ! to jump)", level="info")
        self._invalidate_workbench()

    async def _park_primary_external_approval(
        self,
        harness: str,
        request: Any,
        capability: Any,
        *,
        is_current: Callable[[], bool],
    ) -> Any:
        from zettcode.harness import ApprovalCapability, ApprovalDecision

        from ..agent.session_driver import PendingApproval

        workbench = self._ensure_workbench()
        if self._primary_session_key is None or not is_current():
            return ApprovalDecision.DENY
        session = workbench.sessions.get(self._primary_session_key)
        if session is None:
            return ApprovalDecision.DENY
        future: asyncio.Future[ApprovalDecision] = asyncio.get_running_loop().create_future()
        pending = PendingApproval(
            session_key=session.key,
            call_id=request.request_id,
            command=request.details,
            work_dir=request.work_dir,
            remember_supported=capability is ApprovalCapability.FULL,
            kind="external",
            harness_id=harness,
            external_request=request,
            external_capability=capability,
            external_future=future,
        )
        session.pending_approval = pending
        session.status = "waiting_approval"
        session.attention_since = time()
        self.flash(f"Approval needed in {session.title} (Ctrl+X ! to jump)", level="info")
        self._invalidate_workbench()
        try:
            decision = await future
            return decision if is_current() else ApprovalDecision.DENY
        finally:
            targets = [session]
            if self._workbench is not None and self._primary_session_key is not None:
                live_primary = self._workbench.sessions.get(self._primary_session_key)
                if live_primary is not None and live_primary is not session:
                    targets.append(live_primary)
            cleared = False
            for item in targets:
                if item.pending_approval is pending:
                    item.pending_approval = None
                    item.attention_since = None
                    if self._primary_running:
                        item.status = "working"
                    cleared = True
            if cleared:
                self._invalidate_workbench()

    async def _park_primary_external_question(
        self,
        harness: str,
        request: Any,
        *,
        is_current: Callable[[], bool],
    ) -> Any:
        from ..agent.session_driver import PendingQuestion

        workbench = self._ensure_workbench()
        if self._primary_session_key is None or not is_current():
            return None
        session = workbench.sessions.get(self._primary_session_key)
        if session is None or not request.questions:
            return None
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        first_q = request.questions[0]
        pending = PendingQuestion(
            session_key=session.key,
            call_id=request.request_id,
            question=f"{first_q.title}\n{first_q.text}".strip(),
            options=tuple(opt.label for opt in first_q.options),
            allow_multiple=first_q.multi_select,
            kind="external",
            harness_id=harness,
            external_request=request,
            external_future=future,
        )
        session.pending_question = pending
        session.status = "waiting_question"
        session.attention_since = time()
        self.flash(f"Question waiting in {session.title} (Ctrl+X ! to jump)", level="info")
        self._invalidate_workbench()
        try:
            answers = await future
            return answers if is_current() else None
        finally:
            targets = [session]
            if self._workbench is not None and self._primary_session_key is not None:
                live_primary = self._workbench.sessions.get(self._primary_session_key)
                if live_primary is not None and live_primary is not session:
                    targets.append(live_primary)
            cleared = False
            for item in targets:
                if item.pending_question is pending:
                    item.pending_question = None
                    item.attention_since = None
                    if self._primary_running:
                        item.status = "working"
                    cleared = True
            if cleared:
                self._invalidate_workbench()

    def _request_activate(self, session_key: str) -> None:
        asyncio.ensure_future(self._workbench_activate(session_key))

    async def _workbench_activate(self, session_key: str) -> None:
        workbench = self._ensure_workbench()
        if session_key in self._pending_delete_keys:
            return
        target = workbench.sessions.get(session_key)
        if target is None:
            return
        self._workbench_activate_seq += 1
        seq = self._workbench_activate_seq
        if (
            target.status == "error"
            and not target.load_not_found
            and target.session_id is not None
            and not target.is_primary_local
        ):
            target.status = "unloaded"
            if target.load_task is not None and target.load_task.done():
                target.load_task = None
        if target.status == "unloaded":
            task = target.load_task
            if task is None or task.done():
                task = asyncio.create_task(self._load_unloaded_session(target))
                target.load_task = task
            # Wait without adopting the load's cancellation: a detach or delete cancels the load, and this
            # activation then ends quietly instead of raising CancelledError in whoever started it.
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                task.cancel()
                raise
            if task.cancelled():
                return
        elif not target.is_primary_local and target.runtime_kind == "native":
            try:
                await self._sync_secondary_lock(target)
            except Exception as error:  # noqa: BLE001 - surface worker error cleanly inside session
                self.flash(f"Could not inspect session lock: {describe_error(error)}", level="error")
        if (
            seq != self._workbench_activate_seq
            or session_key in self._pending_delete_keys
            or workbench.sessions.get(session_key) is not target
        ):
            return
        self._switch_active_view(target)
        if self.app.screens.top is self.app.screens.base:
            self._focus_composer()

    async def _sync_secondary_lock(self, session: TuiSessionState) -> None:
        """Check or claim the OS lock for a non-primary native session when viewing/opening it."""
        if session.is_primary_local or session.runtime_kind != "native" or not session.session_id:
            session.locked = False
            return
        if session.is_working or session.is_attention:
            session.locked = False
            return
        was_locked = session.locked
        worker = self._worker_pool.get(session.workspace) if self._worker_pool is not None else None
        if worker is not None and getattr(worker, "usable", True):
            info: dict[str, Any] | None = None
            state_fn = getattr(worker, "session_state", None)
            if callable(state_fn):
                try:
                    probed = await state_fn(session.session_id)
                except Exception:  # noqa: BLE001 - an older worker/server has no state route; use the legacy probe
                    probed = None
                if isinstance(probed, dict) and probed:
                    info = probed
            if info is None:
                current_fn = getattr(worker, "current_session", None)
                if callable(current_fn):
                    current = await current_fn(session.session_id)
                    info = current if isinstance(current, dict) else {}
                else:
                    query = urlencode({"session_id": session.session_id})
                    reply = await worker.request("GET", f"/sessions/current?{query}")
                    info = reply.body if isinstance(reply.body, dict) else {}
            session.locked = bool(info.get("locked", False))
            if info.get("open", True):
                if isinstance(info.get("mode"), str) and info["mode"]:
                    session.mode = info["mode"]
                if "bot_id" in info and (info["bot_id"] is None or isinstance(info["bot_id"], str)):
                    session.bot_id = info["bot_id"]
                raw_usage = info.get("usage")
                returned_id = info.get("id") if "id" in info else info.get("session_id")
                if isinstance(raw_usage, dict) and returned_id in (None, session.session_id):
                    from ..agent.session_driver import _usage_from_dict

                    session.usage = _usage_from_dict(raw_usage)
                    if self._workbench is not None and self._workbench.active_session_key == session.key:
                        self._usage = session.usage
            else:
                from ..agent.workbench import is_native_session_locked

                session.locked = await asyncio.to_thread(
                    is_native_session_locked, session.workspace, session.session_id, store=self._workbench_store()
                )
        else:
            from ..agent.workbench import is_native_session_locked

            session.locked = await asyncio.to_thread(
                is_native_session_locked, session.workspace, session.session_id, store=self._workbench_store()
            )
        if session.locked and not was_locked:
            chord = format_keybind(self._keybinds.get("workbench_chord", "ctrl_x"))
            hint = f"{chord} n" if chord != "(unbound)" else "/new"
            session.transcript.notice(
                "This session is open in another ZettCode process, so it is read-only here. "
                f"Press Enter on the empty prompt to retry, or {hint} for a new session."
            )

    def _retry_secondary_lock(self) -> bool:
        """Attempt to claim the lock for the currently active locked secondary session."""
        workbench = self._workbench
        if workbench is None:
            return False
        session = workbench.active_session()
        if session is None or session.is_primary_local or not session.locked:
            return False

        async def _retry() -> None:
            was_locked = session.locked
            try:
                await self._sync_secondary_lock(session)
                if not session.locked and session.session_id:
                    from ..agent.workbench import load_native_session_snapshot

                    max_entries = getattr(getattr(self.agent.runtime, "config", None), "transcript_max_entries", None)
                    snap = await asyncio.to_thread(
                        load_native_session_snapshot,
                        session.workspace,
                        session.session_id,
                        store=self._workbench_store(),
                        presenters=self._primary_transcript.presenters,
                        max_entries=max_entries if isinstance(max_entries, int) else None,
                    )
                    session.transcript = snap.transcript
                    session.usage = snap.usage
                    if snap.title and session.title == UNTITLED_SESSION:
                        session.title = snap.title
                    if snap.model and session.model is None:
                        session.model = snap.model
                    if snap.effort and session.effort is None:
                        session.effort = snap.effort
                    if snap.conversation_bytes is not None:
                        session.conversation_bytes = snap.conversation_bytes
                    if session.driver is not None and hasattr(session.driver, "transcript"):
                        session.driver.transcript = session.transcript
                    session.transcript.notice("The other process has let go of this session; it is yours now.")
                    if workbench.active_session_key == session.key:
                        self._switch_active_view(session)
                elif was_locked:
                    self.flash("still open in another ZettCode process", level="error")
            except Exception as error:  # noqa: BLE001 - surface retake error cleanly
                self.flash(f"Could not retake session lock: {describe_error(error)}", level="error")
            self._invalidate_workbench()

        asyncio.ensure_future(_retry())
        return True

    async def _load_unloaded_session(self, session: TuiSessionState) -> None:
        if session.session_id is None:
            session.status = "idle"
            return
        if session.key in self._pending_delete_keys or (
            self._workbench is not None and self._workbench.sessions.get(session.key) is not session
        ):
            # Detached or deleted before the load began: leave it unloaded rather than reopening it behind the user.
            return
        try:
            if session.runtime_kind == "external" and session.harness_id is not None:
                from zettcode.sdk.external_session import ForegroundSession

                from ..agent.conversation.external_replay import replay_external
                from ..agent.conversation.transcript import Transcript
                from ..agent.workbench import external_session_bytes
                from .sessions import FOREGROUND_REPLAY_LIMIT

                fg = await asyncio.to_thread(ForegroundSession.read, session.workspace, session.session_id)
                if (
                    size := await asyncio.to_thread(external_session_bytes, session.workspace, session.session_id)
                ) is not None:
                    session.conversation_bytes = size
                page = await asyncio.to_thread(fg.history, limit=FOREGROUND_REPLAY_LIMIT)
                rows = Transcript(
                    renderers=self._primary_transcript.renderers,
                    presenters=self._primary_transcript.presenters,
                    max_entries=len(page.events) + 1,
                    workspace=session.workspace,
                )
                if page.older is not None:
                    rows.notice("Scroll up at the top to load older events.")
                anchors: dict[Any, Any] = {}
                replay_external(
                    rows,
                    page.events,
                    harness=fg.harness,
                    has_older=page.older is not None,
                    anchors=anchors,
                    on_plan=lambda items: self._on_driver_tasks(session.key, items),
                )
                session.transcript.clear()
                session.transcript.replace_history(rows.entries)
                session.external_events = tuple(page.events)
                session.external_older = page.older
                session.external_anchors = anchors
                saved_usage, saved_model, saved_effort = await asyncio.to_thread(fg.saved_status)
                session.external_usage = saved_usage
                if saved_model:
                    session.model = saved_model
                if saved_effort:
                    session.effort = saved_effort
                session.workspace_write = fg.workspace_write
                session.collaboration_mode = fg.collaboration_mode
                session.driver = self._build_external_driver(session, fg)
            else:
                from ..agent.workbench import load_native_session_snapshot

                max_entries = getattr(getattr(self.agent.runtime, "config", None), "transcript_max_entries", None)
                snap = await asyncio.to_thread(
                    load_native_session_snapshot,
                    session.workspace,
                    session.session_id or "",
                    store=self._workbench_store(),
                    presenters=self._primary_transcript.presenters,
                    max_entries=max_entries if isinstance(max_entries, int) else None,
                )
                session.transcript = snap.transcript
                session.usage = snap.usage
                if snap.title and session.title == UNTITLED_SESSION:
                    session.title = snap.title
                if snap.model and session.model is None:
                    session.model = snap.model
                if snap.effort and session.effort is None:
                    session.effort = snap.effort
                session.mode = snap.mode
                session.bot_id = snap.bot_id
                if snap.conversation_bytes is not None:
                    session.conversation_bytes = snap.conversation_bytes
                if session.last_activity_at <= 0:
                    session.last_activity_at = snap.updated_at
                session.driver = self._build_native_driver(session)
                await self._sync_secondary_lock(session)
            session.status = "idle"
            session.load_not_found = False
            if self._workbench is not None and self._workbench.active_session_key == session.key:
                self._sync_right_panel()
        except Exception as error:  # noqa: BLE001 - surface load error cleanly inside session
            from zettcode.sdk.errors import SessionNotFoundError

            session.load_not_found = isinstance(error, (SessionNotFoundError, FileNotFoundError, LookupError))
            session.transcript = self._new_secondary_transcript()
            session.transcript.error(f"Could not load session: {describe_error(error)}")
            session.status = "error"

    def _load_older_secondary_external(self) -> None:
        """Ask for the previous page of an active secondary external conversation's journal."""
        workbench = self._workbench
        if workbench is None:
            return
        session = workbench.active_session()
        if (
            session is None
            or session.is_primary_local
            or session.runtime_kind != "external"
            or session.session_id is None
            or session.external_older is None
        ):
            return
        fg = getattr(session.driver, "session", None)
        if fg is None:
            return
        task = session.external_history_task
        if task is not None and not task.done():
            return
        session.external_history_task = asyncio.create_task(self._prepend_secondary_external(session, fg))

    async def _prepend_secondary_external(self, session: TuiSessionState, fg: Any) -> None:
        older = session.external_older
        try:
            if older is None or session.session_id is None or fg is None:
                return
            fg = cast(Any, fg)
            from zettcode.plugin_api.entries import ToolEntry

            from ..agent.conversation.external_replay import replay_external
            from ..agent.conversation.transcript import Transcript
            from .sessions import FOREGROUND_REPLAY_LIMIT

            page = await asyncio.to_thread(fg.history, before=older, limit=FOREGROUND_REPLAY_LIMIT)
            workbench = self._workbench
            if workbench is None or workbench.sessions.get(session.key) is not session:
                return
            if session.driver is None or getattr(session.driver, "session", None) is not fg:
                return
            events = page.events + session.external_events
            rows = Transcript(
                renderers=self._primary_transcript.renderers,
                presenters=self._primary_transcript.presenters,
                max_entries=len(events) + 1,
                workspace=session.workspace,
            )
            if page.older is not None:
                rows.notice("Scroll up at the top to load older events.")
            anchors: dict[Any, Any] = {}
            replay_external(
                rows,
                events,
                harness=str(getattr(fg, "harness", "")),
                has_older=page.older is not None,
                anchors=anchors,
                on_plan=lambda items: self._on_driver_tasks(session.key, items),
            )
            expanded = {
                row.call_id for row in session.transcript.entries if isinstance(row, ToolEntry) and row.expanded
            }
            for row in rows.entries:
                if isinstance(row, ToolEntry) and row.call_id in expanded:
                    row.expanded = True

            active = workbench.active_session_key == session.key
            view = self.view if active else None
            target_entry = None
            width = 0
            old_top = 0
            old_start = 0
            follow_tail = False
            width = self.view.line_width
            if view is None:
                from .widgets.transcript import TranscriptSource

                source = TranscriptSource(
                    session.transcript, theme=self.view.transcript_source.theme, frame=lambda: session.transcript.frame
                )
                old_top = session.scroll_top
                follow_tail = session.follow_tail and old_top > 0
            else:
                source = view.transcript_source
                old_top = view.top
                follow_tail = view.follow_tail and old_top > 0
            if width > 0:
                old_entry = source.entry_at(old_top, width)
                old_start = (source.entry_start(old_entry, width) if old_entry is not None else None) or 0
                if old_entry is not None:
                    target_entry = next(
                        (
                            anchors[key]
                            for key, row in session.external_anchors.items()
                            if row is old_entry and key in anchors
                        ),
                        None,
                    )
                    if target_entry is None:
                        target_entry = next((anchors[key] for key in session.external_anchors if key in anchors), None)
            if view is not None:
                view.clear_selection()

            session.transcript.replace_history(rows.entries)
            session.external_events = tuple(events)
            session.external_older = page.older
            session.external_anchors = anchors
            if view is None and not follow_tail and width > 0:
                new_source = TranscriptSource(
                    session.transcript, theme=self.view.transcript_source.theme, frame=lambda: session.transcript.frame
                )
                new_start = new_source.entry_start(target_entry, width) if target_entry is not None else None
                session.scroll_top = 0 if new_start is None else new_start + max(0, old_top - old_start)
            if view is not None:
                if not follow_tail:
                    new_start = (
                        view.transcript_source.entry_start(target_entry, width) if target_entry is not None else None
                    )
                    view.scroll_to(0 if new_start is None else new_start + max(0, old_top - old_start))
                session.scroll_top = view.top
                session.follow_tail = view.follow_tail
                self.app.request_layout()
            self._invalidate_workbench()
        except Exception as error:  # noqa: BLE001 - surface the page read failure in the active session
            workbench = self._workbench
            if (
                workbench is not None
                and workbench.sessions.get(session.key) is session
                and workbench.active_session_key == session.key
            ):
                self.flash(str(error), level="error")
        finally:
            if session.external_history_task is asyncio.current_task():
                session.external_history_task = None

    def _ensure_sink(self) -> SessionSink:
        if self._workbench_sink is None:
            self._workbench_sink = _build_workbench_sink(self)
        return self._workbench_sink

    def _session_model_info(self, session: TuiSessionState):
        """Return the configured ``ModelInfo`` for ``session`` (or ``None`` for external/unconfigured)."""
        if session.runtime_kind == "external":
            return None
        primary = self.model
        if session.model:
            if primary is not None and (primary.name == session.model or primary.model == session.model):
                return primary
            for item in self.client.models:
                if item.name == session.model or item.model == session.model:
                    return item
        return primary

    def _active_session_model(self):
        workbench = self._workbench
        active = workbench.active_session() if workbench is not None else None
        if active is None or active.is_primary_local:
            return self.model
        return self._session_model_info(active)

    def _clamp_session_effort(self, session: TuiSessionState) -> None:
        """Move a secondary session's effort to the nearest level its current model accepts."""
        target = self._session_model_info(session)
        if target is None or not target.efforts or not session.effort or session.effort in target.efforts:
            return
        try:
            from zettcode.config import ReasoningEffort

            order = tuple(level.value for level in ReasoningEffort)
            position = order.index(session.effort)
            clamped = min(target.efforts, key=lambda level: (abs(order.index(level) - position), order.index(level)))
        except ValueError:
            return
        previous = session.effort
        session.effort = clamped
        session.transcript.effort_changed(previous, clamped)
        from ..agent.session_driver import NativeServerDriver

        if isinstance(session.driver, NativeServerDriver):
            session.driver.effort = clamped
            session.driver._synced_settings = None

    def _reconcile_native_session_model(self, session: TuiSessionState) -> None:
        """Drop a saved model/effort the current configuration no longer offers, letting the worker fall back."""
        if session.runtime_kind != "native":
            return
        if (
            session.model
            and self.client.models
            and not any(item.name == session.model or item.model == session.model for item in self.client.models)
        ):
            session.model = None
            session.effort = None
        target = self._session_model_info(session)
        if target is not None and session.effort and (not target.efforts or session.effort not in target.efforts):
            session.effort = None

    def _build_native_driver(self, session: TuiSessionState):
        from ..agent.session_driver import NativeServerDriver

        self._reconcile_native_session_model(session)
        pool = self._ensure_worker_pool()
        explicit_permission = session.permission
        return NativeServerDriver(
            session.key,
            session.workspace,
            session.transcript,
            pool,
            self._ensure_sink(),
            session_id=session.session_id,
            permission=explicit_permission,
            approvals_mode=(
                approval_mode_for_permission(explicit_permission) if explicit_permission is not None else None
            ),
            model=session.model,
            effort=session.effort,
            mode=session.mode,
            bot_id=session.bot_id,
        )

    @staticmethod
    def _normalized_draft_title(title: str | None) -> str | None:
        cleaned = (title or "").strip()
        if not cleaned or cleaned in ("New session", UNTITLED_SESSION):
            return None
        return cleaned

    def _build_external_driver(self, session: TuiSessionState, fg=None):
        from ..agent.session_driver import ExternalSessionDriver

        return ExternalSessionDriver(
            session_key=session.key,
            workspace=session.workspace,
            harness_id=session.harness_id or "codex",
            model=session.model or "",
            transcript=session.transcript,
            sink=self._ensure_sink(),
            session=fg,
            workspace_write=session.workspace_write,
            collaboration_mode=session.collaboration_mode,
            effort=session.effort,
            title=self._normalized_draft_title(session.title),
            external_usage=session.external_usage,
        )

    def _workbench_submit(self, value: str, *, command: bool | None = None) -> bool | None:
        """Handle input submission when viewing a secondary (non-primary) session."""
        workbench = self._workbench
        if workbench is None:
            return None
        session = workbench.active_session()
        if session is None:
            if self._pending_delete_keys:
                self.flash("Session is being deleted; please wait", level="info")
                return False
            return None
        if session.key in self._pending_delete_keys:
            self.flash("Session is being deleted; please wait", level="info")
            return False
        if session.is_primary_local:
            return None

        is_cmd = self._is_command(value) if command is None else command
        if is_cmd:
            return self._workbench_run_command(session, value)
        if not value.strip():
            return False
        if session.locked:
            self.flash("Session is open in another ZettCode process (read-only)", level="error")
            return False
        if session.is_working or session.is_attention:
            return self._send_while_busy(value)

        parts = mention_parts(self.composer.parts(), self._mentions_for_workspace(session.workspace))
        if session.runtime_kind == "external":
            from zettcode.sdk.harnesses import external_backends

            backend = external_backends().get(session.harness_id or "")
            if carries_image(parts) and (backend is None or backend.descriptor.capabilities.text_only):
                self.flash(
                    f"{session.harness_id or 'External'} sessions take plain text only (no images).", level="error"
                )
                return False
            if not (session.model or "").strip():
                self.flash("Select a model with /model before starting an external session.", level="error")
                return False
        elif carries_image(parts):
            target_model = self._session_model_info(session)
            if target_model is not None and not target_model.multimodal:
                session.transcript.error(f"{target_model.name} does not take images")
                self.app.invalidate()
                return False
        if session.driver is None:
            if session.runtime_kind == "external":
                session.driver = self._build_external_driver(session)
            else:
                session.driver = self._build_native_driver(session)

        session.status = "starting"
        session.turn_started_at = time()
        session.last_activity_at = session.turn_started_at
        session.activity_estimated = False
        provisional = session.title in ("New session", UNTITLED_SESSION)
        should_name = session.runtime_kind == "native" and (provisional or session.auto_title_pending)
        if provisional:
            session.title = terminal_safe(value.strip().splitlines()[0])[:48]
            self._session_title = session.title
        if should_name:
            self._schedule_secondary_title(session, value)
        self._busy = True
        self._activity = Activity.RUNNING
        self.app.scheduler.animate("activity", active=True)

        async def _run() -> None:
            assert session.driver is not None
            try:
                await session.driver.send_prompt(value, parts)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - guarantee UI never stays stuck busy
                logger.exception("workbench.submit_failed", extra={"session": session.key})
                session.transcript.error(describe_error(error))
                self._on_driver_finished(session.key, False, "failed", None)

        session.run_task = asyncio.ensure_future(_run())
        self._ensure_inbox_watch(session.workspace)
        self._invalidate_workbench()
        return True

    def _workbench_submit_secondary_prompt(
        self,
        session: TuiSessionState,
        text: str,
        parts: Sequence[PromptPart] = (),
        *,
        shown: str | None = None,
        instructions: str | None = None,
        cache: str | None = None,
    ) -> bool:
        """Send a prompt turn on ``session`` (used by turn-producing plugin commands and follow-ups)."""
        if session.runtime_kind == "external":
            from zettcode.sdk.harnesses import external_backends

            backend = external_backends().get(session.harness_id or "")
            if carries_image(parts) and (backend is None or backend.descriptor.capabilities.text_only):
                session.transcript.error(
                    f"{session.harness_id or 'External'} sessions take plain text only (no images)."
                )
                self._invalidate_workbench()
                return False
            if not (session.model or "").strip():
                session.transcript.error("Select a model with /model before starting an external session.")
                self._invalidate_workbench()
                return False
        if session.driver is None:
            session.driver = (
                self._build_external_driver(session)
                if session.runtime_kind == "external"
                else self._build_native_driver(session)
            )
        session.status = "starting"
        session.turn_started_at = time()
        session.last_activity_at = session.turn_started_at
        session.activity_estimated = False
        display = shown or text
        provisional = session.title in ("New session", UNTITLED_SESSION)
        should_name = session.runtime_kind == "native" and (provisional or session.auto_title_pending)
        if provisional:
            session.title = terminal_safe(display.strip().splitlines()[0])[:48]
            if self._workbench is not None and self._workbench.active_session_key == session.key:
                self._session_title = session.title
        if should_name:
            self._schedule_secondary_title(session, display)
        if self._workbench is not None and self._workbench.active_session_key == session.key:
            self._busy = True
            self._activity = Activity.RUNNING
            self.app.scheduler.animate("activity", active=True)

        async def _run() -> None:
            assert session.driver is not None
            try:
                await session.driver.send_prompt(text, parts, shown=shown, instructions=instructions, cache=cache)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - guarantee UI never stays stuck busy
                logger.exception("workbench.secondary_prompt_failed", extra={"session": session.key})
                session.transcript.error(describe_error(error))
                self._on_driver_finished(session.key, False, "failed", None)

        session.run_task = asyncio.ensure_future(_run())
        self._ensure_inbox_watch(session.workspace)
        self._invalidate_workbench()
        return True

    def _schedule_secondary_title(self, session: TuiSessionState, question: str | None = None) -> None:
        """Start (or retry) automatic naming for a secondary native session."""
        if session.runtime_kind != "native" or self._session_is_closing(session):
            return
        session.auto_title_pending = True
        if question and not session.auto_title_question:
            session.auto_title_question = question
        if session.title_task is not None and not session.title_task.done():
            return
        if not session.auto_title_question or session.auto_title_attempts >= 2:
            return
        session.auto_title_attempts += 1
        session.title_task = asyncio.ensure_future(self._workbench_name_secondary(session, session.auto_title_question))

    async def _workbench_name_secondary(self, session: TuiSessionState, question: str) -> None:
        """Name a secondary native session from the reader's first message, off the turn's critical path."""
        deadline = time() + 10.0
        while session.session_id is None and session.status in ("starting", "working") and time() < deadline:
            await asyncio.sleep(0.05)
        sid = session.session_id
        if not sid:
            return
        title: object = None
        try:
            worker = await self._ensure_worker_pool().acquire(session.workspace)
            query = urlencode({"session_id": sid, "question": question})
            reply = await worker.request("POST", f"/sessions/current/name?{query}")
            body = reply.body if isinstance(reply.body, dict) else {}
            title = body.get("title")
        except Exception:  # noqa: BLE001 - naming is a nicety and never fails a turn
            title = None
        if session.session_id != sid or not session.auto_title_pending:
            return
        if isinstance(title, str) and title.strip():
            self._on_driver_title(session.key, title.strip())
            return
        if session.title_task is asyncio.current_task():
            session.title_task = None
        if session.status == "idle" and session.auto_title_pending:
            self._schedule_secondary_title(session)

    def _workbench_run_command(self, session: TuiSessionState, raw: str) -> bool | None:
        """Dispatch any slash command in a secondary session through the real command & plugin pipeline.

        TUI commands and third-party plugins run in-process against :class:`SecondaryCommandHost`,
        fetching and mutating session state over the workspace's stdio JSON-RPC worker while building
        their own TUI widgets directly.
        """
        name, _, arg = raw.strip().partition(" ")
        name = name.lower()
        arg = arg.strip()

        # Shell-global commands that act on the terminal UI itself run on the shell directly.
        if name in _SHELL_GLOBAL_COMMANDS:
            return None

        # Secondary-session lifecycle commands owned by the workbench rather than the primary engine.
        if name == "/new":
            if session.mode == MODE_BOT:
                if session.is_working or session.is_attention:
                    self.flash("Stop or finish the current turn before /new.", level="error")
                    return False
                if session.locked:
                    self.flash("Session is open in another ZettCode process (read-only)", level="error")
                    return False
                asyncio.ensure_future(self._workbench_reset_bot_context(session))
                return True
            self._workbench_new_session(session.workspace)
            return True
        if name == "/harness":
            from zettcode.sdk.harnesses import external_backends

            head = arg.split()[0].lower() if arg else ""
            if head == "zettcode" or head in external_backends():
                if session.session_id is not None or session.is_working:
                    self.flash("Switch harness only before sending the first prompt in a draft.", level="error")
                    return False
                if head == "zettcode":
                    session.runtime_kind = "native"
                    session.harness_id = None
                    session.model = self.model.name if self.model is not None else None
                    session.workspace_write = False
                    session.collaboration_mode = "default"
                    session.effort = None
                    session.driver = None
                    self.flash("Draft switched to native ZettCode", level="success")
                else:
                    from .foreground import codex_workspace_write_supported

                    backend = external_backends()[head]
                    session.runtime_kind = "external"
                    session.harness_id = head
                    session.workspace_write = codex_workspace_write_supported() if head == "codex" else False
                    session.collaboration_mode = "default"
                    session.effort = None
                    cached = self._draft_model_choices()
                    first_choice = next((c for c in cached if c.harness == head), None)
                    if first_choice is not None:
                        session.model = first_choice.model
                    else:
                        models = backend.descriptor.models
                        session.model = models[0].id if models else ""
                        asyncio.ensure_future(self._discover_secondary_harness_model(session, head))
                    session.driver = None
                    self.flash(f"Draft switched to {backend.title}", level="success")
                self._invalidate_workbench()
                return True
        if name == "/clear":
            if session.runtime_kind == "external":
                title = session.harness_id or "this external harness"
                session.transcript.error(f"/clear is not available with {title}. Use /new to start a fresh session.")
                self.app.request_layout()
                return False
            if session.is_working or session.is_attention:
                self.flash("Stop or finish the current turn before /clear.", level="error")
                return False
            session.transcript.clear()
            self._invalidate_workbench()
            self.app.request_layout()
            return True
        if name == "/export":
            if session.runtime_kind != "native":
                self.flash("/export is available for native ZettCode sessions.", level="info")
                return False
            if not session.session_id:
                self.flash("Nothing to export yet — send a message first.", level="info")
                return False
            asyncio.ensure_future(self._workbench_export_remote(session, arg))
            return True
        if name == "/model" and session.session_id is None:
            return self._workbench_draft_model_command(session, arg)
        if name == "/model" and session.runtime_kind == "external":
            if session.session_id is not None:
                self.flash(
                    "External session model is fixed once started. Use /new to start a fresh session.", level="error"
                )
                return False
            if arg:
                return self._workbench_set_model(session, arg)
            return self._workbench_pick_external_model(session)
        if name == "/effort" and session.runtime_kind == "external":
            if session.is_working or session.is_attention:
                self.flash("/effort: wait for the current turn to finish or press Esc to stop it", level="info")
                return False
            if session.command_task is not None and not session.command_task.done():
                self.flash("/effort: wait for the current command to finish or press Esc to stop it", level="info")
                return False
            session.command_task = asyncio.ensure_future(self._workbench_external_effort(session, arg))
            return True

        if session.runtime_kind == "external":
            from .input_surface import EXTERNAL_BLOCKED_COMMANDS, HOST_RESERVED_COMMANDS

            ext_cmd, _ = self._lookup(raw)
            host_opted_in = (
                ext_cmd is not None and ext_cmd.external_visible and ext_cmd.matches_mode(session.mode or MODE_GENERAL)
            )
            if name not in HOST_RESERVED_COMMANDS and name not in EXTERNAL_BLOCKED_COMMANDS and not host_opted_in:
                # A vendor command (Codex's /compact, /review, ...) belongs to the harness, not to the host.
                from zettcode.sdk.harnesses import external_backends

                harness = session.harness_id or ""
                key_fn = getattr(self, "_foreground_input_key", None)
                cache_key = key_fn(harness, session.workspace) if callable(key_fn) and harness else harness
                catalog = getattr(self, "_foreground_inputs", {}).get(cache_key)
                found = external_backends().get(harness)
                offered = {c.name for c in (catalog.commands if catalog is not None else ())}
                if found is not None:
                    offered |= {c.name for c in found.descriptor.commands}
                if name not in offered:
                    session.transcript.error(f"{name} is not available with {harness or 'this external harness'}.")
                    self.app.request_layout()
                    return False
                if session.locked:
                    self.flash("Session is open in another ZettCode process (read-only)", level="error")
                    return False
                if session.is_working or session.is_attention:
                    return self._send_while_busy(raw)
                return self._workbench_submit_secondary_prompt(session, raw)

        command, argument = self._lookup(raw)
        if command is None:
            session.transcript.error(f"Unknown command: {name}. Try /help.")
            self.app.request_layout()
            return True
        if not command.matches_mode(session.mode or MODE_GENERAL):
            # The lookup above is not filtered by mode, so a Bot-only command would otherwise run in a general session.
            allowed = "/".join(command.modes)
            session.transcript.error(f"{command.name} is only available in {allowed} sessions.")
            self.app.request_layout()
            return False

        busy = session.is_working or session.is_attention
        try:
            policy = command.busy_policy(argument)
        except Exception as error:  # noqa: BLE001 - report misbehaving plugin busy policy cleanly
            logger.warning("workbench.command_policy_failed", extra={"command": command.name, "reason": str(error)})
            session.transcript.error(f"{command.name}: {describe_error(error)}")
            self.app.request_layout()
            return False
        if busy:
            if policy == "refuse":
                self.flash(f"{command.name}: wait for the current turn to finish or press Esc to stop it", level="info")
                return False
            if policy == "queue":
                session.queued_commands.append((command, argument, raw))
                self.flash(f"Queued {command.name} to run after this turn", level="info")
                return True
            if policy == "prompt":
                if command.build_prompt is not None:
                    return self._send_while_busy(raw, command=True)
                session.queued_commands.append((command, argument, raw))
                self.flash(f"Queued {command.name} to run after this turn", level="info")
                return True

        if session.command_task is not None and not session.command_task.done():
            self.flash(f"{command.name}: wait for the current command to finish or press Esc to stop it", level="info")
            return False

        session.command_task = asyncio.ensure_future(self._execute_workbench_command(session, command, argument, raw))
        return True

    async def _run_remote_plain_command(
        self, session: TuiSessionState, plain_name: str, argument: str, cmd_host: Any
    ) -> Any:
        """Execute a headless ``ctx.commands`` plugin command inside the target workspace worker.

        Returns a :class:`CommandResult` when handled by the worker, or ``None`` if the worker
        reports ``404`` so the caller can fall back to the local handler.
        """
        from zettcode.plugin_api.commands import CommandResult

        from ..agent.worker_pool import StdioServerError

        worker = await self._ensure_worker_pool().acquire(session.workspace)
        slug = quote(plain_name.lstrip("/"), safe="")
        sid = session.session_id
        if not sid:
            # An untouched draft has no session id yet. Bind it before the worker command runs so the command
            # cannot fall back to whichever unrelated session happens to be the worker's current slot.
            sid = await worker.new_session(pin=True)
            session.session_id = sid
            self._on_driver_session_bound(session.key, sid)
        payload: dict[str, Any] = {"argument": argument, "session_id": sid}
        try:
            reply = await worker.request("POST", f"/commands/{slug}", payload)
        except StdioServerError as error:
            if error.status == 404:
                return None
            raise
        body = reply.body if isinstance(reply.body, dict) else {}
        prompt_text = str(body.get("prompt") or "")
        if prompt_text:
            shown = str(body.get("shown") or "") or None
            cache = str(body.get("cache") or "") or None
            started = await cmd_host.prompt(prompt_text, shown=shown, cache=cache)
            if not started:
                reason = "session is read-only" if session.locked else "session is busy"
                raise RuntimeError(f"Could not start {plain_name} ({reason}).")
        widget = None
        markdown = str(body.get("markdown") or "")
        if markdown:
            from .widgets import DocumentPage

            widget = DocumentPage(markdown, title=plain_name)
        return CommandResult(
            message=str(body.get("message") or ""),
            notification=str(body.get("notification") or ""),
            widget=widget,
        )

    async def _execute_workbench_command(self, session: TuiSessionState, command: Any, argument: str, raw: str) -> None:
        """Run any built-in or plugin command handler against ``SecondaryCommandHost``."""
        from zettcode.plugin_api.commands import CommandContext

        from .secondary_host import SecondaryCommandHost

        cmd_host = SecondaryCommandHost(self, session)
        cancelled = False
        try:
            if command.name == "/compact":
                await self._workbench_compact_remote(session)
                return
            plain_name = getattr(command.handler, "_plain_command_name", None)
            result = None
            if isinstance(plain_name, str) and session.runtime_kind == "native":
                result = await self._run_remote_plain_command(session, plain_name, argument, cmd_host)
            if result is None:
                result = await command.handler(CommandContext(argument=argument, ui=cmd_host, host=cmd_host, draft=raw))
            if result.run is not None:
                if result.intro:
                    self.flash(result.intro)
                result = await result.run
        except asyncio.CancelledError:
            cancelled = True
            session.transcript.notice("stopped")
            raise
        except Exception as error:  # noqa: BLE001 - report any command or plugin failure into the session
            logger.warning("workbench.command_failed", extra={"command": command.name, "reason": str(error)})
            session.transcript.error(f"{command.name}: {describe_error(error)}")
        else:
            if result.message:
                session.transcript.markdown(result.message)
            if result.notification:
                self.notify(result.notification, level="success")
            if result.widget is not None:
                if self._workbench is not None and self._workbench.active_session_key == session.key:
                    self.app.push_screen(Screen(result.widget, name=PAGE_SCREEN, modal=True))
            if result.relayout:
                self.app.request_layout()
        finally:
            if session.command_task is asyncio.current_task():
                session.command_task = None
            self.app.invalidate()
            self._invalidate_workbench()
            if (
                not cancelled
                and not session.is_working
                and not session.is_attention
                and (session.run_task is None or session.run_task.done())
            ):
                self._drain_secondary_after_work(session)

    async def _workbench_reset_bot_context(self, session: TuiSessionState) -> None:
        """Reset a secondary native Bot session's context in place without changing its session ID."""
        from zettcode.sdk.types import Usage

        from .secondary_host import SecondaryCommandHost
        from .widgets.welcome import WELCOME

        if session.runtime_kind == "external":
            title = session.harness_id or "external harness"
            self.flash(
                f"Cannot reset an external {title} Bot session in place while keeping its session ID.",
                level="error",
            )
            return

        try:
            if session.session_id:
                host = SecondaryCommandHost(self, session)
                try:
                    await host.client.session.rewind(None)
                except Exception as error:  # noqa: BLE001 - tolerate an unpersisted brand-new Bot session
                    if "Unknown session" not in str(error) and "404" not in str(error):
                        raise
            session.transcript.clear()
            session.transcript.welcome(WELCOME)
            session.usage = Usage()
            session.follow_tail = True
            session.scroll_top = 0
            if session.follow_ups:
                texts = [item.text for item in session.follow_ups]
                session.follow_ups.clear()
                session.follow_up_selected = None
                session.editing_slot = None
                restored = "\n\n".join(texts)
                session.draft = f"{session.draft}\n\n{restored}" if session.draft.strip() else restored
            if self._workbench is not None and self._workbench.active_session_key == session.key:
                self.view.scroll_end()
                self.view.clear_selection()
                self._usage = session.usage
            sid_hint = session.session_id[:8] if session.session_id else "draft"
            self.notify(f"reset context for Bot session {sid_hint} (session ID kept)", level="success")
        except Exception as error:  # noqa: BLE001 - report rewind failures without leaving the Bot
            session.transcript.error(f"/new: {describe_error(error)}")
        finally:
            self._invalidate_workbench()
            self.app.request_layout()

    async def _reload_secondary_native_session(self, session: TuiSessionState) -> None:
        """Reload a secondary native session's transcript (e.g. after ``/rewind``)."""
        if not session.session_id:
            return
        from ..agent.workbench import load_native_session_snapshot

        max_entries = getattr(getattr(self.agent.runtime, "config", None), "transcript_max_entries", None)
        reloaded: Transcript | None = None
        reloaded_usage: Usage | None = None
        reloaded_bytes: int | None = None
        try:
            snap = await asyncio.to_thread(
                load_native_session_snapshot,
                session.workspace,
                session.session_id,
                store=self._workbench_store(),
                presenters=self._primary_transcript.presenters,
                max_entries=max_entries if isinstance(max_entries, int) else None,
            )
            reloaded = snap.transcript
            reloaded_usage = snap.usage
            reloaded_bytes = snap.conversation_bytes
        except Exception:  # noqa: BLE001 - fall back to worker history when store file is mocked/remote
            reloaded = None
            reloaded_usage = None
        if reloaded is None or not reloaded.entries:
            try:
                worker = await self._ensure_worker_pool().acquire(session.workspace)
                query = urlencode({"session_id": session.session_id})
                reply = await worker.request("GET", f"/sessions/current/history?{query}")
                body = reply.body if isinstance(reply.body, dict) else {}
                messages = body.get("messages") or []
                reloaded = self._new_secondary_transcript()
                for msg in messages:
                    if not isinstance(msg, dict):
                        continue
                    role = msg.get("role")
                    text = str(msg.get("text", ""))
                    if role == "user":
                        reloaded.begin_turn(text)
                    elif role == "assistant" and text:
                        reloaded.markdown(text)
                current_fn = getattr(worker, "current_session", None)
                if callable(current_fn):
                    info = await current_fn(session.session_id)
                    raw_usage = info.get("usage") if isinstance(info, dict) else None
                    if isinstance(raw_usage, dict):
                        from ..agent.session_driver import _usage_from_dict

                        reloaded_usage = _usage_from_dict(raw_usage)
            except Exception as error:  # noqa: BLE001
                session.transcript.error(f"Could not reload session: {describe_error(error)}")
                return
        session.transcript = reloaded
        if reloaded_usage is not None:
            session.usage = reloaded_usage
        if reloaded_bytes is not None:
            session.conversation_bytes = reloaded_bytes
        if session.driver is not None and hasattr(session.driver, "transcript"):
            session.driver.transcript = reloaded
        if self._workbench is not None and self._workbench.active_session_key == session.key:
            self._switch_active_view(session)
        self._invalidate_workbench()

    def _workbench_set_model(self, session: TuiSessionState, model_name: str) -> bool:
        if session.runtime_kind == "external" and session.session_id is not None:
            self.flash(
                "External session model is fixed once started. Use /new to start a fresh session.", level="error"
            )
            return False
        if (
            session.runtime_kind != "external"
            and self.client.models
            and not any(item.name == model_name or item.model == model_name for item in self.client.models)
        ):
            names = ", ".join(item.name for item in self.client.models)
            self.flash(f"Unknown model {model_name!r}; choose from {names}", level="error")
            return False
        previous = session.model or (self.model.name if self.model is not None else "")
        previous_effort = session.effort
        previous_driver_model = getattr(session.driver, "model", None)
        previous_driver_effort = getattr(session.driver, "effort", None)
        session.model = model_name
        if previous != model_name:
            session.transcript.model_changed(previous, model_name)
            if session.runtime_kind == "external":
                session.effort = None
            else:
                self._clamp_session_effort(session)
        if session.session_id is None:
            session.driver = None
        elif session.runtime_kind == "native":
            from ..agent.session_driver import NativeServerDriver

            if isinstance(session.driver, NativeServerDriver):
                session.driver.model = model_name
                session.driver._synced_settings = None
            if self._background_started or self._worker_pool is not None:
                asyncio.ensure_future(
                    self._workbench_patch_worker_settings(
                        session,
                        model=model_name,
                        previous_model=previous,
                        previous_effort=previous_effort,
                        previous_driver_model=previous_driver_model,
                        previous_driver_effort=previous_driver_effort,
                    )
                )
        self.app.request_layout()
        self._invalidate_workbench()
        return True

    def _workbench_set_effort(self, session: TuiSessionState, level: str) -> bool:
        if session.runtime_kind == "external":
            self.flash("Reasoning effort is managed by the external harness for this session.", level="info")
            return False
        if session.locked:
            self.flash("Session is open in another ZettCode process (read-only)", level="error")
            return False
        target_model = self._session_model_info(session)
        efforts = target_model.efforts if target_model is not None else self.client.efforts
        if target_model is not None and not efforts:
            self.flash(f"{target_model.name} does not support reasoning effort.", level="error")
            return False
        if efforts and level not in efforts:
            self.flash(f"Unknown effort {level!r}; choose from {', '.join(efforts)}", level="error")
            return False
        previous = session.effort or self.client.effort or ""
        previous_driver_effort = getattr(session.driver, "effort", None)
        session.effort = level
        if level != previous:
            session.transcript.effort_changed(previous, level)
            self.start_effort_animation(previous, level)
        if session.runtime_kind == "native":
            from ..agent.session_driver import NativeServerDriver

            if isinstance(session.driver, NativeServerDriver):
                session.driver.effort = level
                session.driver._synced_settings = None
            if session.session_id and (self._background_started or self._worker_pool is not None):
                asyncio.ensure_future(
                    self._workbench_patch_worker_settings(
                        session,
                        effort=level,
                        previous_effort=previous,
                        previous_driver_effort=previous_driver_effort,
                    )
                )
        self.app.request_layout()
        self._invalidate_workbench()
        return True

    async def _discover_secondary_harness_model(self, session: TuiSessionState, harness_id: str) -> None:
        from zettcode.sdk.harnesses import external_backends

        backend = external_backends().get(harness_id)
        if backend is None:
            return
        try:
            models, _ = await backend.discover_models(session.workspace)
        except Exception:  # noqa: BLE001
            return
        if (
            self._workbench is None
            or self._workbench.sessions.get(session.key) is not session
            or session.runtime_kind != "external"
            or session.harness_id != harness_id
            or session.session_id is not None
        ):
            return
        if models and not (session.model or "").strip():
            session.model = models[0].id
            session.driver = None
            self.app.request_layout()
            self._invalidate_workbench()

    async def _workbench_external_effort(self, session: TuiSessionState, argument: str) -> None:
        """Apply or open the vendor effort picker for a secondary external session."""
        from zettcode.sdk.external_session import ForegroundSession
        from zettcode.sdk.harnesses import external_backends

        from .widgets import EffortPage

        harness_id = session.harness_id or ""
        backend = external_backends().get(harness_id)
        title = backend.title if backend is not None else (harness_id or "External harness")
        model = (session.model or "").strip()
        if not model:
            self.flash("Select a model with /model first.", level="error")
            return
        fg: ForegroundSession | None = getattr(session.driver, "session", None)
        if fg is None and session.session_id is not None:
            try:
                fg = await asyncio.to_thread(ForegroundSession.read, session.workspace, session.session_id)
                if session.driver is None:
                    session.driver = self._build_external_driver(session, fg)
            except Exception as error:  # noqa: BLE001
                session.transcript.error(f"/effort: {describe_error(error)}")
                self.app.request_layout()
                return
        try:
            draft_title = self._normalized_draft_title(session.title)
            title_kw: dict[str, Any] = {"title": draft_title} if draft_title is not None else {}
            if argument:
                if fg is None:
                    fg = await ForegroundSession.create_with_effort(
                        session.workspace,
                        harness_id,
                        model,
                        argument,
                        workspace_write=session.workspace_write,
                        collaboration_mode=session.collaboration_mode,
                        **title_kw,
                    )
                    session.driver = self._build_external_driver(session, fg)
                    self._on_driver_session_bound(session.key, fg.id)
                else:
                    await fg.use_effort(argument)
                session.effort = argument
                if hasattr(session.driver, "effort"):
                    session.driver.effort = argument  # type: ignore[union-attr]
                session.transcript.notice(f"{title} confirmed reasoning effort {argument} for the next turn.")
                self.app.request_layout()
                self._invalidate_workbench()
                return

            if fg is None:
                if backend is not None and backend.descriptor.capabilities.bound_effort:
                    fg, levels = await ForegroundSession.bind_efforts(
                        session.workspace,
                        harness_id,
                        model,
                        workspace_write=session.workspace_write,
                        collaboration_mode=session.collaboration_mode,
                        **title_kw,
                    )
                    session.driver = self._build_external_driver(session, fg)
                    self._on_driver_session_bound(session.key, fg.id)
                else:
                    levels = await ForegroundSession.draft_efforts(
                        session.workspace,
                        harness_id,
                        model,
                        workspace_write=session.workspace_write,
                        collaboration_mode=session.collaboration_mode,
                    )
                current = levels.current
            else:
                levels = await fg.efforts()
                current = fg.saved_effort() or levels.current
            if not levels.options:
                session.transcript.notice(f"{title} does not offer reasoning effort for {model}.")
                self.app.request_layout()
                return

            def select(level: str) -> None:
                self.close_page()
                if self._workbench is not None and self._workbench.sessions.get(session.key) is session:
                    session.command_task = asyncio.ensure_future(self._workbench_external_effort(session, level))

            page = EffortPage(
                tuple(level.id for level in levels.options),
                current,
                notes={level.id: level.description for level in levels.options},
                on_select=select,
                on_cancel=self.close_page,
            )
            self.app.push_screen(Screen(bottom_panel(page, rows=12), name=PAGE_SCREEN, modal=True))
            self.app.request_layout()
        except Exception as error:  # noqa: BLE001
            session.transcript.error(f"/effort: {describe_error(error)}")
            self.app.request_layout()

    def _workbench_pick_external_model(self, session: TuiSessionState) -> bool:
        from zettcode.sdk.harnesses import external_backends
        from zettcode.tui import ListItem, ListPage

        harness_id = session.harness_id or ""
        backend = external_backends().get(harness_id)
        cached = [c for c in self._draft_model_choices() if c.harness == harness_id]
        if cached:
            items = [ListItem(c.model, c.label or c.model, "") for c in cached]
        elif backend is not None:
            items = [ListItem(m.id, m.label or m.id, "") for m in backend.descriptor.models]
        else:
            items = []
        if not items and backend is not None:

            async def _discover_and_pick() -> None:
                try:
                    models, _ = await backend.discover_models(session.workspace)
                except Exception as error:  # noqa: BLE001
                    self.flash(f"Could not discover {backend.title} models: {describe_error(error)}", level="error")
                    return
                if not models:
                    self.flash("No models available to select.", level="error")
                    return
                if self._workbench is None or self._workbench.active_session_key != session.key:
                    return
                discovered_items = [ListItem(m.id, m.label or m.id, "") for m in models]

                def _choose_discovered(value: object) -> None:
                    self.close_page()
                    if isinstance(value, str):
                        self._workbench_set_model(session, value)

                list_page = ListPage(
                    discovered_items, title="Select model", on_select=_choose_discovered, on_cancel=self.close_page
                )
                self.app.push_screen(Screen(bottom_panel(list_page, rows=12), name=PAGE_SCREEN, modal=True))
                self.app.request_layout()

            asyncio.ensure_future(_discover_and_pick())
            return True
        if not items:
            self.flash("No models available to select.", level="error")
            return False

        def _choose(value: object) -> None:
            self.close_page()
            if isinstance(value, str):
                self._workbench_set_model(session, value)

        list_page = ListPage(items, title="Select model", on_select=_choose, on_cancel=self.close_page)
        self.app.push_screen(Screen(bottom_panel(list_page, rows=12), name=PAGE_SCREEN, modal=True))
        return True

    async def _workbench_patch_worker_settings(
        self,
        session: TuiSessionState,
        *,
        model: str | None = None,
        effort: str | None = None,
        permission: str | None = None,
        previous_model: str | None = None,
        previous_effort: str | None = None,
        previous_driver_model: str | None = None,
        previous_driver_effort: str | None = None,
    ) -> bool:
        sid = session.session_id
        workspace = session.workspace
        if not sid:
            return True
        try:
            worker = await self._ensure_worker_pool().acquire(workspace)
            if session.session_id != sid:
                return True
            payload: dict[str, Any] = {"session_id": sid}
            if model is not None:
                payload["model"] = model
            if effort is not None:
                payload["effort"] = effort
            if permission is not None:
                payload["permission"] = permission
            if len(payload) > 1:
                requested_model = model or session.model
                reply = await worker.request("PATCH", "/settings", payload)
                if session.session_id != sid:
                    return True
                body = reply.body if isinstance(reply.body, dict) else {}
                model_body = body.get("model")
                if isinstance(model_body, dict) and requested_model == session.model:
                    value = model_body.get("compact_percent")
                    if isinstance(value, (int, float)) and not isinstance(value, bool) and requested_model:
                        session.compact_percents[requested_model] = float(value)
                if requested_model == session.model:
                    effective_effort = body.get("effort")
                    if isinstance(effective_effort, str) and effective_effort and effective_effort != session.effort:
                        previous_effective = session.effort or ""
                        session.effort = effective_effort
                        session.transcript.effort_changed(previous_effective, effective_effort)
                        from ..agent.session_driver import NativeServerDriver

                        if isinstance(session.driver, NativeServerDriver):
                            session.driver.effort = effective_effort
                            session.driver._synced_settings = None
            return True
        except Exception as error:  # noqa: BLE001 - surface error in flash
            from ..agent.session_driver import NativeServerDriver

            driver = session.driver if isinstance(session.driver, NativeServerDriver) else None
            if model is not None and session.model == model and previous_model is not None:
                session.model = previous_model
                if previous_effort is not None:
                    session.effort = previous_effort
                if driver is not None:
                    if previous_driver_model is not None:
                        driver.model = previous_driver_model
                    if previous_driver_effort is not None:
                        driver.effort = previous_driver_effort
                    driver._synced_settings = None
            elif effort is not None and session.effort == effort and previous_effort is not None:
                session.effort = previous_effort
                if driver is not None and previous_driver_effort is not None:
                    driver.effort = previous_driver_effort
                    driver._synced_settings = None
            self.flash(f"Could not update setting: {describe_error(error)}", level="error")
            return False

    def _workbench_rename_session(self, session_key: str, new_title: str) -> None:
        """Rename a session from the sidebar inline editor or ``/title`` and persist it."""
        workbench = self._ensure_workbench()
        session = workbench.sessions.get(session_key)
        if session is None:
            return
        cleaned = terminal_safe(new_title.strip())[:64]
        if not cleaned:
            return
        if session.title_task is not None and not session.title_task.done():
            session.title_task.cancel()
        session.title_task = None
        session.auto_title_pending = False
        session.auto_title_question = None
        session.auto_title_attempts = 0
        if session.runtime_kind == "external":
            sid = session.session_id or (
                self._foreground_session.id
                if session.is_primary_local and self._foreground_session is not None
                else None
            )
            if sid:
                workspace = session.workspace

                async def _rename_external() -> None:
                    from zettcode.sdk.external_session import rename_foreground_session

                    try:
                        await asyncio.to_thread(rename_foreground_session, workspace, sid, cleaned)
                    except Exception as error:  # noqa: BLE001 - show inline save failure without mutating UI
                        self.flash(f"Could not save title: {describe_error(error)}", level="error")
                        return
                    session.title = cleaned
                    if workbench.active_session_key == session.key:
                        self._session_title = cleaned
                    self.flash(f"renamed to {cleaned}", level="info")
                    self._invalidate_workbench()

                session.title_task = asyncio.ensure_future(_rename_external())
                return
            session.title = cleaned
            if session.is_primary_local:
                self._foreground_draft_title = cleaned
            if session.driver is not None and hasattr(session.driver, "title"):
                session.driver.title = cleaned
            if workbench.active_session_key == session.key:
                self._session_title = cleaned
            self.flash(f"renamed to {cleaned}", level="info")
            self._invalidate_workbench()
            return
        session.title = cleaned
        if workbench.active_session_key == session.key:
            self._session_title = cleaned
        self.flash(f"renamed to {cleaned}", level="info")
        self._invalidate_workbench()
        if session.is_primary_local:
            rename = getattr(self, "rename_session", None)
            if callable(rename):

                async def _rename_primary() -> None:
                    try:
                        await rename(cleaned)
                    except Exception as error:  # noqa: BLE001 - show inline save failure
                        self.flash(f"Could not save title: {describe_error(error)}", level="error")

                asyncio.ensure_future(_rename_primary())
        elif session.runtime_kind == "native" and session.session_id:
            asyncio.ensure_future(self._workbench_rename_remote(session, cleaned))

    async def _workbench_rename_remote(self, session: TuiSessionState, title: str) -> None:
        sid = session.session_id
        workspace = session.workspace
        if not sid:
            return
        try:
            worker = await self._ensure_worker_pool().acquire(workspace)
            if session.session_id != sid:
                return
            await worker.request("POST", "/sessions/current/rename", {"title": title, "session_id": sid})
        except Exception as error:  # noqa: BLE001
            self.flash(f"Could not save title: {describe_error(error)}", level="error")

    async def _workbench_apply_compact_percent(
        self,
        session: TuiSessionState,
        percent: float,
        *,
        model_key: str,
        model_id: str = "",
        seq: int,
        previous: float | None = None,
    ) -> None:
        sid = session.session_id
        workspace = session.workspace
        if not sid:
            return
        try:
            worker = await self._ensure_worker_pool().acquire(workspace)
            if session.session_id != sid:
                return
            reply = await worker.request(
                "PATCH",
                "/settings",
                {"compact_percent": percent, "session_id": sid, "model": model_key},
            )
            body = reply.body if isinstance(reply.body, dict) else {}
            model_body = body.get("model")
            effective = percent
            response_name: str | None = None
            response_id: str | None = None
            if isinstance(model_body, dict):
                value = model_body.get("compact_percent")
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    effective = float(value)
                if isinstance(model_body.get("name"), str):
                    response_name = model_body["name"]
                if isinstance(model_body.get("model"), str):
                    response_id = model_body["model"]
            identified = response_name is not None or response_id is not None
            matches_target = (response_name is not None and response_name == model_key) or (
                response_id is not None and bool(model_id) and response_id == model_id
            )
            if identified and not matches_target:
                if session.compact_requests.get(model_key) == seq:
                    if previous is None:
                        session.compact_percents.pop(model_key, None)
                    else:
                        session.compact_percents[model_key] = previous
                self.flash(
                    f"Could not update compaction point: worker changed {response_name or response_id!r} instead of {model_key!r}",
                    level="error",
                )
                return
            if session.compact_requests.get(model_key) == seq:
                session.compact_percents[model_key] = effective
            unsaved = body.get("unsaved")
            if isinstance(unsaved, str) and unsaved:
                self.flash(f"Compaction set to {percent:g}% (not saved: {unsaved})", level="info")
            else:
                self.flash(f"Compaction threshold set to {percent:g}%", level="success")
        except Exception as error:  # noqa: BLE001
            if session.compact_requests.get(model_key) == seq:
                if previous is None:
                    session.compact_percents.pop(model_key, None)
                else:
                    session.compact_percents[model_key] = previous
            self.flash(f"Could not update compaction point: {describe_error(error)}", level="error")

    async def _workbench_side_question(self, session: TuiSessionState, question: str) -> None:
        """Stream a ``/btw`` side question into the shared :attr:`side_answer_panel`."""
        from time import monotonic

        from .widgets.side_answer import SideAnswer

        if not session.session_id:
            return
        # Cancel any prior side question on this session (both local task and server-side run).
        prev = session.side_task
        if prev is not None and not prev.done() and prev is not asyncio.current_task():
            prev.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(prev, timeout=1.5)
        answer = SideAnswer(question=question)
        session.side_answer = answer
        if self._workbench is not None and self._workbench.active_session_key == session.key:
            self.side_answer_panel.set_answer(answer)

        def _sync_panel() -> None:
            if self.side_answer_panel.answer is answer:
                if self.side_answer_panel.body.markdown.text != answer.body:
                    self.side_answer_panel.body.set_text(answer.body)
                self.side_answer_panel.refresh()

        async def _stream_side() -> None:
            sid = session.session_id or ""
            try:
                worker = await self._ensure_worker_pool().acquire(session.workspace)
                # Closing the stream cancels ONLY this /btw JSON-RPC request id via stdio cancel,
                # never sending a session-wide /runs/cancel that could kill an active main turn.
                async with contextlib.aclosing(worker.ask_side_question_stream(question, session_id=sid)) as stream:
                    async for event_name, payload in stream:
                        if session.side_answer is not answer:
                            answer.state = "stopped"
                            answer.activity = ""
                            answer.ended = monotonic()
                            _sync_panel()
                            break
                        kind = str(payload.get("type", event_name))
                        if kind == "text_delta":
                            text = str(payload.get("text", ""))
                            if text:
                                answer.body += text
                                answer.activity = "Writing answer"
                                _sync_panel()
                        elif kind in ("tool_started", "server_tool_started"):
                            call_id = str(payload.get("call_id", ""))
                            tool_name = str(payload.get("name", "tool"))
                            answer.tools[call_id] = tool_name
                            answer.activity = f"Running {tool_name}"
                            _sync_panel()
                        elif kind in ("tool_finished", "server_tool_finished"):
                            call_id = str(payload.get("call_id", ""))
                            answer.tools.pop(call_id, None)
                            answer.activity = "Waiting for model"
                            _sync_panel()
                        elif kind == "reasoning_started":
                            answer.activity = "Thinking"
                            _sync_panel()
                        elif kind == "reasoning_finished":
                            answer.activity = "Waiting for model"
                            _sync_panel()
                        elif kind == "model_stopped":
                            answer.state = "stopped"
                            answer.activity = str(payload.get("message") or payload.get("reason") or "").replace(
                                "_", " "
                            )
                            _sync_panel()
                        elif event_name == "result":
                            text = str(payload.get("text", ""))
                            if text and not answer.body:
                                answer.body = text
                            answer.state = "answered"
                            answer.activity = ""
                            answer.ended = monotonic()
                            _sync_panel()
                        elif event_name == "cancelled":
                            answer.state = "stopped"
                            answer.activity = ""
                            answer.ended = monotonic()
                            _sync_panel()
                        elif event_name == "error":
                            answer.state = "failed"
                            answer.activity = ""
                            answer.ended = monotonic()
                            answer.body = str(payload.get("message", "Side question failed"))
                            _sync_panel()
                if answer.ended is None:
                    answer.state = "answered"
                    answer.activity = ""
                    answer.ended = monotonic()
                    _sync_panel()
            except asyncio.CancelledError:
                answer.state = "stopped"
                answer.activity = ""
                answer.ended = monotonic()
                _sync_panel()
                raise
            except Exception as error:  # noqa: BLE001
                answer.state = "failed"
                answer.activity = ""
                answer.ended = monotonic()
                answer.body = describe_error(error)
                _sync_panel()
            finally:
                if session.side_task is asyncio.current_task():
                    session.side_task = None

        task = asyncio.create_task(_stream_side())
        session.side_task = task
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _workbench_export_remote(self, session: TuiSessionState, raw_path: str) -> None:
        sid = session.session_id
        workspace = session.workspace
        if not sid:
            return
        try:
            worker = await self._ensure_worker_pool().acquire(workspace)
            query = urlencode({"session_id": sid})
            reply = await worker.request("GET", f"/sessions/current/export?{query}")
            html = reply.body if isinstance(reply.body, str) else ""
            if not html:
                self.flash("Export returned empty output.", level="error")
                return
            if raw_path:
                target = Path(raw_path).expanduser()
                if not target.is_absolute():
                    target = workspace / target
            else:
                target = workspace / f"zettcode-{sid[:8]}.html"
            target.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(target.write_text, html, "utf-8")
            session.transcript.notice(f"Exported conversation to {target}")
        except Exception as error:  # noqa: BLE001
            session.transcript.error(f"Could not export session: {describe_error(error)}")
        self.app.request_layout()
        self._invalidate_workbench()

    async def _workbench_fork_remote(self, session: TuiSessionState) -> str | None:
        sid = session.session_id
        workspace = session.workspace
        if not sid:
            return None
        try:
            worker = await self._ensure_worker_pool().acquire(workspace)
            query = urlencode({"session_id": sid})
            reply = await worker.request("POST", f"/sessions/current/fork?{query}")
            body = reply.body if isinstance(reply.body, dict) else {}
            new_id = str(body.get("id", ""))
            if not new_id:
                self.flash("Fork failed: server did not return a session id.", level="error")
                return None
            from ..agent.workbench import TuiSessionState, native_session_bytes, native_session_key

            workbench = self._ensure_workbench()
            fork_key = native_session_key(new_id)
            title = str(body.get("title") or session.title or UNTITLED_SESSION)
            forked = TuiSessionState(
                key=fork_key,
                workspace=session.workspace,
                runtime_kind="native",
                session_id=new_id,
                model=session.model,
                effort=session.effort,
                mode=session.mode,
                bot_id=session.bot_id,
                title=title,
                status="unloaded",
                last_activity_at=time(),
                conversation_bytes=native_session_bytes(session.workspace, new_id, store=self._workbench_store()),
            )
            workbench.add_session(forked)
            self._request_activate(fork_key)
            self.flash(f"Forked into session {new_id[:8]}", level="success")
            return new_id
        except Exception as error:  # noqa: BLE001
            self.flash(f"Could not fork session: {describe_error(error)}", level="error")
            return None

    def _workbench_continue_remote(self, session: TuiSessionState) -> None:
        if session.runtime_kind != "native":
            self.flash("/continue is only supported for native ZettCode sessions.", level="info")
            return
        from ..agent.session_driver import NativeServerDriver

        if session.driver is None or not isinstance(session.driver, NativeServerDriver):
            session.driver = self._build_native_driver(session)
        driver = session.driver
        assert isinstance(driver, NativeServerDriver)
        session.status = "starting"
        session.turn_started_at = time()
        session.last_activity_at = session.turn_started_at
        session.activity_estimated = False
        self._busy = True
        self._activity = Activity.RUNNING
        self.app.scheduler.animate("activity", active=True)

        async def _resume() -> None:
            try:
                await driver.resume_turn()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                session.transcript.error(describe_error(error))
                self._on_driver_finished(session.key, False, "failed", None)

        session.run_task = asyncio.ensure_future(_resume())
        self._ensure_inbox_watch(session.workspace)
        self._invalidate_workbench()

    async def _workbench_compact_remote(self, session: TuiSessionState) -> None:
        if session.runtime_kind != "native":
            session.transcript.notice("/compact is available for native ZettCode sessions.")
            return
        if session.locked:
            session.transcript.error("Session is open in another ZettCode process (read-only).")
            return
        sid = session.session_id
        workspace = session.workspace
        if not sid:
            session.transcript.notice("Nothing to compact yet.")
            return
        session.transcript.start_compaction()
        session.status = "working"
        if self._workbench is not None and self._workbench.active_session_key == session.key:
            self._busy = True
            self._activity = Activity.RUNNING
            self._note = "/compact …"
            self.app.scheduler.animate("activity", active=True)
        self.app.request_layout()
        self._invalidate_workbench()
        completed = False
        try:
            await self.wait_for_frame()
            worker = await self._ensure_worker_pool().acquire(workspace)
            if (session.model or session.effort or session.permission) and callable(
                getattr(worker, "patch_settings", None)
            ):
                await worker.patch_settings(
                    session_id=sid,
                    model=session.model,
                    effort=session.effort,
                    permission=session.permission,
                )
            query = urlencode({"session_id": sid})
            reply = await worker.request("POST", f"/sessions/current/compact?{query}", timeout=None)
            body = reply.body if isinstance(reply.body, dict) else {}
            if body.get("applied"):
                summary = str(body.get("summary") or "").strip()
                if summary:
                    session.transcript.append_compaction(summary)
                session.transcript.complete_compaction()
                session.transcript.notice(
                    f"Compacted: compressed {body.get('compressed', 0)} messages, kept {body.get('kept', 0)}."
                )
                with contextlib.suppress(Exception):
                    current_fn = getattr(worker, "current_session", None)
                    info = await current_fn(sid) if callable(current_fn) else None
                    raw_usage = info.get("usage") if isinstance(info, dict) else None
                    if isinstance(raw_usage, dict):
                        from ..agent.session_driver import _usage_from_dict

                        session.usage = _usage_from_dict(raw_usage)
                        if self._workbench is not None and self._workbench.active_session_key == session.key:
                            self._usage = session.usage
            else:
                session.transcript.complete_compaction()
                session.transcript.notice(
                    "Nothing compacted — only turns before the latest turn can be summarized (when the summary is smaller)."
                )
            completed = True
        except asyncio.CancelledError:
            session.transcript.complete_compaction("Compacting stopped")
            raise
        except Exception as error:  # noqa: BLE001
            session.transcript.complete_compaction()
            session.transcript.error(f"/compact: {describe_error(error)}")
        finally:
            session.status = "idle"
            if self._workbench is not None and self._workbench.active_session_key == session.key:
                self._busy = False
                self._activity = Activity.READY
                self._note = None
                self.app.scheduler.animate("activity", active=False)
            self._settle_session_queues(session, completed=completed, turn=False)
            self.app.request_layout()
            self._invalidate_workbench()

    def _steer_secondary_now(self, session: TuiSessionState, item: FollowUp) -> bool:
        """Queue and send one steering message or prompt command on an active secondary session."""
        if session.runtime_kind != "native" or session.driver is None:
            return False
        if item.command:
            from zettcode.plugin_api.commands import CommandContext

            from .secondary_host import SecondaryCommandHost

            command, argument = self._lookup(item.text)
            if command is None or command.build_prompt is None:
                return False
            cmd_host = SecondaryCommandHost(self, session)
            try:
                built = command.build_prompt(
                    CommandContext(argument=argument, ui=cmd_host, host=cmd_host, draft=item.text)
                )
            except Exception as error:  # noqa: BLE001
                session.transcript.error(f"{command.name}: {describe_error(error)}")
                self.app.request_layout()
                return False
            if not built.prompt.strip():
                return False
            steer_text = built.prompt
            self._queue_steering(item.text, steer_text, (item.text,), command=True)
            session.steering_sent = self._steering_sent
            if built.notification:
                self.notify(built.notification, level="success")
            asyncio.ensure_future(self._steer_secondary(session, steer_text, item))
            return True

        parts = mention_parts(item.parts, self._mentions_for_workspace(session.workspace))
        if carries_image(parts):
            chosen_model = self._session_model_info(session)
            if chosen_model is not None and not chosen_model.multimodal:
                session.transcript.error(f"{chosen_model.name} does not take images")
                self.app.invalidate()
                return False
        self._queue_steering(item.text, item.text, parts)
        session.steering_sent = self._steering_sent
        asyncio.ensure_future(self._steer_secondary(session, item.text, item, parts=parts))
        return True

    async def _steer_secondary(
        self,
        session: TuiSessionState,
        steer_text: str,
        item: FollowUp,
        *,
        parts: Sequence[PromptPart] = (),
    ) -> None:
        adopted: str | None = None
        if session.driver is not None:
            try:
                adopted = await session.driver.steer(steer_text, parts)
            except Exception as error:  # noqa: BLE001 - fall back to follow-up so the message is never lost
                logger.warning("workbench.steer_failed", extra={"session": session.key, "reason": str(error)})
                adopted = None
        is_active = self._workbench is not None and self._workbench.active_session_key == session.key
        if adopted is not None:
            if adopted != steer_text:
                for idx, (key, meta_item) in enumerate(session.steering_meta):
                    if key == steer_text and meta_item == item:
                        session.steering_meta[idx] = (adopted, meta_item)
                        break
            return
        # Steer was rejected or failed: pull it out of steering and queue as a follow-up so it is never lost.
        removed = False
        for idx, (key, meta_item) in enumerate(session.steering_meta):
            if key == steer_text and meta_item == item:
                del session.steering_meta[idx]
                if idx < len(session.steering):
                    del session.steering[idx]
                removed = True
                break
        if not removed:
            return
        if is_active:
            self._steering_sent = max(0, self._steering_sent - 1)
            session.steering_sent = self._steering_sent
            self.steering.set_messages(self._steering)
        else:
            session.steering_sent = max(0, session.steering_sent - 1)
        if is_active:
            session.follow_up_selected = self._follow_up_selected
            session.editing_slot = self._editing_slot
        session.follow_ups.insert(0, item)
        if session.follow_up_selected is not None:
            session.follow_up_selected += 1
        if session.editing_slot is not None:
            session.editing_slot += 1
        session.transcript.notice("could not steer — queued as a follow-up")
        if is_active:
            self._follow_up_selected = session.follow_up_selected
            self._editing_slot = session.editing_slot
            self._sync_follow_ups()
            self.app.request_layout()
        self._invalidate_workbench()

    def _drop_session_steering(self, session: TuiSessionState, text: str) -> FollowUp | None:
        """Remove one adopted or interrupted steering message from ``session``."""
        index: int | None = None
        for idx, value in enumerate(session.steering):
            key = session.steering_meta[idx][0] if idx < len(session.steering_meta) else value
            if key == text or value == text:
                index = idx
                break
        if index is None:
            return None
        item = session.steering_meta[index][1] if index < len(session.steering_meta) else None
        del session.steering[index]
        if index < len(session.steering_meta):
            del session.steering_meta[index]
        if self._workbench is not None and self._workbench.active_session_key == session.key:
            self.steering.set_messages(self._steering)
            self.app.request_layout()
            self.app.invalidate()
        return item

    def _settle_session_queues(self, session: TuiSessionState, *, completed: bool, turn: bool) -> None:
        """Settle unread steering and held follow-ups for ``session`` after a turn ends."""
        from .followups import FollowUp

        is_active = self._workbench is not None and self._workbench.active_session_key == session.key
        if is_active:
            session.follow_up_selected = self._follow_up_selected
            session.follow_ups_held = self._follow_ups_held
            session.editing_slot = self._editing_slot
            session.steering_sent = self._steering_sent

        unread = [
            session.steering_meta[idx][1] if idx < len(session.steering_meta) else FollowUp(value, (value,))
            for idx, value in enumerate(session.steering)
        ]
        session.steering_sent = 0
        session.steering.clear()
        session.steering_meta.clear()
        if completed and turn:
            session.follow_ups_held = False
        if completed:
            if unread:
                session.follow_ups[:0] = unread
                if session.follow_up_selected is not None:
                    session.follow_up_selected += len(unread)
                if session.editing_slot is not None:
                    session.editing_slot += len(unread)
        else:
            if unread:
                noun = "steering message was" if len(unread) == 1 else "steering messages were"
                notice = (
                    f"{len(unread)} {noun} never read by the agent and "
                    f"{'is' if len(unread) == 1 else 'are'} back in the draft"
                )
                if is_active:
                    self._return_to_draft([(item.text, item.parts) for item in unread], notice)
                else:
                    restored = "\n\n".join(item.text for item in unread)
                    session.draft = f"{session.draft}\n\n{restored}" if session.draft.strip() else restored
                    session.transcript.notice(notice)
            if session.follow_ups:
                session.follow_ups_held = True
                held = len(session.follow_ups)
                noun = "follow-up is" if held == 1 else "follow-ups are"
                session.transcript.notice(f"{held} {noun} held and will be sent after your next reply completes")

        if is_active:
            self._follow_up_selected = session.follow_up_selected
            self._follow_ups_held = session.follow_ups_held
            self._editing_slot = session.editing_slot
            self._steering_sent = session.steering_sent
            self.steering.set_messages(self._steering)
            self._sync_follow_ups()
            self.app.request_layout()

    def _attach_inbox_watch(self, workspace: Path, worker: Any) -> None:
        """Start broker inbox streaming on ``worker`` whenever a workspace worker starts or respawns."""
        norm = workspace.expanduser().resolve()
        if self._workbench_inbox_workers.get(norm) is worker:
            return
        start_fn = getattr(worker, "start_inbox_watch", None)
        if not callable(start_fn):
            return
        self._workbench_inbox_workers[norm] = worker

        def _on_closed() -> None:
            if self._workbench_inbox_workers.get(norm) is worker:
                self._workbench_inbox_workers.pop(norm, None)

        start_fn(
            lambda sid, msg: self._on_worker_inbox_message(norm, sid, msg),
            on_closed=_on_closed,
        )

    def _ensure_inbox_watch(self, workspace: Path) -> None:
        if self._worker_pool is None:
            return
        norm = workspace.expanduser().resolve()
        worker = self._worker_pool.get(norm)
        if worker is None:
            return
        self._attach_inbox_watch(norm, worker)

    def _on_worker_inbox_message(self, workspace: Path, session_id: str, msg: dict[str, Any]) -> None:
        del workspace
        workbench = self._workbench
        if workbench is None:
            return
        from ..agent.session_driver import NativeServerDriver
        from ..agent.workbench import native_session_key

        key = native_session_key(session_id)
        session = workbench.sessions.get(key)
        if session is None or not isinstance(session.driver, NativeServerDriver):
            return
        if session.is_working or session.is_attention or (session.run_task is not None and not session.run_task.done()):
            return
        msg_id = str(msg.get("id", ""))
        sender = str(msg.get("sender", "peer"))
        sender_id = str(msg.get("sender_id", ""))
        via = str(msg.get("via", "agent"))
        hops = int(msg.get("hops", 1) or 1)
        group = str(msg.get("group", ""))
        text = str(msg.get("text", ""))
        if not msg_id:
            return
        session.status = "starting"
        session.turn_started_at = time()
        session.last_activity_at = session.turn_started_at
        session.activity_estimated = False
        driver = session.driver

        async def _run_msg() -> None:
            try:
                await driver.run_broker_message(
                    msg_id, sender, text, sender_id=sender_id, via=via, hops=hops, group=group
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                session.transcript.error(describe_error(error))
                self._on_driver_finished(session.key, False, "failed", None)

        session.run_task = asyncio.ensure_future(_run_msg())
        self._invalidate_workbench()

    async def _drain_secondary_inbox(self, session: TuiSessionState) -> None:
        """Check for any broker messages that arrived while ``session`` was busy."""
        if (
            session.runtime_kind != "native"
            or not session.session_id
            or session.is_working
            or session.is_attention
            or (session.run_task is not None and not session.run_task.done())
            or self._worker_pool is None
        ):
            return
        worker = self._worker_pool.get(session.workspace)
        if worker is None:
            return
        try:
            query = urlencode({"session_id": session.session_id})
            reply = await worker.request("GET", f"/messages?{query}", timeout=5.0)
        except Exception:  # noqa: BLE001
            return
        body = reply.body if isinstance(reply.body, dict) else {}
        messages = body.get("messages") or []
        if messages and isinstance(messages[0], dict):
            self._on_worker_inbox_message(session.workspace, session.session_id, messages[0])

    def _workbench_cancel_active(self) -> bool:
        """Cancel ONLY the currently visible secondary session; returns ``True`` if handled."""
        workbench = self._workbench
        if workbench is None:
            return False
        session = workbench.active_session()
        if session is None or session.is_primary_local:
            return False
        if session.side_task is not None and not session.side_task.done():
            session.side_task.cancel()
            return True
        if session.command_task is not None and not session.command_task.done():
            session.command_task.cancel()
            return True
        if session.driver is not None and session.is_working:
            asyncio.ensure_future(session.driver.cancel())
            return True
        if session.is_attention:
            if session.pending_approval is not None and session.driver is not None:
                asyncio.ensure_future(session.driver.resolve_approval(session.pending_approval, approve=False))
            elif session.pending_question is not None and session.driver is not None:
                asyncio.ensure_future(session.driver.resolve_question(session.pending_question, answer=None))
            return True
        return False

    def _workbench_close_session(self, session_key: str) -> None:
        """Detach (deactivate & release the OS session lock) without hiding or deleting the session."""
        workbench = self._workbench
        if workbench is None:
            return
        session = workbench.sessions.get(session_key)
        if session is None:
            return
        if session.is_primary_local:
            if self._primary_is_busy():
                self.flash("Wait for the active turn to finish or cancel it before detaching", level="info")
                return
            asyncio.ensure_future(self._release_primary_session(session_key))
            return
        if session.is_working or session.is_attention:
            dialog = ConfirmDialog(
                f"Cancel active run and release lock on {session.title!r}?",
                title="Detach active session",
                tone="warning",
                actions=[
                    ConfirmAction(
                        "Cancel run & detach", lambda: self._confirm_close_session(session_key), tone="danger"
                    ),
                    ConfirmAction("Keep", self.close_page),
                ],
                on_cancel=self.close_page,
            )
            self.app.push_screen(Screen(centered(dialog, scrim=True), name=PAGE_SCREEN, modal=True))
            return
        if session.session_id is None:
            # An unsaved draft with unsent text is the reader's work: confirm before it disappears.
            is_active = workbench.active_session_key == session_key
            draft = self.composer.text if is_active else session.draft
            follow_ups = self._follow_ups if is_active else session.follow_ups
            steering = self._steering if is_active else session.steering
            if draft.strip() or follow_ups or steering or session.queued_commands:
                dialog = ConfirmDialog(
                    f"Discard unsaved draft {session.title!r} and its unsent text?",
                    title="Discard draft",
                    tone="warning",
                    actions=[
                        ConfirmAction("Discard", lambda: self._confirm_close_session(session_key), tone="danger"),
                        ConfirmAction("Keep", self.close_page),
                    ],
                    on_cancel=self.close_page,
                )
                self.app.push_screen(Screen(centered(dialog, scrim=True), name=PAGE_SCREEN, modal=True))
                return
        self._finish_close_session(session_key)

    def _confirm_close_session(self, session_key: str) -> None:
        self.close_page()
        self._finish_close_session(session_key)

    async def _release_primary_session(self, session_key: str) -> None:
        """Release the primary session's OS lock by moving primary to a fresh session while keeping the old row visible."""
        from ..agent.workbench import TuiSessionState

        workbench = self._workbench
        if workbench is None:
            return
        session = workbench.sessions.get(session_key)
        if session is None or not session.is_primary_local:
            return
        if self._primary_is_busy():
            self.flash("Wait for the active turn to finish or cancel it before detaching", level="info")
            return
        old_sid = session.session_id
        old_ws = session.workspace.expanduser().resolve()
        old_title = session.title
        old_mode = session.mode
        old_bot_id = session.bot_id
        old_kind = session.runtime_kind
        old_harness = session.harness_id
        old_model = session.model
        old_effort = session.effort
        old_pinned = session.pinned
        old_activity = session.last_activity_at
        # A detach releases the lock; it must not throw away what the reader typed or queued. The reset below
        # discards the primary's unsent state, so carry it over to the detached row.
        if self._visible_is_primary():
            old_draft = self.composer.text
            old_draft_images = dict(self.composer.images)
            old_draft_pastes = dict(self.composer.pastes)
            old_follow_ups = list(self._follow_ups)
            old_follow_up_selected = self._follow_up_selected
            old_follow_ups_held = self._follow_ups_held
            old_editing_slot = self._editing_slot
            old_steering = list(self._steering)
            old_steering_meta = list(self._steering_meta)
            old_steering_sent = self._steering_sent
        else:
            old_draft = session.draft
            old_draft_images = dict(session.draft_images)
            old_draft_pastes = dict(session.draft_pastes)
            old_follow_ups = list(session.follow_ups)
            old_follow_up_selected = session.follow_up_selected
            old_follow_ups_held = session.follow_ups_held
            old_editing_slot = session.editing_slot
            old_steering = list(session.steering)
            old_steering_meta = list(session.steering_meta)
            old_steering_sent = session.steering_sent

        if old_kind == "external" and self._foreground_choice is not None:
            leave_fg = getattr(self, "_leave_foreground", None)
            if callable(leave_fg):
                leave_fg()
            else:
                self._foreground_choice = None
                self._foreground_session = None
            await self._reset_primary_to_new_session(
                switch_to_primary=self._visible_is_primary(), start_new_session=True, discard_old_state=True
            )
        else:
            persistence = getattr(getattr(getattr(self.client, "_agent", None), "runtime", None), "persistence", None)
            has_data = False
            if old_sid and persistence is not None:
                with contextlib.suppress(ValueError, OSError):
                    folder = persistence.session_dir(old_sid)
                    has_data = folder.is_dir() and any(entry.name != "session.lock" for entry in folder.iterdir())
            if not has_data:
                self.flash("Session is already idle with no saved history to detach", level="info")
                return
            await self._reset_primary_to_new_session(
                switch_to_primary=self._visible_is_primary(), start_new_session=True, discard_old_state=True
            )

        # Keep the detached saved session visible in the sidebar as an unloaded (unlocked) entry.
        if old_sid and session_key not in workbench.sessions:
            detached = TuiSessionState(
                key=session_key,
                workspace=old_ws,
                session_id=old_sid,
                runtime_kind=old_kind,
                harness_id=old_harness,
                mode=old_mode,
                bot_id=old_bot_id,
                model=old_model,
                effort=old_effort,
                title=old_title,
                transcript=self._new_secondary_transcript(),
                status="unloaded",
                last_activity_at=old_activity,
                pinned=old_pinned,
                is_primary_local=False,
                draft=old_draft,
                draft_images=old_draft_images,
                draft_pastes=old_draft_pastes,
                follow_ups=old_follow_ups,
                follow_up_selected=old_follow_up_selected,
                follow_ups_held=old_follow_ups_held,
                editing_slot=old_editing_slot,
                steering=old_steering,
                steering_meta=old_steering_meta,
                steering_sent=old_steering_sent,
            )
            workbench.add_session(detached)
            if old_pinned:
                workbench.pinned_session_keys.add(detached.key)
            if old_bot_id and old_bot_id in workbench.bots:
                workbench.bots[old_bot_id].session_key = detached.key
        self._save_workbench()
        self._sync_right_panel()
        self._invalidate_workbench()
        self.flash(f"Detached {old_title!r} (lock released)", level="info")

    def _finish_close_session(self, session_key: str) -> None:
        workbench = self._workbench
        if workbench is None or session_key in self._pending_delete_keys:
            return
        session = workbench.sessions.get(session_key)
        if session is None:
            return
        was_active = workbench.active_session_key == session_key
        if session.session_id is None:
            # Unsaved draft with nothing on disk: remove it cleanly.
            removed = workbench.remove_session(session_key, hide_only=False)
            if removed is not None:
                asyncio.ensure_future(self._cleanup_removed_session(removed))
        else:
            # Persisted session: reserve before switching/detaching so clicks or submits cannot hit a closing driver.
            self._pending_delete_keys.add(session_key)
            if was_active and self._primary_session_key is not None:
                if (primary := workbench.sessions.get(self._primary_session_key)) is not None:
                    self._switch_active_view(primary)
            asyncio.ensure_future(self._detach_secondary_session(session))
            self._save_workbench()
            self._invalidate_workbench()
            self.flash(f"Detached {session.title!r} (lock released)", level="info")
            return
        if was_active and self._primary_session_key is not None:
            if (primary := workbench.sessions.get(self._primary_session_key)) is not None:
                self._switch_active_view(primary)
        self._save_workbench()
        self._invalidate_workbench()

    async def _detach_secondary_session(self, session: TuiSessionState) -> None:
        """Stop active tasks on a secondary session, close its driver/slot to release the OS lock, and mark unloaded."""
        # A detach voids any activation still waiting on this session, exactly as a delete does.
        self._workbench_activate_seq += 1
        try:
            await self._cleanup_removed_session(session)
            session.driver = None
            session.status = "unloaded"
            session.locked = False
            session.pending_approval = None
            session.pending_question = None
            session.unread = False
        finally:
            self._pending_delete_keys.discard(session.key)
        self._sync_right_panel()
        self._invalidate_workbench()

    async def _cleanup_removed_session(self, removed: TuiSessionState) -> None:
        current = asyncio.current_task()
        # Cancelling a run can finish through the driver's own callback and spawn the next queued item, so sweep
        # again until nothing new is running: a task created behind the sweep would outlive the session.
        for _ in range(3):
            pending = [
                task
                for task in (
                    removed.load_task,
                    removed.side_task,
                    removed.command_task,
                    removed.run_task,
                    removed.title_task,
                    removed.external_history_task,
                )
                if task is not None and not task.done() and task is not current
            ]
            if not pending:
                break
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                    await asyncio.wait_for(task, timeout=1.5)
        # A load that was still running would otherwise finish after the detach and reopen the session.
        removed.load_task = None
        if removed.driver is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(removed.driver.close(), timeout=2.0)
        elif removed.runtime_kind == "native" and removed.session_id and self._worker_pool is not None:
            worker = self._worker_pool.get(removed.workspace.expanduser().resolve())
            if worker is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(worker.close_session(removed.session_id), timeout=2.0)

    def _workbench_delete_session(self, session_key: str) -> None:
        workbench = self._workbench
        if workbench is None:
            return
        session = workbench.sessions.get(session_key)
        if session is None:
            return
        if session.is_primary_local and self._primary_is_busy():
            self.flash("Wait for the active turn to finish or cancel it before deleting", level="info")
            return
        if session.locked or (session.is_primary_local and getattr(self.client.session, "locked", False)):
            self.flash("This session is open in another ZettCode process and cannot be deleted", level="error")
            return
        prompt = (
            f"Cancel active run and permanently delete {session.title!r}?"
            if (session.is_working or session.is_attention)
            else f"Permanently delete session {session.title!r} and its saved history?"
        )
        dialog = ConfirmDialog(
            prompt,
            title="Delete session",
            tone="danger",
            actions=[
                ConfirmAction("Delete", lambda: self._confirm_delete_session(session_key), tone="danger"),
                ConfirmAction("Cancel", self.close_page),
            ],
            on_cancel=self.close_page,
        )
        self.app.push_screen(Screen(centered(dialog, scrim=True), name=PAGE_SCREEN, modal=True))

    def _confirm_delete_session(self, session_key: str) -> None:
        self.close_page()
        asyncio.ensure_future(self._finish_delete_session(session_key))

    async def _finish_delete_session(self, session_key: str) -> None:
        from zettcode.sdk.errors import SessionBusyError, SessionLockedError, SessionNotFoundError
        from zettcode.sdk.external_session import delete_foreground_session

        workbench = self._workbench
        if workbench is None or session_key in self._pending_delete_keys:
            return
        session = workbench.sessions.get(session_key)
        if session is None:
            return
        title = session.title
        sid = session.session_id
        ws = session.workspace.expanduser().resolve()
        runtime_kind = session.runtime_kind

        if session.is_primary_local:
            if self._primary_is_busy():
                self.flash("Wait for the active turn to finish or cancel it before deleting", level="info")
                return
            self._pending_delete_keys.add(session_key)
            expected_fg = self._foreground_choice
            expected_epoch = getattr(self.client, "_session_epoch", 0)
            was_primary_visible = self._visible_is_primary()
            before_act_seq = self._workbench_activate_seq
            try:
                if runtime_kind == "external" and expected_fg is not None:
                    # Verify & delete external foreground journal first so lock/IO errors leave primary untouched.
                    if sid:
                        with contextlib.suppress(SessionNotFoundError):
                            await asyncio.to_thread(delete_foreground_session, ws, sid)
                    # Only clear foreground & reset if the user didn't switch sessions while deletion awaited.
                    if self._foreground_choice is expected_fg and getattr(self._foreground_session, "id", None) == sid:
                        leave_fg = getattr(self, "_leave_foreground", None)
                        if callable(leave_fg):
                            leave_fg()
                        else:
                            self._foreground_choice = None
                            self._foreground_session = None
                        keep_focus = was_primary_visible and self._workbench_activate_seq == before_act_seq
                        await self._reset_primary_to_new_session(switch_to_primary=keep_focus, discard_old_state=True)
                else:
                    # Stop side question before deleting; `sessions.delete` validates & rolls back on failure.
                    stop_side = getattr(self, "_stop_primary_side_answer", None)
                    if callable(stop_side):
                        await stop_side()
                    deleted_switched = False
                    if sid:
                        try:
                            await self.client.sessions.delete(sid)
                            deleted_switched = True
                        except SessionNotFoundError:
                            deleted_switched = False
                    after_epoch = getattr(self.client, "_session_epoch", 0)
                    still_target = self._foreground_choice is None and (
                        self.client.session.id == sid or (deleted_switched and after_epoch == expected_epoch + 1)
                    )
                    if still_target:
                        keep_focus = was_primary_visible and self._workbench_activate_seq == before_act_seq
                        await self._reset_primary_to_new_session(
                            switch_to_primary=keep_focus,
                            start_new_session=(self.client.session.id == sid),
                            discard_old_state=True,
                        )
            except (SessionBusyError, SessionLockedError, OSError) as error:
                self.flash(f"Could not delete session: {describe_error(error)}", level="error")
                return
            finally:
                self._pending_delete_keys.discard(session_key)
            self._deleted_session_keys.add(session_key)
            if session_key != self._primary_session_key:
                workbench.sessions.pop(session_key, None)
            workbench.hidden_keys.discard(session_key)
            workbench.pinned_session_keys.discard(session_key)
            if sid and self._on_session_deleted_callback is not None:
                with contextlib.suppress(Exception):
                    self._on_session_deleted_callback(sid, ws)
            self._save_workbench()
            self._invalidate_workbench()
            self.flash(f"Deleted session {title!r}", level="info")
            return

        if session.locked:
            self.flash("This session is open in another ZettCode process and cannot be deleted", level="error")
            return
        self._pending_delete_keys.add(session_key)
        # If the user is currently viewing the session being deleted, switch to primary BEFORE awaiting cleanup/delete
        # so they cannot submit into a closing session and won't be yanked back if they switch to a third session.
        if workbench.active_session_key == session_key and self._primary_session_key is not None:
            if (primary := workbench.sessions.get(self._primary_session_key)) is not None:
                self._switch_active_view(primary)
        try:
            await self._cleanup_removed_session(session)
            session.driver = None
            if sid:
                try:
                    if runtime_kind == "external":
                        with contextlib.suppress(SessionNotFoundError):
                            await asyncio.to_thread(delete_foreground_session, ws, sid)
                    else:
                        await self._delete_native_session_on_disk(sid, ws, suppress_missing=True)
                except (SessionBusyError, SessionLockedError, OSError) as error:
                    # Reset cleanly to unloaded so re-activating rebuilds a fresh driver instead of hitting a closed one.
                    session.status = "unloaded"
                    session.pending_approval = None
                    session.pending_question = None
                    self._invalidate_workbench()
                    self.flash(f"Could not delete session: {describe_error(error)}", level="error")
                    return
        finally:
            self._pending_delete_keys.discard(session_key)

        still_active = workbench.active_session_key == session_key
        self._deleted_session_keys.add(session_key)
        workbench.remove_session(session_key, hide_only=False)
        workbench.hidden_keys.discard(session_key)
        workbench.pinned_session_keys.discard(session_key)
        if sid and self._on_session_deleted_callback is not None:
            with contextlib.suppress(Exception):
                self._on_session_deleted_callback(sid, ws)
        if still_active and self._primary_session_key is not None:
            if (primary := workbench.sessions.get(self._primary_session_key)) is not None:
                self._switch_active_view(primary)
        self._save_workbench()
        self._sync_right_panel()
        self._invalidate_workbench()
        self.flash(f"Deleted session {title!r}", level="info")

    def _ordered_visible_sessions(self) -> list[TuiSessionState]:
        workbench = self._ensure_workbench()
        ordered: list[TuiSessionState] = []
        if not workbench.bots_section_collapsed:
            bot_sessions = workbench.bot_sessions()
            for bot in workbench.ordered_bots():
                linked = bot_sessions.get(bot.bot_id)
                if linked is not None:
                    ordered.append(linked)
        if not workbench.workspaces_section_collapsed:
            for ws in workbench.ordered_workspaces():
                if workbench.workspaces[ws].collapsed:
                    continue
                visible, _ = workbench.visible_sessions(ws)
                ordered.extend(visible)
        return ordered

    def _workbench_quick_switch(self, index: int) -> None:
        """Jump to the Nth (1-based) visible session across workspaces (``Alt+1..9``)."""
        ordered = self._ordered_visible_sessions()
        if 0 <= index - 1 < len(ordered):
            asyncio.ensure_future(self._workbench_activate(ordered[index - 1].key))

    def _workbench_step_session(self, delta: int) -> None:
        """Cycle active session forward/backward across visible sessions (``Ctrl+Shift+←`` / ``Ctrl+Shift+→``)."""
        workbench = self._ensure_workbench()
        ordered = self._ordered_visible_sessions()
        if not ordered:
            return
        current = workbench.active_session_key
        pos = next((idx for idx, item in enumerate(ordered) if item.key == current), 0)
        target = ordered[(pos + delta) % len(ordered)]
        asyncio.ensure_future(self._workbench_activate(target.key))

    def _workbench_jump_attention(self) -> None:
        """Jump straight to the next background session waiting on approval or unread (``Ctrl+X !``)."""
        workbench = self._ensure_workbench()
        target = workbench.next_attention_or_unread()
        if target is None:
            self.flash("No background sessions waiting or unread", level="info")
            return
        asyncio.ensure_future(self._workbench_activate(target.key))

    def _workbench_quick_palette(self) -> None:
        """Open fuzzy search over workspaces and sessions, or add a workspace (``Ctrl+K``)."""
        from zettcode.tui import ListItem, ListPage

        workbench = self._ensure_workbench()
        labels = workbench.workspace_labels()
        bot_sessions = workbench.bot_sessions()
        items: list[ListItem] = []
        for bot in workbench.ordered_bots():
            linked = bot_sessions.get(bot.bot_id)
            if linked is not None:
                ws_label = labels.get(bot.workspace, bot.workspace.name or str(bot.workspace))
                items.append(ListItem(linked.key, f"Bot · {bot.name} ({ws_label})", linked.status))
        for ws in workbench.ordered_workspaces():
            ws_label = labels.get(ws, str(ws))
            for session in workbench.ordered_sessions(ws):
                tag = f"[{session.harness_id}] " if session.harness_id else ""
                items.append(ListItem(session.key, f"{ws_label} · {tag}{session.title}", session.status))
        items.append(ListItem("__add__", "+ Add workspace directory", "Register a new folder in the sidebar"))

        def _choose(value: object) -> None:
            self.close_page()
            if value == "__add__":
                self._workbench_prompt_add_workspace()
            elif isinstance(value, str):
                asyncio.ensure_future(self._workbench_activate(value))

        chord = format_keybind(self._keybinds.get("workbench_chord", "ctrl_x"))
        step_hint = f"{chord} [/] step {SEPARATOR} {chord} n new" if chord != "(unbound)" else "↑↓ select"
        page = ListPage(
            items,
            title="Switch workspace or session",
            footer=f"enter/click select {SEPARATOR} {step_hint} {SEPARATOR} esc back",
            on_select=_choose,
            on_cancel=self.close_page,
        )
        self.app.push_screen(Screen(bottom_panel(page, rows=16), name=PAGE_SCREEN, modal=True))

    def _workbench_has_live_runs(self) -> int:
        count = 1 if self._primary_running else 0
        if self._workbench is None:
            return count
        return sum(
            1
            for s in self._workbench.sessions.values()
            if (s.is_primary_local and self._primary_running)
            or (not s.is_primary_local and (s.is_working or s.is_attention))
        )

    def _workbench_confirm_exit(self) -> bool:
        """Return ``True`` if a confirmation dialog was opened instead of exiting immediately."""
        if self._workbench_quit_confirming:
            return False
        live = self._workbench_has_live_runs()
        # Single foreground primary session keeps existing instant Ctrl-D behavior unless multiple/bg runs exist.
        if live == 0 or (self._workbench is None and self._primary_running):
            return False
        if live == 1 and self._visible_is_primary() and self._primary_running and self._workbench is None:
            return False
        if self._workbench is None:
            return False
        bg_or_multi = sum(1 for s in self._workbench.sessions.values() if s.is_working or s.is_attention)
        if bg_or_multi == 0:
            return False

        def _proceed() -> None:
            self._workbench_quit_confirming = True
            self.close_page()
            self.app.exit()

        dialog = ConfirmDialog(
            f"{bg_or_multi} active session(s) running.\nCancel them and exit?",
            title="Exit ZettCode",
            tone="warning",
            actions=[
                ConfirmAction("Cancel runs & exit", _proceed, tone="danger"),
                ConfirmAction("Stay", self.close_page),
            ],
            on_cancel=self.close_page,
        )
        self.app.push_screen(Screen(centered(dialog, scrim=True), name=PAGE_SCREEN, modal=True))
        return True

    def _workbench_badge(self) -> TextLine:
        """Header status pill summarizing background sessions when multiple exist."""
        if self._workbench is None:
            return TextLine(())
        attn, work, unread = self._workbench.global_summary()
        if not (attn or work or unread) and len(self._workbench.sessions) <= 1:
            return TextLine(())
        theme = self.app.theme
        icons = current_icons()
        spans: list[Span] = []
        parts: list[tuple[str, str]] = []
        if attn:
            parts.append((f"{attn}{icons.attention}", theme.warning))
        if work:
            parts.append((f"{work}{icons.working}", theme.accent))
        if unread:
            parts.append((f"{unread}{icons.session_unread}", theme.addition))
        chord = format_keybind(self._keybinds.get("workbench_chord", "ctrl_x"))
        focus_key = format_keybind(self._keybinds.get("toggle_sidebar_focus", "backtab"))
        toggle_key = format_keybind(self._keybinds.get("toggle_sidebar", "ctrl_backslash"))
        sidebar_key = focus_key if focus_key != "(unbound)" else (toggle_key if toggle_key != "(unbound)" else "")
        if not parts and not self._sidebar_shown_now():
            bits = []
            count = len(self._workbench.sessions)
            noun = "session" if count == 1 else "sessions"
            if sidebar_key:
                bits.append(f"{sidebar_key} {count} {noun}")
            else:
                bits.append(f"{count} {noun}")
            if chord != "(unbound)":
                bits.append(f"{chord} k switch")
            return TextLine((Span(" · ".join(bits), Style(foreground=theme.muted)),))
        for idx, (text, color) in enumerate(parts):
            if idx:
                spans.append(Span(" ", Style(foreground=theme.muted)))
            spans.append(Span(text, Style(foreground=color, bold=True)))
        if (attn or unread) and chord != "(unbound)":
            spans.append(Span(f" {chord} !", Style(foreground=theme.muted)))
        if not self._sidebar_shown_now() and sidebar_key:
            spans.append(Span(f" {SEPARATOR} {sidebar_key}", Style(foreground=theme.muted)))
        return TextLine(tuple(spans))

    def _present_pending_approval(self, pending: PendingApproval) -> None:
        workbench = self._workbench
        if workbench is None:
            return
        session = workbench.sessions.get(pending.session_key)
        if session is None or (session.driver is None and pending.external_future is None):
            return

        if (
            pending.kind == "external"
            and pending.external_request is not None
            and pending.external_capability is not None
        ):
            from .widgets.harness_approval_page import HarnessApprovalPage, painted_over

            tui = self.app
            codex = pending.harness_id == "codex"
            answered = False

            def _external_answer(decision: ApprovalDecision) -> None:
                nonlocal answered
                if answered:
                    return
                answered = True
                self.close_page()
                if session.driver is not None:
                    asyncio.ensure_future(
                        session.driver.resolve_approval(
                            pending, approve=(decision is not ApprovalDecision.DENY), decision=decision
                        )
                    )
                elif pending.external_future is not None and not pending.external_future.done():
                    pending.external_future.set_result(decision)

            page = HarnessApprovalPage(
                pending.harness_id or "external",
                pending.external_request,
                pending.external_capability,
                on_answer=_external_answer,
                formatted_details=codex,
                occluded=lambda: painted_over(tui.screens, screen, page.rect),
            )
            screen = Screen(page.panel(), name=PAGE_SCREEN, modal=True)
            self.app.push_screen(screen)
            return

        def _choose(choice: ApprovalChoice) -> None:
            self.close_page()
            approve = choice is not ApprovalChoice.ABORT
            remember = choice is ApprovalChoice.ALWAYS
            if choice is ApprovalChoice.RUN_SAFE:
                from .secondary_host import SecondaryCommandHost

                with contextlib.suppress(Exception):
                    SecondaryCommandHost(self, session).change_permission("safe")
            elif choice is ApprovalChoice.RUN_AUTO:
                from .secondary_host import SecondaryCommandHost

                with contextlib.suppress(Exception):
                    SecondaryCommandHost(self, session).change_permission("full")
            decision = (
                ApprovalDecision.DENY
                if choice is ApprovalChoice.ABORT
                else (ApprovalDecision.FULL if choice is ApprovalChoice.ALWAYS else ApprovalDecision.ALLOW_ONCE)
            )
            asyncio.ensure_future(
                session.driver.resolve_approval(pending, approve=approve, remember=remember, decision=decision)  # type: ignore[union-attr]
            )

        native_page = ApprovalPage(
            pending.command,
            on_choice=_choose,
            remember_supported=pending.remember_supported,
            permission=session.permission or session.effective_permission or "ask",
            work_dir=pending.work_dir,
        )
        self.app.push_screen(Screen(bottom_panel(native_page, rows=APPROVAL_ROWS), name=PAGE_SCREEN, modal=True))

    def _present_pending_question(self, pending: PendingQuestion) -> None:
        workbench = self._workbench
        if workbench is None:
            return
        session = workbench.sessions.get(pending.session_key)
        if session is None or (session.driver is None and pending.external_future is None):
            return

        if pending.kind == "external" and pending.external_request is not None:
            asyncio.ensure_future(self._present_external_question_batch(session, pending))
            return

        def _answer(text: str | None) -> None:
            self.close_page()
            asyncio.ensure_future(session.driver.resolve_question(pending, answer=text))  # type: ignore[union-attr]

        sdk_event = pending.as_sdk_event(session.session_id or session.key)
        page = AskUserPage(sdk_event, on_answer=lambda answer: _answer(answer), on_cancel=lambda: _answer(None))
        panel = Overlay([OverlaySlot(page, Anchor(horizontal="stretch", vertical="end"))])
        self.app.push_screen(Screen(panel, name=ASK_SCREEN, modal=True))

    async def _present_external_question_batch(self, session: TuiSessionState, pending: PendingQuestion) -> None:
        """Present every question of an external harness batch sequentially, preserving option-index answers."""
        from .widgets.live_question_page import LiveQuestionPage

        request = pending.external_request
        driver = session.driver

        async def finish(result: tuple[QuestionAnswer, ...] | None) -> None:
            if driver is not None:
                await driver.resolve_question(pending, external_answers=result, answer=None)
            if pending.external_future is not None and not pending.external_future.done():
                pending.external_future.set_result(result)

        if request is None or (driver is None and pending.external_future is None):
            await finish(None)
            return
        tui = self.app
        harness = pending.harness_id or "external"

        def top_interactive() -> Screen:
            return next(screen for screen in reversed(tui.screens) if screen.interactive)

        async def show(index: int) -> QuestionAnswer | None:
            question = request.questions[index]
            answer: asyncio.Future[QuestionAnswer | None] = asyncio.get_running_loop().create_future()

            def respond(value: QuestionAnswer | None) -> None:
                if not answer.done():
                    answer.set_result(value)

            labels = tuple(terminal_safe(option.label).replace("\n", "\ufffd") for option in question.options)
            prompt = [
                f"{terminal_safe(harness)} \u00b7 Question {index + 1}/{len(request.questions)}",
                terminal_safe(question.title),
                terminal_safe(question.text),
            ]
            if labels:
                prompt.extend(("", "Options:"))
            for number, (label, option) in enumerate(zip(labels, question.options, strict=True), 1):
                description = terminal_safe(option.description)
                prompt.append(f"{number}. {label}" + (f" \u2014 {description}" if description else ""))
            page = LiveQuestionPage(
                "\n".join(prompt),
                labels,
                on_option=lambda option: respond((option,)),
                on_answer=respond if question.allow_text else None,
                on_cancel=lambda: respond(None),
                on_multiple=respond if question.multi_select else None,
                foreground=True,
            )
            screen = Screen(page.panel(), name=PAGE_SCREEN, modal=True)
            try:
                tui.push_screen(screen)
                return await answer
            finally:
                answer.cancel()
                if top_interactive() is screen:
                    while tui.screens.top is not screen and tui.screens.top.name == TOAST_SCREEN:
                        tui.pop_screen()
                    if tui.screens.top is screen:
                        tui.pop_screen()

        answers: list[QuestionAnswer] = []
        for index in range(len(request.questions)):
            if session.pending_question is not pending or self._workbench is None:
                await finish(None)
                return
            if self._workbench.active_session_key != session.key:
                await finish(None)
                return
            if top_interactive() is not tui.screens.base:
                await finish(None)
                return
            picked = await show(index)
            if picked is None:
                await finish(None)
                return
            answers.append(picked)
        await finish(tuple(answers))

    # -- driver sink callbacks ----------------------------------------------
    def _on_driver_session_bound(self, session_key: str, session_id: str) -> None:
        if self._workbench is None:
            return
        from ..agent.workbench import external_session_key, native_session_key

        sess = self._workbench.sessions.get(session_key)
        if sess is not None and session_key.startswith("draft:"):
            if sess.runtime_kind == "native":
                new_key = native_session_key(session_id)
            elif sess.harness_id:
                new_key = external_session_key(sess.harness_id, session_id)
            else:
                new_key = ""
            if new_key:
                self._workbench.rekey_session(session_key, new_key, session_id=session_id)
                if sess.driver is not None and hasattr(sess.driver, "session_key"):
                    sess.driver.session_key = new_key
            else:
                self._workbench.rebind_session_id(session_key, session_id)
        else:
            self._workbench.rebind_session_id(session_key, session_id)
        if sess is not None and sess.runtime_kind == "native":
            self._ensure_inbox_watch(sess.workspace)
            if sess.bot_id and self._on_bot_session_bound_callback is not None:
                with contextlib.suppress(Exception):
                    self._on_bot_session_bound_callback(sess.bot_id, session_id)
        self._invalidate_workbench()

    def _on_driver_status(self, session_key: str, status: str) -> None:
        workbench = self._workbench
        if workbench is None or (session := workbench.sessions.get(session_key)) is None:
            return
        session.status = status  # type: ignore[assignment]
        if session.key == workbench.active_session_key:
            self._busy = session.is_working
            self._activity = Activity.RUNNING if self._busy else Activity.READY
            self.app.scheduler.animate("activity", active=self._busy)
        any_working = any(s.is_working for s in workbench.sessions.values())
        self.app.scheduler.animate("workbench", active=any_working)
        self._invalidate_workbench()

    def _on_driver_approval(self, session_key: str, pending: PendingApproval | None) -> None:
        workbench = self._workbench
        if workbench is None or (session := workbench.sessions.get(session_key)) is None:
            return
        session.pending_approval = pending
        if pending is not None:
            session.status = "waiting_approval"
            session.attention_since = time()
            if session.key == workbench.active_session_key:
                self._present_pending_approval(pending)
            else:
                self.flash(f"Approval needed in {session.title} (Ctrl+X ! to jump)", level="info")
        elif session.status == "waiting_approval":
            session.status = "working"
            session.attention_since = None
        self._invalidate_workbench()

    def _on_driver_question(self, session_key: str, pending: PendingQuestion | None) -> None:
        workbench = self._workbench
        if workbench is None or (session := workbench.sessions.get(session_key)) is None:
            return
        session.pending_question = pending
        if pending is not None:
            session.status = "waiting_question"
            session.attention_since = time()
            if session.key == workbench.active_session_key:
                self._present_pending_question(pending)
            else:
                self.flash(f"Question waiting in {session.title} (Ctrl+X ! to jump)", level="info")
        elif session.status == "waiting_question":
            session.status = "working"
            session.attention_since = None
        self._invalidate_workbench()

    def _on_driver_usage(self, session_key: str, usage: Usage) -> None:
        workbench = self._workbench
        if workbench is None or (session := workbench.sessions.get(session_key)) is None:
            return
        session.usage = usage
        if session.key == workbench.active_session_key:
            self._usage = usage
            self.app.invalidate()

    def _on_driver_external_usage(
        self, session_key: str, usage: Any, *, model: str | None = None, effort: str | None = None
    ) -> None:
        workbench = self._workbench
        if workbench is None or (session := workbench.sessions.get(session_key)) is None:
            return
        session.external_usage = usage
        if model:
            session.model = model
        if effort:
            session.effort = effort
        if session.key == workbench.active_session_key:
            self.app.invalidate()

    def _on_driver_title(self, session_key: str, title: str) -> None:
        workbench = self._workbench
        if workbench is None or (session := workbench.sessions.get(session_key)) is None:
            return
        session.title = title
        session.auto_title_pending = False
        session.auto_title_question = None
        session.auto_title_attempts = 0
        if session.key == workbench.active_session_key:
            self._session_title = title
        self._invalidate_workbench()

    def _on_driver_tasks(self, session_key: str, tasks: tuple[tuple[str, str], ...]) -> None:
        workbench = self._workbench
        if workbench is None or (session := workbench.sessions.get(session_key)) is None:
            return
        session.tasks = tasks
        if session.key == workbench.active_session_key:
            self.panel.set_tasks(tasks)
            self.app.request_layout()

    def _workbench_turn_parts(self, turn: TurnContext) -> tuple[str, ...]:
        from .turns import turn_parts

        return turn_parts(self.agent.turn_segments, turn, self.agent.statusline_hidden)

    def _on_driver_steered(self, session_key: str, text: str) -> None:
        workbench = self._workbench
        if workbench is None or (session := workbench.sessions.get(session_key)) is None:
            return
        self._drop_session_steering(session, text)

    def _on_driver_steering_interrupted(self, session_key: str, text: str) -> None:
        workbench = self._workbench
        if workbench is None or (session := workbench.sessions.get(session_key)) is None:
            return
        self._drop_session_steering(session, text)

    def _on_driver_permission(self, session_key: str, permission: str) -> None:
        workbench = self._workbench
        if workbench is None or (session := workbench.sessions.get(session_key)) is None:
            return
        session.effective_permission = permission
        if session.key == workbench.active_session_key:
            self.app.invalidate()

    def _session_is_closing(self, session: TuiSessionState) -> bool:
        """Return whether ``session`` is being detached or deleted, has left the workbench, or is already unloaded."""
        workbench = self._workbench
        if workbench is None or workbench.sessions.get(session.key) is not session:
            return True
        return session.key in self._pending_delete_keys or session.status == "unloaded"

    def _on_driver_finished(self, session_key: str, completed: bool, outcome: str, turn: TurnContext | None) -> None:
        workbench = self._workbench
        if workbench is None or (session := workbench.sessions.get(session_key)) is None:
            return
        if self._session_is_closing(session):
            # A detach or delete cancelled this turn: its late finish must not revive the session or drain its queues.
            return
        session.status = "idle"
        session.turn_started_at = None
        session.attention_since = None
        session.last_activity_at = time()
        session.activity_estimated = False
        session.outcome = outcome
        session.last_turn = turn
        self._refresh_conversation_bytes(session)
        is_active = session.key == workbench.active_session_key
        if not is_active:
            session.unread = True
        else:
            self._busy = False
            self._activity = Activity.READY
            self.app.scheduler.animate("activity", active=False)
        self._settle_session_queues(session, completed=completed, turn=True)
        if session.session_id is not None and session.auto_title_pending:
            self._schedule_secondary_title(session)
        any_working = any(s.is_working for s in workbench.sessions.values())
        self.app.scheduler.animate("workbench", active=any_working)
        self._invalidate_workbench()
        self._drain_secondary_after_work(session)

    def _drain_secondary_after_work(self, session: TuiSessionState) -> None:
        """Start the next queued command, follow-up, or broker message after ``session`` settles."""
        if self._session_is_closing(session):
            # Closing a session cancels its run; that cancellation must not start the next queued item.
            return
        if session.command_task is not None and not session.command_task.done():
            return
        is_active = self._workbench is not None and self._workbench.active_session_key == session.key
        if session.queued_commands:
            next_cmd, next_arg, next_raw = session.queued_commands.pop(0)
            session.command_task = asyncio.ensure_future(
                self._execute_workbench_command(session, next_cmd, next_arg, next_raw)
            )
        elif session.follow_ups and not session.follow_ups_held:
            item = session.follow_ups.pop(0)
            if session.follow_up_selected is not None:
                session.follow_up_selected = None if session.follow_up_selected == 0 else session.follow_up_selected - 1
            if session.editing_slot:
                session.editing_slot -= 1
            if is_active:
                self._follow_up_selected = session.follow_up_selected
                self._editing_slot = session.editing_slot
                self._sync_follow_ups()
            if item.command:
                self._workbench_run_command(session, item.text)
            else:
                parts = mention_parts(item.parts, self._mentions_for_workspace(session.workspace))
                self._workbench_submit_secondary_prompt(session, item.text, parts)
        elif session.runtime_kind == "native" and session.session_id:
            asyncio.ensure_future(self._drain_secondary_inbox(session))

    def _on_driver_changed(self, session_key: str) -> None:
        if self._workbench is not None and self._workbench.active_session_key == session_key:
            self.app.invalidate()

    async def _stop_workbench(self) -> None:
        self._workbench_stopped = True
        self._flush_resize_save()
        cleanups, self._workbench_cleanups = self._workbench_cleanups, []
        for cleanup in cleanups:
            with contextlib.suppress(Exception):
                cleanup()
        async_cleanups, self._workbench_async_cleanups = self._workbench_async_cleanups, []
        for async_cleanup in async_cleanups:
            with contextlib.suppress(Exception):
                await async_cleanup()
        self._teardown_right_panel(clear_override=True)
        task, self._workbench_discovery_task = self._workbench_discovery_task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        try:
            if self._workbench is not None:
                self._save_workbench()
                for session in list(self._workbench.sessions.values()):
                    for pending_task in (session.side_task, session.command_task, session.run_task, session.title_task):
                        if pending_task is not None and not pending_task.done():
                            pending_task.cancel()
                            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                                await asyncio.wait_for(pending_task, timeout=1.5)
                    if session.driver is not None:
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(session.driver.close(), timeout=2.0)
        finally:
            if self._worker_pool is not None:
                await self._worker_pool.close_all()
                self._worker_pool = None
