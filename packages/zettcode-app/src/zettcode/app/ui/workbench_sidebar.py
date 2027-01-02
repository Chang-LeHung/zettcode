"""Sidebar layout, pointer/focus, resize debounce, pinning, and navigation mixin for :class:`WorkbenchMixin`."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from zettcode.keybinds import format_keybind
from zettcode.tui import (
    SEPARATOR,
    FocusEvent,
    MouseAction,
    MouseEvent,
    Screen,
    Span,
    Style,
    TextLine,
    current_icons,
)

from .shell import PAGE_SCREEN
from .widgets import InputPage, bottom_panel
from .widgets.input_page import DirectoryCompleter
from .workbench_state import RESIZE_SAVE_SECONDS, WorkbenchStateBase

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from ..agent.workbench import TuiSessionState
    from .widgets.workspace_sidebar import WorkspaceSidebar


def _resize_save_seconds() -> float:
    """Read ``RESIZE_SAVE_SECONDS`` via ``workbench_mixin`` so monkeypatches propagate."""
    mod = sys.modules.get("zettcode.app.ui.workbench_mixin")
    value = getattr(mod, "RESIZE_SAVE_SECONDS", None) if mod is not None else None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else RESIZE_SAVE_SECONDS


class WorkbenchSidebarMixin(WorkbenchStateBase):
    """Owns left-sidebar visibility, width/resize persistence, pointer tracking, pinning, and navigation."""

    if TYPE_CHECKING:

        def _load_more_workspace_sessions(self, workspace: Path) -> None: ...
        def _workbench_new_session(self, workspace: Path | None = None) -> None: ...
        def _workbench_close_session(self, session_key: str) -> None: ...
        def _workbench_delete_session(self, session_key: str) -> None: ...
        def _workbench_rename_session(self, session_key: str, new_title: str) -> None: ...
        def _workbench_activate_bot(self, bot_id: str) -> None: ...
        def _workbench_toggle_pin_bot(self, bot_id: str) -> None: ...
        def _right_panel_focused(self) -> bool: ...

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

        min_term_w = self._min_sidebar_terminal_width()
        right_want = self._right_panel_visible and self._right_panel_container is not None
        left_width = self._workbench.sidebar_width if self._workbench is not None else DEFAULT_SIDEBAR_WIDTH
        right_width = self._workbench.right_panel_width if self._workbench is not None else self._right_panel_width
        if self._dual_split_widths is not None:
            exit_avail, split_left, split_right = self._dual_split_widths
            avail = self.app.width - 2 - MIN_MAIN_PANE_WIDTH
            if self._sidebar_visible and right_want and self.app.width >= min_term_w and avail < exit_avail:
                return resolve_sidebar_widths(
                    self.app.width,
                    left_want=True,
                    left_width=split_left,
                    right_want=True,
                    right_width=split_right,
                    min_terminal_width=min_term_w,
                )
            self._dual_split_widths = None

        return resolve_sidebar_widths(
            self.app.width,
            left_want=self._sidebar_visible,
            left_width=left_width,
            right_want=right_want,
            right_width=right_width,
            min_terminal_width=min_term_w,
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
                on_open_needs_you=lambda: self._open_needs_you(toggle=True),
                needs_you_summary=self._needs_you_summary,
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
        self._resize_save_timer = loop.call_later(_resize_save_seconds(), self._on_resize_save_timer)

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

    def _workbench_toggle_section(self, section: Literal["bots", "workspaces"]) -> None:
        workbench = self._ensure_workbench()
        if section == "bots":
            workbench.bots_section_collapsed = not workbench.bots_section_collapsed
        else:
            workbench.workspaces_section_collapsed = not workbench.workspaces_section_collapsed
        self._save_workbench()
        self._invalidate_workbench()

    def _focus_composer(self) -> None:
        self.app.focus(self.composer)
        self.app.invalidate()

    def _focus_sidebar(self) -> None:
        """Open the sidebar if closed and move keyboard focus into it (``Shift+Tab``)."""
        if not self._sidebar_visible:
            self._toggle_sidebar()
            return
        sidebar = self._ensure_sidebar()
        if not self._sidebar_shown_now():
            self.flash(f"Terminal too narrow for sidebar (< {self._min_sidebar_terminal_width()} cols)", level="info")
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
            min_w = self._min_sidebar_terminal_width()
            if self.app.width < min_w:
                self.flash(f"Terminal too narrow for sidebar (< {min_w} cols)", level="info")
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

    def _workbench_collapse_history(self, workspace: Path) -> None:
        workbench = self._ensure_workbench()
        workbench.collapse_workspace_history(workspace)
        self._save_workbench()
        self._invalidate_workbench()

    def _workbench_toggle_pin_workspace(self, workspace: Path) -> None:
        workbench = self._ensure_workbench()
        if (entry := workbench.workspaces.get(workspace)) is not None:
            entry.pinned = not entry.pinned
            # Release any active sort anchor so the toggled workspace reorders immediately instead of
            # staying pinned to its previous visual index until sidebar focus leaves or the app restarts.
            workbench.clear_sort_anchor()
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
            # Release any active sort anchor so the toggled session jumps to its new sorted position at once.
            workbench.clear_sort_anchor()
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
            entry = workbench.ensure_workspace(path, added_at=self._now())
            self._warm_workspace_worker(path)
            self._save_workbench()
            self.flash(f"Added workspace {entry.label}", level="success")
            self._invalidate_workbench()
            return None

        page = InputPage(
            "Add workspace directory",
            help_lines=(f"Prefix + directory suggestions (~/…, /…, or relative to {self.client.workspace})",),
            placeholder=f"{self.client.workspace.parent}/project",
            on_submit=_add,
            on_cancel=self.close_page,
            completer=DirectoryCompleter(cwd=self.client.workspace),
        )
        self.app.push_screen(Screen(bottom_panel(page, rows=13), name=PAGE_SCREEN, modal=True))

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
            summary = self._needs_you_summary()
            if summary.total > 0:
                self._open_needs_you(tab="pending")
                return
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

        def _choose(selected: object) -> None:
            value = selected.value if isinstance(selected, ListItem) else selected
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
            footer=f"type filter {SEPARATOR} enter/click select {SEPARATOR} {step_hint} {SEPARATOR} esc back",
            on_select=_choose,
            on_cancel=self.close_page,
            filterable=True,
            activate_on_click=True,
        )
        self.app.push_screen(Screen(bottom_panel(page, rows=16), name=PAGE_SCREEN, modal=True))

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
