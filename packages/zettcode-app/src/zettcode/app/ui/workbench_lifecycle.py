"""Session open, switch, load, lock, detach, delete, and teardown mixin for :class:`WorkbenchMixin`."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

from zettcode.error_text import describe_error
from zettcode.keybinds import format_keybind
from zettcode.plugin_api.state import Activity
from zettcode.sdk.types import Usage
from zettcode.session_mode import MODE_BOT
from zettcode.tui import ConfirmAction, ConfirmDialog, Screen, centered
from zettcode.wording import UNTITLED_SESSION

from ..agent.conversation.transcript import Transcript
from .shell import PAGE_SCREEN
from .widgets.welcome import WELCOME
from .workbench_state import WorkbenchStateBase

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from ..agent.workbench import TuiSessionState


class WorkbenchLifecycleMixin(WorkbenchStateBase):
    """Owns workbench session creation, activation, lock/reload, close/detach, delete, and teardown."""

    if TYPE_CHECKING:

        def _build_external_driver(self, session: TuiSessionState, fg: Any = None) -> Any: ...
        def _on_driver_tasks(self, session_key: str, tasks: tuple[tuple[str, str], ...]) -> None: ...
        def _schedule_host_secondary_bot(self, session: TuiSessionState) -> None: ...
        def _primary_is_busy(self) -> bool: ...
        async def _reset_primary_to_new_session(
            self,
            *,
            switch_to_primary: bool = True,
            start_new_session: bool = True,
            discard_old_state: bool = False,
        ) -> None: ...
        async def _delete_native_session_on_disk(
            self,
            session_id: str,
            workspace: Path,
            *,
            suppress_missing: bool = False,
            expected_bot_id: str | None = None,
        ) -> None: ...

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
        entry = workbench.ensure_workspace(norm_ws, added_at=self._now())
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
            last_activity_at=self._now(),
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
        if self.panel is not None:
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
                    from zettcode.sdk.external_effort import canonical_effort_name

                    session.effort = canonical_effort_name(saved_effort)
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
            if session.runtime_kind == "native" and session.mode == MODE_BOT and session.bot_id and not session.locked:
                self._schedule_host_secondary_bot(session)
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
                        import base64

                        raw_pics = msg.get("pictures")
                        pics: list[tuple[bytes, str]] = []
                        if isinstance(raw_pics, list):
                            for pic in raw_pics[:4]:
                                if isinstance(pic, dict):
                                    b64 = pic.get("data")
                                    mt = pic.get("media_type")
                                    if isinstance(b64, str) and isinstance(mt, str) and b64 and mt:
                                        with contextlib.suppress(ValueError):
                                            pics.append((base64.b64decode(b64), mt))
                        pic_tuple = tuple(pics)
                        raw_relay = msg.get("relay")
                        if isinstance(raw_relay, dict):
                            from zettcode.messaging.relayed import Relayed

                            reloaded.relayed_message(
                                Relayed(
                                    sender_id=str(raw_relay.get("sender_id") or ""),
                                    sender=str(raw_relay.get("sender") or "peer"),
                                    text=text,
                                    via=str(raw_relay.get("via") or "agent"),
                                    hops=int(raw_relay.get("hops", 1) or 1),
                                    group=str(raw_relay.get("group") or ""),
                                ),
                                images=pic_tuple,
                            )
                        else:
                            from ..agent.conversation.replay import legacy_im_relay

                            legacy = legacy_im_relay(text)
                            if legacy is not None:
                                reloaded.relayed_message(legacy, images=pic_tuple)
                            else:
                                reloaded.user_message(text, images=pic_tuple)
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
        if removed.driver is not None and hasattr(removed.driver, "_closing"):
            removed.driver._closing = True
        # Cancelling a run can finish through the driver's own callback and spawn the next queued item, so sweep
        # again until nothing new is running: a task created behind the sweep would outlive the session.
        for _ in range(3):
            host_task = self._bot_host_tasks.pop(removed.key, None)
            ext_model_task = getattr(removed, "_ext_model_task", None)
            pending = [
                task
                for task in (
                    removed.load_task,
                    removed.side_task,
                    removed.command_task,
                    removed.run_task,
                    removed.title_task,
                    removed.external_history_task,
                    ext_model_task if isinstance(ext_model_task, asyncio.Task) else None,
                    host_task,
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
        if hasattr(removed, "_ext_model_task"):
            object.__setattr__(removed, "_ext_model_task", None)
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
                        self._pending_external_renames.pop(sid, None)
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
                self._pending_external_renames.pop(sid, None)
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

    def _session_is_closing(self, session: TuiSessionState) -> bool:
        """Return whether ``session`` is being detached or deleted, has left the workbench, or is already unloaded."""
        workbench = self._workbench
        if workbench is None or workbench.sessions.get(session.key) is not session:
            return True
        return session.key in self._pending_delete_keys or session.status == "unloaded"

    async def _stop_workbench(self) -> None:
        self._workbench_stopped = True
        # Cancel any pending debounced resize save timer without writing twice; _save_workbench() writes once below.
        resize_timer = getattr(self, "_resize_save_timer", None)
        if resize_timer is not None:
            resize_timer.cancel()
            self._resize_save_timer = None
        cleanups, self._workbench_cleanups = self._workbench_cleanups, []
        for cleanup in cleanups:
            with contextlib.suppress(Exception):
                cleanup()
        self._teardown_right_panel(clear_override=True)
        task, self._workbench_discovery_task = self._workbench_discovery_task, None
        if task is not None and not task.done():
            task.cancel()

        host_tasks = [t for t in self._bot_host_tasks.values() if not t.done()]
        self._bot_host_tasks.clear()
        for host_task in host_tasks:
            host_task.cancel()

        session_tasks: list[asyncio.Task[Any]] = []
        driver_closes: list[Any] = []
        self._pending_external_renames.clear()
        try:
            if self._workbench is not None:
                self._save_workbench()
                for session in list(self._workbench.sessions.values()):
                    ext_mt = getattr(session, "_ext_model_task", None)
                    for pending_task in (
                        session.load_task,
                        session.external_history_task,
                        session.side_task,
                        session.command_task,
                        session.run_task,
                        session.title_task,
                        ext_mt if isinstance(ext_mt, asyncio.Task) else None,
                    ):
                        if pending_task is not None and not pending_task.done():
                            pending_task.cancel()
                            session_tasks.append(pending_task)
                    if session.driver is not None:
                        close_fn = getattr(session.driver, "close", None)
                        if callable(close_fn):
                            with contextlib.suppress(Exception):
                                driver_closes.append(close_fn())

            async_cleanups, self._workbench_async_cleanups = self._workbench_async_cleanups, []
            wait_coros: list[Any] = []
            for cleanup in async_cleanups:
                with contextlib.suppress(Exception):
                    wait_coros.append(cleanup())
            if task is not None:
                wait_coros.append(task)
            wait_coros.extend(host_tasks)
            wait_coros.extend(session_tasks)
            wait_coros.extend(driver_closes)
            if wait_coros:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.gather(*wait_coros, return_exceptions=True), timeout=0.35)
        finally:
            if self._worker_pool is not None:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._worker_pool.close_all(), timeout=0.85)
                self._worker_pool = None
