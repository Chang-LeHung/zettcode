"""Bot session lifecycle and workbench plugin hook mixin for :class:`WorkbenchMixin`."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from zettcode.error_text import describe_error
from zettcode.session_mode import MODE_BOT, MODE_GENERAL

from .widgets.welcome import WELCOME
from .workbench_state import WorkbenchStateBase

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from ..agent.workbench import TuiSessionState

logger = logging.getLogger("zettcode.terminal.workbench")


class WorkbenchBotsMixin(WorkbenchStateBase):
    """Owns bot sidebar synchronization, bot session opening/deletion, and workbench plugin hooks."""

    @property
    def screen_height(self) -> int:
        """Return the current terminal height in rows, or ``0`` when headless."""
        app = getattr(self, "app", None)
        height = getattr(app, "height", 0) if app is not None else 0
        return height if isinstance(height, int) else 0

    @property
    def top_modal(self) -> object | None:
        """Return an opaque token identifying the topmost screen on the stack, if mounted."""
        app = getattr(self, "app", None)
        screens = getattr(app, "screens", None)
        return getattr(screens, "top", None)

    @property
    def session_store_root(self) -> Path | None:
        """Return the session store root directory for the host's primary workspace, if configured."""
        config = getattr(self.client, "config", None)
        store = getattr(config, "store", None)
        return store if isinstance(store, Path) else None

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

    def notify_session_title(self, session_id: str, title: str) -> None:
        """Apply a persisted session title update (e.g. from ``bot_set_title``) to live TUI & sidebar views."""
        cleaned = title.strip()
        if not session_id or not cleaned:
            return
        if self.client.session.id == session_id:
            pending = self._title_tasks.pop(session_id, None)
            if pending is not None and not pending.done():
                pending.cancel()
            if self._title_task is pending:
                self._title_task = None
            self._title_attempts.pop(session_id, None)
            self._title_questions.pop(session_id, None)
            if self._visible_is_primary():
                self._session_title = cleaned
                self.app.invalidate()
            if self._workbench is not None and self._primary_session_key is not None:
                if (primary := self._workbench.sessions.get(self._primary_session_key)) is not None:
                    primary.title = cleaned
                    primary.auto_title_pending = False
                    primary.auto_title_question = None
                    primary.auto_title_attempts = 0
                    if primary.title_task is not None and not primary.title_task.done():
                        primary.title_task.cancel()
                    primary.title_task = None
                    self._invalidate_workbench()
            self._sync_messaging()
            return
        if self._workbench is not None:
            for sess in list(self._workbench.sessions.values()):
                if sess.session_id == session_id:
                    on_driver_title = getattr(self, "_on_driver_title", None)
                    if callable(on_driver_title):
                        on_driver_title(sess.key, cleaned)
                    break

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

        from ..agent.workbench import native_session_key

        workbench = self._workbench
        expected_ws = workspace.expanduser().resolve() if workspace is not None else None
        root_path = self.session_store_root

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

    def _can_host_secondary_bot(self, session: TuiSessionState) -> bool:
        if (
            self._workbench_stopped
            or session.is_primary_local
            or session.runtime_kind != "native"
            or session.mode != MODE_BOT
            or not session.bot_id
            or not session.session_id
            or session.locked
            or self._session_is_closing(session)
        ):
            return False
        return bool(getattr(self, "_messaging_live", False) or self._worker_pool is not None)

    async def _ensure_secondary_bot_hosted(self, session: TuiSessionState) -> None:
        """Open and pin a secondary Bot session on its workspace server so it joins the broker with ``direct=True``."""
        from ..agent.session_driver import NativeServerDriver

        if not self._can_host_secondary_bot(session):
            return
        sid = session.session_id
        bot_id = session.bot_id
        if not sid or not bot_id:
            return
        try:
            pool = self._ensure_worker_pool()
            worker = await pool.acquire(session.workspace)
            if self._workbench_stopped or self._session_is_closing(session) or not getattr(worker, "usable", True):
                return
            open_fn = getattr(worker, "open_session", None)
            if callable(open_fn):
                await open_fn(sid, pin=True)
                if self._workbench_stopped or self._session_is_closing(session):
                    close_fn = getattr(worker, "close_session", None)
                    if callable(close_fn):
                        with contextlib.suppress(Exception):
                            await close_fn(sid)
                    return
                if isinstance(session.driver, NativeServerDriver):
                    session.driver.mark_opened(worker)
            mode_fn = getattr(worker, "set_session_mode", None)
            if callable(mode_fn) and not self._workbench_stopped and not self._session_is_closing(session):
                await mode_fn(sid, MODE_BOT, bot_id=bot_id)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - best-effort hosting; never break viewing the Bot transcript
            from ..agent.worker_pool import StdioServerError

            if isinstance(error, StdioServerError) and getattr(error, "code", "") == "locked":
                session.locked = True
                self._invalidate_workbench()
            else:
                logger.debug("workbench.host_secondary_bot_failed bot=%s error=%s", bot_id, error)

    def _schedule_host_secondary_bot(self, session: TuiSessionState) -> None:
        """Host a secondary Bot session on its workspace worker in the background without blocking transcript render."""
        if not self._can_host_secondary_bot(session):
            return
        existing = self._bot_host_tasks.get(session.key)
        if existing is not None and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._ensure_secondary_bot_hosted(session))
        self._bot_host_tasks[session.key] = task

        def _done(finished: asyncio.Task[None]) -> None:
            if self._bot_host_tasks.get(session.key) is finished:
                self._bot_host_tasks.pop(session.key, None)

        task.add_done_callback(_done)

    def ensure_bot_hosted(self, bot_id: str) -> None:
        """Ensure an open secondary Bot session for ``bot_id`` is hosted on its workspace server and broker."""
        workbench = self._workbench
        if workbench is None:
            return
        linked = workbench.session_for_bot(bot_id)
        if linked is not None and not linked.is_primary_local:
            self._schedule_host_secondary_bot(linked)

    def is_bot_session_online(self, bot_id: str, session_id: str | None = None) -> bool:
        """Return whether ``bot_id`` is hosted by this process or present on the live broker roster."""
        if self.bot_session_client(bot_id) is not None:
            return True
        if not session_id:
            return False
        messenger = getattr(self, "messenger", None)
        if messenger is None or not getattr(messenger, "connected", False):
            return False
        roster = getattr(getattr(messenger, "client", None), "roster", ()) or ()
        return any(getattr(peer, "session_id", None) == session_id for peer in roster)

    async def _ensure_secondary_bot_mode(self, session: TuiSessionState, bot_id: str) -> None:
        """Re-apply ``mode="bot"`` and ``bot_id`` on a secondary session, its driver, and its worker after load."""

        from ..agent.session_driver import NativeServerDriver

        session.mode = MODE_BOT
        session.bot_id = bot_id
        if isinstance(session.driver, NativeServerDriver):
            session.driver.mode = MODE_BOT
            session.driver.bot_id = bot_id
        if session.session_id and not session.is_primary_local and not self._session_is_closing(session):
            if self._worker_pool is not None and (worker := self._worker_pool.get(session.workspace)) is not None:
                if worker.usable:
                    with contextlib.suppress(Exception):
                        open_fn = getattr(worker, "open_session", None)
                        if callable(open_fn) and not session.locked:
                            await open_fn(session.session_id, pin=True)
                            if self._workbench_stopped or self._session_is_closing(session):
                                close_fn = getattr(worker, "close_session", None)
                                if callable(close_fn):
                                    await close_fn(session.session_id)
                                return
                            if isinstance(session.driver, NativeServerDriver):
                                session.driver.mark_opened(worker)
                        await worker.set_session_mode(session.session_id, MODE_BOT, bot_id=bot_id)
                    return
            self._schedule_host_secondary_bot(session)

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
            entry = workbench.ensure_workspace(target_ws, added_at=self._now())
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
                        last_activity_at=self._now(),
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
                last_activity_at=self._now(),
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
