"""Secondary session driver orchestration, streaming, steering, queues, and sink callbacks for :class:`WorkbenchMixin`."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

from zettcode.error_text import describe_error
from zettcode.modes import approval_mode_for_permission
from zettcode.plugin_api.state import Activity, TurnContext
from zettcode.presenters.text import terminal_safe
from zettcode.prompt import PromptPart, carries_image, mention_parts
from zettcode.sdk.types import Usage
from zettcode.wording import UNTITLED_SESSION

from .workbench_state import WorkbenchStateBase

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from ..agent.session_driver import PendingApproval, PendingQuestion, SessionSink
    from ..agent.workbench import TuiSessionState
    from .followups import FollowUp

logger = logging.getLogger("zettcode.terminal.workbench")


class WorkbenchDriversMixin(WorkbenchStateBase):
    """Owns secondary driver construction, prompt submission, steering/queues, inbox watch, and driver callbacks."""

    if TYPE_CHECKING:

        def _ensure_sink(self) -> SessionSink: ...
        def _session_model_info(self, session: TuiSessionState) -> Any: ...
        def _reconcile_native_session_model(self, session: TuiSessionState) -> None: ...
        def _workbench_run_command(self, session: TuiSessionState, raw: str) -> bool | None: ...
        async def _execute_workbench_command(
            self, session: TuiSessionState, command: Any, argument: str, raw: str
        ) -> None: ...
        def _refresh_conversation_bytes(self, session: TuiSessionState) -> None: ...
        def _session_is_closing(self, session: TuiSessionState) -> bool: ...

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

    def _resolve_external_wire_effort(self, session: TuiSessionState, fg: Any = None) -> str | None:
        """Translate a secondary session's canonical UI effort onto the raw vendor wire ID."""
        if fg is not None and callable(getattr(fg, "saved_effort", None)):
            with contextlib.suppress(Exception):
                saved = fg.saved_effort()
                if isinstance(saved, str) and saved:
                    return saved
        if not session.effort:
            return None
        from zettcode.sdk.external_effort import adapt_effort_options, resolve_requested_effort
        from zettcode.sdk.harness_cache import cached_model_efforts

        cached_eff = cached_model_efforts(session.harness_id or "", session.model or "", session.workspace)
        if cached_eff is not None and cached_eff.options:
            with contextlib.suppress(Exception):
                _, vendor_eff, _ = resolve_requested_effort(session.effort, adapt_effort_options(cached_eff))
                return vendor_eff
        if session.harness_id == "codex" and session.effort == "off":
            return "none"
        return session.effort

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
            effort=self._resolve_external_wire_effort(session, fg),
            title=self._normalized_draft_title(session.title),
            external_usage=session.external_usage,
            permission=session.permission,
            permission_getter=lambda: session.permission or self.client.permission,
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

        ext_zero_turn = session.runtime_kind == "external" and self._is_secondary_zero_turn_draft(session)
        session.status = "starting"
        session.turn_started_at = self._now()
        session.last_activity_at = session.turn_started_at
        session.activity_estimated = False
        provisional = session.title in ("New session", UNTITLED_SESSION) and (
            session.runtime_kind != "external" or ext_zero_turn
        )
        should_name = provisional or session.auto_title_pending
        if provisional:
            if session.runtime_kind == "external":
                from zettcode.sdk.external_history import concise_external_title

                derived = concise_external_title(value)
                session.title = derived or terminal_safe(value.strip().splitlines()[0])[:48]
                session.auto_title_pending = True
                session.auto_title_question = value
            else:
                session.title = terminal_safe(value.strip().splitlines()[0])[:48]
            self._session_title = session.title
        if should_name and session.runtime_kind == "native":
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
        ext_zero_turn = session.runtime_kind == "external" and self._is_secondary_zero_turn_draft(session)
        session.status = "starting"
        session.turn_started_at = self._now()
        session.last_activity_at = session.turn_started_at
        session.activity_estimated = False
        display = shown or text
        provisional = session.title in ("New session", UNTITLED_SESSION) and (
            session.runtime_kind != "external" or ext_zero_turn
        )
        should_name = provisional or session.auto_title_pending
        if provisional:
            if session.runtime_kind == "external":
                from zettcode.sdk.external_history import concise_external_title

                derived = concise_external_title(display)
                session.title = derived or terminal_safe(display.strip().splitlines()[0])[:48]
                session.auto_title_pending = True
                session.auto_title_question = display
            else:
                session.title = terminal_safe(display.strip().splitlines()[0])[:48]
            if self._workbench is not None and self._workbench.active_session_key == session.key:
                self._session_title = session.title
        if should_name and session.runtime_kind == "native":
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
        """Start (or retry) automatic naming for a secondary native or external session."""
        if self._session_is_closing(session):
            return
        if session.runtime_kind == "external":
            if session.session_id is None or not session.auto_title_pending:
                return
            if question and not session.auto_title_question:
                session.auto_title_question = question
            if not session.auto_title_question or session.auto_title_attempts >= 1:
                return
            if session.title_task is not None and not session.title_task.done():
                return
            session.auto_title_attempts += 1
            session.title_task = asyncio.ensure_future(
                self._workbench_name_secondary_external(session, session.auto_title_question)
            )
            return
        if session.runtime_kind != "native":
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
        deadline = self._now() + 10.0
        while session.session_id is None and session.status in ("starting", "working") and self._now() < deadline:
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

    async def _workbench_name_secondary_external(self, session: TuiSessionState, question: str) -> None:
        """Summarize a completed Turn-1 secondary external session via background LLM title call."""
        from zettcode.sdk.external_session import ForegroundSession
        from zettcode.sdk.external_title import summarize_external_session_title

        sid = session.session_id
        if not sid or not session.auto_title_pending:
            return
        answer = ""
        with contextlib.suppress(Exception):
            fg = await asyncio.to_thread(ForegroundSession.read, session.workspace, sid)
            page = await asyncio.to_thread(fg.history, limit=20)
            parts = [
                str(ev.payload.get("text"))
                for ev in page.events
                if ev.turn == 1 and ev.kind == "assistant" and isinstance(ev.payload.get("text"), str)
            ]
            answer = "".join(parts)
        title = await summarize_external_session_title(
            self.client,
            workspace=session.workspace,
            session_id=sid,
            harness_id=session.harness_id or "",
            model=session.model,
            question=question,
            answer=answer,
        )
        if session.session_id != sid or not session.auto_title_pending:
            return
        session.auto_title_pending = False
        if title:
            if session.driver is not None and hasattr(session.driver, "title"):
                session.driver.title = title
            self._on_driver_title(session.key, title, provisional=False)

    # -- steering, queues & broker inbox ------------------------------------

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
            cmd_host = SecondaryCommandHost(cast(Any, self), session)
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
        raw_images = msg.get("images")
        decoded_images: list[tuple[bytes, str]] = []
        if isinstance(raw_images, list):
            for item in raw_images[:4]:
                if not isinstance(item, dict):
                    continue
                b64 = item.get("data")
                mt = item.get("media_type")
                if isinstance(b64, str) and isinstance(mt, str) and b64 and mt:
                    with contextlib.suppress(ValueError):
                        decoded_images.append((base64.b64decode(b64), mt))
        if not msg_id:
            return
        session.status = "starting"
        session.turn_started_at = self._now()
        session.last_activity_at = session.turn_started_at
        session.activity_estimated = False
        driver = session.driver

        async def _run_msg() -> None:
            try:
                await driver.run_broker_message(
                    msg_id,
                    sender,
                    text,
                    sender_id=sender_id,
                    via=via,
                    hops=hops,
                    group=group,
                    images=tuple(decoded_images),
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
            session.attention_since = self._now()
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
            session.attention_since = self._now()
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
        from zettcode.sdk.external_effort import canonical_effort_name

        workbench = self._workbench
        if workbench is None or (session := workbench.sessions.get(session_key)) is None:
            return
        session.external_usage = usage
        if model:
            session.model = model
        if effort:
            session.effort = canonical_effort_name(effort)
        if session.key == workbench.active_session_key:
            self.app.invalidate()

    def _on_driver_title(self, session_key: str, title: str, *, provisional: bool = False) -> None:
        workbench = self._workbench
        if workbench is None or (session := workbench.sessions.get(session_key)) is None:
            return
        if provisional and session.session_id and session.session_id in self._pending_external_renames:
            return
        if not provisional:
            if (
                session.title_task is not None
                and not session.title_task.done()
                and session.title_task is not asyncio.current_task()
            ):
                session.title_task.cancel()
                session.title_task = None
            session.auto_title_pending = False
            session.auto_title_question = None
            session.auto_title_attempts = 0
        session.title = title
        if session.key == workbench.active_session_key:
            self._session_title = title
        self._invalidate_workbench()

    def _on_driver_tasks(self, session_key: str, tasks: tuple[tuple[str, str], ...]) -> None:
        workbench = self._workbench
        if workbench is None or (session := workbench.sessions.get(session_key)) is None:
            return
        session.tasks = tasks
        if session.key == workbench.active_session_key:
            if self.panel is not None:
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
        session.last_activity_at = self._now()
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
        if session.session_id is not None and session.session_id in self._pending_external_renames:
            from zettcode.plugin_api.commands import Command, CommandContext, CommandResult

            sid_to_flush = session.session_id
            session.auto_title_pending = False
            session.auto_title_question = None

            async def _flush_staged_title(_ctx: CommandContext) -> CommandResult:
                await self._flush_pending_external_rename_async(sid_to_flush)
                return CommandResult()

            flush_cmd = Command("/title", "flush staged external rename", "app", _flush_staged_title)
            session.queued_commands.insert(0, (flush_cmd, "", ""))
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
