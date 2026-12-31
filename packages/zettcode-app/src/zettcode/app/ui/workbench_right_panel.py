"""Right-sidebar panel host mixin for :class:`WorkbenchMixin`."""

from __future__ import annotations

import logging

from zettcode.error_text import describe_error
from zettcode.plugin_api.right_panel import RightPanelContext, RightPanelProvider
from zettcode.session_mode import MODE_GENERAL
from zettcode.tui import Screen, Widget

from .shell import PAGE_SCREEN, TOAST_SCREEN
from .workbench_state import WorkbenchStateBase

logger = logging.getLogger("zettcode.terminal.workbench")


class WorkbenchRightPanelMixin(WorkbenchStateBase):
    """Owns right-sidebar provider matching, layout/resize, modal lifecycle, and focus."""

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
        pinned = getattr(self, "_right_panel_pinned_name", None)
        if pinned is not None:
            from .inbox import NEEDS_YOU_PANEL_NAME

            if pinned == NEEDS_YOU_PANEL_NAME:
                return self._get_needs_you_provider()
            for provider in self._registered_right_panels():
                if provider.name == pinned:
                    return provider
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
            self._right_panel_pinned_name = None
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
                if reset_override:
                    self._right_panel_pinned_name = None
                    self._right_panel_user_override = None
                elif getattr(self, "_right_panel_pinned_name", None) is None:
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
        """Close the right sidebar, restoring any session auto-open panel if Needs you was pinned over it."""
        was_pinned = self._right_panel_pinned_name is not None
        self._right_panel_pinned_name = None
        if was_pinned:
            self._right_panel_user_override = None
            self._teardown_right_panel()
            self._sync_right_panel()
        else:
            self._right_panel_user_override = False
            self._teardown_right_panel()
        if self._sidebar is not None:
            self._sidebar.invalidate()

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
        min_width = self._min_sidebar_terminal_width()
        if self.app.width < min_width:
            self.flash(f"Terminal too narrow for right panel (< {min_width} cols)", level="info")
            return
        self._right_panel_session_identity = (context.session_id, context.mode, context.bot_id)
        self._right_panel_failed_key = None
        self._right_panel_user_override = True
        self._sync_right_panel()
        if self._right_panel_shown_now() and self._right_panel_container is not None:
            self.app.focus(self._right_panel_container.focus_target())
            self.app.invalidate()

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
            min_width = self._min_sidebar_terminal_width()
            self.flash(f"Terminal too narrow for right panel (< {min_width} cols)", level="info")
            return
        self.app.focus(self._right_panel_container.focus_target())
        self.app.invalidate()
