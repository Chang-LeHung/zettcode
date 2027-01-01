"""Disk discovery, history pagination, size sampling, and primary session sync for :class:`WorkbenchMixin`."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.sdk.types import Usage
from zettcode.session_mode import MODE_GENERAL
from zettcode.wording import UNTITLED_SESSION

from .workbench_state import WorkbenchStateBase

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from ..agent.workbench import DiscoveredSession, TuiSessionState, WorkbenchState

logger = logging.getLogger("zettcode.terminal.workbench")


class WorkbenchDiscoveryMixin(WorkbenchStateBase):
    """Owns primary session syncing, background disk discovery, pagination, and size refresh."""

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
            from zettcode.sdk.harnesses import external_backends

            harness_titles = {b.title for b in external_backends().values()}
            existing_title = (
                existing_ext.title if (existing_ext is not None and existing_ext.title not in harness_titles) else None
            )
            resolved_title = (
                title
                if title is not None
                else (self._session_title if primary_visible else existing_title)
                or (UNTITLED_SESSION if fg_id is None else self._foreground_choice.title)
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
        updated = self._build_primary_session_state(workbench, now=self._now(), title=title, usage=usage)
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
