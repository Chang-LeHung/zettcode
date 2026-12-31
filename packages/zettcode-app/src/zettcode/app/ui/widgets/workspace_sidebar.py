"""Collapsible left sidebar listing workspaces and mixed concurrent sessions."""

from __future__ import annotations

import asyncio
import contextlib
import math
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic, time
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .needs_you_panel import NeedsYouSummary

from zettcode.app.agent.workbench import (
    DEFAULT_BOTS_SPLIT_RATIO,
    HISTORY_PAGE_STEP,
    BotEntry,
    TuiSessionState,
    WorkbenchRows,
    WorkbenchState,
    clamp_section_split_ratio,
)
from zettcode.plugin_api.commands import CommandHost
from zettcode.plugin_api.sidebar import SidebarSectionContext, SidebarSectionItem, SidebarSectionProvider
from zettcode.session_mode import MODE_BOT
from zettcode.tui import (
    ELLIPSIS,
    SEPARATOR,
    SPINNER,
    AnyEvent,
    Canvas,
    Constraints,
    Host,
    IconSet,
    KeyEvent,
    MouseAction,
    MouseEvent,
    PasteEvent,
    Size,
    Span,
    Style,
    TextEvent,
    Theme,
    Widget,
    current_icons,
    event_key,
)
from zettcode.tui.render import Cell, blend, display_width, truncate
from zettcode.wording import UNTITLED_SESSION

#: Compact harness badges so mixed sessions stay legible in a narrow sidebar.
_HARNESS_TAGS: dict[str, str] = {
    "codex": "cx",
    "claude-code": "cl",
    "agy": "ag",
}
_SCROLLBAR_COLS = 2
_TIME_MIN_WIDTH = 30
_HintPair = tuple[str, str]
_HintTone = Literal["normal", "alert", "interrupt"]
_HINT_GAP = "  "
_HINT_GAP_WIDTH = display_width(_HINT_GAP)
_HINT_SEPARATOR = f" {SEPARATOR} "
_HINT_SEPARATOR_WIDTH = display_width(_HINT_SEPARATOR)
#: Calm hold duration before transitioning to the next flow hint, and short slide-fade transition timing.
#: The footer stays completely still during the hold (zero 60fps wakeups) and activates the frame loop
#: only for the brief outgoing/incoming transition.
_HINT_HOLD_SECONDS = 3.6
_HINT_OUT_SECONDS = 0.12
_HINT_IN_SECONDS = 0.16
_HINT_TRANSITION_SECONDS = _HINT_OUT_SECONDS + _HINT_IN_SECONDS
_HINT_CYCLE_SECONDS = _HINT_HOLD_SECONDS + _HINT_TRANSITION_SECONDS
_HINT_SLIDE_DISTANCE = 3
_HINT_OPACITY_STEPS = 16
#: Slack applied to transition clock arithmetic so an exact phase boundary lands on the later phase.
_HINT_EPSILON = 1e-6
#: Compact label fallbacks used only when the full label does not fit the sidebar's column budget.
_COMPACT_LABELS: dict[str, str] = {
    "prev/next": "nav",
    "jump to message": "jump msg",
    "fold tools": "tools",
    "expand tools": "tools",
    "next alert": "alert",
    "interrupt": "stop",
}

#: How long a cached row model may serve frames before its time-decayed scores and ordering are
#: recomputed. Decay is slow (a two-day half-life) but a workspace crossing the score floor changes
#: its place and warmth, and an idle shell repaints on its own timer, so a bounded refresh keeps the
#: sidebar agreeing with ``ordered_workspaces`` without rebuilding on every scroll or spinner frame.
_ROWS_MODEL_TTL = 60.0

#: Most off-screen session-row canvases kept between frames; a full cache is cleared so a long
#: session with many renaming/selection states cannot grow without bound.
_ROW_CANVAS_CACHE_LIMIT = 512

#: Every key name ``WorkspaceSidebar._handle_key`` can act on. Anything else (page up/down, home, end,
#: unbound chords, paste-like text events) returns ``False`` before the row list is materialized, so the
#: event bubbles to the shell's bindings without paying a sidebar row rebuild.
_HANDLED_KEYS = frozenset(
    {
        "up",
        "down",
        "k",
        "j",
        "left",
        "h",
        "right",
        "l",
        "enter",
        "i",
        "p",
        "x",
        "d",
        "delete",
        "backspace",
        "e",
        "n",
        "c",
        "a",
        "shift_c",
        "[",
        "【",
        "]",
        "】",
        "shift_up",
        "shift_down",
        "ctrl_up",
        "ctrl_down",
        "alt_up",
        "alt_down",
        "escape",
        "tab",
        "backtab",
    }
)


def _hint_key(value: str, default: str) -> str:
    """Return a displayable footer key: empty when explicitly unbound, else the value or its default."""
    if value == "(unbound)":
        return ""
    return value or default


def _compact_key(key: str) -> str:
    """Shorten verbose modifier names for narrow sidebar rows while keeping the key legible."""
    return (
        key.replace("Ctrl+", "^")
        .replace("Shift+", "⇧")
        .replace("Option+", "⌥")
        .replace("Cmd+", "⌘")
        .replace("Meta+", "M-")
        .replace("Alt+", "A+")
    )


def _compact_label(label: str) -> str:
    """Return a shorter action word when space is tight, or ``label`` unchanged."""
    return _COMPACT_LABELS.get(label, label)


def _hint_tone(pair: _HintPair) -> _HintTone:
    """Classify whether a hint is an alert to preempt the flow, an interrupt tip, or a regular tip."""
    label = pair[1]
    if label in ("interrupt", "stop"):
        return "interrupt"
    if label in ("next alert", "alert"):
        return "alert"
    return "normal"


def _hint_glyph(pair: _HintPair, tone: _HintTone, icons: IconSet | None = None) -> str:
    """Pick a subtle 1-cell semantic icon for a flow hint."""
    active_icons = icons if icons is not None else current_icons()
    if tone == "interrupt":
        return "■"
    if tone == "alert":
        return active_icons.attention
    key, label = pair
    if key.startswith("/") or label in ("menu", "rebind", "commands"):
        return "⌘"
    if label in ("switch", "new", "jump to message", "jump msg", "scroll", "prev/next", "nav"):
        return active_icons.chevron_right
    return active_icons.hint_default


@dataclass(frozen=True, slots=True)
class _FlowHint:
    """One fitted flow hint carrying its pre-compaction tone and optional semantic glyph."""

    key: str
    label: str
    tone: _HintTone = "normal"
    glyph: str = ""

    @property
    def pair(self) -> _HintPair:
        return (self.key, self.label)

    @property
    def width(self) -> int:
        glyph_w = (display_width(self.glyph) + 1) if self.glyph else 0
        key_w = display_width(self.key)
        label_w = (1 + display_width(self.label)) if self.label else 0
        return glyph_w + key_w + label_w


@dataclass(frozen=True, slots=True)
class SidebarRow:
    """One rendered row in the workspace sidebar."""

    kind: Literal[
        "needs_you",
        "section",
        "bot",
        "add_bot",
        "plugin_item",
        "plugin_add",
        "workspace",
        "session",
        "more",
        "less",
        "add",
    ]
    workspace: Path | None = None
    session_key: str | None = None
    hidden_count: int = 0
    section_id: str | None = None

    @property
    def identity(self) -> tuple[str, Path | None, str | None]:
        return (self.kind, self.workspace, self.session_key)


class _CompatBotsSectionProvider(SidebarSectionProvider):
    """Fallback sentinel enabling the ``BOTS`` pane for standalone unit-test sidebars with bot data/callbacks."""

    id = "bots"
    title = "BOTS"
    priority = 10
    empty_action_label = "New bot"

    def items(self) -> Sequence[SidebarSectionItem]:
        return ()


_COMPAT_BOTS_SECTION = _CompatBotsSectionProvider()


@dataclass(frozen=True, slots=True)
class _CustomPaneLayout:
    """Geometry for one plugin-supplied custom left-sidebar section."""

    provider_id: str
    header_y: int | None
    body_y: int
    body_h: int
    header_row: SidebarRow
    items: tuple[SidebarRow, ...]


@dataclass(frozen=True, slots=True)
class _PaneLayout:
    """VS Code-style layered pane geometry inside the sidebar list viewport."""

    bots_header_y: int | None
    bots_body_y: int
    bots_body_h: int
    splitter_y: int | None
    ws_header_y: int | None
    ws_body_y: int
    ws_body_h: int
    split_body_total: int
    custom_panes: tuple[_CustomPaneLayout, ...] = ()
    needs_you_y: int | None = None


def _compact_age(timestamp: float, *, now: float) -> tuple[str, float | None]:
    """Return a compact 2-4 cell relative age string and age in seconds."""
    if not math.isfinite(timestamp) or timestamp <= 0.0:
        return "", None
    age = max(0.0, now - timestamp)
    seconds = int(age)
    if seconds < 60:
        return "now", age
    if seconds < 3600:
        return f"{seconds // 60}m", age
    if seconds < 86_400:
        return f"{seconds // 3600}h", age
    days = seconds // 86_400
    if days < 14:
        return f"{days}d", age
    if days < 60:
        return f"{days // 7}w", age
    if days < 365:
        return f"{days // 30}mo", age
    return f"{days // 365}y", age


def _age_colour(theme: Theme, age_seconds: float | None, *, selected: bool = False) -> str:
    if selected:
        return blend(theme.subtle, theme.text, 0.65)
    if age_seconds is None:
        return theme.muted
    if age_seconds < 3600:
        return theme.accent
    if age_seconds < 86_400:
        return theme.subtle
    return theme.muted


def _harness_badge(session: TuiSessionState, theme: Theme, *, selected: bool = False) -> tuple[str, str] | None:
    if session.runtime_kind != "external" or not session.harness_id:
        return None
    short = _HARNESS_TAGS.get(session.harness_id, session.harness_id[:4])
    if session.harness_id == "claude-code":
        return short, theme.accent
    if session.harness_id == "codex":
        return short, theme.addition
    if session.harness_id == "agy":
        return short, theme.warning
    return short, blend(theme.subtle, theme.text, 0.65) if selected else theme.subtle


def _rollup_spans(
    attn: int,
    work: int,
    unread: int,
    theme: Theme,
    *,
    bg: str | None,
    icons: IconSet | None = None,
) -> tuple[Span, ...]:
    """Build coloured live-status count spans (attention, working, unread)."""
    active_icons = icons if icons is not None else current_icons()
    spans: list[Span] = []
    if attn:
        spans.append(Span(f"{attn}{active_icons.attention}", Style(foreground=theme.warning, background=bg, bold=True)))
    if work:
        if spans:
            spans.append(Span(" ", Style(background=bg)))
        spans.append(Span(f"{work}{active_icons.working}", Style(foreground=theme.accent, background=bg, bold=True)))
    if unread:
        if spans:
            spans.append(Span(" ", Style(background=bg)))
        spans.append(
            Span(f"{unread}{active_icons.session_unread}", Style(foreground=theme.addition, background=bg, bold=True))
        )
    return tuple(spans)


class WorkspaceSidebar(Widget):
    """Two-level workspace and session tree that holds the focused or hovered row in place."""

    def __init__(
        self,
        workbench: WorkbenchState,
        *,
        on_activate: Callable[[str], None],
        on_new_session: Callable[[Path], None],
        on_toggle_collapse: Callable[[Path], None],
        on_toggle_show_all: Callable[[Path], None],
        on_toggle_pin_workspace: Callable[[Path], None],
        on_toggle_pin_session: Callable[[str], None],
        on_close_session: Callable[[str], None],
        on_delete_session: Callable[[str], None] | None = None,
        on_add_workspace: Callable[[], None],
        on_leave: Callable[[], None],
        on_collapse_history: Callable[[Path], None] | None = None,
        on_collapse_all: Callable[[], None] | None = None,
        on_resize: Callable[[int], None] | None = None,
        on_rename_session: Callable[[str, str], None] | None = None,
        on_activate_bot: Callable[[str], None] | None = None,
        on_new_bot: Callable[[], None] | None = None,
        on_edit_bot: Callable[[str], None] | None = None,
        on_delete_bot: Callable[[str], None] | None = None,
        on_toggle_section: Callable[[Literal["bots", "workspaces"]], None] | None = None,
        on_toggle_pin_bot: Callable[[str], None] | None = None,
        on_section_split_end: Callable[[], None] | None = None,
        on_open_needs_you: Callable[[], None] | None = None,
        needs_you_summary: Callable[[], NeedsYouSummary] | None = None,
        section_providers: Sequence[SidebarSectionProvider] | None = None,
        shortcut_hints: Callable[[], tuple[tuple[_HintPair, ...], tuple[_HintPair, ...]]] | None = None,
        shortcut_index: Callable[[], int] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__()
        self.workbench = workbench
        self._on_activate = on_activate
        self._on_new_session = on_new_session
        self._on_toggle_collapse = on_toggle_collapse
        self._on_toggle_show_all = on_toggle_show_all
        self._on_toggle_pin_workspace = on_toggle_pin_workspace
        self._on_toggle_pin_session = on_toggle_pin_session
        self._on_close_session = on_close_session
        self._on_delete_session = on_delete_session
        self._on_add_workspace = on_add_workspace
        self._on_leave = on_leave
        self._on_collapse_history = on_collapse_history
        self._on_collapse_all = on_collapse_all
        self._on_resize = on_resize
        self._on_rename_session = on_rename_session
        self._on_activate_bot = on_activate_bot
        self._on_new_bot = on_new_bot
        self._on_edit_bot = on_edit_bot
        self._on_delete_bot = on_delete_bot
        self._on_toggle_section = on_toggle_section
        self._on_toggle_pin_bot = on_toggle_pin_bot
        self._on_section_split_end = on_section_split_end
        self._on_open_needs_you = on_open_needs_you
        self._needs_you_summary = needs_you_summary
        self._explicit_section_providers: tuple[SidebarSectionProvider, ...] | None = (
            tuple(sorted(section_providers, key=lambda provider: provider.priority))
            if section_providers is not None
            else None
        )
        self._custom_section_collapsed: dict[str, bool] = {}
        self._custom_scroll_tops: dict[str, int] = {}
        self._custom_items_cache: dict[str, tuple[SidebarSectionItem, ...]] = {}
        self._custom_item_map: dict[str, tuple[SidebarSectionProvider, SidebarSectionItem]] = {}
        self._refreshed_provider_ids: set[int] = set()
        self._last_provider_signature: tuple[int, ...] | None = None
        self._clock: Callable[[], float] = clock if clock is not None else getattr(workbench, "_clock", time)
        self._selected: tuple[str, Path | None, str | None] | None = None
        self._bots_scroll_top = 0
        self._scroll_top = 0
        self._follow_selection = True
        self._focused = False
        self._hovered = False
        self._pointer: tuple[int, int] | None = None
        self._scrollbar_grab: tuple[Literal["bots", "workspaces"], int] | None = None
        self._splitter_grab = False
        self._splitter_y: int | None = None
        self._spinner_index = 0
        self._last_spinner_at = 0.0
        self._new_hitboxes: dict[int, tuple[int, int, Path]] = {}
        self._section_action_hitboxes: dict[int, tuple[int, int, str]] = {}
        self._fold_all_hitbox: tuple[int, int, int] | None = None
        self._bots_scrollbar_visible = False
        self._scrollbar_visible = False
        self._renaming_key: str | None = None
        self._rename_text: str = ""
        self._rename_cursor: int = 0
        self._hint_focus = "Shift+Tab"
        self._hint_toggle = "Ctrl+\\"
        self._hint_chord = "Ctrl+X"
        self._shortcut_hints = shortcut_hints
        self._shortcut_index = shortcut_index if shortcut_index is not None else (lambda: 0)
        self._hint_token = f"sidebar-hints:{id(self)}"
        self._hint_animating = False
        self._hint_timer: asyncio.TimerHandle | None = None
        self._hint_timer_deadline: float | None = None
        self._hint_scroll_start: float | None = None
        self._hint_pause_at: float | None = None
        self._hint_urgent_pause_at: float | None = None
        self._hint_urgent_start: float | None = None
        self._hint_urgent_hover_at: float | None = None
        self._hint_manual_step = 0
        self._hint_urgent_manual_step = 0
        self._hint_scroll_hints: tuple[_FlowHint, ...] = ()
        self._hint_urgent_hints: tuple[_FlowHint, ...] = ()
        self._hint_drawn_frame: tuple[_FlowHint, int, int, bool] | None = None
        self._hint_urgent_active = False
        self._hint_focus_kind: str | None = None
        self._pointer_cursor_active = False
        self._cursor_shape: str | None = None
        #: Row model cached against ``workbench.revision``; rebuilt only when a mutation moved it
        #: or the score clock moved past ``_ROWS_MODEL_TTL``.
        self._rows_model_cache: WorkbenchRows | None = None
        #: Rows built from the cached model, together with the exact model instance they belong to.
        self._built_rows_cache: tuple[WorkbenchRows, list[SidebarRow]] | None = None
        #: Off-screen canvases for session rows keyed by every painted value; cleared at the limit.
        self._row_canvas_cache: dict[tuple[object, ...], Canvas] | None = {}
        self._row_canvas_palette: tuple[Theme, IconSet] | None = None
        #: Last inactive footer hint groups and the inputs they were derived from.
        self._inactive_hint_cache: (
            tuple[tuple[object, ...], tuple[tuple[_HintPair, ...], tuple[_HintPair, ...], tuple[_HintPair, ...]]] | None
        ) = None
        #: Cached row partition & pane layout for repeated hover/render frames.
        self._pane_layout_cache: (
            tuple[
                object,
                tuple[object, ...],
                tuple[
                    SidebarRow | None,
                    SidebarRow | None,
                    list[SidebarRow],
                    list[tuple[str, SidebarRow, list[SidebarRow]]],
                    SidebarRow | None,
                    list[SidebarRow],
                    _PaneLayout,
                ],
            ]
            | None
        ) = None
        #: Snapshot of header+body cells & hitboxes when unchanged on pure-Python canvases.
        self._body_canvas_cache: (
            tuple[
                Theme,
                IconSet,
                WorkbenchRows,
                tuple[object, ...],
                Canvas,
                dict[int, tuple[int, int, Path]],
                dict[int, tuple[int, int, str]],
                tuple[int, int, int] | None,
                bool,
                bool,
                int | None,
            ]
            | None
        ) = None
        #: Snapshot of footer cells during calm hold / static states on pure-Python canvases.
        self._footer_canvas_cache: tuple[Theme, IconSet, tuple[object, ...], int, list[list[Cell]]] | None = None

    @property
    def is_renaming(self) -> bool:
        """Whether a session title is currently being edited inline."""
        return self._renaming_key is not None

    def set_on_new_bot(self, callback: Callable[[], None] | None) -> None:
        """Install or clear the callback invoked by the ``BOTS`` section's ``+`` / ``+ New bot`` affordance."""
        self._on_new_bot = callback
        self._built_rows_cache = None
        self._request_repaint()

    def set_on_edit_bot(self, callback: Callable[[str], None] | None) -> None:
        """Install or clear the callback invoked when pressing ``e`` on a Bot row."""
        self._on_edit_bot = callback
        self._request_repaint()

    def set_on_delete_bot(self, callback: Callable[[str], None] | None) -> None:
        """Install or clear the callback invoked when pressing ``d`` or ``Delete`` on a Bot row."""
        self._on_delete_bot = callback
        self._request_repaint()

    def set_keybind_hints(self, *, focus: str, toggle: str, chord: str) -> None:
        """Update footer shortcut hints when the user customizes keybinds."""
        self._hint_focus = _hint_key(focus, "Shift+Tab")
        self._hint_toggle = _hint_key(toggle, "Ctrl+\\")
        self._hint_chord = _hint_key(chord, "Ctrl+X")
        self._request_repaint()

    def _request_repaint(self) -> None:
        self.invalidate()
        if self.app is not None:
            self.app.invalidate()

    @property
    def focusable(self) -> bool:
        return True

    @property
    def selects_text(self) -> bool:
        return True

    def advance_spinner(self) -> bool:
        """Advance the working indicator frame when a visible row spins (throttled to ~8 Hz).

        The throttle is checked before anything is read from the workbench, and a sidebar with no
        painted working row (hidden, collapsed section/workspace, idle) reports no change so the
        frame loop can skip the repaint instead of redrawing the shell at 8 Hz for a spinner nobody
        can see.
        """
        if self.rect.empty:
            return False
        now = monotonic()
        if now - self._last_spinner_at < 0.12:
            return False
        if not self._rows_model().spinning:
            return False
        self._last_spinner_at = now
        self._spinner_index = (self._spinner_index + 1) % len(SPINNER)
        self.invalidate()
        return True

    def _set_cursor_shape(self, shape: str | None, host: Host | None = None) -> None:
        """Apply a pointer-cursor override only when the requested shape actually changes."""
        if shape == self._cursor_shape:
            return
        self._cursor_shape = shape
        self._pointer_cursor_active = shape is not None
        target = host if host is not None else self.app
        if target is not None:
            target.set_pointer_shape(shape)

    def _clear_pointer_cursor(self, host: Host | None = None) -> None:
        """Reset any pointer-cursor override on the active host or app."""
        self._set_cursor_shape(None, host)

    def clear_hover(self, host: Host) -> None:
        """Clear hover state and release the hovered row's anchor when the pointer leaves the sidebar."""
        if self._hovered:
            self._hovered = False
            self._pointer = None
            if not self._splitter_grab:
                self._clear_pointer_cursor(host)
            self._resume_hint_cycle()
            self._sync_freeze()
            host.invalidate()

    def clear_interaction_state(self) -> None:
        """Release hover/focus anchoring when the sidebar is hidden or collapsed by resize."""
        self._hovered = False
        self._focused = False
        self._pointer = None
        self._scrollbar_grab = None
        self._splitter_grab = False
        self._splitter_y = None
        self._renaming_key = None
        self._rename_text = ""
        self._rename_cursor = 0
        self._clear_pointer_cursor()
        self._release_hint_animation()
        self._reset_hint_scroll()
        self._sync_freeze()

    def _rows_model(self) -> WorkbenchRows:
        """Return the cached row model, rebuilding it on a revision change or a stale score clock."""
        model = self._rows_model_cache
        now = self._clock()
        if model is not None and model.revision == self.workbench.revision:
            age = now - model.computed_at
            if 0.0 <= age < _ROWS_MODEL_TTL:
                return model
        model = self.workbench.sidebar_rows(now=now)
        self._rows_model_cache = model
        return model

    def set_section_providers(self, providers: Sequence[SidebarSectionProvider]) -> None:
        """Install explicit plugin-supplied left-sidebar section providers and repaint."""
        self._explicit_section_providers = tuple(sorted(providers, key=lambda provider: provider.priority))
        self._built_rows_cache = None
        self._request_repaint()

    def _shell_controller(self) -> object | None:
        """Return the owning ``ZettCodeApp`` controller when mounted inside a shell root, else ``None``."""
        node: Widget | None = self.parent
        while node is not None:
            controller = getattr(node, "controller", None)
            if controller is not None:
                return controller
            node = node.parent
        app = self.app
        if app is not None:
            root = getattr(app, "root", None)
            controller = getattr(root, "controller", None)
            if controller is not None:
                return controller
        return None

    def _refresh_from_provider(self) -> None:
        self._built_rows_cache = None
        self._request_repaint()

    def _section_context(self) -> SidebarSectionContext:
        controller = self._shell_controller()
        host = controller if isinstance(controller, CommandHost) else None
        return SidebarSectionContext(request_refresh=self._refresh_from_provider, host=host)

    def _active_section_providers(self) -> tuple[SidebarSectionProvider, ...]:
        """Resolve registered left-sidebar section providers in ascending priority order."""
        if self._explicit_section_providers is not None:
            resolved = self._explicit_section_providers
        else:
            controller = self._shell_controller()
            agent = getattr(controller, "agent", None) if controller is not None else None
            runtime = getattr(agent, "runtime", None) if agent is not None else None
            plugins = getattr(runtime, "plugins", None) if runtime is not None else None
            registered = getattr(plugins, "sidebar_sections", None) if plugins is not None else None
            if registered is not None:
                resolved = tuple(registered)
            elif (
                self.workbench.bots
                or self._on_new_bot is not None
                or self._on_activate_bot is not None
                or self._on_edit_bot is not None
                or self._on_delete_bot is not None
            ):
                resolved = (_COMPAT_BOTS_SECTION,)
            else:
                resolved = ()

        signature = tuple(id(provider) for provider in resolved)
        if signature != self._last_provider_signature:
            self._last_provider_signature = signature
            self._built_rows_cache = None

        context: SidebarSectionContext | None = None
        for provider in resolved:
            pid = id(provider)
            if pid not in self._refreshed_provider_ids:
                self._refreshed_provider_ids.add(pid)
                if context is None:
                    context = self._section_context()
                with contextlib.suppress(Exception):
                    provider.on_refresh(context)
        return resolved

    def _bots_provider(
        self, providers: Sequence[SidebarSectionProvider] | None = None
    ) -> SidebarSectionProvider | None:
        active = providers if providers is not None else self._active_section_providers()
        return next((provider for provider in active if provider.id == "bots"), None)

    def _custom_providers(
        self, providers: Sequence[SidebarSectionProvider] | None = None
    ) -> tuple[SidebarSectionProvider, ...]:
        active = providers if providers is not None else self._active_section_providers()
        return tuple(provider for provider in active if provider.id != "bots")

    def _provider_by_id(self, section_id: str) -> SidebarSectionProvider | None:
        return next((provider for provider in self._active_section_providers() if provider.id == section_id), None)

    def _has_bots_section(self) -> bool:
        return self._bots_provider() is not None

    def _has_new_bot_action(self, bots_provider: SidebarSectionProvider | None = None) -> bool:
        provider = bots_provider if bots_provider is not None else self._bots_provider()
        return self._on_new_bot is not None or (provider is not None and provider.can_create)

    def _has_edit_bot_action(self, bots_provider: SidebarSectionProvider | None = None) -> bool:
        provider = bots_provider if bots_provider is not None else self._bots_provider()
        return self._on_edit_bot is not None or (provider is not None and provider.can_edit)

    def _has_delete_bot_action(self, bots_provider: SidebarSectionProvider | None = None) -> bool:
        provider = bots_provider if bots_provider is not None else self._bots_provider()
        return self._on_delete_bot is not None or (provider is not None and provider.can_delete)

    def _invoke_new_bot(self) -> bool:
        if self._on_new_bot is not None:
            self._on_new_bot()
            return True
        provider = self._bots_provider()
        if provider is not None and provider.can_create:
            provider.on_new(self._section_context())
            return True
        return False

    def _invoke_edit_bot(self, bot_id: str) -> bool:
        if self._on_edit_bot is not None:
            self._on_edit_bot(bot_id)
            return True
        provider = self._bots_provider()
        if provider is not None and provider.can_edit:
            provider.on_edit(bot_id, self._section_context())
            return True
        return False

    def _invoke_delete_bot(self, bot_id: str) -> bool:
        if self._on_delete_bot is not None:
            self._on_delete_bot(bot_id)
            return True
        provider = self._bots_provider()
        if provider is not None and provider.can_delete:
            provider.on_delete(bot_id, self._section_context())
            return True
        return False

    def _invoke_activate_bot(self, bot_id: str) -> None:
        if self._on_activate_bot is not None:
            self._on_activate_bot(bot_id)
            return
        provider = self._bots_provider()
        if provider is not None and provider is not _COMPAT_BOTS_SECTION:
            provider.on_activate(bot_id, self._section_context())
            return
        if (linked := self.workbench.session_for_bot(bot_id)) is not None:
            self._on_activate(linked.key)

    def _invoke_toggle_pin_bot(self, bot_id: str) -> None:
        if self._on_toggle_pin_bot is not None:
            self._on_toggle_pin_bot(bot_id)
            return
        provider = self._bots_provider()
        if provider is not None and provider.can_pin:
            provider.on_toggle_pin(bot_id, self._section_context())
            return
        if (bot := self.workbench.bots.get(bot_id)) is not None:
            bot.pinned = not bot.pinned

    def _build_rows_from(
        self,
        model: WorkbenchRows,
        *,
        providers: Sequence[SidebarSectionProvider] | None = None,
    ) -> list[SidebarRow]:
        """Materialize the tree rows from one already-computed :class:`WorkbenchRows` model."""
        active_providers = tuple(providers) if providers is not None else self._active_section_providers()
        bots_provider = self._bots_provider(active_providers)
        custom_providers = self._custom_providers(active_providers)
        rows: list[SidebarRow] = []

        if self._on_open_needs_you is not None:
            rows.append(SidebarRow("needs_you", session_key="needs_you"))

        if bots_provider is not None:
            rows.append(SidebarRow("section", session_key="bots", section_id="bots"))
            if not self.workbench.bots_section_collapsed:
                for bot in model.bots:
                    rows.append(SidebarRow("bot", workspace=bot.workspace, session_key=bot.bot_id, section_id="bots"))
                if not model.bots and self._has_new_bot_action(bots_provider):
                    rows.append(SidebarRow("add_bot", section_id="bots"))

        self._custom_items_cache.clear()
        self._custom_item_map.clear()
        for provider in custom_providers:
            rows.append(SidebarRow("section", session_key=provider.id, section_id=provider.id))
            try:
                section_items = tuple(provider.items())
            except Exception:  # noqa: BLE001 - a failing plugin section must never crash the sidebar
                section_items = ()
            self._custom_items_cache[provider.id] = section_items
            if not self._custom_section_collapsed.get(provider.id, False):
                for item in section_items:
                    row_key = f"{provider.id}:{item.id}"
                    self._custom_item_map[row_key] = (provider, item)
                    rows.append(
                        SidebarRow(
                            "plugin_item",
                            workspace=item.workspace,
                            session_key=row_key,
                            section_id=provider.id,
                        )
                    )
                if not section_items and provider.can_create and provider.empty_action_label:
                    rows.append(SidebarRow("plugin_add", session_key=provider.id, section_id=provider.id))

        rows.append(SidebarRow("section", session_key="workspaces", section_id="workspaces"))
        if not self.workbench.workspaces_section_collapsed:
            for ws_rows in model.workspaces:
                rows.append(SidebarRow("workspace", workspace=ws_rows.path, section_id="workspaces"))
                if not ws_rows.entry.collapsed:
                    for session in ws_rows.visible:
                        rows.append(
                            SidebarRow(
                                "session",
                                workspace=ws_rows.path,
                                session_key=session.key,
                                section_id="workspaces",
                            )
                        )
                    if ws_rows.hidden > 0 or ws_rows.entry.has_more_on_disk:
                        rows.append(
                            SidebarRow(
                                "more",
                                workspace=ws_rows.path,
                                hidden_count=ws_rows.hidden,
                                section_id="workspaces",
                            )
                        )
                    if ws_rows.can_collapse:
                        rows.append(SidebarRow("less", workspace=ws_rows.path, section_id="workspaces"))
            rows.append(SidebarRow("add", section_id="workspaces"))
        return rows

    def _rows_for_model(self, model: WorkbenchRows) -> list[SidebarRow]:
        """Return the tree rows for ``model``, reusing them while it is still the cached model instance."""
        providers = self._active_section_providers()
        if any(provider.id != "bots" for provider in providers):
            return self._build_rows_from(model)
        cached = self._built_rows_cache
        if cached is not None and cached[0] is model:
            return cached[1]
        rows = self._build_rows_from(model)
        self._built_rows_cache = (model, rows)
        return rows

    def build_rows(self) -> list[SidebarRow]:
        """Materialize the VS Code-style collapsible ``BOTS`` and ``WORKSPACES`` tree rows.

        Rows are derived from the revision-keyed row model and cached as well: a frame that only
        scrolls, hovers or moves the selection reuses them, while any row-relevant mutation (session,
        workspace, bot, pin, collapse, anchor) bumps the revision and rebuilds them next call.
        """
        return self._rows_for_model(self._rows_model())

    def _is_bot_row_active(
        self,
        bot_id: str,
        *,
        bot_sessions: Mapping[str, TuiSessionState] | None = None,
    ) -> bool:
        active_key = self.workbench.active_session_key
        if active_key is None:
            return False
        linked = bot_sessions.get(bot_id) if bot_sessions is not None else self.workbench.session_for_bot(bot_id)
        return linked is not None and linked.key == active_key

    def _selected_index(
        self,
        rows: list[SidebarRow],
        *,
        bot_sessions: Mapping[str, TuiSessionState] | None = None,
    ) -> int:
        if not rows:
            return 0
        if self._selected is not None:
            for idx, row in enumerate(rows):
                if row.identity == self._selected:
                    return idx
        active_key = self.workbench.active_session_key
        if active_key is not None:
            for idx, row in enumerate(rows):
                if row.kind == "session" and row.session_key == active_key:
                    self._selected = row.identity
                    return idx
                if (
                    row.kind == "bot"
                    and row.session_key is not None
                    and self._is_bot_row_active(row.session_key, bot_sessions=bot_sessions)
                ):
                    self._selected = row.identity
                    return idx
        for idx, row in enumerate(rows):
            if row.kind in ("bot", "workspace"):
                self._selected = row.identity
                return idx
        self._selected = rows[0].identity
        return 0

    @staticmethod
    def _needs_you_row(rows: Sequence[SidebarRow]) -> SidebarRow | None:
        return rows[0] if rows and rows[0].kind == "needs_you" else None

    @staticmethod
    def _split_rows(
        rows: Sequence[SidebarRow],
    ) -> tuple[
        SidebarRow | None,
        list[SidebarRow],
        list[tuple[str, SidebarRow, list[SidebarRow]]],
        SidebarRow | None,
        list[SidebarRow],
    ]:
        """Partition unified sidebar rows into BOTS, custom plugin sections, and WORKSPACES panes."""
        bots_header: SidebarRow | None = None
        bots_items: list[SidebarRow] = []
        custom_sections: list[tuple[str, SidebarRow, list[SidebarRow]]] = []
        ws_header: SidebarRow | None = None
        ws_items: list[SidebarRow] = []
        section: str = "workspaces"
        current_custom: list[SidebarRow] | None = None
        for row in rows:
            if row.kind == "needs_you":
                continue
            if row.kind == "section" and row.session_key == "bots":
                bots_header = row
                section = "bots"
                current_custom = None
            elif row.kind == "section" and row.session_key == "workspaces":
                ws_header = row
                section = "workspaces"
                current_custom = None
            elif row.kind == "section" and row.session_key is not None:
                section = row.session_key
                current_custom = []
                custom_sections.append((row.session_key, row, current_custom))
            elif section == "bots":
                bots_items.append(row)
            elif section == "workspaces":
                ws_items.append(row)
            elif current_custom is not None:
                current_custom.append(row)
        return bots_header, bots_items, custom_sections, ws_header, ws_items

    def _pane_layout(
        self,
        list_y: int,
        list_height: int,
        bots_header: SidebarRow | None,
        bots_items: Sequence[SidebarRow],
        custom_sections: Sequence[tuple[str, SidebarRow, Sequence[SidebarRow]]],
        ws_items: Sequence[SidebarRow],
        *,
        has_needs_you: bool = False,
    ) -> _PaneLayout:
        """Compute VS Code-style stacked pane geometry for plugin sections and WORKSPACES."""
        if has_needs_you and list_height >= 1:
            inner = self._pane_layout_inner(
                list_y + 1, list_height - 1, bots_header, bots_items, custom_sections, ws_items
            )
            return replace(inner, needs_you_y=list_y)
        return self._pane_layout_inner(list_y, list_height, bots_header, bots_items, custom_sections, ws_items)

    def _pane_layout_inner(
        self,
        list_y: int,
        list_height: int,
        bots_header: SidebarRow | None,
        bots_items: Sequence[SidebarRow],
        custom_sections: Sequence[tuple[str, SidebarRow, Sequence[SidebarRow]]],
        ws_items: Sequence[SidebarRow],
    ) -> _PaneLayout:
        del ws_items
        if list_height <= 0:
            return _PaneLayout(None, list_y, 0, None, None, list_y, 0, 0)

        ws_collapsed = self.workbench.workspaces_section_collapsed

        # Pure WORKSPACES layout when no plugin sidebar sections (neither BOTS nor custom) are registered.
        if bots_header is None and not custom_sections:
            ws_body_h = 0 if ws_collapsed else max(0, list_height - 1)
            return _PaneLayout(None, list_y, 0, None, list_y, list_y + 1, ws_body_h, 0)

        # Custom plugin sections (with or without BOTS): allocate headers + bounded bodies cleanly above WORKSPACES.
        if custom_sections:
            bots_collapsed = self.workbench.bots_section_collapsed
            cursor_y = list_y
            remaining = list_height

            bots_header_y: int | None = None
            bots_body_y = list_y
            bots_body_h = 0
            splitter_y: int | None = None

            # Reserve at least 1 row per remaining section header (custom + workspaces).
            reserved_after_bots = len(custom_sections) + 1
            if bots_header is not None and remaining > 0:
                bots_header_y = cursor_y
                cursor_y += 1
                remaining -= 1
                bots_body_y = cursor_y
                if not bots_collapsed and bots_items:
                    avail_for_bots = max(0, remaining - reserved_after_bots)
                    bots_cap = max(1, round(list_height * DEFAULT_BOTS_SPLIT_RATIO))
                    bots_body_h = min(len(bots_items), bots_cap, avail_for_bots)
                    cursor_y += bots_body_h
                    remaining -= bots_body_h

            custom_panes: list[_CustomPaneLayout] = []
            for idx, (sec_id, sec_header, sec_items) in enumerate(custom_sections):
                if remaining <= 0:
                    break
                header_y = cursor_y
                cursor_y += 1
                remaining -= 1
                body_y = cursor_y
                collapsed = self._custom_section_collapsed.get(sec_id, False)
                # Leave room for subsequent custom headers + WORKSPACES header (and body when expanded).
                later_headers = (len(custom_sections) - idx - 1) + 1
                min_ws_body = 0 if ws_collapsed else min(2, max(0, remaining - later_headers))
                avail_for_body = max(0, remaining - later_headers - min_ws_body)
                if collapsed or not sec_items or avail_for_body <= 0:
                    body_h = 0
                else:
                    later_expanded = [
                        len(later_items)
                        for later_id, _lh, later_items in custom_sections[idx + 1 :]
                        if not self._custom_section_collapsed.get(later_id, False) and later_items
                    ]
                    if later_expanded:
                        share = max(1, avail_for_body // (len(later_expanded) + 1))
                        reserve_for_later = sum(min(count, share) for count in later_expanded)
                        cap_for_this = max(1, avail_for_body - reserve_for_later)
                        body_h = min(len(sec_items), cap_for_this)
                    else:
                        body_h = min(len(sec_items), avail_for_body)
                cursor_y += body_h
                remaining -= body_h
                custom_panes.append(
                    _CustomPaneLayout(
                        provider_id=sec_id,
                        header_y=header_y,
                        body_y=body_y,
                        body_h=body_h,
                        header_row=sec_header,
                        items=tuple(sec_items),
                    )
                )

            if remaining <= 0:
                return _PaneLayout(
                    bots_header_y,
                    bots_body_y,
                    bots_body_h,
                    splitter_y,
                    None,
                    cursor_y,
                    0,
                    0,
                    tuple(custom_panes),
                )
            ws_header_y = cursor_y
            ws_body_y = ws_header_y + 1
            ws_body_h = 0 if ws_collapsed else max(0, remaining - 1)
            return _PaneLayout(
                bots_header_y,
                bots_body_y,
                bots_body_h,
                splitter_y,
                ws_header_y,
                ws_body_y,
                ws_body_h,
                0,
                tuple(custom_panes),
            )

        # Standard BOTS + WORKSPACES dual-pane split.
        if list_height == 1:
            return _PaneLayout(list_y, list_y + 1, 0, None, None, list_y + 1, 0, 0)

        bots_collapsed = self.workbench.bots_section_collapsed

        if bots_collapsed and ws_collapsed:
            return _PaneLayout(list_y, list_y + 1, 0, None, list_y + 1, list_y + 2, 0, 0)
        if bots_collapsed:
            return _PaneLayout(list_y, list_y + 1, 0, None, list_y + 1, list_y + 2, max(0, list_height - 2), 0)
        if ws_collapsed:
            bots_h = max(0, list_height - 2)
            ws_header_y = list_y + list_height - 1
            return _PaneLayout(list_y, list_y + 1, bots_h, None, ws_header_y, ws_header_y + 1, 0, 0)

        # Both sections expanded.
        if not bots_items:
            # No bots and no '+ New bot' affordance: keep BOTS as a compact header so WORKSPACES gets all rows.
            return _PaneLayout(list_y, list_y + 1, 0, None, list_y + 1, list_y + 2, max(0, list_height - 2), 0)

        if list_height < 5:
            # Very short viewport: omit the horizontal splitter so headers and at least one body row remain usable.
            bots_h = 1 if list_height >= 3 else 0
            ws_header_y = list_y + 1 + bots_h
            ws_h = max(0, list_height - 2 - bots_h)
            return _PaneLayout(list_y, list_y + 1, bots_h, None, ws_header_y, ws_header_y + 1, ws_h, 0)

        # Full VS Code dual-pane split with a 1-row draggable horizontal splitter between panes.
        split_body_total = list_height - 3
        max_bots = max(1, split_body_total - 1)
        saved_ratio = self.workbench.bots_section_ratio
        if saved_ratio is not None:
            bots_h = max(1, min(max_bots, round(split_body_total * saved_ratio)))
        else:
            default_cap = max(2, round(split_body_total * DEFAULT_BOTS_SPLIT_RATIO))
            bots_h = max(1, min(max_bots, min(len(bots_items), default_cap)))
        ws_h = max(0, split_body_total - bots_h)
        bots_body_y = list_y + 1
        splitter_y = bots_body_y + bots_h
        ws_header_y = splitter_y + 1
        ws_body_y = ws_header_y + 1
        return _PaneLayout(list_y, bots_body_y, bots_h, splitter_y, ws_header_y, ws_body_y, ws_h, split_body_total)

    def _set_split_from_bots_height(self, target_bots_h: int, split_body_total: int) -> bool:
        """Update persisted BOTS/WORKSPACES split ratio from a desired BOTS body height."""
        if split_body_total < 2:
            return False
        clamped_h = max(1, min(split_body_total - 1, target_bots_h))
        ratio = clamp_section_split_ratio(clamped_h / split_body_total)
        if ratio == self.workbench.bots_section_ratio:
            return False
        self.workbench.bots_section_ratio = ratio
        return True

    def _adjust_split_rows(self, delta: int) -> bool:
        """Adjust the horizontal pane splitter by ``delta`` rows using keyboard navigation."""
        list_y, list_height = self._list_bounds()
        rows = self.build_rows()
        needs_you_row = self._needs_you_row(rows)
        bots_header, bots_items, custom_sections, _, ws_items = self._split_rows(rows)
        layout = self._pane_layout(
            list_y,
            list_height,
            bots_header,
            bots_items,
            custom_sections,
            ws_items,
            has_needs_you=needs_you_row is not None,
        )
        if layout.splitter_y is None or layout.split_body_total < 2:
            return False
        return self._set_split_from_bots_height(layout.bots_body_h + delta, layout.split_body_total)

    def row_screen_y(self, identity: tuple[str, Path | None, str | None]) -> int | None:
        """Return the screen y-coordinate of ``identity`` if currently visible, else ``None``."""
        list_y, list_height = self._list_bounds()
        rows = self.build_rows()
        needs_you_row = self._needs_you_row(rows)
        bots_header, bots_items, custom_sections, ws_header, ws_items = self._split_rows(rows)
        layout = self._pane_layout(
            list_y,
            list_height,
            bots_header,
            bots_items,
            custom_sections,
            ws_items,
            has_needs_you=needs_you_row is not None,
        )
        if needs_you_row is not None and needs_you_row.identity == identity:
            return layout.needs_you_y
        if bots_header is not None and bots_header.identity == identity:
            return layout.bots_header_y
        if ws_header is not None and ws_header.identity == identity:
            return layout.ws_header_y
        for pane in layout.custom_panes:
            if pane.header_row.identity == identity:
                return pane.header_y
            if pane.body_h > 0:
                scroll_top = self._custom_scroll_tops.get(pane.provider_id, 0)
                for idx, item in enumerate(pane.items):
                    if item.identity == identity:
                        rel = idx - scroll_top
                        return pane.body_y + rel if 0 <= rel < pane.body_h else None
        if layout.bots_body_h > 0:
            for idx, item in enumerate(bots_items):
                if item.identity == identity:
                    rel = idx - self._bots_scroll_top
                    return layout.bots_body_y + rel if 0 <= rel < layout.bots_body_h else None
        if layout.ws_body_h > 0:
            for idx, item in enumerate(ws_items):
                if item.identity == identity:
                    rel = idx - self._scroll_top
                    return layout.ws_body_y + rel if 0 <= rel < layout.ws_body_h else None
        return None

    def _ensure_row_visible(
        self,
        row: SidebarRow,
        bots_items: Sequence[SidebarRow],
        ws_items: Sequence[SidebarRow],
        layout: _PaneLayout,
    ) -> None:
        """Scroll whichever pane owns ``row`` so it is visible."""
        if row.kind in ("needs_you", "section"):
            return
        if row.kind in ("bot", "add_bot"):
            if layout.bots_body_h <= 0:
                return
            for idx, item in enumerate(bots_items):
                if item.identity == row.identity:
                    if idx < self._bots_scroll_top:
                        self._bots_scroll_top = idx
                    elif idx >= self._bots_scroll_top + layout.bots_body_h:
                        self._bots_scroll_top = idx - layout.bots_body_h + 1
                    return
            return
        if row.kind in ("plugin_item", "plugin_add"):
            for pane in layout.custom_panes:
                if pane.provider_id != row.section_id or pane.body_h <= 0:
                    continue
                scroll_top = self._custom_scroll_tops.get(pane.provider_id, 0)
                for idx, item in enumerate(pane.items):
                    if item.identity == row.identity:
                        if idx < scroll_top:
                            self._custom_scroll_tops[pane.provider_id] = idx
                        elif idx >= scroll_top + pane.body_h:
                            self._custom_scroll_tops[pane.provider_id] = idx - pane.body_h + 1
                        return
            return
        if layout.ws_body_h <= 0:
            return
        for idx, item in enumerate(ws_items):
            if item.identity == row.identity:
                if idx < self._scroll_top:
                    self._scroll_top = idx
                elif idx >= self._scroll_top + layout.ws_body_h:
                    self._scroll_top = idx - layout.ws_body_h + 1
                return

    def _is_row_visible(
        self,
        row: SidebarRow,
        bots_items: Sequence[SidebarRow],
        ws_items: Sequence[SidebarRow],
        layout: _PaneLayout,
    ) -> bool:
        if row.kind == "needs_you":
            return layout.needs_you_y is not None
        if row.kind == "section":
            if row.session_key == "bots":
                return layout.bots_header_y is not None
            if row.session_key == "workspaces":
                return layout.ws_header_y is not None
            return any(
                pane.provider_id == row.session_key and pane.header_y is not None for pane in layout.custom_panes
            )
        if row.kind in ("bot", "add_bot"):
            if layout.bots_body_h <= 0:
                return False
            for idx, item in enumerate(bots_items):
                if item.identity == row.identity:
                    return self._bots_scroll_top <= idx < self._bots_scroll_top + layout.bots_body_h
            return False
        if row.kind in ("plugin_item", "plugin_add"):
            for pane in layout.custom_panes:
                if pane.provider_id != row.section_id or pane.body_h <= 0:
                    continue
                scroll_top = self._custom_scroll_tops.get(pane.provider_id, 0)
                for idx, item in enumerate(pane.items):
                    if item.identity == row.identity:
                        return scroll_top <= idx < scroll_top + pane.body_h
            return False
        if layout.ws_body_h <= 0:
            return False
        for idx, item in enumerate(ws_items):
            if item.identity == row.identity:
                return self._scroll_top <= idx < self._scroll_top + layout.ws_body_h
        return False

    def _ensure_visible(self, index: int, height: int) -> None:
        rows = self.build_rows()
        if not rows or not (0 <= index < len(rows)):
            return
        list_y, list_height = self._list_bounds()
        needs_you_row = self._needs_you_row(rows)
        bots_header, bots_items, custom_sections, _, ws_items = self._split_rows(rows)
        layout = self._pane_layout(
            list_y,
            list_height if list_height > 0 else height,
            bots_header,
            bots_items,
            custom_sections,
            ws_items,
            has_needs_you=needs_you_row is not None,
        )
        self._ensure_row_visible(rows[index], bots_items, ws_items, layout)

    def _row_under_pointer(self) -> SidebarRow | None:
        """Return the list row under the pointer, if it is over one."""
        pointer = self._pointer
        if pointer is None or self.rect.empty:
            return None
        x, y = pointer
        if not self.rect.contains(x, y):
            return None
        list_y, list_height = self._list_bounds()
        if list_height <= 0 or y < list_y or y >= list_y + list_height:
            return None
        rows = self.build_rows()
        needs_you_row = self._needs_you_row(rows)
        bots_header, bots_items, custom_sections, ws_header, ws_items = self._split_rows(rows)
        layout = self._pane_layout(
            list_y,
            list_height,
            bots_header,
            bots_items,
            custom_sections,
            ws_items,
            has_needs_you=needs_you_row is not None,
        )
        if layout.needs_you_y is not None and y == layout.needs_you_y:
            return needs_you_row
        if layout.splitter_y is not None and y == layout.splitter_y:
            return None
        if layout.bots_header_y is not None and y == layout.bots_header_y:
            return bots_header
        if layout.ws_header_y is not None and y == layout.ws_header_y:
            return ws_header
        for pane in layout.custom_panes:
            if pane.header_y is not None and y == pane.header_y:
                return pane.header_row
            if pane.body_h > 0 and pane.body_y <= y < pane.body_y + pane.body_h:
                if len(pane.items) > pane.body_h and x >= self.rect.right - _SCROLLBAR_COLS:
                    return None
                scroll_top = self._custom_scroll_tops.get(pane.provider_id, 0)
                idx = scroll_top + (y - pane.body_y)
                return pane.items[idx] if 0 <= idx < len(pane.items) else None
        if layout.bots_body_h > 0 and layout.bots_body_y <= y < layout.bots_body_y + layout.bots_body_h:
            if self._bots_scrollbar_visible and x >= self.rect.right - _SCROLLBAR_COLS:
                return None
            idx = self._bots_scroll_top + (y - layout.bots_body_y)
            return bots_items[idx] if 0 <= idx < len(bots_items) else None
        if layout.ws_body_h > 0 and layout.ws_body_y <= y < layout.ws_body_y + layout.ws_body_h:
            if self._scrollbar_visible and x >= self.rect.right - _SCROLLBAR_COLS:
                return None
            idx = self._scroll_top + (y - layout.ws_body_y)
            return ws_items[idx] if 0 <= idx < len(ws_items) else None
        return None

    @staticmethod
    def _is_anchorable_row(row: SidebarRow | None) -> bool:
        return row is not None and row.kind in ("workspace", "session", "more", "less") and row.workspace is not None

    def _hover_row(self) -> SidebarRow | None:
        """Return the hovered row when it anchors a workspace; section/bot/add rows have no workspace anchor."""
        row = self._row_under_pointer()
        return row if self._is_anchorable_row(row) else None

    def _sync_freeze(self, *, prefer_hover: bool = False) -> None:
        """Anchor the row the reader is on; the rest of the sidebar keeps sorting live around it.

        Only a workspace header or a session row is anchored: a ``more``/``less`` row holds its workspace
        header, and section/bot/add rows fall back to the focused selection (or release the anchor).
        """
        target: SidebarRow | None = None
        if prefer_hover and self._hovered:
            target = self._hover_row()
        if target is None and self._focused:
            rows = self.build_rows()
            if rows:
                selected = rows[self._selected_index(rows)]
                if self._is_anchorable_row(selected):
                    target = selected
        if target is None and self._hovered:
            target = self._hover_row()
        if target is None or target.workspace is None:
            self.workbench.clear_sort_anchor()
            return
        self.workbench.set_sort_anchor(target.workspace, target.session_key if target.kind == "session" else None)

    def on_focus(self) -> None:
        self._focused = True
        self._follow_selection = True
        rows = self.build_rows()
        if rows:
            idx = self._selected_index(rows)
            self._selected = rows[idx].identity
        self._clear_pointer_cursor()
        self._release_hint_animation()
        self._reset_hint_scroll()
        self._sync_freeze()
        self._request_repaint()

    def on_blur(self) -> None:
        self._focused = False
        self._renaming_key = None
        self._rename_text = ""
        self._rename_cursor = 0
        self._reset_hint_scroll()
        self._sync_freeze()
        self._request_repaint()

    def on_unmount(self) -> None:
        """Release the slide's frame-loop animation when the sidebar leaves the tree."""
        self._clear_pointer_cursor()
        self._release_hint_animation()
        self._reset_hint_scroll()

    def layout(self, rect) -> None:
        super().layout(rect)
        if self.rect.empty or self._footer_rows(self.rect.height) == 0:
            self._clear_pointer_cursor()
            self._release_hint_animation()

    def measure(self, constraints: Constraints) -> Size:
        width = constraints.max_width if constraints.max_width is not None else self.workbench.sidebar_width
        height = constraints.max_height if constraints.max_height is not None else 1
        return constraints.constrain(Size(width, height))

    @staticmethod
    def _header_rows(height: int) -> int:
        return 1 if height >= 7 else 0

    @staticmethod
    def _footer_rows(height: int) -> int:
        if height >= 9:
            return 3
        if height >= 6:
            return 2
        if height >= 4:
            return 1
        return 0

    def _list_bounds(self) -> tuple[int, int]:
        height = self.rect.height
        header_rows = self._header_rows(height)
        footer_rows = self._footer_rows(height)
        return self.rect.y + header_rows, max(0, height - header_rows - footer_rows)

    def _resolve_panes(
        self,
        rows: list[SidebarRow],
        list_y: int,
        list_height: int,
    ) -> tuple[
        SidebarRow | None,
        SidebarRow | None,
        list[SidebarRow],
        list[tuple[str, SidebarRow, list[SidebarRow]]],
        SidebarRow | None,
        list[SidebarRow],
        _PaneLayout,
    ]:
        """Partition ``rows`` and compute ``_PaneLayout``, reusing the last result when unchanged."""
        cached_rows = self._built_rows_cache
        rows_ref: object | None = cached_rows[1] if (cached_rows is not None and cached_rows[1] is rows) else None
        key: tuple[object, ...] | None = (
            (list_y, list_height, self.workbench.bots_section_ratio, self.workbench.revision)
            if rows_ref is not None and not self._custom_items_cache
            else None
        )
        cached = self._pane_layout_cache
        if key is not None and cached is not None and cached[0] is rows and cached[1] == key:
            return cached[2]
        needs_you_row = self._needs_you_row(rows)
        bots_header, bots_items, custom_sections, ws_header, ws_items = self._split_rows(rows)
        layout = self._pane_layout(
            list_y,
            list_height,
            bots_header,
            bots_items,
            custom_sections,
            ws_items,
            has_needs_you=needs_you_row is not None,
        )
        result = (needs_you_row, bots_header, bots_items, custom_sections, ws_header, ws_items, layout)
        if key is not None and rows_ref is not None:
            self._pane_layout_cache = (rows_ref, key, result)
        return result

    def render(self, canvas: Canvas) -> None:
        self._new_hitboxes.clear()
        self._section_action_hitboxes.clear()
        self._fold_all_hitbox = None
        self._bots_scrollbar_visible = False
        self._scrollbar_visible = False
        self._splitter_y = None
        if self.rect.empty:
            self._release_hint_animation()
            return
        theme = self.theme
        icons = self.icons
        model = self._rows_model()
        rows = self._rows_for_model(model)
        bot_sessions = model.bot_sessions
        height = self.rect.height
        header_rows = self._header_rows(height)
        footer_rows = self._footer_rows(height)
        list_y = self.rect.y + header_rows
        list_height = max(0, height - header_rows - footer_rows)

        selected_row: SidebarRow | None = None
        if rows:
            selected_idx = self._selected_index(rows, bot_sessions=bot_sessions)
            selected_row = rows[selected_idx]

        needs_you_row: SidebarRow | None = None
        bots_header: SidebarRow | None = None
        bots_items: list[SidebarRow] = []
        custom_sections: list[tuple[str, SidebarRow, list[SidebarRow]]] = []
        ws_header: SidebarRow | None = None
        ws_items: list[SidebarRow] = []
        layout: _PaneLayout | None = None

        if list_height > 0:
            needs_you_row, bots_header, bots_items, custom_sections, ws_header, ws_items, layout = self._resolve_panes(
                rows, list_y, list_height
            )
            self._splitter_y = layout.splitter_y
            if self._focused and self._follow_selection and selected_row is not None:
                self._ensure_row_visible(selected_row, bots_items, ws_items, layout)

            max_bots_scroll = max(0, len(bots_items) - layout.bots_body_h)
            self._bots_scroll_top = max(0, min(self._bots_scroll_top, max_bots_scroll))
            max_ws_scroll = max(0, len(ws_items) - layout.ws_body_h)
            self._scroll_top = max(0, min(self._scroll_top, max_ws_scroll))
            for pane in layout.custom_panes:
                max_custom_scroll = max(0, len(pane.items) - pane.body_h)
                cur = self._custom_scroll_tops.get(pane.provider_id, 0)
                self._custom_scroll_tops[pane.provider_id] = max(0, min(cur, max_custom_scroll))

        rx = self.rect.x
        ry = self.rect.y
        rw = self.rect.width
        body_h = header_rows + list_height
        rx1 = rx + rw
        ry1 = ry + body_h
        now = self._clock()
        can_cache_body = (
            body_h > 0
            and not custom_sections
            and self._row_canvas_cache is not None
            and not canvas.uses_rust
            and canvas._cells is not None
            and 0 <= rx
            and rx1 <= canvas.width
            and 0 <= ry
            and ry1 <= canvas.height
        )
        body_key: tuple[object, ...] | None = None
        if can_cache_body:
            assert canvas._cells is not None
            cells = canvas._cells
            row_uniform = canvas._row_uniform
            clean_from = canvas._row_clean_from
            base_cell = cells[ry][rx]
            uniform_bg = (
                base_cell.character == " "
                and base_cell.style == Style(background=base_cell.style.background)
                and all(
                    cells[y][rx] is base_cell
                    and (
                        (row_uniform is not None and row_uniform[y]) or (clean_from is not None and rx >= clean_from[y])
                    )
                    for y in range(ry, ry1)
                )
            )
            if uniform_bg:
                ptr = self._pointer
                body_ptr = ptr if (ptr is not None and ry <= ptr[1] < ry1) else None
                ny_summary = (
                    self._needs_you_summary()
                    if (needs_you_row is not None and self._needs_you_summary is not None)
                    else None
                )
                body_key = (
                    rx,
                    ry,
                    rw,
                    body_h,
                    base_cell.style.background,
                    self.workbench.active_session_key,
                    selected_row.identity if (self._focused and selected_row is not None) else None,
                    self._bots_scroll_top,
                    self._scroll_top,
                    self._focused,
                    self._hovered,
                    body_ptr,
                    self._splitter_grab,
                    self.workbench.bots_section_ratio,
                    self._spinner_index if model.spinning else -1,
                    self._reduced_motion(),
                    self._renaming_key,
                    self._rename_text,
                    self._rename_cursor,
                    int(now) if rw >= _TIME_MIN_WIDTH else 0,
                    ny_summary,
                    self._on_collapse_all is not None,
                    self._has_new_bot_action(),
                    self._last_provider_signature,
                )
                cached_body = self._body_canvas_cache
                if (
                    cached_body is not None
                    and cached_body[0] is theme
                    and cached_body[1] is icons
                    and cached_body[2] is model
                    and cached_body[3] == body_key
                ):
                    canvas.blit_rect(cached_body[4], rx, ry)
                    self._new_hitboxes.update(cached_body[5])
                    self._section_action_hitboxes.update(cached_body[6])
                    self._fold_all_hitbox = cached_body[7]
                    self._bots_scrollbar_visible = cached_body[8]
                    self._scrollbar_visible = cached_body[9]
                    self._splitter_y = cached_body[10]
                    if footer_rows:
                        self._paint_footer(canvas, footer_rows, selected_row=selected_row)
                    else:
                        self._release_hint_animation()
                    return

        if header_rows:
            self._paint_header(canvas, self.rect.y, model)

        if list_height > 0 and layout is not None:
            show_bots_bar = layout.bots_body_h > 0 and len(bots_items) > layout.bots_body_h and self.rect.width >= 18
            show_ws_bar = layout.ws_body_h > 0 and len(ws_items) > layout.ws_body_h and self.rect.width >= 18
            self._bots_scrollbar_visible = show_bots_bar
            self._scrollbar_visible = show_ws_bar

            labels = model.labels
            scores = model.scores
            guide_fg = blend(theme.border, theme.muted, 0.55)
            sel_sub = blend(theme.subtle, theme.text, 0.65)
            section_bg = blend(theme.surface, theme.surface_alt, 0.45)

            def paint_item(y: int, row: SidebarRow, row_width: int) -> None:
                is_selected = self._focused and selected_row is not None and row.identity == selected_row.identity
                plugin_entry = (
                    self._custom_item_map.get(row.session_key)
                    if row.kind == "plugin_item" and row.session_key is not None
                    else None
                )
                is_active = (
                    (row.kind == "session" and row.session_key == self.workbench.active_session_key)
                    or (
                        row.kind == "bot"
                        and row.session_key is not None
                        and self._is_bot_row_active(row.session_key, bot_sessions=bot_sessions)
                    )
                    or (plugin_entry is not None and plugin_entry[1].active)
                )
                is_hovered = self._pointer_in(y, self.rect.x, self.rect.x + row_width)
                if is_selected:
                    bg: str | None = theme.selection
                elif row.kind == "section":
                    bg = theme.surface_alt if is_hovered else section_bg
                elif row.kind == "workspace":
                    bg = theme.surface_alt if is_hovered else theme.surface
                elif is_active:
                    bg = blend(theme.surface, theme.accent, 0.12)
                elif is_hovered:
                    bg = theme.surface
                else:
                    bg = None
                session = (
                    self.workbench.sessions.get(row.session_key)
                    if row.kind == "session" and row.session_key is not None
                    else None
                )
                if session is not None and self._renaming_key != row.session_key and self._row_canvas_cache is not None:
                    canvas.blit_row(
                        self._session_row_canvas(
                            row_width,
                            row,
                            session,
                            bg=bg,
                            active=is_active,
                            selected=is_selected,
                            hovered=is_hovered,
                            now=now,
                            guide_fg=guide_fg,
                            sel_sub=sel_sub,
                        ),
                        self.rect.x,
                        y,
                    )
                    return
                if bg is not None:
                    canvas.fill(self.rect.x, y, row_width, 1, Style(background=bg))
                self._paint_row(
                    canvas,
                    y,
                    row_width,
                    row,
                    labels,
                    scores,
                    now=now,
                    bg=bg,
                    active=is_active,
                    selected=is_selected,
                    bot_sessions=bot_sessions,
                    model=model,
                    guide_fg=guide_fg,
                    sel_sub=sel_sub,
                )

            if layout.needs_you_y is not None and needs_you_row is not None:
                is_ny_sel = (
                    self._focused and selected_row is not None and needs_you_row.identity == selected_row.identity
                )
                is_ny_hov = self._pointer_in(layout.needs_you_y, self.rect.x, self.rect.right)
                self._paint_needs_you_row(
                    canvas,
                    self.rect.x,
                    layout.needs_you_y,
                    self.rect.width,
                    selected=is_ny_sel,
                    hovered=is_ny_hov,
                )

            if layout.bots_header_y is not None and bots_header is not None:
                paint_item(layout.bots_header_y, bots_header, self.rect.width)
            if layout.bots_body_h > 0:
                bots_w = max(1, self.rect.width - (_SCROLLBAR_COLS if show_bots_bar else 0))
                for offset in range(layout.bots_body_h):
                    row_idx = self._bots_scroll_top + offset
                    if row_idx >= len(bots_items):
                        break
                    paint_item(layout.bots_body_y + offset, bots_items[row_idx], bots_w)
                if show_bots_bar:
                    self._paint_scrollbar(
                        canvas,
                        layout.bots_body_y,
                        layout.bots_body_h,
                        len(bots_items),
                        scroll_top=self._bots_scroll_top,
                    )

            for pane in layout.custom_panes:
                if pane.header_y is not None:
                    paint_item(pane.header_y, pane.header_row, self.rect.width)
                if pane.body_h > 0:
                    show_custom_bar = len(pane.items) > pane.body_h and self.rect.width >= 18
                    custom_w = max(1, self.rect.width - (_SCROLLBAR_COLS if show_custom_bar else 0))
                    scroll_top = self._custom_scroll_tops.get(pane.provider_id, 0)
                    for offset in range(pane.body_h):
                        row_idx = scroll_top + offset
                        if row_idx >= len(pane.items):
                            break
                        paint_item(pane.body_y + offset, pane.items[row_idx], custom_w)
                    if show_custom_bar:
                        self._paint_scrollbar(
                            canvas,
                            pane.body_y,
                            pane.body_h,
                            len(pane.items),
                            scroll_top=scroll_top,
                        )

            if layout.splitter_y is not None:
                splitter_hot = self._splitter_grab or self._pointer_in(layout.splitter_y, self.rect.x, self.rect.right)
                glyph = "━" if splitter_hot else "─"
                fg = theme.accent_bright if splitter_hot else theme.border
                canvas.draw_spans(
                    self.rect.x,
                    layout.splitter_y,
                    (Span(glyph * self.rect.width, Style(foreground=fg, bold=splitter_hot)),),
                    max_width=self.rect.width,
                )

            if layout.ws_header_y is not None and ws_header is not None:
                paint_item(layout.ws_header_y, ws_header, self.rect.width)
            if layout.ws_body_h > 0:
                ws_w = max(1, self.rect.width - (_SCROLLBAR_COLS if show_ws_bar else 0))
                for offset in range(layout.ws_body_h):
                    row_idx = self._scroll_top + offset
                    if row_idx >= len(ws_items):
                        break
                    paint_item(layout.ws_body_y + offset, ws_items[row_idx], ws_w)
                if show_ws_bar:
                    self._paint_scrollbar(
                        canvas,
                        layout.ws_body_y,
                        layout.ws_body_h,
                        len(ws_items),
                        scroll_top=self._scroll_top,
                    )

        if body_key is not None and canvas._cells is not None:
            cells = canvas._cells
            snap_canvas = Canvas(rw, body_h, _use_rust=False)
            snap_canvas._cells = [list(cells[y][rx:rx1]) for y in range(ry, ry1)]
            snap_canvas._row_uniform = [False] * body_h
            snap_canvas._row_clean_from = [rw] * body_h
            self._body_canvas_cache = (
                theme,
                icons,
                model,
                body_key,
                snap_canvas,
                dict(self._new_hitboxes),
                dict(self._section_action_hitboxes),
                self._fold_all_hitbox,
                self._bots_scrollbar_visible,
                self._scrollbar_visible,
                self._splitter_y,
            )

        if footer_rows:
            self._paint_footer(canvas, footer_rows, selected_row=selected_row)
        else:
            self._release_hint_animation()

    def _pointer_in(self, y: int, x_start: int, x_end: int) -> bool:
        return self._pointer is not None and self._pointer[1] == y and x_start <= self._pointer[0] < x_end

    def _paint_header(self, canvas: Canvas, y: int, model: WorkbenchRows | None = None) -> None:
        theme = self.theme
        icons = self.icons
        x = self.rect.x
        width = self.rect.width
        focused = self._focused
        fill = blend(theme.surface_alt, theme.accent, 0.24) if focused else theme.surface_alt
        canvas.fill(x, y, width, 1, Style(background=fill))

        right_end = x + width
        has_expanded = any(not entry.collapsed for entry in self.workbench.workspaces.values())
        if self._on_collapse_all is not None and width >= 18:
            fold_glyph = icons.collapse_all if has_expanded else icons.expand_all
            fold_label = f" {fold_glyph} "
            fold_w = display_width(fold_label)
            fold_x = right_end - fold_w
            hovered = self._pointer_in(y, fold_x, right_end)
            canvas.draw_spans(
                fold_x,
                y,
                (
                    Span(
                        fold_label,
                        Style(
                            foreground=theme.accent_bright if hovered else theme.subtle,
                            background=fill,
                            bold=hovered,
                        ),
                    ),
                ),
                max_width=fold_w,
            )
            self._fold_all_hitbox = (y, fold_x, fold_x + fold_w)
            right_end = fold_x

        attn, work, unread = model.global_summary if model is not None else self.workbench.global_summary()
        summary = _rollup_spans(attn, work, unread, theme, bg=fill, icons=icons)
        summary_w = sum(display_width(span.text) for span in summary)
        avail = right_end - x
        full_title = "Workspaces"
        short_title = "WS"
        lead = f" {icons.workspaces} "
        lead_w = display_width(lead)
        if summary_w > 0:
            if avail >= display_width(f"{lead}{full_title}") + summary_w + 1:
                title_text = full_title
            elif avail >= display_width(f"{lead}{short_title}") + summary_w + 1:
                title_text = short_title
            else:
                title_text = full_title if width >= 22 else short_title
                summary = ()
                summary_w = 0
        else:
            title_text = full_title if width >= 22 else short_title
        if summary_w > 0:
            sum_x = right_end - summary_w
            canvas.draw_spans(sum_x, y, summary, max_width=summary_w)
            right_end = sum_x - 1

        left_budget = max(1, right_end - x)
        if focused and width >= 2:
            lead_spans: tuple[Span, ...] = (
                Span("\u258c", Style(foreground=theme.accent_bright, background=fill, bold=True)),
                Span(f"{icons.workspaces} ", Style(foreground=theme.accent, background=fill, bold=True)),
            )
        else:
            lead_spans = (Span(lead, Style(foreground=theme.accent, background=fill, bold=True)),)
        title_spans = (
            *lead_spans,
            Span(
                truncate(title_text, max(0, left_budget - lead_w), ellipsis=ELLIPSIS),
                Style(foreground=theme.text, background=fill, bold=True),
            ),
        )
        canvas.draw_spans(x, y, title_spans, max_width=left_budget)

    def _scrollbar_thumb(self, height: int, total: int, *, scroll_top: int | None = None) -> tuple[int, int]:
        size = max(1, min(height - 1, round(height * height / total)))
        travel = height - size
        offset = self._scroll_top if scroll_top is None else scroll_top
        return round(travel * offset / (total - height)), size

    def _scroll_to_thumb(
        self, top: int, height: int, total: int, *, pane: Literal["bots", "workspaces"] = "workspaces"
    ) -> None:
        if height <= 0 or total <= height:
            return
        current = self._bots_scroll_top if pane == "bots" else self._scroll_top
        thumb_top, size = self._scrollbar_thumb(height, total, scroll_top=current)
        travel = height - size
        if travel > 0 and top != thumb_top:
            self._follow_selection = False
            new_top = round(min(travel, max(0, top)) * (total - height) / travel)
            if pane == "bots":
                self._bots_scroll_top = new_top
            else:
                self._scroll_top = new_top

    def _paint_scrollbar(
        self, canvas: Canvas, list_y: int, list_height: int, total: int, *, scroll_top: int | None = None
    ) -> None:
        theme = self.theme
        bar_x = self.rect.right - 1
        track = Style(foreground=theme.muted)
        thumb = Style(foreground=theme.accent)
        thumb_y, thumb_h = self._scrollbar_thumb(list_height, total, scroll_top=scroll_top)
        for row in range(list_height):
            in_thumb = thumb_y <= row < thumb_y + thumb_h
            canvas.draw_text(bar_x, list_y + row, "┃" if in_thumb else "│", thumb if in_thumb else track, max_width=1)

    @staticmethod
    def _pair_separator(pairs: Sequence[_HintPair]) -> tuple[str, int]:
        """Use airy two-space gaps when labels separate keys, and a middle dot between bare keys."""
        if any(label for _, label in pairs):
            return _HINT_GAP, _HINT_GAP_WIDTH
        return _HINT_SEPARATOR, _HINT_SEPARATOR_WIDTH

    @staticmethod
    def _hint_pair_width(pair: _HintPair) -> int:
        key, label = pair
        return display_width(key) + (1 + display_width(label) if label else 0)

    @classmethod
    def _hint_pairs_width(cls, pairs: Sequence[_HintPair]) -> int:
        if not pairs:
            return 0
        _, sep_w = cls._pair_separator(pairs)
        return sum(cls._hint_pair_width(pair) for pair in pairs) + sep_w * (len(pairs) - 1)

    @staticmethod
    def _footer_inner_width(width: int) -> int:
        """Reserve 1-column breathing margins on both sides whenever the sidebar is wide enough."""
        if width >= 4:
            return width - 2
        return max(0, width - 1)

    def _footer_bounds(self) -> tuple[int, int, int]:
        """Return ``(content_y, content_rows, divider_y)`` derived directly from ``self.rect``."""
        footer_rows = self._footer_rows(self.rect.height)
        if self.rect.empty or footer_rows <= 0:
            return self.rect.bottom, 0, -1
        start_y = self.rect.bottom - footer_rows
        if footer_rows == 3:
            return start_y + 1, 2, start_y
        return start_y, footer_rows, -1

    def _footer_flow_y(self) -> int | None:
        """Return the y-coordinate of the clickable rotating flow row when 2+ content rows are visible."""
        content_y, content_rows, _ = self._footer_bounds()
        if content_rows < 2 or self.is_renaming:
            return None
        if self._focused:
            return content_y + 1
        pinned, _, _ = self._inactive_hint_groups()
        fixed, _ = self._fit_fixed_pairs(pinned, self.rect.width)
        return content_y + 1 if fixed else content_y

    def _footer_hovered(self) -> bool:
        """Whether the mouse pointer currently rests over the footer content rows."""
        if self._pointer is None or self.rect.empty:
            return False
        content_y, content_rows, _ = self._footer_bounds()
        if content_rows <= 0:
            return False
        px, py = self._pointer
        return self.rect.x <= px < self.rect.right and content_y <= py < content_y + content_rows

    def _footer_row_hovered(self, row_y: int) -> bool:
        """Whether the mouse pointer currently rests on a specific footer row."""
        if self._pointer is None or self.rect.empty:
            return False
        px, py = self._pointer
        return py == row_y and self.rect.x <= px < self.rect.right

    def _pointer_over_clickable_footer(self) -> bool:
        """Whether the pointer is over a clickable footer affordance (pinned or rotating flow row)."""
        return not self.is_renaming and self._footer_hovered()

    def _hint_pair_styles(
        self,
        pair: _HintPair,
        *,
        emphasis: Literal["focused", "pinned", "flow"],
        background: str | None,
        tone: _HintTone | None = None,
        hovered: bool = False,
        opacity: float = 1.0,
    ) -> tuple[Style, Style]:
        """Return ``(key_style, label_style)`` with tactile keycap tint and optional fade into ``background``."""
        theme = self.theme
        resolved_tone = tone if tone is not None else _hint_tone(pair)
        key_bg: str | None = background
        if resolved_tone == "interrupt":
            key_fg = theme.error
            label_fg = theme.subtle
            if background is not None:
                key_bg = blend(background, theme.error, 0.18)
        elif resolved_tone == "alert":
            key_fg = theme.warning
            label_fg = theme.subtle
            if background is not None:
                key_bg = blend(background, theme.warning, 0.18)
        elif emphasis == "focused":
            key_fg = theme.accent_bright
            label_fg = theme.subtle
            if background is not None:
                key_bg = theme.surface_alt
        elif emphasis == "pinned":
            key_fg = theme.accent_bright if hovered else blend(theme.subtle, theme.accent_bright, 0.42)
            label_fg = theme.text if hovered else theme.subtle
            if background is not None:
                key_bg = blend(background, theme.accent, 0.16) if hovered else theme.surface_alt
        else:
            key_fg = theme.text if hovered else theme.subtle
            label_fg = theme.subtle if hovered else theme.muted
            if background is not None:
                key_bg = blend(background, theme.accent, 0.14) if hovered else theme.surface_alt
        if opacity < 1.0 and background is not None:
            key_fg = blend(background, key_fg, opacity)
            label_fg = blend(background, label_fg, opacity)
            if key_bg is not None:
                key_bg = blend(background, key_bg, opacity)
        return (
            Style(foreground=key_fg, background=key_bg, bold=True),
            Style(foreground=label_fg, background=background),
        )

    def _glyph_style(
        self,
        hint: _FlowHint,
        *,
        background: str | None,
        hovered: bool = False,
        opacity: float = 1.0,
    ) -> Style:
        """Return the style for a flow hint's semantic leading glyph."""
        theme = self.theme
        if hint.tone == "interrupt":
            fg = theme.error
        elif hint.tone == "alert":
            fg = theme.warning
        elif hint.glyph == "⌘":
            fg = theme.accent_bright if hovered else theme.accent
        elif hint.glyph in (self.icons.chevron_right, "▸"):
            fg = theme.accent_bright if hovered else blend(theme.subtle, theme.accent_bright, 0.5)
        else:
            fg = theme.accent_bright if hovered else theme.subtle
        if opacity < 1.0 and background is not None:
            fg = blend(background, fg, opacity)
        return Style(foreground=fg, background=background, bold=hint.tone != "normal" or hovered)

    def _paint_hint_line(
        self,
        canvas: Canvas,
        x: int,
        y: int,
        width: int,
        pairs: Sequence[_HintPair],
        *,
        emphasis: Literal["focused", "pinned", "flow"] | None = None,
        background: str | None = None,
        tones: Sequence[_HintTone] | None = None,
        glyph: str = "",
        glyph_style: Style | None = None,
        hovered: bool = False,
        right_note: str = "",
        right_note_fg: str | None = None,
        right_note_bold: bool = False,
    ) -> None:
        theme = self.theme
        role: Literal["focused", "pinned", "flow"] = (
            emphasis if emphasis is not None else ("focused" if self._focused else "pinned")
        )
        if background is not None:
            canvas.fill(x, y, width, 1, Style(background=background))
        if not pairs and not right_note:
            return
        sep_text, sep_w = self._pair_separator(pairs)
        sep_style = Style(foreground=theme.muted, background=background)
        pad_style = Style(foreground=theme.muted, background=background)
        inner_limit = width - 1 if width >= 4 else width
        note_w = display_width(right_note) if right_note else 0
        glyph_w = (display_width(glyph) + 1) if glyph else 0
        pairs_limit = inner_limit
        draw_note = False
        if note_w > 0 and width >= 4:
            content_w = glyph_w + self._hint_pairs_width(pairs)
            if 1 + content_w + 2 + note_w <= inner_limit:
                draw_note = True
                pairs_limit = inner_limit - note_w - 2
        spans: list[Span] = [Span(" ", pad_style)]
        used = 1
        if glyph and used + glyph_w <= pairs_limit:
            spans.append(Span(glyph, glyph_style or pad_style))
            spans.append(Span(" ", pad_style))
            used += glyph_w
        for idx, pair in enumerate(pairs):
            key, label = pair
            piece_w = self._hint_pair_width(pair)
            need = piece_w + (sep_w if idx else 0)
            if used + need > pairs_limit:
                break
            if idx:
                spans.append(Span(sep_text, sep_style))
                used += sep_w
            pair_tone = tones[idx] if tones is not None and idx < len(tones) else None
            key_style, label_style = self._hint_pair_styles(
                pair, emphasis=role, background=background, tone=pair_tone, hovered=hovered
            )
            spans.append(Span(key, key_style))
            used += display_width(key)
            if label:
                spans.append(Span(f" {label}", label_style))
                used += 1 + display_width(label)
        canvas.draw_spans(x, y, tuple(spans), max_width=pairs_limit)
        if draw_note:
            note_style = Style(
                foreground=right_note_fg or theme.muted,
                background=background,
                bold=right_note_bold,
            )
            canvas.draw_spans(x + inner_limit - note_w, y, (Span(right_note, note_style),), max_width=note_w)

    @classmethod
    def _fit_fixed_pairs(cls, pairs: Sequence[_HintPair], width: int) -> tuple[tuple[_HintPair, ...], int]:
        """Fit fixed keys with progressive compaction so labels survive the default 28-column sidebar.

        Returns ``(fitted_pairs, kept_original_count)``. Long modifier keys compact before any label
        is dropped, and labels drop before any pinned key is pushed into the flow row.
        """
        if not pairs or width <= 1:
            return (), 0
        budget = cls._footer_inner_width(width)
        short_labels = tuple((key, _compact_label(label)) for key, label in pairs)
        compact_long = tuple(
            (_compact_key(key) if display_width(key) > 9 else key, label) for key, label in short_labels
        )
        compact_all = tuple((_compact_key(key), label) for key, label in short_labels)

        for candidate in (tuple(pairs), short_labels, compact_long, compact_all):
            if cls._hint_pairs_width(candidate) <= budget:
                return candidate, len(pairs)

        # Keep every compact key and spend any leftover budget on compact labels from left to right.
        keys_only = tuple((key, "") for key, _ in compact_all)
        if cls._hint_pairs_width(keys_only) <= budget:
            gap_base = sum(display_width(key) for key, _ in compact_all) + _HINT_GAP_WIDTH * (len(compact_all) - 1)
            spare = budget - gap_base
            fitted: list[_HintPair] = []
            for key, label in compact_all:
                cost = 1 + display_width(label) if label else 0
                if label and cost <= spare:
                    fitted.append((key, label))
                    spare -= cost
                else:
                    fitted.append((key, ""))
            if any(label for _, label in fitted) and cls._hint_pairs_width(fitted) <= budget:
                return tuple(fitted), len(pairs)
            return keys_only, len(pairs)

        # Ultra-narrow fallback: keep as many compact keys as fit; callers rescue the rest into the flow.
        fitted_keys: list[_HintPair] = []
        used = 0
        for key, _ in compact_all:
            need = display_width(key) + (_HINT_SEPARATOR_WIDTH if fitted_keys else 0)
            if used + need > budget:
                break
            fitted_keys.append((key, ""))
            used += need
        return tuple(fitted_keys), len(fitted_keys)

    @classmethod
    def _fit_focused_pairs(
        cls, pairs: Sequence[_HintPair], width: int, *, preserve_last: bool = False
    ) -> tuple[_HintPair, ...]:
        """Fit focused-sidebar hints cleanly without producing cryptic single-letter bare keys."""
        if not pairs or width <= 1:
            return ()
        budget = cls._footer_inner_width(width)
        if cls._hint_pairs_width(pairs) <= budget:
            return tuple(pairs)
        # Only trim the leading label for self-explanatory keys like Enter, never single letters like ``c fold``.
        working = list(pairs)
        if working[0][0] == "Enter" and working[0][1]:
            trimmed = ((working[0][0], ""), *working[1:])
            if cls._hint_pairs_width(trimmed) <= budget:
                return trimmed
            # Also try compacting the exit key (e.g. Shift+Tab -> ⇧Tab) so narrow sidebars keep all actions.
            compact_exit = tuple((_compact_key(k) if display_width(k) > 5 else k, lbl) for k, lbl in trimmed)
            if cls._hint_pairs_width(compact_exit) <= budget:
                return compact_exit
            working = list(trimmed)
        # Keep the longest prefix whose true rendered width (including separator rule) fits ``budget``.
        kept: list[_HintPair] = []
        for pair in working:
            candidate = (*kept, pair)
            if cls._hint_pairs_width(candidate) <= budget:
                kept.append(pair)
            else:
                compact_pair = (_compact_key(pair[0]), pair[1])
                if compact_pair != pair and cls._hint_pairs_width((*kept, compact_pair)) <= budget:
                    kept.append(compact_pair)
                break
        # Preserve a trailing exit key (e.g. Shift+Tab) in narrow sidebars by dropping middle items first.
        if preserve_last and len(working) >= 2:
            last = working[-1]
            if not last[1] and not any(k in (last[0], _compact_key(last[0])) for k, _ in kept):
                compact_last = (_compact_key(last[0]), "")
                for trimmed_len in range(len(kept), 0, -1):
                    candidate = (*kept[:trimmed_len], compact_last)
                    if cls._hint_pairs_width(candidate) <= budget:
                        return candidate
        return tuple(kept)

    @classmethod
    def _fit_flow_hint(
        cls,
        pair: _HintPair,
        room: int,
        *,
        tone: _HintTone | None = None,
        allow_glyph: bool = True,
    ) -> _FlowHint | None:
        """Fit one flow hint into ``room`` columns, preserving its pre-compaction tone."""
        if room <= 0:
            return None
        key, label = pair
        resolved_tone = tone if tone is not None else _hint_tone(pair)
        glyph = _hint_glyph(pair, resolved_tone) if (allow_glyph and room >= 15) else ""
        short_label = _compact_label(label)
        short_key = _compact_key(key)
        candidates: tuple[tuple[str, str, str], ...] = (
            (glyph, key, label),
            ("", key, label),
            (glyph, key, short_label),
            ("", key, short_label),
            (glyph, short_key, short_label),
            ("", short_key, short_label),
            (glyph if resolved_tone != "normal" else "", short_key, ""),
            ("", short_key, ""),
        )
        for cand_glyph, cand_key, cand_label in candidates:
            if not cand_key:
                continue
            hint = _FlowHint(cand_key, cand_label, tone=resolved_tone, glyph=cand_glyph)
            if hint.width <= room:
                return hint
        return None

    @classmethod
    def _fitting_flow_hints(
        cls, pairs: Sequence[_HintPair], width: int, *, reserve_pager: bool = False
    ) -> tuple[_FlowHint, ...]:
        """Fit every flow hint monotonically, never dropping a label solely to reserve pager columns."""
        room = cls._footer_inner_width(width)
        if room <= 0:
            return ()
        hint_room = room
        if reserve_pager and len(pairs) > 1 and room >= 20:
            pager_w = display_width(f"{len(pairs)}/{len(pairs)} ›")
            candidate_room = room - pager_w - 2
            if candidate_room >= 15:
                hint_room = candidate_room
        fitted: list[_FlowHint] = []
        seen_keys: set[tuple[str, str, _HintTone]] = set()
        for pair in pairs:
            tone = _hint_tone(pair)
            candidate = cls._fit_flow_hint(pair, hint_room, tone=tone)
            # Monotonicity guard: if reserving pager space forced dropping the label while the full
            # width preserves a label, keep the labelled form in the full room instead.
            if hint_room < room and (candidate is None or (pair[1] and not candidate.label)):
                wider = cls._fit_flow_hint(pair, room, tone=tone)
                if wider is not None and (candidate is None or bool(wider.label)):
                    candidate = wider
            if candidate is not None:
                dedup_key = (candidate.key, candidate.label, candidate.tone)
                if dedup_key not in seen_keys:
                    seen_keys.add(dedup_key)
                    fitted.append(candidate)
        return tuple(fitted)

    @classmethod
    def _fitting_hints(
        cls, pairs: Sequence[_HintPair], width: int, *, reserve_pager: bool = False
    ) -> tuple[_HintPair, ...]:
        """Compatibility helper returning fitted ``(key, label)`` pairs."""
        return tuple(hint.pair for hint in cls._fitting_flow_hints(pairs, width, reserve_pager=reserve_pager))

    @classmethod
    def _rotating_hint(cls, pairs: Sequence[_HintPair], index: int, width: int) -> _FlowHint | None:
        """Pick one whole rotating hint that fits ``width``, preserving its tone."""
        fitting = cls._fitting_flow_hints(pairs, width)
        if not fitting:
            return None
        return fitting[index % len(fitting)]

    def footer_visible(self) -> bool:
        """Return whether the lower-left shortcut footer has at least one row on screen."""
        return self.rect.width > 0 and self._footer_rows(self.rect.height) >= 1

    def _footer_on_screen(self) -> bool:
        """Whether no interactive page covers the base screen and the terminal window holds focus."""
        app = self.app
        if app is None:
            return True
        top = next((screen for screen in reversed(app.screens) if screen.interactive), app.screens.base)
        return app.window_focused and top is app.screens.base

    def _reduced_motion(self) -> bool:
        """Whether the host shell requested reduced motion."""
        return self.app is not None and self.app.reduced_motion

    def _animation_now(self) -> float:
        """Return the animation clock: the app's when mounted, otherwise the sidebar's injected clock."""
        return self.app.clock() if self.app is not None else self._clock()

    def _slides_hints(self) -> bool:
        """Whether the lower-left flow row should animate smoothly rather than stepping discretely."""
        return not self.is_renaming and not self._reduced_motion()

    def _flow_hint_spans(
        self,
        hint: _FlowHint,
        *,
        background: str | None = None,
        hovered: bool = False,
        opacity: float = 1.0,
    ) -> tuple[Span, ...]:
        """Return one flow hint's styled spans (optional glyph, keycap pill, and label)."""
        key_style, label_style = self._hint_pair_styles(
            hint.pair, emphasis="flow", background=background, tone=hint.tone, hovered=hovered, opacity=opacity
        )
        pad_style = Style(foreground=label_style.foreground, background=background)
        spans: list[Span] = []
        if hint.glyph:
            spans.append(
                Span(hint.glyph, self._glyph_style(hint, background=background, hovered=hovered, opacity=opacity))
            )
            spans.append(Span(" ", pad_style))
        spans.append(Span(hint.key, key_style))
        if hint.label:
            spans.append(Span(" ", pad_style))
            spans.append(Span(hint.label, label_style))
        return tuple(spans)

    @staticmethod
    def _slice_hint_spans(spans: Sequence[Span], skip: int, width: int) -> tuple[Span, ...]:
        """Clip styled spans to ``width`` columns after dropping ``skip`` columns from the left."""
        if width <= 0:
            return ()
        clipped: list[Span] = []
        column = 0
        used = 0
        kept_real_glyph = False
        for span in spans:
            characters: list[str] = []
            for character in span.text:
                size = display_width(character)
                if size <= 0:
                    if kept_real_glyph and characters:
                        characters.append(character)
                    continue
                start = column
                column += size
                if column <= skip:
                    continue
                if start < skip:
                    # A wide glyph straddling the left edge leaves its visible columns blank.
                    pad = min(column - skip, width - used)
                    characters.append(" " * pad)
                    used += pad
                    kept_real_glyph = False
                    continue
                if used + size > width:
                    if characters:
                        clipped.append(Span("".join(characters), span.style))
                    return tuple(clipped)
                characters.append(character)
                used += size
                kept_real_glyph = True
            if characters:
                clipped.append(Span("".join(characters), span.style))
            if used >= width:
                break
        return tuple(clipped)

    @staticmethod
    def _fade_edge_spans(
        spans: Sequence[Span],
        *,
        background: str | None,
        fade_left: bool,
        fade_right: bool,
    ) -> tuple[Span, ...]:
        """Softly blend the outermost visible grapheme cluster into ``background`` during a slide transition."""
        if background is None or (not fade_left and not fade_right) or not spans:
            return tuple(spans)
        # Group into display-cell clusters so combining marks stay attached to their base glyph.
        clusters: list[tuple[str, Style]] = []
        for span in spans:
            for ch in span.text:
                if display_width(ch) <= 0 and clusters:
                    prev_text, prev_style = clusters[-1]
                    clusters[-1] = (prev_text + ch, prev_style)
                else:
                    clusters.append((ch, span.style))
        if not clusters:
            return tuple(spans)

        def _dim(style: Style) -> Style:
            fg = blend(background, style.foreground, 0.45) if style.foreground is not None else None
            bg = (
                blend(background, style.background, 0.45)
                if style.background is not None and style.background != background
                else style.background
            )
            return replace(style, foreground=fg, background=bg)

        if fade_left:
            text, st = clusters[0]
            clusters[0] = (text, _dim(st))
        if fade_right and (len(clusters) > 1 or not fade_left):
            text, st = clusters[-1]
            clusters[-1] = (text, _dim(st))
        return tuple(Span(text, st) for text, st in clusters)

    @classmethod
    def _hint_transition_frame(
        cls, hints: Sequence[_FlowHint], elapsed: float
    ) -> tuple[_FlowHint, int, int, float, bool, int]:
        """Return ``(hint, index, shift_cols, opacity, animating, total)`` for one instant.

        Each hint rests steadily at ``shift_cols = 0, opacity = 1.0`` for ``_HINT_HOLD_SECONDS``,
        then drifts left while fading out (``_HINT_OUT_SECONDS``) before the next hint glides in
        from the right with cubic ease-out while fading in (``_HINT_IN_SECONDS``).
        """
        count = len(hints)
        if count == 0:
            return _FlowHint("", ""), 0, 0, 0.0, False, 0
        if count == 1:
            return hints[0], 0, 0, 1.0, False, 1
        t = max(0.0, elapsed) + _HINT_EPSILON
        step = int(t // _HINT_CYCLE_SECONDS)
        phase = t % _HINT_CYCLE_SECONDS
        idx = step % count
        if phase < _HINT_HOLD_SECONDS:
            return hints[idx], idx, 0, 1.0, False, count
        trans = phase - _HINT_HOLD_SECONDS
        if trans < _HINT_OUT_SECONDS:
            u = min(1.0, max(0.0, trans / _HINT_OUT_SECONDS))
            eased = u * u
            shift = -round(eased * max(1, _HINT_SLIDE_DISTANCE - 1))
            return hints[idx], idx, shift, max(0.0, 1.0 - eased), True, count
        nxt_idx = (idx + 1) % count
        u = min(1.0, max(0.0, (trans - _HINT_OUT_SECONDS) / _HINT_IN_SECONDS))
        eased = 1.0 - (1.0 - u) ** 3
        shift = round((1.0 - eased) * _HINT_SLIDE_DISTANCE)
        return hints[nxt_idx], nxt_idx, shift, min(1.0, eased), True, count

    @staticmethod
    def _hint_frame_signature(
        hint: _FlowHint, shift: int, opacity: float, animating: bool
    ) -> tuple[_FlowHint, int, int, bool]:
        """Quantize one flow frame so ``on_tick`` repaints only when visible cells change."""
        return (hint, shift, round(opacity * _HINT_OPACITY_STEPS), animating)

    def _effective_hint_elapsed(self, now: float) -> float:
        if self._hint_scroll_start is None:
            return 0.0
        anchor = self._hint_pause_at if self._hint_pause_at is not None else now
        return max(0.0, anchor - self._hint_scroll_start)

    def _cancel_hint_timer(self) -> None:
        if self._hint_timer is not None:
            self._hint_timer.cancel()
            self._hint_timer = None
        self._hint_timer_deadline = None

    def _schedule_hint_wake(self, delay: float) -> None:
        """Schedule one wake-up when the current calm hold finishes, avoiding redundant timer churn."""
        if (
            not self._hint_slide_ready()
            or self._hint_pause_at is not None
            or (self._hint_urgent_active and self._hint_urgent_hover_at is not None)
        ):
            self._cancel_hint_timer()
            return
        pool_len = len(self._hint_urgent_hints) if self._hint_urgent_active else len(self._hint_scroll_hints)
        if pool_len <= 1:
            self._cancel_hint_timer()
            return
        now = self._animation_now()
        clamped = max(0.01, delay)
        deadline = now + clamped
        if (
            self._hint_timer is not None
            and self._hint_timer_deadline is not None
            and abs(deadline - self._hint_timer_deadline) < 0.05
        ):
            return
        self._cancel_hint_timer()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._hint_timer_deadline = deadline
        self._hint_timer = loop.call_later(clamped, self._wake_hint_transition)

    def _wake_hint_transition(self) -> None:
        self._hint_timer = None
        self._hint_timer_deadline = None
        if not self._hint_slide_ready():
            return
        if self._hint_urgent_active:
            if self._hint_urgent_hover_at is None and len(self._hint_urgent_hints) > 1:
                self._request_repaint()
            return
        if self._hint_pause_at is not None or len(self._hint_scroll_hints) <= 1:
            return
        self._sync_hint_animation(True)
        self._request_repaint()

    def _pause_hint_cycle(self, *, snap: bool = False) -> None:
        """Freeze the flow hint cycle (optionally snapping mid-transition to the settled visible hint)."""
        now = self._animation_now()
        if self._hint_urgent_active:
            if self._hint_urgent_hover_at is None and self._hint_urgent_start is not None:
                self._hint_urgent_hover_at = now
                self._cancel_hint_timer()
            return
        if self._hint_pause_at is None and self._hint_scroll_start is not None:
            if snap:
                elapsed = max(0.0, now - self._hint_scroll_start) + _HINT_EPSILON
                step = int(elapsed // _HINT_CYCLE_SECONDS)
                phase = elapsed % _HINT_CYCLE_SECONDS
                if phase >= _HINT_HOLD_SECONDS:
                    target_step = step + 1 if phase >= _HINT_HOLD_SECONDS + _HINT_OUT_SECONDS else step
                    self._hint_scroll_start = now - target_step * _HINT_CYCLE_SECONDS
            self._hint_pause_at = now
            self._release_hint_animation()
            self._cancel_hint_timer()

    def _resume_hint_cycle(self) -> None:
        """Resume the flow hint cycle cleanly from the exact instant it paused."""
        now = self._animation_now()
        if self._hint_urgent_hover_at is not None:
            if self._hint_urgent_start is not None:
                self._hint_urgent_start += max(0.0, now - self._hint_urgent_hover_at)
            self._hint_urgent_hover_at = None
        if self._hint_urgent_active:
            return
        if self._hint_pause_at is None:
            return
        if self._hint_scroll_start is not None:
            self._hint_scroll_start += max(0.0, now - self._hint_pause_at)
        self._hint_pause_at = None

    def _advance_hint_now(self) -> bool:
        """Step immediately to the next flow hint on click without stealing keyboard focus."""
        if self._hint_urgent_active:
            count = len(self._hint_urgent_hints)
            if count > 1:
                if self._reduced_motion():
                    self._hint_urgent_manual_step = (self._hint_urgent_manual_step + 1) % count
                    return True
                now = self._animation_now()
                anchor = self._hint_urgent_hover_at if self._hint_urgent_hover_at is not None else now
                start = self._hint_urgent_start if self._hint_urgent_start is not None else anchor
                u_elapsed = max(0.0, anchor - start) + _HINT_EPSILON
                current_idx = (int(u_elapsed // _HINT_HOLD_SECONDS) + self._hint_urgent_manual_step) % count
                self._hint_urgent_manual_step = (current_idx + 1) % count
                self._hint_urgent_start = anchor
                return True
            return False
        if self._reduced_motion():
            self._hint_manual_step += 1
            return True
        count = len(self._hint_scroll_hints)
        if count <= 1:
            return False
        now = self._animation_now()
        if self._hint_scroll_start is None:
            self._hint_scroll_start = now
        elapsed = self._effective_hint_elapsed(now) + _HINT_EPSILON
        current_step = int(elapsed // _HINT_CYCLE_SECONDS)
        phase = elapsed % _HINT_CYCLE_SECONDS
        # If the incoming hint (current_step + 1) is already visible, step past it to current_step + 2.
        next_step = current_step + 2 if phase >= _HINT_HOLD_SECONDS + _HINT_OUT_SECONDS else current_step + 1
        anchor = self._hint_pause_at if self._hint_pause_at is not None else now
        self._hint_scroll_start = anchor - next_step * _HINT_CYCLE_SECONDS
        self._hint_drawn_frame = None
        return True

    def _paint_flow_hint(
        self,
        canvas: Canvas,
        x: int,
        y: int,
        width: int,
        pairs: Sequence[_HintPair],
        *,
        background: str,
        urgent: bool = False,
    ) -> bool:
        """Paint the lower-left flow row with calm holds, eased slide-fade transitions, and a clickable pager."""
        hovered = self._footer_row_hovered(y)
        row_bg = self.theme.surface_alt if hovered else background
        canvas.fill(x, y, width, 1, Style(background=row_bg))
        fitting = self._fitting_flow_hints(pairs, width, reserve_pager=len(pairs) > 1)
        if not fitting:
            self._release_hint_animation()
            self._reset_hint_scroll()
            return False
        now = self._animation_now()
        on_screen = self._footer_on_screen()
        if not on_screen and self._footer_hovered():
            # Clear stale pointer coordinates when a modal or window blur takes over.
            self._pointer = None
            hovered = False
            row_bg = background
            canvas.fill(x, y, width, 1, Style(background=row_bg))

        if urgent:
            if not self._hint_urgent_active:
                self._hint_urgent_active = True
                self._hint_urgent_start = now
                self._hint_urgent_hover_at = None
                self._hint_urgent_manual_step = 0
                # Fold any in-flight hover/off-screen pause into _hint_scroll_start before
                # urgent takes ownership of the freeze, so overlapping pauses never double-shift.
                if self._hint_pause_at is not None and self._hint_scroll_start is not None:
                    self._hint_scroll_start += max(0.0, now - self._hint_pause_at)
                self._hint_pause_at = None
                if self._hint_scroll_start is not None and self._hint_urgent_pause_at is None:
                    self._hint_urgent_pause_at = now
                self._hint_drawn_frame = None
            self._hint_urgent_hints = fitting
            self._sync_hint_animation(False)
            if len(fitting) == 1:
                hint = fitting[0]
                self._cancel_hint_timer()
            else:
                if not on_screen or self._footer_hovered():
                    if self._hint_urgent_hover_at is None:
                        self._hint_urgent_hover_at = now
                    self._cancel_hint_timer()
                elif self._hint_urgent_hover_at is not None:
                    if self._hint_urgent_start is not None:
                        self._hint_urgent_start += max(0.0, now - self._hint_urgent_hover_at)
                    self._hint_urgent_hover_at = None
                anchor = self._hint_urgent_hover_at if self._hint_urgent_hover_at is not None else now
                start = self._hint_urgent_start if self._hint_urgent_start is not None else now
                u_elapsed = max(0.0, anchor - start) + _HINT_EPSILON
                u_idx = (int(u_elapsed // _HINT_HOLD_SECONDS) + self._hint_urgent_manual_step) % len(fitting)
                hint = fitting[u_idx]
                if on_screen and not self._footer_hovered() and not self._reduced_motion():
                    u_phase = u_elapsed % _HINT_HOLD_SECONDS
                    self._schedule_hint_wake(max(0.01, _HINT_HOLD_SECONDS - u_phase))
                else:
                    self._cancel_hint_timer()
            pager = f"{fitting.index(hint) + 1}/{len(fitting)} ›" if len(fitting) > 1 else ""
            pager_fg = self.theme.accent_bright if hovered else self.theme.muted
            self._paint_hint_line(
                canvas,
                x,
                y,
                width,
                (hint.pair,),
                emphasis="flow",
                background=row_bg,
                tones=(hint.tone,),
                glyph=hint.glyph,
                glyph_style=self._glyph_style(hint, background=row_bg, hovered=hovered) if hint.glyph else None,
                hovered=hovered,
                right_note=pager,
                right_note_fg=pager_fg,
                right_note_bold=hovered,
            )
            return False

        # Returning from urgent preemption: restore regular flow clock without losing saved phase.
        if self._hint_urgent_active:
            self._hint_urgent_active = False
            self._hint_urgent_hints = ()
            self._hint_urgent_start = None
            self._hint_urgent_hover_at = None
            self._hint_urgent_manual_step = 0
            if self._hint_urgent_pause_at is not None and self._hint_scroll_start is not None:
                self._hint_scroll_start += max(0.0, now - self._hint_urgent_pause_at)
                # Snap to a clean hold boundary if urgent cleared mid-transition.
                elapsed_after = max(0.0, now - self._hint_scroll_start) + _HINT_EPSILON
                if (elapsed_after % _HINT_CYCLE_SECONDS) >= _HINT_HOLD_SECONDS:
                    step = int(elapsed_after // _HINT_CYCLE_SECONDS)
                    self._hint_scroll_start = now - step * _HINT_CYCLE_SECONDS
            self._hint_urgent_pause_at = None
            self._hint_drawn_frame = None

        if self._hint_scroll_start is None:
            self._hint_scroll_start = now
        self._hint_scroll_hints = fitting

        if not on_screen:
            self._pause_hint_cycle(snap=False)
        elif self._footer_hovered():
            self._pause_hint_cycle(snap=True)
        elif self._hint_pause_at is not None:
            self._resume_hint_cycle()

        elapsed = self._effective_hint_elapsed(now)
        hint, idx, shift, opacity, animating, total = self._hint_transition_frame(fitting, elapsed)
        if not on_screen or self._footer_hovered():
            animating = False
        self._hint_drawn_frame = self._hint_frame_signature(hint, shift, opacity, animating)

        inner_x = x + 1 if width >= 4 else x
        inner_w = self._footer_inner_width(width) if width >= 4 else width
        theme = self.theme

        pager = f"{idx + 1}/{total} ›" if total > 1 else ""
        pager_w = display_width(pager)
        show_pager = bool(pager) and width >= 4 and (hint.width + 2 + pager_w <= inner_w)
        viewport_w = (inner_w - pager_w - 2) if show_pager else inner_w

        if opacity > 0.02 and viewport_w > 0:
            spans = self._flow_hint_spans(hint, background=row_bg, hovered=hovered, opacity=opacity)
            if shift < 0:
                clipped = self._slice_hint_spans(spans, -shift, viewport_w)
                clipped = self._fade_edge_spans(clipped, background=row_bg, fade_left=True, fade_right=False)
                if clipped:
                    canvas.draw_spans(inner_x, y, clipped, max_width=viewport_w)
            else:
                draw_x = inner_x + shift
                avail = viewport_w - shift
                if avail > 0:
                    clipped = self._slice_hint_spans(spans, 0, avail)
                    if shift > 0 and hint.width > avail:
                        clipped = self._fade_edge_spans(clipped, background=row_bg, fade_left=False, fade_right=True)
                    if clipped:
                        canvas.draw_spans(draw_x, y, clipped, max_width=avail)

        if show_pager:
            pager_fg = theme.accent_bright if hovered else theme.muted
            canvas.draw_spans(
                inner_x + inner_w - pager_w,
                y,
                (Span(pager, Style(foreground=pager_fg, background=row_bg, bold=hovered)),),
                max_width=pager_w,
            )

        if not animating and total > 1 and on_screen and not self._footer_hovered():
            phase = (elapsed + _HINT_EPSILON) % _HINT_CYCLE_SECONDS
            self._schedule_hint_wake(max(0.01, _HINT_HOLD_SECONDS - phase))
        else:
            self._cancel_hint_timer()
        return animating

    def _reset_hint_scroll(self) -> None:
        self._cancel_hint_timer()
        self._hint_scroll_start = None
        self._hint_pause_at = None
        self._hint_urgent_pause_at = None
        self._hint_urgent_start = None
        self._hint_urgent_hover_at = None
        self._hint_manual_step = 0
        self._hint_urgent_manual_step = 0
        self._hint_scroll_hints = ()
        self._hint_urgent_hints = ()
        self._hint_drawn_frame = None
        self._hint_urgent_active = False
        self._hint_focus_kind = None

    def _release_hint_animation(self) -> None:
        self._cancel_hint_timer()
        if self._hint_animating:
            self._hint_animating = False
            if self.app is not None:
                self.app.scheduler.animate(self._hint_token, active=False)

    def _hint_slide_ready(self) -> bool:
        """Whether a running shell should keep animating the rotating hint footer."""
        return (
            self.app is not None
            and not self.app.reduced_motion
            and self._footer_on_screen()
            and not self.is_renaming
            and self.rect.width > 0
            and self._footer_rows(self.rect.height) >= 2
        )

    def _sync_hint_animation(self, active: bool) -> None:
        if self.app is None:
            self._hint_animating = False
            return
        if active and self._hint_slide_ready() and self._hint_pause_at is None:
            if not self._hint_animating:
                self._hint_animating = True
                self.app.scheduler.animate(self._hint_token)
            return
        if self._hint_animating:
            self._hint_animating = False
            self.app.scheduler.animate(self._hint_token, active=False)

    def on_tick(self) -> bool:
        """Ask for the next frame only during a brief transition when visible cells change."""
        if not self._hint_animating:
            return False
        if not self._hint_slide_ready() or self._hint_pause_at is not None or self._hint_urgent_active:
            self._release_hint_animation()
            return False
        if self._hint_scroll_start is None or len(self._hint_scroll_hints) <= 1:
            self._release_hint_animation()
            return False
        elapsed = self._effective_hint_elapsed(self._animation_now())
        hint, _idx, shift, opacity, animating, _total = self._hint_transition_frame(self._hint_scroll_hints, elapsed)
        signature = self._hint_frame_signature(hint, shift, opacity, animating)
        if not animating:
            if signature != self._hint_drawn_frame:
                return True
            self._sync_hint_animation(False)
            phase = (elapsed + _HINT_EPSILON) % _HINT_CYCLE_SECONDS
            self._schedule_hint_wake(max(0.01, _HINT_HOLD_SECONDS - phase))
            return False
        return signature != self._hint_drawn_frame

    def _inactive_hint_groups(self) -> tuple[tuple[_HintPair, ...], tuple[_HintPair, ...], tuple[_HintPair, ...]]:
        """Return ``(pinned, urgent, flow)`` hints shown while focus is outside the sidebar."""
        result: tuple[tuple[_HintPair, ...], tuple[_HintPair, ...], tuple[_HintPair, ...]]
        if self._shortcut_hints is None:
            key: tuple[object, ...] = ("raw", self._hint_focus, self._hint_toggle, self._hint_chord)
            cached = self._inactive_hint_cache
            if cached is not None and cached[0] == key:
                return cached[1]
            pinned: tuple[_HintPair, ...] = ((self._hint_focus, "focus"),) if self._hint_focus else ()
            flow: list[_HintPair] = []
            if self._hint_chord:
                flow.append((self._hint_chord, "menu"))
            if self._hint_toggle:
                flow.append((self._hint_toggle, "hide"))
            flow.append(("/keybinds", "rebind"))
            flow.append(("[ ]", "size"))
            flow.append(("Drag", "bar"))
            result = (pinned, (), tuple(flow))
            self._inactive_hint_cache = (key, result)
            return result
        pinned_hints, sliding = self._shortcut_hints()
        key = ("hints", pinned_hints, sliding, self._hint_chord)
        cached = self._inactive_hint_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        # Only alerts preempt the flow row. The built-in flow omits interrupt hints before they reach
        # the footer, but a hint supplied directly still flows and keeps its error tone.
        urgent: list[_HintPair] = [pair for pair in sliding if _hint_tone(pair) == "alert"]
        regular: list[_HintPair] = [pair for pair in sliding if _hint_tone(pair) != "alert"]
        ordered: list[_HintPair] = []
        if self._hint_chord and self._hint_chord != "(unbound)":
            ordered.append((self._hint_chord, "menu"))
        ordered.extend(regular)
        ordered.append(("[ ]", "size"))
        ordered.append(("Drag", "bar"))
        result = (tuple(pinned_hints), tuple(dict.fromkeys(urgent)), tuple(dict.fromkeys(ordered)))
        self._inactive_hint_cache = (key, result)
        return result

    def _rescue_dropped_pinned(
        self, pinned: Sequence[_HintPair], kept_count: int, flow: Sequence[_HintPair], width: int
    ) -> tuple[_HintPair, ...]:
        """Put any pinned key the fixed row could not keep into the flow rather than hiding it."""
        dropped = pinned[kept_count:]
        room = self._footer_inner_width(width)
        if not dropped or room <= 0:
            return tuple(flow)
        rescued: list[_HintPair] = []
        for pair in dropped:
            if (fitted := self._fit_flow_hint(pair, room, allow_glyph=False)) is not None:
                rescued.append(fitted.pair)
        return tuple(dict.fromkeys((*rescued, *flow)))

    @staticmethod
    def _split_hint() -> _HintPair:
        """Return the platform-appropriate key label for adjusting the Bots/Workspaces split."""
        return ("⌥/⇧↑↓", "split") if sys.platform == "darwin" else ("Alt/⇧↑↓", "split")

    def _focused_footer_pairs(
        self, selected_row: SidebarRow | None
    ) -> tuple[tuple[_HintPair, ...], tuple[_HintPair, ...]]:
        """Build ``(pinned_row, rotating_flow_hints)`` for the focused sidebar based on the selected row."""
        focus_hint: tuple[_HintPair, ...] = ((self._hint_focus, ""),) if self._hint_focus else ()
        has_custom = any(provider.id != "bots" for provider in self._active_section_providers())
        has_split = self._has_bots_section() and not has_custom
        split_tail: tuple[_HintPair, ...] = (self._split_hint(),) if has_split else ()
        tail_flow: tuple[_HintPair, ...] = (*split_tail, ("[ ]", "size"), ("Drag", "bar"), ("Esc", "back"))
        if selected_row is not None and selected_row.kind == "needs_you":
            pinned: tuple[_HintPair, ...] = (("Enter", "open"), ("↑↓", "move"), *focus_hint)
            flow: tuple[_HintPair, ...] = (("→", "panel"), *tail_flow)
        elif selected_row is not None and selected_row.kind == "section":
            if selected_row.session_key == "bots":
                pinned = (("Enter", "fold"), ("↑↓", "move"), *focus_hint)
                new_hint: tuple[_HintPair, ...] = (("n", "new"),) if self._has_new_bot_action() else ()
                flow = (*new_hint, *tail_flow)
            elif selected_row.session_key == "workspaces":
                pinned = (("Enter", "fold"), ("↑↓", "move"), *focus_hint)
                flow = (("n", "new"), ("a", "all"), *tail_flow)
            else:
                provider = self._provider_by_id(selected_row.session_key or "")
                pinned = (("Enter", "fold"), ("↑↓", "move"), *focus_hint)
                new_hint = (("n", "new"),) if (provider is not None and provider.can_create) else ()
                flow = (*new_hint, *tail_flow)
        elif selected_row is not None and selected_row.kind == "bot":
            new_bot_hint: tuple[_HintPair, ...] = (("n", "new"),) if self._has_new_bot_action() else ()
            pinned = (("Enter", "open"), *new_bot_hint, *focus_hint)
            flow_items: list[_HintPair] = []
            if self._has_edit_bot_action():
                flow_items.append(("e", "edit"))
            flow_items.append(("p", "pin"))
            if self._has_delete_bot_action():
                flow_items.append(("d", "del"))
            flow_items.append(("c", "fold"))
            flow_items.extend(tail_flow)
            flow = tuple(flow_items)
        elif selected_row is not None and selected_row.kind == "plugin_item":
            provider = self._provider_by_id(selected_row.section_id or "")
            new_item_hint: tuple[_HintPair, ...] = (
                (("n", "new"),) if (provider is not None and provider.can_create) else ()
            )
            pinned = (("Enter", "open"), *new_item_hint, *focus_hint)
            flow_items = []
            if provider is not None and provider.can_edit:
                flow_items.append(("e", "edit"))
            if provider is not None and provider.can_pin:
                flow_items.append(("p", "pin"))
            if provider is not None and provider.can_delete:
                flow_items.append(("d", "del"))
            flow_items.append(("c", "fold"))
            flow_items.extend(tail_flow)
            flow = tuple(flow_items)
        elif selected_row is not None and selected_row.kind == "workspace":
            pinned = (("Enter", "fold"), ("n", "new"), *focus_hint)
            flow = (("c", "fold"), ("p", "pin"), ("a", "all"), *tail_flow)
        elif selected_row is not None and selected_row.kind in ("more", "less", "add", "add_bot", "plugin_add"):
            pinned = (("Enter", "open"), ("↑↓", "move"), *focus_hint)
            flow = (("c", "fold"), ("p", "pin"), *tail_flow)
        else:
            del_hint: tuple[_HintPair, ...] = (("d", "del"),) if self._on_delete_session is not None else ()
            pinned = (("Enter", "open"), ("n", "new"), *focus_hint)
            flow = (("c", "fold"), ("p", "pin"), ("i", "rename"), *del_hint, ("x", "detach"), *tail_flow)
        return pinned, flow

    def _paint_footer(self, canvas: Canvas, footer_rows: int, *, selected_row: SidebarRow | None = None) -> None:
        theme = self.theme
        icons = self.icons
        x = self.rect.x
        width = self.rect.width
        start_y, content_rows, divider_y = self._footer_bounds()
        if content_rows <= 0:
            if divider_y >= 0:
                canvas.draw_spans(
                    x,
                    divider_y,
                    (Span("─" * width, Style(foreground=theme.accent if self._focused else theme.border)),),
                    max_width=width,
                )
            self._release_hint_animation()
            return
        fy0 = divider_y if divider_y >= 0 else start_y
        fy1 = start_y + content_rows
        fx1 = x + width
        can_cache_footer = (
            not self._hint_animating
            and not self.is_renaming
            and not canvas.uses_rust
            and canvas._cells is not None
            and 0 <= x
            and fx1 <= canvas.width
            and 0 <= fy0
            and fy1 <= canvas.height
        )
        footer_key: tuple[object, ...] | None = None
        if can_cache_footer:
            on_screen = self._footer_on_screen()
            ptr = self._pointer
            footer_ptr = ptr if (ptr is not None and fy0 <= ptr[1] < fy1) else None
            slides = self._slides_hints()
            step_token: int | None = None
            cacheable_phase = True
            if slides and content_rows >= 2:
                now_anim = self._animation_now()
                if self._hint_urgent_active:
                    cacheable_phase = False
                elif self._hint_scroll_start is None:
                    cacheable_phase = False
                elif (
                    on_screen
                    and self._hint_pause_at is None
                    and len(self._hint_scroll_hints) > 1
                    and self._hint_timer is None
                ):
                    try:
                        asyncio.get_running_loop()
                    except RuntimeError:
                        pass
                    else:
                        cacheable_phase = False
                if cacheable_phase and self._hint_timer_deadline is not None and now_anim >= self._hint_timer_deadline:
                    cacheable_phase = False
                if cacheable_phase:
                    elapsed = self._effective_hint_elapsed(now_anim) + _HINT_EPSILON
                    phase = elapsed % _HINT_CYCLE_SECONDS
                    if phase >= _HINT_HOLD_SECONDS - 0.02:
                        cacheable_phase = False
                    else:
                        step_token = int(elapsed // _HINT_CYCLE_SECONDS)
            if cacheable_phase:
                if self._focused:
                    row_kind: object = (
                        f"{selected_row.kind}:{selected_row.session_key}"
                        if selected_row is not None and selected_row.kind == "section"
                        else (selected_row.kind if selected_row is not None else None)
                    )
                    hint_state: object = (row_kind, self._focused_footer_pairs(selected_row))
                else:
                    hint_state = self._inactive_hint_groups()
                footer_key = (
                    x,
                    fy0,
                    fy1,
                    width,
                    divider_y,
                    self._focused,
                    on_screen,
                    footer_ptr,
                    slides,
                    step_token,
                    self._hint_manual_step,
                    self._hint_urgent_manual_step,
                    self._shortcut_index() if not slides else 0,
                    self._hint_focus,
                    self._hint_toggle,
                    self._hint_chord,
                    hint_state,
                )
                cached_f = self._footer_canvas_cache
                if cached_f is not None and cached_f[0] is theme and cached_f[1] is icons and cached_f[2] == footer_key:
                    base_y = cached_f[3]
                    for off, snap_row in enumerate(cached_f[4]):
                        canvas.blit_cells(base_y + off, x, snap_row)
                    return

        self._paint_footer_uncached(canvas, footer_rows, start_y, content_rows, divider_y, selected_row=selected_row)
        if (
            can_cache_footer
            and footer_key is not None
            and not self._hint_animating
            and not self._hint_urgent_active
            and canvas._cells is not None
        ):
            cells = canvas._cells
            self._footer_canvas_cache = (
                theme,
                icons,
                footer_key,
                fy0,
                [list(cells[y][x:fx1]) for y in range(fy0, fy1)],
            )

    def _paint_footer_uncached(
        self,
        canvas: Canvas,
        footer_rows: int,
        start_y: int,
        content_rows: int,
        divider_y: int,
        *,
        selected_row: SidebarRow | None = None,
    ) -> None:
        theme = self.theme
        x = self.rect.x
        width = self.rect.width
        footer_bg = theme.surface
        if divider_y >= 0:
            canvas.draw_spans(
                x,
                divider_y,
                (Span("─" * width, Style(foreground=theme.accent if self._focused else theme.border)),),
                max_width=width,
            )
        # Always paint the full footer dock background so empty rows never leave an unstyled strip.
        canvas.fill(x, start_y, width, content_rows, Style(background=footer_bg))
        if self.is_renaming:
            self._release_hint_animation()
            self._reset_hint_scroll()
            if content_rows >= 2:
                canvas.draw_spans(
                    x,
                    start_y,
                    (
                        Span(
                            truncate(" Rename session title", width, ellipsis=ELLIPSIS),
                            Style(foreground=theme.subtle, background=footer_bg),
                        ),
                    ),
                    max_width=width,
                )
                self._paint_hint_line(
                    canvas,
                    x,
                    start_y + 1,
                    width,
                    (("Enter", "save"), ("Esc", "cancel")),
                    emphasis="focused",
                    background=footer_bg,
                )
            else:
                self._paint_hint_line(
                    canvas,
                    x,
                    start_y,
                    width,
                    (("Enter", "save"), ("Esc", "cancel")),
                    emphasis="focused",
                    background=footer_bg,
                )
            return
        if not self._footer_on_screen() and self._footer_hovered():
            self._pointer = None
            self._hovered = False
            self._clear_pointer_cursor()
        if self._focused:
            row_kind = (
                f"{selected_row.kind}:{selected_row.session_key}"
                if selected_row is not None and selected_row.kind == "section"
                else (selected_row.kind if selected_row is not None else None)
            )
            if self._hint_focus_kind is not None and row_kind != self._hint_focus_kind:
                self._reset_hint_scroll()
            self._hint_focus_kind = row_kind
            pinned, flow_hints = self._focused_footer_pairs(selected_row)
            fixed = self._fit_focused_pairs(pinned, width, preserve_last=bool(self._hint_focus))
            kept_count = len(fixed)
            urgent: tuple[_HintPair, ...] = ()
            fixed_emphasis: Literal["focused", "pinned"] = "focused"
        else:
            self._hint_focus_kind = None
            pinned, urgent, sliding = self._inactive_hint_groups()
            fixed, kept_count = self._fit_fixed_pairs(pinned, width)
            flow_hints = self._rescue_dropped_pinned(pinned, kept_count, sliding, width)
            fixed_emphasis = "pinned"
        if content_rows >= 2:
            flow_y = start_y + 1 if fixed else start_y
            if fixed:
                row1_hovered = self._footer_row_hovered(start_y)
                row1_bg = theme.surface_alt if row1_hovered else footer_bg
                self._paint_hint_line(
                    canvas,
                    x,
                    start_y,
                    width,
                    fixed,
                    emphasis=fixed_emphasis,
                    background=row1_bg,
                    hovered=row1_hovered,
                )
            if self._slides_hints():
                active = self._paint_flow_hint(
                    canvas,
                    x,
                    flow_y,
                    width,
                    urgent if urgent else flow_hints,
                    background=footer_bg,
                    urgent=bool(urgent),
                )
                self._sync_hint_animation(active)
            else:
                # Reduced motion: step whole hints cleanly without sliding, supporting manual click stepping.
                self._release_hint_animation()
                active_pool = urgent if urgent else flow_hints
                fitting = self._fitting_flow_hints(active_pool, width, reserve_pager=len(active_pool) > 1)
                if urgent:
                    self._hint_urgent_active = True
                    self._hint_urgent_hints = fitting
                    flow_idx = self._hint_urgent_manual_step % len(fitting) if fitting else 0
                else:
                    self._hint_urgent_active = False
                    self._hint_urgent_hints = ()
                    self._hint_urgent_manual_step = 0
                    self._hint_urgent_start = None
                    self._hint_urgent_hover_at = None
                    self._hint_scroll_hints = fitting
                    flow_idx = (self._shortcut_index() + self._hint_manual_step) % len(fitting) if fitting else 0
                flow_hovered = self._footer_row_hovered(flow_y)
                flow_bg = theme.surface_alt if flow_hovered else footer_bg
                flow = fitting[flow_idx] if fitting else None
                pager = f"{flow_idx + 1}/{len(fitting)} ›" if len(fitting) > 1 else ""
                pager_fg = theme.accent_bright if flow_hovered else theme.muted
                if flow is not None:
                    self._paint_hint_line(
                        canvas,
                        x,
                        flow_y,
                        width,
                        (flow.pair,),
                        emphasis="flow",
                        background=flow_bg,
                        tones=(flow.tone,),
                        glyph=flow.glyph,
                        glyph_style=self._glyph_style(flow, background=flow_bg, hovered=flow_hovered)
                        if flow.glyph
                        else None,
                        hovered=flow_hovered,
                        right_note=pager,
                        right_note_fg=pager_fg,
                        right_note_bold=flow_hovered,
                    )
                else:
                    canvas.fill(x, flow_y, width, 1, Style(background=flow_bg))
            return
        # One row: urgent hints preempt immediately; otherwise keep fixed prefix ahead of one fitting hint.
        self._release_hint_animation()
        self._reset_hint_scroll()
        row_hovered = self._footer_row_hovered(start_y)
        row_bg = theme.surface_alt if row_hovered else footer_bg
        if urgent:
            urgent_hint = self._rotating_hint(urgent, 0, width)
            if urgent_hint is not None:
                self._paint_hint_line(
                    canvas,
                    x,
                    start_y,
                    width,
                    (urgent_hint.pair,),
                    emphasis="flow",
                    background=row_bg,
                    tones=(urgent_hint.tone,),
                    glyph=urgent_hint.glyph,
                    glyph_style=self._glyph_style(urgent_hint, background=row_bg, hovered=row_hovered)
                    if urgent_hint.glyph
                    else None,
                    hovered=row_hovered,
                )
                return
        index = self._shortcut_index()
        pairs = fixed
        tones = tuple(_hint_tone(pair) for pair in fixed)
        if fixed and kept_count == len(pinned):
            sep_w = _HINT_GAP_WIDTH if any(label for _, label in fixed) else _HINT_SEPARATOR_WIDTH
            room = self._footer_inner_width(width) - self._hint_pairs_width(fixed) - sep_w
            if room > 0:
                flow_candidates = [
                    h for pair in flow_hints if (h := self._fit_flow_hint(pair, room, allow_glyph=False)) is not None
                ]
                if flow_candidates:
                    chosen = flow_candidates[index % len(flow_candidates)]
                    combined = (*fixed, chosen.pair)
                    if self._hint_pairs_width(combined) <= self._footer_inner_width(width):
                        pairs = combined
                        tones = (*tones, chosen.tone)
        elif not fixed:
            chosen_single = self._rotating_hint(flow_hints, index, width)
            if chosen_single is not None:
                pairs = (chosen_single.pair,)
                tones = (chosen_single.tone,)
        if pairs:
            self._paint_hint_line(
                canvas,
                x,
                start_y,
                width,
                pairs,
                emphasis=fixed_emphasis,
                background=row_bg,
                tones=tones,
                hovered=row_hovered,
            )

    def _session_row_canvas(
        self,
        width: int,
        row: SidebarRow,
        session: TuiSessionState,
        *,
        bg: str | None,
        active: bool,
        selected: bool,
        hovered: bool,
        now: float,
        guide_fg: str | None,
        sel_sub: str | None,
    ) -> Canvas:
        """Return the off-screen canvas for one session row, reusing it while every painted value matches.

        The cache key is the whole row state including the width, selection/active/hover state,
        background, title, session flags, age bucket, glyph/spinner, theme and icon identities and
        the two shared guide colours; ``bg is None`` rows keep the page background the app filled
        the frame with, so the cached row carries that fill too. Misses paint into a fresh canvas
        at column zero and are bounded by clearing the cache once it holds
        ``_ROW_CANVAS_CACHE_LIMIT`` rows.
        """
        theme = self.theme
        icons = self.icons
        cache = self._row_canvas_cache
        palette = self._row_canvas_palette
        if palette is None or palette[0] is not theme or palette[1] is not icons:
            if palette is not None and (palette[0] != theme or palette[1] != icons) and cache is not None:
                cache.clear()
            self._row_canvas_palette = (theme, icons)
        glyph, glyph_fg = self._session_glyph(session, selected=selected)
        if self.rect.width >= _TIME_MIN_WIDTH:
            age_text, age_secs = _compact_age(session.last_activity_at, now=now)
            age_colour = _age_colour(theme, age_secs, selected=selected) if age_text else None
        else:
            age_text, age_colour = "", None
        key = (
            row.session_key,
            width,
            self.rect.width,
            selected,
            active,
            hovered,
            bg,
            session.title,
            session.pinned,
            session.locked,
            session.mode,
            session.runtime_kind,
            session.harness_id,
            session.unread,
            session.is_attention,
            session.is_working,
            age_text,
            age_colour,
            glyph,
            glyph_fg,
            self._spinner_index if session.is_working else -1,
            guide_fg,
            sel_sub,
        )
        if cache is not None:
            cached = cache.get(key)
            if cached is not None:
                return cached
        row_canvas = Canvas(width, 1)
        if bg is not None:
            row_canvas.fill(0, 0, width, 1, Style(background=bg))
        elif theme.background is not None:
            row_canvas.fill(0, 0, width, 1, Style(background=theme.background))
        self._paint_row(
            row_canvas,
            0,
            width,
            row,
            {},
            {},
            now=now,
            bg=bg,
            active=active,
            selected=selected,
            guide_fg=guide_fg,
            sel_sub=sel_sub,
            origin_x=0,
        )
        if cache is not None:
            if len(cache) >= _ROW_CANVAS_CACHE_LIMIT:
                cache.clear()
            cache[key] = row_canvas
        return row_canvas

    def _paint_row(
        self,
        canvas: Canvas,
        y: int,
        width: int,
        row: SidebarRow,
        labels: dict[Path, str],
        scores: dict[Path, float],
        *,
        now: float,
        bg: str | None,
        active: bool,
        selected: bool,
        bot_sessions: Mapping[str, TuiSessionState] | None = None,
        model: WorkbenchRows | None = None,
        guide_fg: str | None = None,
        sel_sub: str | None = None,
        origin_x: int | None = None,
    ) -> None:
        theme = self.theme
        icons = self.icons
        x = self.rect.x if origin_x is None else origin_x
        guide_fg = blend(theme.border, theme.muted, 0.55) if guide_fg is None else guide_fg
        sel_sub = blend(theme.subtle, theme.text, 0.65) if sel_sub is None else sel_sub

        if row.kind == "section" and row.session_key in ("bots", "workspaces"):
            section_id: Literal["bots", "workspaces"] = "bots" if row.session_key == "bots" else "workspaces"
            collapsed = (
                self.workbench.bots_section_collapsed
                if section_id == "bots"
                else self.workbench.workspaces_section_collapsed
            )
            arrow = icons.chevron_right if collapsed else icons.chevron_down
            title = "BOTS" if section_id == "bots" else "WORKSPACES"
            right_end = x + width

            has_plus = section_id == "workspaces" or self._has_new_bot_action()
            if has_plus and width >= 14:
                plus = " + "
                plus_w = display_width(plus)
                plus_x = max(x, right_end - plus_w)
                canvas.draw_spans(
                    plus_x,
                    y,
                    (
                        Span(
                            plus,
                            Style(
                                foreground=(
                                    theme.accent_bright
                                    if self._pointer_in(y, plus_x, plus_x + plus_w)
                                    else theme.subtle
                                ),
                                background=bg,
                                bold=True,
                            ),
                        ),
                    ),
                    max_width=plus_w,
                )
                self._section_action_hitboxes[y] = (plus_x, plus_x + plus_w, section_id)
                right_end = plus_x

            attn, work, unread = (
                (model.bots_summary if section_id == "bots" else model.workspaces_summary)
                if model is not None
                else (
                    self.workbench.bots_summary(bot_sessions=bot_sessions)
                    if section_id == "bots"
                    else self.workbench.workspaces_summary(
                        owned_bot_keys={s.key for s in bot_sessions.values()} if bot_sessions is not None else None
                    )
                )
            )
            sec_icon = (
                icons.bots if section_id == "bots" else (icons.root_folder if collapsed else icons.root_folder_open)
            )
            prefix_w = display_width(f" {arrow} {sec_icon} ")
            if collapsed:
                rollup = _rollup_spans(attn, work, unread, theme, bg=bg, icons=icons)
                rollup_w = sum(display_width(span.text) for span in rollup)
                if rollup_w > 0 and right_end - x >= prefix_w + len(title) + rollup_w + 1:
                    rx = right_end - rollup_w
                    canvas.draw_spans(rx, y, rollup, max_width=rollup_w)
                    right_end = rx - 1
            else:
                count = len(self.workbench.bots) if section_id == "bots" else len(self.workbench.workspaces)
                if count > 0:
                    count_text = str(count)
                    count_w = display_width(count_text)
                    if right_end - x >= prefix_w + len(title) + count_w + 1:
                        cx = right_end - count_w
                        canvas.draw_spans(
                            cx,
                            y,
                            (Span(count_text, Style(foreground=sel_sub if selected else theme.muted, background=bg)),),
                            max_width=count_w,
                        )
                        right_end = cx - 1

            left_budget = max(1, right_end - x)
            bot_accent = theme.tools.subagent
            icon_fg = theme.accent_bright if selected else (bot_accent if section_id == "bots" else theme.accent)
            label_fg = theme.text if selected else (bot_accent if section_id == "bots" else theme.subtle)
            arrow_fg = theme.accent_bright if selected else (bot_accent if section_id == "bots" else theme.muted)
            canvas.draw_spans(
                x,
                y,
                (
                    Span(" ", Style(background=bg)),
                    Span(f"{arrow} ", Style(foreground=arrow_fg, background=bg, bold=True)),
                    Span(f"{sec_icon} ", Style(foreground=icon_fg, background=bg, bold=True)),
                    Span(
                        truncate(title, max(1, left_budget - prefix_w), ellipsis=ELLIPSIS),
                        Style(foreground=label_fg, background=bg, bold=True),
                    ),
                ),
                max_width=left_budget,
            )
            return

        if row.kind == "section" and row.session_key is not None:
            provider = self._provider_by_id(row.session_key)
            if provider is None:
                return
            sec_id = provider.id
            collapsed = self._custom_section_collapsed.get(sec_id, False)
            arrow = icons.chevron_right if collapsed else icons.chevron_down
            title = provider.title
            right_end = x + width

            if provider.can_create and width >= 14:
                plus = " + "
                plus_w = display_width(plus)
                plus_x = max(x, right_end - plus_w)
                canvas.draw_spans(
                    plus_x,
                    y,
                    (
                        Span(
                            plus,
                            Style(
                                foreground=(
                                    theme.accent_bright
                                    if self._pointer_in(y, plus_x, plus_x + plus_w)
                                    else theme.subtle
                                ),
                                background=bg,
                                bold=True,
                            ),
                        ),
                    ),
                    max_width=plus_w,
                )
                self._section_action_hitboxes[y] = (plus_x, plus_x + plus_w, sec_id)
                right_end = plus_x

            sec_items = self._custom_items_cache.get(sec_id, ())
            sec_icon = provider.icon or icons.hint_default
            prefix_w = display_width(f" {arrow} {sec_icon} ")
            if collapsed:
                attn = sum(1 for item in sec_items if item.status == "attention")
                work = sum(1 for item in sec_items if item.status == "working")
                unread = sum(1 for item in sec_items if item.status == "unread")
                rollup = _rollup_spans(attn, work, unread, theme, bg=bg, icons=icons)
                rollup_w = sum(display_width(span.text) for span in rollup)
                if rollup_w > 0 and right_end - x >= prefix_w + len(title) + rollup_w + 1:
                    rx = right_end - rollup_w
                    canvas.draw_spans(rx, y, rollup, max_width=rollup_w)
                    right_end = rx - 1
            elif sec_items:
                count_text = str(len(sec_items))
                count_w = display_width(count_text)
                if right_end - x >= prefix_w + len(title) + count_w + 1:
                    cx = right_end - count_w
                    canvas.draw_spans(
                        cx,
                        y,
                        (Span(count_text, Style(foreground=sel_sub if selected else theme.muted, background=bg)),),
                        max_width=count_w,
                    )
                    right_end = cx - 1

            left_budget = max(1, right_end - x)
            icon_fg = theme.accent_bright if selected else theme.accent
            label_fg = theme.text if selected else theme.subtle
            arrow_fg = theme.accent_bright if selected else theme.muted
            canvas.draw_spans(
                x,
                y,
                (
                    Span(" ", Style(background=bg)),
                    Span(f"{arrow} ", Style(foreground=arrow_fg, background=bg, bold=True)),
                    Span(f"{sec_icon} ", Style(foreground=icon_fg, background=bg, bold=True)),
                    Span(
                        truncate(title, max(1, left_budget - prefix_w), ellipsis=ELLIPSIS),
                        Style(foreground=label_fg, background=bg, bold=True),
                    ),
                ),
                max_width=left_budget,
            )
            return

        if row.kind == "plugin_item" and row.session_key is not None:
            entry_pair = self._custom_item_map.get(row.session_key)
            if entry_pair is None:
                return
            self._paint_plugin_item_row(
                canvas,
                x,
                y,
                width,
                entry_pair[1],
                bg=bg,
                active=active,
                selected=selected,
            )
            return

        if row.kind == "plugin_add" and row.session_key is not None:
            provider = self._provider_by_id(row.session_key)
            label = provider.empty_action_label if provider is not None and provider.empty_action_label else "New"
            text = truncate(f"  + {label}", width, ellipsis=ELLIPSIS)
            canvas.draw_spans(
                x,
                y,
                (Span(text, Style(foreground=theme.text if selected else theme.accent, background=bg)),),
                max_width=width,
            )
            return

        if row.kind == "bot" and row.session_key is not None:
            bot = self.workbench.bots.get(row.session_key)
            if bot is None:
                return
            self._paint_bot_row(
                canvas,
                x,
                y,
                width,
                bot,
                labels,
                bg=bg,
                active=active,
                selected=selected,
                bot_sessions=bot_sessions,
            )
            return

        if row.kind == "add_bot":
            text = truncate("  + New bot", width, ellipsis=ELLIPSIS)
            canvas.draw_spans(
                x,
                y,
                (Span(text, Style(foreground=theme.text if selected else theme.accent, background=bg)),),
                max_width=width,
            )
            return

        if row.kind == "workspace" and row.workspace is not None:
            entry = self.workbench.workspaces[row.workspace]
            arrow = icons.chevron_right if entry.collapsed else icons.chevron_down
            folder_icon = icons.folder if entry.collapsed else icons.folder_open
            attn, work, unread = (
                model.summaries.get(row.workspace, (0, 0, 0))
                if model is not None
                else self.workbench.workspace_summary(row.workspace)
            )
            score = scores.get(row.workspace, 0)
            plus = " + "
            plus_w = display_width(plus)
            right_end = x + width

            plus_x = max(x, right_end - plus_w)
            canvas.draw_spans(
                plus_x,
                y,
                (
                    Span(
                        plus,
                        Style(
                            foreground=(
                                theme.accent_bright if self._pointer_in(y, plus_x, plus_x + plus_w) else theme.accent
                            ),
                            background=bg,
                            bold=True,
                        ),
                    ),
                ),
                max_width=plus_w,
            )
            self._new_hitboxes[y] = (plus_x, plus_x + plus_w, row.workspace)
            right_end = plus_x

            arrow_fg = sel_sub if selected else (theme.subtle if not entry.collapsed else theme.muted)
            warm = score > 0 or entry.pinned or attn > 0 or work > 0
            ws_icon_fg = theme.accent_bright if selected else (theme.accent if warm else theme.muted)
            prefix_spans: list[Span] = [
                Span(" ", Style(background=bg)),
                Span(f"{arrow} ", Style(foreground=arrow_fg, background=bg)),
                Span(f"{folder_icon} ", Style(foreground=ws_icon_fg, background=bg)),
            ]
            prefix_w = sum(display_width(span.text) for span in prefix_spans)

            if entry.collapsed:
                rollup = _rollup_spans(attn, work, unread, theme, bg=bg, icons=icons)
                rollup_w = sum(display_width(span.text) for span in rollup)
                if rollup_w > 0 and right_end - x >= prefix_w + 5 + rollup_w + 1:
                    rx = right_end - rollup_w
                    canvas.draw_spans(rx, y, rollup, max_width=rollup_w)
                    right_end = rx - 1
            else:
                count = (
                    model.counts.get(row.workspace, 0)
                    if model is not None
                    else len(self.workbench.sessions_in(row.workspace))
                )
                if count > 0:
                    count_text = str(count)
                    count_w = display_width(count_text)
                    if right_end - x >= prefix_w + 8 + count_w + 1:
                        cx = right_end - count_w
                        canvas.draw_spans(
                            cx,
                            y,
                            (Span(count_text, Style(foreground=sel_sub if selected else theme.muted, background=bg)),),
                            max_width=count_w,
                        )
                        right_end = cx - 1

            if entry.pinned:
                pin_w = display_width(icons.pinned)
                if right_end - x >= prefix_w + 5 + pin_w + 1:
                    px = right_end - pin_w
                    canvas.draw_spans(
                        px,
                        y,
                        (Span(icons.pinned, Style(foreground=theme.accent_bright, background=bg, bold=True)),),
                        max_width=pin_w,
                    )
                    right_end = px - 1

            left_budget = max(1, right_end - x)
            name_budget = max(1, left_budget - prefix_w)
            name = truncate(labels.get(row.workspace, entry.label), name_budget, ellipsis=ELLIPSIS)
            name_fg = theme.text if (warm or selected) else blend(theme.subtle, theme.text, 0.25)
            prefix_spans.append(Span(name, Style(foreground=name_fg, background=bg, bold=True)))
            canvas.draw_spans(x, y, tuple(prefix_spans), max_width=left_budget)
            return

        if row.kind == "session" and row.session_key is not None:
            session = self.workbench.sessions.get(row.session_key)
            if session is None:
                return
            if self._renaming_key == row.session_key:
                self._paint_rename_row(canvas, x, y, width, bg)
                return
            glyph, glyph_fg = self._session_glyph(session, selected=selected)

            # Build optional right-side metadata from right to left, leaving room for the title.
            right_parts: list[tuple[str, Style]] = []
            if session.pinned:
                right_parts.append((icons.pinned, Style(foreground=theme.accent_bright, background=bg, bold=True)))
            if session.locked:
                right_parts.append(("[ro]", Style(foreground=theme.warning, background=bg)))
            if session.mode == MODE_BOT:
                right_parts.append(("bot", Style(foreground=theme.accent, background=bg, bold=True)))
            if (badge := _harness_badge(session, theme, selected=selected)) is not None:
                tag_text, tag_fg = badge
                right_parts.append((tag_text, Style(foreground=tag_fg, background=bg)))
            if self.rect.width >= _TIME_MIN_WIDTH:
                age_text, age_secs = _compact_age(session.last_activity_at, now=now)
                if age_text:
                    right_parts.append(
                        (age_text, Style(foreground=_age_colour(theme, age_secs, selected=selected), background=bg))
                    )

            lead_w = 3 + display_width(glyph) + 1  # "▌  " or " │ " (3) + "{glyph} "
            min_title = 7
            right_end = x + width - 1  # Keep 1-cell breathing margin on the right edge.
            drawn_right: list[tuple[int, str, Style]] = []
            cursor_x = right_end
            for text, style in right_parts:
                piece_w = display_width(text)
                if cursor_x - piece_w < x + lead_w + min_title + 1:
                    continue
                cursor_x -= piece_w
                drawn_right.append((cursor_x, text, style))
                cursor_x -= 1  # Gap before the next tag to the left.

            right_limit = drawn_right[-1][0] - 1 if drawn_right else max(x + lead_w, x + width - 1)
            title_budget = max(1, right_limit - (x + lead_w))
            title = truncate(session.title, title_budget, ellipsis=ELLIPSIS)
            fg = (
                theme.text
                if (active or selected or session.unread or session.is_attention or session.is_working)
                else theme.subtle
            )
            lead_span = (
                Span("▌  ", Style(foreground=theme.accent_bright, background=bg, bold=True))
                if active
                else Span(" │ ", Style(foreground=guide_fg, background=bg))
            )
            left_spans = (
                lead_span,
                Span(
                    f"{glyph} ",
                    Style(
                        foreground=glyph_fg,
                        background=bg,
                        bold=active or session.is_attention or session.is_working or session.unread,
                    ),
                ),
                Span(title, Style(foreground=fg, background=bg, bold=active or session.unread)),
            )
            canvas.draw_spans(x, y, left_spans, max_width=max(1, right_limit - x))
            for rx, text, style in drawn_right:
                canvas.draw_spans(rx, y, (Span(text, style),), max_width=display_width(text))
            return

        if row.kind == "more":
            ws_entry = self.workbench.workspaces.get(row.workspace) if row.workspace is not None else None
            has_disk = ws_entry is not None and ws_entry.has_more_on_disk
            if row.hidden_count <= 0:
                label = "… Load more sessions"
            else:
                step = min(HISTORY_PAGE_STEP, row.hidden_count)
                suffix = "+" if has_disk else ""
                label = (
                    f"… +{step} more ({row.hidden_count}{suffix} left)"
                    if row.hidden_count > HISTORY_PAGE_STEP or has_disk
                    else f"… +{row.hidden_count} more"
                )
            text = truncate(label, max(1, width - 3), ellipsis=ELLIPSIS)
            canvas.draw_spans(
                x,
                y,
                (
                    Span(" │ ", Style(foreground=guide_fg, background=bg)),
                    Span(text, Style(foreground=theme.text if selected else theme.subtle, background=bg)),
                ),
                max_width=width,
            )
            return

        if row.kind == "less":
            text = truncate("− Show less", max(1, width - 3), ellipsis=ELLIPSIS)
            canvas.draw_spans(
                x,
                y,
                (
                    Span(" │ ", Style(foreground=guide_fg, background=bg)),
                    Span(text, Style(foreground=theme.text if selected else theme.subtle, background=bg)),
                ),
                max_width=width,
            )
            return

        if row.kind == "add":
            text = truncate(" + Add workspace", width, ellipsis=ELLIPSIS)
            canvas.draw_spans(
                x,
                y,
                (Span(text, Style(foreground=theme.text if selected else theme.accent, background=bg)),),
                max_width=width,
            )

    def _paint_needs_you_row(
        self,
        canvas: Canvas,
        x: int,
        y: int,
        width: int,
        *,
        selected: bool,
        hovered: bool,
    ) -> None:
        """Paint a calm, Apple-style inset ``Needs you`` row with soft pill highlight and no harsh left bar."""
        theme = self.theme
        summary = self._needs_you_summary() if self._needs_you_summary is not None else None
        total = summary.total if summary is not None else 0
        approvals = summary.approvals if summary is not None else 0
        panel_open = summary.panel_open if summary is not None else False
        urgent_accent = theme.warning if approvals > 0 else theme.accent_bright

        surface = theme.surface
        canvas.fill(x, y, width, 1, Style(background=surface))

        if selected:
            pill_fill = theme.selection
        elif panel_open:
            pill_fill = blend(surface, theme.accent, 0.16)
        elif hovered:
            pill_fill = theme.surface_alt
        else:
            pill_fill = surface

        # macOS sidebar inset pill (1-column breathing gutter left & right when highlighted)
        inset = 1 if width >= 12 else 0
        px = x + inset
        pw = max(1, width - inset * 2)
        if pill_fill != surface:
            canvas.fill(px, y, pw, 1, Style(background=pill_fill))

        inner_x = px + 1
        right_end = px + pw - 1
        chevron = "\u2039" if panel_open else "\u203a"
        chevron_fg = theme.accent_bright if panel_open else (urgent_accent if total > 0 else theme.muted)

        if total > 0:
            badge = f" {total} "
            badge_w = display_width(badge)
            right_w = badge_w + 2
            if pw >= right_w + 8:
                rx = right_end - right_w
                badge_bg = blend(pill_fill, urgent_accent, 0.22)
                canvas.draw_spans(
                    rx,
                    y,
                    (
                        Span(badge, Style(foreground=urgent_accent, background=badge_bg, bold=True)),
                        Span(f" {chevron}", Style(foreground=chevron_fg, background=pill_fill)),
                    ),
                    max_width=right_w,
                )
                right_end = rx - 1
        else:
            if panel_open and summary is not None and summary.active_tab == "pending":
                tab_word = "Pending"
            else:
                tab_word = "History"
            right_label = f"{tab_word} {chevron}" if pw >= 23 else chevron
            rl_w = display_width(right_label)
            if pw >= rl_w + 8:
                rx = right_end - rl_w
                rl_fg = theme.accent_bright if panel_open else (theme.subtle if (hovered or selected) else theme.muted)
                canvas.draw_text(
                    rx,
                    y,
                    right_label,
                    Style(foreground=rl_fg, background=pill_fill, bold=panel_open),
                    max_width=rl_w,
                )
                right_end = rx - 1

        if total > 0:
            glyph = "\u25cf"
            glyph_fg = urgent_accent
            label_fg = theme.text
            label_bold = True
        else:
            glyph = "\u25cb"
            glyph_fg = theme.accent_bright if panel_open else (theme.subtle if (hovered or selected) else theme.muted)
            label_fg = theme.text if (panel_open or hovered or selected) else theme.subtle
            label_bold = panel_open or selected

        left_budget = max(1, right_end - inner_x)
        label_budget = max(1, left_budget - 2)
        canvas.draw_spans(
            inner_x,
            y,
            (
                Span(f"{glyph} ", Style(foreground=glyph_fg, background=pill_fill, bold=total > 0 or panel_open)),
                Span(
                    truncate("Needs you", label_budget, ellipsis=ELLIPSIS),
                    Style(foreground=label_fg, background=pill_fill, bold=label_bold),
                ),
            ),
            max_width=left_budget,
        )

    def _paint_plugin_item_row(
        self,
        canvas: Canvas,
        x: int,
        y: int,
        width: int,
        item: SidebarSectionItem,
        *,
        bg: str | None,
        active: bool,
        selected: bool,
    ) -> None:
        theme = self.theme
        icons = self.icons
        if item.status == "attention":
            glyph, glyph_fg = icons.attention, theme.warning
        elif item.status == "working":
            reduced = self.app is not None and self.app.reduced_motion
            glyph = icons.working if reduced else SPINNER[self._spinner_index % len(SPINNER)]
            glyph_fg = theme.accent
        elif item.status == "unread":
            glyph, glyph_fg = icons.session_unread, theme.addition
        else:
            glyph = item.icon or (icons.session_active if active else icons.session)
            glyph_fg = theme.accent_bright if (active or selected) else theme.subtle

        right_parts: list[tuple[str, Style]] = []
        if item.pinned:
            right_parts.append((icons.pinned, Style(foreground=theme.accent_bright, background=bg, bold=True)))
        if item.badge:
            right_parts.append((item.badge, Style(foreground=theme.accent_bright, background=bg, bold=True)))
        if item.secondary and self.rect.width >= _TIME_MIN_WIDTH:
            right_parts.append((item.secondary, Style(foreground=theme.muted, background=bg)))

        lead = "▌ " if active else "  "
        lead_w = display_width(lead) + display_width(glyph) + 1
        min_name = 6
        cursor_x = x + width - 1
        drawn_right: list[tuple[int, str, Style]] = []
        for text, style in right_parts:
            piece_w = display_width(text)
            if cursor_x - piece_w < x + lead_w + min_name + 1:
                continue
            cursor_x -= piece_w
            drawn_right.append((cursor_x, text, style))
            cursor_x -= 1

        right_limit = drawn_right[-1][0] - 1 if drawn_right else max(x + lead_w, x + width - 1)
        name_budget = max(1, right_limit - (x + lead_w))
        fg = (
            theme.text
            if (active or selected or item.status in ("attention", "working", "unread"))
            else blend(theme.subtle, theme.text, 0.35)
        )
        lead_span = (
            Span(lead, Style(foreground=theme.accent_bright, background=bg, bold=True))
            if active
            else Span(lead, Style(background=bg))
        )
        left_spans = (
            lead_span,
            Span(
                f"{glyph} ",
                Style(
                    foreground=glyph_fg,
                    background=bg,
                    bold=active or item.status in ("attention", "working", "unread"),
                ),
            ),
            Span(
                truncate(item.label, name_budget, ellipsis=ELLIPSIS),
                Style(foreground=fg, background=bg, bold=active or item.status == "unread"),
            ),
        )
        canvas.draw_spans(x, y, left_spans, max_width=max(1, right_limit - x))
        for rx, text, style in drawn_right:
            canvas.draw_spans(rx, y, (Span(text, style),), max_width=display_width(text))

    def _bot_glyph(
        self,
        bot: BotEntry,
        *,
        active: bool = False,
        selected: bool = False,
        flags: tuple[bool, bool, bool] | None = None,
    ) -> tuple[str, str]:
        theme = self.theme
        icons = self.icons
        attention, working, unread = flags if flags is not None else self.workbench.bot_live_flags(bot.bot_id)
        if attention:
            return icons.attention, theme.warning
        if working:
            reduced = self.app is not None and self.app.reduced_motion
            return (icons.working if reduced else SPINNER[self._spinner_index % len(SPINNER)]), theme.accent
        if unread:
            return icons.session_unread, theme.addition
        role_glyph = icons.role_icon(bot.role)
        if active:
            return role_glyph, theme.accent_bright
        return role_glyph, theme.accent_bright if selected else theme.tools.subagent

    def _paint_bot_row(
        self,
        canvas: Canvas,
        x: int,
        y: int,
        width: int,
        bot: BotEntry,
        labels: dict[Path, str],
        *,
        bg: str | None,
        active: bool,
        selected: bool,
        bot_sessions: Mapping[str, TuiSessionState] | None = None,
    ) -> None:
        theme = self.theme
        icons = self.icons
        flags = self.workbench.bot_live_flags(bot.bot_id, bot_sessions=bot_sessions)
        attention, working, unread = flags
        glyph, glyph_fg = self._bot_glyph(bot, active=active, selected=selected, flags=flags)
        right_parts: list[tuple[str, Style]] = []
        if bot.pinned:
            right_parts.append((icons.pinned, Style(foreground=theme.accent_bright, background=bg, bold=True)))
        if bot.running_tasks > 0:
            right_parts.append(
                (
                    f"{bot.running_tasks}{icons.task_running}",
                    Style(foreground=theme.accent_bright, background=bg, bold=True),
                )
            )
        if bot.pending_tasks > 0:
            right_parts.append(
                (f"{bot.pending_tasks}{icons.task_pending}", Style(foreground=theme.warning, background=bg, bold=True))
            )
        ws_label = labels.get(bot.workspace, bot.workspace.name or str(bot.workspace))

        lead = "▌ " if active else "  "
        lead_w = display_width(lead) + display_width(glyph) + 1
        min_name = 6
        cursor_x = x + width - 1
        drawn_right: list[tuple[int, str, Style]] = []
        for text, style in right_parts:
            piece_w = display_width(text)
            if cursor_x - piece_w < x + lead_w + min_name + 1:
                continue
            cursor_x -= piece_w
            drawn_right.append((cursor_x, text, style))
            cursor_x -= 1

        if ws_label and self.rect.width >= _TIME_MIN_WIDTH:
            folder_prefix = f"{icons.folder} "
            prefix_w = display_width(folder_prefix)
            # Keep the bot's name legible (full width when it fits in 60% of the sidebar) while still showing a
            # meaningful truncated workspace badge when enough spare columns remain on the right.
            desired_name_w = min(display_width(bot.name), max(14, (width * 3) // 5))
            ws_avail = cursor_x - (x + lead_w + desired_name_w + 1)
            ws_text_budget = ws_avail - prefix_w
            min_readable_ws = min(display_width(ws_label), 6)
            if ws_text_budget >= min_readable_ws and ws_text_budget >= 2:
                ws_text = folder_prefix + truncate(ws_label, ws_text_budget, ellipsis=ELLIPSIS)
                ws_w = display_width(ws_text)
                cursor_x -= ws_w
                drawn_right.append((cursor_x, ws_text, Style(foreground=theme.muted, background=bg)))
                cursor_x -= 1

        right_limit = drawn_right[-1][0] - 1 if drawn_right else max(x + lead_w, x + width - 1)
        name_budget = max(1, right_limit - (x + lead_w))
        fg = (
            theme.text
            if (active or selected or unread or attention or working)
            else blend(theme.subtle, theme.text, 0.35)
        )
        lead_span = (
            Span(lead, Style(foreground=theme.accent_bright, background=bg, bold=True))
            if active
            else Span(lead, Style(background=bg))
        )
        left_spans = (
            lead_span,
            Span(f"{glyph} ", Style(foreground=glyph_fg, background=bg, bold=active or attention or working or unread)),
            Span(
                truncate(bot.name, name_budget, ellipsis=ELLIPSIS),
                Style(foreground=fg, background=bg, bold=active or unread),
            ),
        )
        canvas.draw_spans(x, y, left_spans, max_width=max(1, right_limit - x))
        for rx, text, style in drawn_right:
            canvas.draw_spans(rx, y, (Span(text, style),), max_width=display_width(text))

    def _session_glyph(self, session: TuiSessionState, *, selected: bool = False) -> tuple[str, str]:
        theme = self.theme
        icons = self.icons
        if session.is_attention:
            return icons.attention, theme.warning
        if session.is_working:
            reduced = self.app is not None and self.app.reduced_motion
            return (icons.working if reduced else SPINNER[self._spinner_index % len(SPINNER)]), theme.accent
        if session.unread:
            return icons.session_unread, theme.addition
        if session.key == self.workbench.active_session_key:
            return icons.session_active, theme.accent_bright
        return icons.session, blend(theme.subtle, theme.text, 0.65) if selected else theme.muted

    def _paint_rename_row(self, canvas: Canvas, x: int, y: int, width: int, bg: str | None) -> None:
        theme = self.theme
        edit_bg = theme.surface_alt if hasattr(theme, "surface_alt") else (bg or theme.selection)
        canvas.fill(x, y, width, 1, Style(background=edit_bg))
        prefix = f"  {self.icons.edit} "
        prefix_w = display_width(prefix)
        budget = max(1, width - prefix_w)
        text = self._rename_text
        cursor = max(0, min(self._rename_cursor, len(text)))
        before = text[:cursor]
        at_char = text[cursor] if cursor < len(text) else " "
        after = text[cursor + 1 :] if cursor < len(text) else ""
        # Keep the cursor visible by trimming the left side when text exceeds the column budget.
        at_w = display_width(at_char)
        avail_before = max(0, budget - at_w)
        while before and display_width(before) > avail_before:
            before = before[1:]
        rem_after = max(0, budget - display_width(before) - at_w)
        visible_after = truncate(after, rem_after, ellipsis="") if rem_after > 0 else ""
        spans = (
            Span(prefix, Style(foreground=theme.accent, background=edit_bg, bold=True)),
            Span(before, Style(foreground=theme.text, background=edit_bg)),
            Span(at_char, Style(foreground=theme.background, background=theme.accent, bold=True)),
            Span(visible_after, Style(foreground=theme.text, background=edit_bg)),
        )
        canvas.draw_spans(x, y, spans, max_width=width)

    def _start_rename(self, session_key: str, host: Host) -> None:
        session = self.workbench.sessions.get(session_key)
        if session is None:
            return
        self._renaming_key = session_key
        initial = "" if session.title in ("New session", UNTITLED_SESSION) else session.title
        self._rename_text = initial
        self._rename_cursor = len(initial)
        host.invalidate()

    def _cancel_rename(self, host: Host) -> None:
        self._renaming_key = None
        self._rename_text = ""
        self._rename_cursor = 0
        host.invalidate()

    def _commit_rename(self, host: Host) -> None:
        key = self._renaming_key
        new_title = self._rename_text.strip()
        self._renaming_key = None
        self._rename_text = ""
        self._rename_cursor = 0
        if key is not None and new_title and self._on_rename_session is not None:
            self._on_rename_session(key, new_title)
        host.invalidate()

    def _handle_rename_event(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, PasteEvent):
            if not (event.alt or event.control or event.meta):
                pasted = " ".join(event.text.splitlines()).strip()
                if pasted:
                    self._rename_text = (
                        self._rename_text[: self._rename_cursor] + pasted + self._rename_text[self._rename_cursor :]
                    )
                    self._rename_cursor += len(pasted)
                    host.invalidate()
            return True
        if isinstance(event, TextEvent):
            if not (event.alt or event.control or event.meta) and event.text:
                cleaned = event.text.replace("\r", "").replace("\n", "")
                if cleaned:
                    self._rename_text = (
                        self._rename_text[: self._rename_cursor] + cleaned + self._rename_text[self._rename_cursor :]
                    )
                    self._rename_cursor += len(cleaned)
                    host.invalidate()
            return True
        if isinstance(event, KeyEvent):
            key = event_key(event)
            if key == "escape":
                self._cancel_rename(host)
                return True
            if key == "enter":
                self._commit_rename(host)
                return True
            if key == "backspace":
                if self._rename_cursor > 0:
                    self._rename_text = (
                        self._rename_text[: self._rename_cursor - 1] + self._rename_text[self._rename_cursor :]
                    )
                    self._rename_cursor -= 1
                    host.invalidate()
                return True
            if key == "delete":
                if self._rename_cursor < len(self._rename_text):
                    self._rename_text = (
                        self._rename_text[: self._rename_cursor] + self._rename_text[self._rename_cursor + 1 :]
                    )
                    host.invalidate()
                return True
            if key in ("left", "ctrl_b"):
                self._rename_cursor = max(0, self._rename_cursor - 1)
                host.invalidate()
                return True
            if key in ("right", "ctrl_f"):
                self._rename_cursor = min(len(self._rename_text), self._rename_cursor + 1)
                host.invalidate()
                return True
            if key in ("alt_left", "ctrl_left", "alt_b"):
                pos = self._rename_cursor
                while pos > 0 and self._rename_text[pos - 1].isspace():
                    pos -= 1
                while pos > 0 and not self._rename_text[pos - 1].isspace():
                    pos -= 1
                self._rename_cursor = pos
                host.invalidate()
                return True
            if key in ("alt_right", "ctrl_right", "alt_f"):
                pos = self._rename_cursor
                n = len(self._rename_text)
                while pos < n and self._rename_text[pos].isspace():
                    pos += 1
                while pos < n and not self._rename_text[pos].isspace():
                    pos += 1
                self._rename_cursor = pos
                host.invalidate()
                return True
            if key in ("home", "ctrl_a"):
                self._rename_cursor = 0
                host.invalidate()
                return True
            if key in ("end", "ctrl_e"):
                self._rename_cursor = len(self._rename_text)
                host.invalidate()
                return True
            if key == "ctrl_u":
                self._rename_text = self._rename_text[self._rename_cursor :]
                self._rename_cursor = 0
                host.invalidate()
                return True
            if key == "ctrl_k":
                self._rename_text = self._rename_text[: self._rename_cursor]
                host.invalidate()
                return True
            if key in ("ctrl_w", "alt_backspace"):
                head = self._rename_text[: self._rename_cursor].rstrip()
                cut = head.rfind(" ") + 1 if " " in head else 0
                self._rename_text = self._rename_text[:cut] + self._rename_text[self._rename_cursor :]
                self._rename_cursor = cut
                host.invalidate()
                return True
            return True
        return False

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if self._renaming_key is not None:
            if isinstance(event, MouseEvent):
                if event.action is MouseAction.DOWN:
                    self._cancel_rename(host)
                return self._handle_mouse(event, host)
            return self._handle_rename_event(event, host)
        if isinstance(event, MouseEvent):
            return self._handle_mouse(event, host)
        if isinstance(event, (KeyEvent, TextEvent)):
            handled = self._handle_key(event, host)
            if handled:
                self._sync_freeze()
            return handled
        return False

    def _handle_mouse(self, event: MouseEvent, host: Host) -> bool:
        inside = self.rect.contains(event.x, event.y)
        if (
            event.action is MouseAction.MOVE
            and event.button == 3
            and not self._splitter_grab
            and self._scrollbar_grab is None
            and ((event.x, event.y) if inside else None) == self._pointer
        ):
            return False
        list_y, list_height = self._list_bounds()
        rows = self.build_rows()
        needs_you_row, bots_header, bots_items, custom_sections, ws_header, ws_items, layout = self._resolve_panes(
            rows, list_y, list_height
        )

        if self._splitter_grab:
            if event.action is MouseAction.UP or (event.action is MouseAction.MOVE and event.button == 3):
                self._splitter_grab = False
                want_shape = (
                    "ns-resize"
                    if inside and layout.splitter_y is not None and event.y == layout.splitter_y
                    else ("pointer" if inside and self._pointer_over_clickable_footer() else None)
                )
                self._set_cursor_shape(want_shape, host)
                if self._on_section_split_end is not None:
                    self._on_section_split_end()
                host.invalidate()
                return True
            if event.action is MouseAction.MOVE:
                if layout.split_body_total >= 2:
                    self._set_split_from_bots_height(event.y - layout.bots_body_y, layout.split_body_total)
                    host.invalidate()
                return True

        on_bots_scrollbar = (
            inside
            and self._bots_scrollbar_visible
            and event.x >= self.rect.right - _SCROLLBAR_COLS
            and layout.bots_body_h > 0
            and layout.bots_body_y <= event.y < layout.bots_body_y + layout.bots_body_h
        )
        on_ws_scrollbar = (
            inside
            and self._scrollbar_visible
            and event.x >= self.rect.right - _SCROLLBAR_COLS
            and layout.ws_body_h > 0
            and layout.ws_body_y <= event.y < layout.ws_body_y + layout.ws_body_h
        )
        under_modal = self.app is not None and any(
            screen.interactive and screen is not self.app.screens.base for screen in self.app.screens
        )
        if not under_modal and event.action in (MouseAction.MOVE, MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN):
            was_footer_hovered = self._footer_hovered()
            was_splitter_hovered = (
                self._pointer is not None and layout.splitter_y is not None and self._pointer[1] == layout.splitter_y
            )
            prev_pointer = self._pointer
            pointer = (event.x, event.y) if inside else None
            if prev_pointer != pointer:
                self._pointer = pointer
                now_footer_hovered = self._footer_hovered()
                now_splitter_hovered = inside and layout.splitter_y is not None and event.y == layout.splitter_y
                now_needs_you_hovered = inside and layout.needs_you_y is not None and event.y == layout.needs_you_y
                hover_changed = self._hovered != inside
                if hover_changed:
                    self._hovered = inside
                want_shape = (
                    "ns-resize"
                    if now_splitter_hovered
                    else ("pointer" if (now_needs_you_hovered or self._pointer_over_clickable_footer()) else None)
                )
                self._set_cursor_shape(want_shape, host)
                row_switched = now_footer_hovered and (prev_pointer is None or prev_pointer[1] != event.y)
                needs_you_switched = layout.needs_you_y is not None and (
                    (prev_pointer is not None and prev_pointer[1] == layout.needs_you_y) != now_needs_you_hovered
                )
                if now_footer_hovered != was_footer_hovered:
                    if now_footer_hovered:
                        self._pause_hint_cycle(snap=True)
                    else:
                        self._resume_hint_cycle()
                    host.invalidate()
                elif (
                    row_switched or hover_changed or now_splitter_hovered != was_splitter_hovered or needs_you_switched
                ):
                    host.invalidate()
                self._sync_freeze(prefer_hover=True)
        if self._scrollbar_grab is not None:
            grab_pane, grab_offset = self._scrollbar_grab
            if event.action is MouseAction.UP or (event.action is MouseAction.MOVE and event.button == 3):
                self._scrollbar_grab = None
                return True
            if event.action is MouseAction.MOVE:
                if grab_pane == "bots":
                    self._scroll_to_thumb(
                        event.y - layout.bots_body_y - grab_offset,
                        layout.bots_body_h,
                        len(bots_items),
                        pane="bots",
                    )
                else:
                    self._scroll_to_thumb(
                        event.y - layout.ws_body_y - grab_offset,
                        layout.ws_body_h,
                        len(ws_items),
                        pane="workspaces",
                    )
                self._sync_freeze(prefer_hover=True)
                host.invalidate()
                return True
        if event.action is MouseAction.MOVE:
            return False
        if not inside:
            return False
        if event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN):
            delta = -2 if event.action is MouseAction.SCROLL_UP else 2
            if layout.bots_body_h > 0 and layout.bots_body_y <= event.y < layout.bots_body_y + layout.bots_body_h:
                self._follow_selection = False
                self._bots_scroll_top = max(
                    0, min(max(0, len(bots_items) - layout.bots_body_h), self._bots_scroll_top + delta)
                )
                self._sync_freeze(prefer_hover=True)
                host.invalidate()
                return True
            for pane in layout.custom_panes:
                if pane.body_h > 0 and pane.body_y <= event.y < pane.body_y + pane.body_h:
                    self._follow_selection = False
                    cur = self._custom_scroll_tops.get(pane.provider_id, 0)
                    self._custom_scroll_tops[pane.provider_id] = max(
                        0, min(max(0, len(pane.items) - pane.body_h), cur + delta)
                    )
                    self._sync_freeze(prefer_hover=True)
                    host.invalidate()
                    return True
            if layout.ws_body_h > 0 and layout.ws_body_y <= event.y < layout.ws_body_y + layout.ws_body_h:
                self._follow_selection = False
                self._scroll_top = max(0, min(max(0, len(ws_items) - layout.ws_body_h), self._scroll_top + delta))
                self._sync_freeze(prefer_hover=True)
                host.invalidate()
                return True
            return True
        if event.action is MouseAction.DOWN and event.button in (0, 1):
            if self._fold_all_hitbox is not None:
                fy, fx0, fx1 = self._fold_all_hitbox
                if event.y == fy and fx0 <= event.x < fx1:
                    host.focus(self)
                    if self._on_collapse_all is not None:
                        self._on_collapse_all()
                    host.invalidate()
                    return True
            if layout.splitter_y is not None and event.y == layout.splitter_y:
                self._splitter_grab = True
                self._set_cursor_shape("ns-resize", host)
                host.invalidate()
                return True
            rel_y = event.y - list_y
            if rel_y < 0 or rel_y >= list_height:
                flow_y = self._footer_flow_y()
                if not self.is_renaming and flow_y is not None and event.y == flow_y:
                    if self._advance_hint_now():
                        host.invalidate()
                    return True
                host.focus(self)
                return True
            if on_bots_scrollbar:
                total = len(bots_items)
                if total > layout.bots_body_h:
                    rel_bar = event.y - layout.bots_body_y
                    thumb_top, size = self._scrollbar_thumb(layout.bots_body_h, total, scroll_top=self._bots_scroll_top)
                    if thumb_top <= rel_bar < thumb_top + size:
                        self._scrollbar_grab = ("bots", rel_bar - thumb_top)
                    else:
                        self._scroll_to_thumb(rel_bar - size // 2, layout.bots_body_h, total, pane="bots")
                        self._sync_freeze(prefer_hover=True)
                host.invalidate()
                return True
            if on_ws_scrollbar:
                total = len(ws_items)
                if total > layout.ws_body_h:
                    rel_bar = event.y - layout.ws_body_y
                    thumb_top, size = self._scrollbar_thumb(layout.ws_body_h, total, scroll_top=self._scroll_top)
                    if thumb_top <= rel_bar < thumb_top + size:
                        self._scrollbar_grab = ("workspaces", rel_bar - thumb_top)
                    else:
                        self._scroll_to_thumb(rel_bar - size // 2, layout.ws_body_h, total, pane="workspaces")
                        self._sync_freeze(prefer_hover=True)
                host.invalidate()
                return True
            if (sec_box := self._section_action_hitboxes.get(event.y)) is not None:
                sx0, sx1, sec_id = sec_box
                if sx0 <= event.x < sx1:
                    if sec_id == "bots":
                        self._invoke_new_bot()
                    elif sec_id == "workspaces":
                        self._on_add_workspace()
                    else:
                        provider = self._provider_by_id(sec_id)
                        if provider is not None and provider.can_create:
                            provider.on_new(self._section_context())
                    return True
            if (box := self._new_hitboxes.get(event.y)) is not None:
                x0, x1, ws = box
                if x0 <= event.x < x1:
                    self._on_new_session(ws)
                    return True
            clicked_row: SidebarRow | None = None
            if layout.needs_you_y is not None and event.y == layout.needs_you_y:
                clicked_row = needs_you_row
            elif layout.bots_header_y is not None and event.y == layout.bots_header_y:
                clicked_row = bots_header
            elif layout.ws_header_y is not None and event.y == layout.ws_header_y:
                clicked_row = ws_header
            elif layout.bots_body_h > 0 and layout.bots_body_y <= event.y < layout.bots_body_y + layout.bots_body_h:
                idx = self._bots_scroll_top + (event.y - layout.bots_body_y)
                if 0 <= idx < len(bots_items):
                    clicked_row = bots_items[idx]
            elif layout.ws_body_h > 0 and layout.ws_body_y <= event.y < layout.ws_body_y + layout.ws_body_h:
                idx = self._scroll_top + (event.y - layout.ws_body_y)
                if 0 <= idx < len(ws_items):
                    clicked_row = ws_items[idx]
            else:
                for pane in layout.custom_panes:
                    if pane.header_y is not None and event.y == pane.header_y:
                        clicked_row = pane.header_row
                        break
                    if pane.body_h > 0 and pane.body_y <= event.y < pane.body_y + pane.body_h:
                        if len(pane.items) > pane.body_h and event.x >= self.rect.right - _SCROLLBAR_COLS:
                            break
                        idx = self._custom_scroll_tops.get(pane.provider_id, 0) + (event.y - pane.body_y)
                        if 0 <= idx < len(pane.items):
                            clicked_row = pane.items[idx]
                        break
            if clicked_row is not None:
                self._selected = clicked_row.identity
                self._follow_selection = True
                if clicked_row.kind not in ("needs_you", "session", "bot", "plugin_item"):
                    host.focus(self)
                self._sync_freeze()
                self._trigger_row(clicked_row)
                host.invalidate()
                return True
            host.focus(self)
            return True
        return False

    def _handle_key(self, event: KeyEvent | TextEvent, host: Host) -> bool:
        key = event_key(event)
        if key not in _HANDLED_KEYS:
            # Unhandled keys bubble (PageUp/PageDown scroll the transcript through the shell's
            # bindings); returning before ``build_rows`` keeps that dispatch off the row path.
            return False
        if key in ("shift_up", "ctrl_up", "alt_up", "shift_down", "ctrl_down", "alt_down"):
            delta = -1 if key in ("shift_up", "ctrl_up", "alt_up") else 1
            if self._adjust_split_rows(delta):
                if self._on_section_split_end is not None:
                    self._on_section_split_end()
                host.invalidate()
            return True
        rows = self.build_rows()
        if not rows:
            return False
        idx = self._selected_index(rows)
        row = rows[idx]
        list_y, list_height = self._list_bounds()
        needs_you_row = self._needs_you_row(rows)
        bots_header, bots_items, custom_sections, _, ws_items = self._split_rows(rows)
        layout = self._pane_layout(
            list_y,
            list_height,
            bots_header,
            bots_items,
            custom_sections,
            ws_items,
            has_needs_you=needs_you_row is not None,
        )
        if (
            key in ("enter", "i", "p", "x", "d", "delete", "backspace", "e", "n", "c", "left", "h", "right", "l")
            and list_height > 0
        ):
            if not self._is_row_visible(row, bots_items, ws_items, layout):
                # The first row action after scrolling reveals its target rather than acting blindly.
                self._follow_selection = True
                self._ensure_row_visible(row, bots_items, ws_items, layout)
                host.invalidate()
                return True
        if key in ("up", "k"):
            idx = max(0, idx - 1)
            self._selected = rows[idx].identity
            self._follow_selection = True
            self._ensure_visible(idx, list_height)
            host.invalidate()
            return True
        if key in ("down", "j"):
            idx = min(len(rows) - 1, idx + 1)
            self._selected = rows[idx].identity
            self._follow_selection = True
            self._ensure_visible(idx, list_height)
            host.invalidate()
            return True
        if key in ("left", "h"):
            self._follow_selection = True
            if row.kind == "section" and row.session_key is not None:
                sec_id = row.session_key
                if sec_id == "bots":
                    is_collapsed = self.workbench.bots_section_collapsed
                elif sec_id == "workspaces":
                    is_collapsed = self.workbench.workspaces_section_collapsed
                else:
                    is_collapsed = self._custom_section_collapsed.get(sec_id, False)
                if not is_collapsed:
                    self._toggle_section(sec_id)
            elif row.kind in ("bot", "add_bot"):
                for p_idx, item in enumerate(rows):
                    if item.kind == "section" and item.session_key == "bots":
                        self._selected = item.identity
                        self._ensure_visible(p_idx, list_height)
                        break
            elif row.kind in ("plugin_item", "plugin_add") and row.section_id is not None:
                for p_idx, item in enumerate(rows):
                    if item.kind == "section" and item.session_key == row.section_id:
                        self._selected = item.identity
                        self._ensure_visible(p_idx, list_height)
                        break
            elif row.kind == "workspace" and row.workspace is not None:
                if not self.workbench.workspaces[row.workspace].collapsed:
                    self._on_toggle_collapse(row.workspace)
                else:
                    for p_idx, item in enumerate(rows):
                        if item.kind == "section" and item.session_key == "workspaces":
                            self._selected = item.identity
                            self._ensure_visible(p_idx, list_height)
                            break
            elif row.workspace is not None:
                for p_idx, item in enumerate(rows):
                    if item.kind == "workspace" and item.workspace == row.workspace:
                        self._selected = item.identity
                        self._ensure_visible(p_idx, list_height)
                        break
            host.invalidate()
            return True
        if key in ("right", "l"):
            if row.kind == "needs_you":
                self._trigger_row(row)
                host.invalidate()
                return True
            if row.kind == "section" and row.session_key is not None:
                sec_id = row.session_key
                if sec_id == "bots":
                    is_collapsed = self.workbench.bots_section_collapsed
                elif sec_id == "workspaces":
                    is_collapsed = self.workbench.workspaces_section_collapsed
                else:
                    is_collapsed = self._custom_section_collapsed.get(sec_id, False)
                if is_collapsed:
                    self._toggle_section(sec_id)
            elif row.kind == "workspace" and row.workspace is not None:
                if self.workbench.workspaces[row.workspace].collapsed:
                    self._on_toggle_collapse(row.workspace)
            elif row.kind == "more" and row.workspace is not None:
                self._on_toggle_show_all(row.workspace)
            host.invalidate()
            return True
        if key == "c":
            if row.kind == "section" and row.session_key is not None:
                self._toggle_section(row.session_key)
                host.invalidate()
                return True
            if row.kind in ("bot", "add_bot"):
                self._selected = ("section", None, "bots")
                self._toggle_section("bots")
                host.invalidate()
                return True
            if row.kind in ("plugin_item", "plugin_add") and row.section_id is not None:
                self._selected = ("section", None, row.section_id)
                self._toggle_section(row.section_id)
                host.invalidate()
                return True
            if row.workspace is not None:
                if not self.workbench.workspaces[row.workspace].collapsed:
                    for item in rows:
                        if item.kind == "workspace" and item.workspace == row.workspace:
                            self._selected = item.identity
                            break
                    self._on_toggle_collapse(row.workspace)
                else:
                    self._on_toggle_collapse(row.workspace)
                host.invalidate()
                return True
        if key in ("a", "shift_c") and self._on_collapse_all is not None:
            if row.kind in ("needs_you", "bot", "add_bot", "plugin_item", "plugin_add") or (
                row.kind == "section" and row.session_key != "workspaces"
            ):
                return False
            if row.kind in ("workspace", "session", "more", "less") and row.workspace is not None:
                self._selected = ("workspace", row.workspace, None)
            self._on_collapse_all()
            host.invalidate()
            return True
        if key == "enter":
            self._trigger_row(row)
            return True
        if key == "i" and row.kind == "session" and row.session_key is not None:
            self._start_rename(row.session_key, host)
            return True
        if key == "n":
            if (row.kind == "section" and row.session_key == "bots") or row.kind == "add_bot":
                return self._invoke_new_bot()
            if row.kind == "bot":
                if self._invoke_new_bot():
                    return True
                if row.workspace is not None:
                    self._on_new_session(row.workspace)
                    return True
                return False
            if row.kind in ("plugin_item", "plugin_add") or (
                row.kind == "section" and row.session_key not in (None, "bots", "workspaces")
            ):
                sec_id = row.section_id or row.session_key or ""
                provider = self._provider_by_id(sec_id)
                if provider is not None and provider.can_create:
                    provider.on_new(self._section_context())
                    host.invalidate()
                    return True
                return False
            if row.kind == "section" and row.session_key == "workspaces":
                self._on_add_workspace()
                return True
            if row.workspace is not None:
                self._on_new_session(row.workspace)
                return True
        if key == "p":
            if row.kind == "bot" and row.session_key is not None:
                self._invoke_toggle_pin_bot(row.session_key)
                self._follow_selection = True
                host.invalidate()
                return True
            if row.kind == "plugin_item" and row.session_key is not None:
                if (entry_pair := self._custom_item_map.get(row.session_key)) is not None:
                    sec_provider, sec_item = entry_pair
                    if sec_provider.can_pin:
                        sec_provider.on_toggle_pin(sec_item.id, self._section_context())
                        self._follow_selection = True
                        host.invalidate()
                        return True
                return False
            if row.kind == "session" and row.session_key is not None:
                self._on_toggle_pin_session(row.session_key)
                self._follow_selection = True
                self._sync_freeze()
                host.invalidate()
                return True
            if row.kind in ("workspace", "more", "less") and row.workspace is not None:
                self._on_toggle_pin_workspace(row.workspace)
                self._follow_selection = True
                self._sync_freeze()
                host.invalidate()
                return True
        if key == "e":
            if row.kind == "bot" and row.session_key is not None and self._invoke_edit_bot(row.session_key):
                return True
            if row.kind == "plugin_item" and row.session_key is not None:
                if (entry_pair := self._custom_item_map.get(row.session_key)) is not None:
                    sec_provider, sec_item = entry_pair
                    if sec_provider.can_edit:
                        sec_provider.on_edit(sec_item.id, self._section_context())
                        host.invalidate()
                        return True
        if key in ("d", "delete", "backspace"):
            if row.kind == "bot" and row.session_key is not None and self._invoke_delete_bot(row.session_key):
                return True
            if row.kind == "plugin_item" and row.session_key is not None:
                if (entry_pair := self._custom_item_map.get(row.session_key)) is not None:
                    sec_provider, sec_item = entry_pair
                    if sec_provider.can_delete:
                        sec_provider.on_delete(sec_item.id, self._section_context())
                        host.invalidate()
                        return True
            if row.kind == "session" and row.session_key is not None and self._on_delete_session is not None:
                self._on_delete_session(row.session_key)
                return True
        if key == "x" and row.kind == "session" and row.session_key is not None:
            self._on_close_session(row.session_key)
            return True
        if key in ("[", "【") and self._on_resize is not None:
            self._on_resize(-2)
            return True
        if key in ("]", "】") and self._on_resize is not None:
            self._on_resize(2)
            return True
        if key in ("escape", "tab", "backtab"):
            self._on_leave()
            return True
        return False

    def _toggle_section(self, section: str) -> None:
        if section in ("bots", "workspaces"):
            typed_section: Literal["bots", "workspaces"] = "bots" if section == "bots" else "workspaces"
            if self._on_toggle_section is not None:
                self._on_toggle_section(typed_section)
                return
            if typed_section == "bots":
                self.workbench.bots_section_collapsed = not self.workbench.bots_section_collapsed
            else:
                self.workbench.workspaces_section_collapsed = not self.workbench.workspaces_section_collapsed
            return
        self._custom_section_collapsed[section] = not self._custom_section_collapsed.get(section, False)
        self._built_rows_cache = None

    def _trigger_row(self, row: SidebarRow) -> None:
        if row.kind == "needs_you":
            if self._on_open_needs_you is not None:
                self._on_open_needs_you()
        elif row.kind == "section" and row.session_key is not None:
            self._toggle_section(row.session_key)
        elif row.kind == "bot" and row.session_key is not None:
            self._invoke_activate_bot(row.session_key)
        elif row.kind == "add_bot":
            self._invoke_new_bot()
        elif row.kind == "plugin_item" and row.session_key is not None:
            if (entry_pair := self._custom_item_map.get(row.session_key)) is not None:
                sec_provider, sec_item = entry_pair
                sec_provider.on_activate(sec_item.id, self._section_context())
        elif row.kind == "plugin_add" and row.session_key is not None:
            add_provider = self._provider_by_id(row.session_key)
            if add_provider is not None and add_provider.can_create:
                add_provider.on_new(self._section_context())
        elif row.kind == "workspace" and row.workspace is not None:
            self._on_toggle_collapse(row.workspace)
        elif row.kind == "session" and row.session_key is not None:
            self._on_activate(row.session_key)
        elif row.kind == "more" and row.workspace is not None:
            self._on_toggle_show_all(row.workspace)
        elif row.kind == "less" and row.workspace is not None:
            if self._on_collapse_history is not None:
                self._on_collapse_history(row.workspace)
                self._selected = ("workspace", row.workspace, None)
        elif row.kind == "add":
            self._on_add_workspace()


class SidebarDivider(Widget):
    """Draggable 1-column divider between ``WorkspaceSidebar`` and the main transcript."""

    def __init__(
        self,
        *,
        on_drag: Callable[[int], None],
        on_drag_end: Callable[[], None],
        is_focused: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__()
        self._on_drag = on_drag
        self._on_drag_end = on_drag_end
        self._is_focused = is_focused
        self._hovered = False
        self._dragging = False
        self._moved = False

    @property
    def selects_text(self) -> bool:
        return True

    def measure(self, constraints: Constraints) -> Size:
        return constraints.constrain(Size(1, constraints.max_height or 1))

    def reset_interaction(self) -> None:
        """Reset hover and drag state when the divider is hidden or collapsed by resize."""
        self._hovered = False
        self._dragging = False
        self._moved = False

    def clear_hover(self, host: Host) -> None:
        """Reset hover state and pointer shape when the pointer leaves the divider."""
        if not self._dragging and self._hovered:
            self._hovered = False
            host.set_pointer_shape(None)
            host.invalidate()

    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            return
        theme = self.theme
        focused = bool(self._is_focused()) if self._is_focused is not None else False
        active = self._dragging or self._hovered or focused
        mid_start = self.rect.height // 2 - 1
        mid_end = mid_start + 3
        accent_style = Style(
            foreground=theme.accent_bright if focused else theme.accent, bold=self._dragging or focused
        )
        idle_style = Style(foreground=theme.border)
        grip_idle = Style(foreground=theme.muted)
        for dy in range(self.rect.height):
            in_grip = mid_start <= dy < mid_end
            glyph = "┃" if (active or in_grip) else "│"
            style = accent_style if active else (grip_idle if in_grip else idle_style)
            canvas.draw_text(self.rect.x, self.rect.y + dy, glyph, style, max_width=1)

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if not isinstance(event, MouseEvent):
            return False
        inside = self.rect.contains(event.x, event.y)
        if event.action is MouseAction.MOVE:
            if self._dragging:
                if event.button == 3:
                    was_moved = self._moved
                    self._dragging = False
                    self._moved = False
                    self._hovered = inside
                    host.set_pointer_shape("ew-resize" if inside else None)
                    if was_moved:
                        self._on_drag_end()
                    host.invalidate()
                    return False
                self._moved = True
                host.set_pointer_shape("ew-resize")
                self._on_drag(event.x)
                host.invalidate()
                return True
            if self._hovered != inside:
                self._hovered = inside
                host.set_pointer_shape("ew-resize" if inside else None)
                host.invalidate()
            return False
        if event.action is MouseAction.DOWN and inside and event.button in (0, 1):
            self._dragging = True
            self._moved = False
            self._hovered = True
            host.set_pointer_shape("ew-resize")
            host.invalidate()
            return True
        if event.action is MouseAction.UP and self._dragging:
            was_moved = self._moved
            self._dragging = False
            self._moved = False
            self._hovered = inside
            host.set_pointer_shape("ew-resize" if inside else None)
            if was_moved:
                self._on_drag(event.x)
                self._on_drag_end()
            host.invalidate()
            return True
        return False
