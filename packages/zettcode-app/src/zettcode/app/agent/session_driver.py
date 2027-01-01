"""Unified session drivers for concurrent native and external-harness TUI sessions."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from zettcode.harness import (
    ApprovalCapability,
    ApprovalDecision,
    ApprovalRequest,
    EphemeralEvent,
    HarnessCommand,
    Prompt,
    QuestionAnswer,
    QuestionRequest,
    VisibleEvent,
)
from zettcode.modes import approval_mode_for_permission
from zettcode.plugin_api.entries import EntryStatus, MarkdownEntry, ThinkingEntry
from zettcode.plugin_api.state import TurnContext
from zettcode.presenters.text import clock_text, elapsed_text
from zettcode.prompt import PromptPart, carries_image
from zettcode.sdk.events import ApprovalRequested, QuestionAsked
from zettcode.sdk.types import Usage

from .conversation.external_tools import extract_external_plan
from .conversation.projection import TranscriptProjector, usage_from_payload
from .conversation.transcript import Transcript

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.sdk.external_session import ForegroundSession, ForegroundStop

    from .worker_pool import StdioServerClient, WorkspaceWorkerPool

logger = logging.getLogger("zettcode.terminal.drivers")

DEFAULT_SEPARATOR = "·"


@dataclass
class PendingApproval:
    """Suspended shell/tool approval belonging to one session."""

    session_key: str
    call_id: str
    command: str
    work_dir: str | None = None
    remember_supported: bool = False
    kind: Literal["native", "external"] = "native"
    #: External harness request metadata when ``kind == "external"``.
    harness_id: str | None = None
    external_request: ApprovalRequest | None = None
    external_capability: ApprovalCapability | None = None
    external_future: asyncio.Future[ApprovalDecision] | None = None
    native_event: ApprovalRequested | None = None


@dataclass
class PendingQuestion:
    """Suspended ``ask_user`` / external plan question belonging to one session."""

    session_key: str
    call_id: str
    question: str
    options: tuple[str, ...] = ()
    allow_multiple: bool = False
    kind: Literal["native", "external"] = "native"
    harness_id: str | None = None
    external_request: QuestionRequest | None = None
    external_future: asyncio.Future[tuple[QuestionAnswer, ...] | None] | None = None
    native_event: QuestionAsked | None = None

    def as_sdk_event(self, session_id: str) -> QuestionAsked:
        """Build a ``QuestionAsked`` event for the existing ``AskUserPage`` widget."""
        return QuestionAsked(
            session_id=session_id,
            call_id=self.call_id,
            question=self.question,
            options=self.options,
            allow_multiple=self.allow_multiple,
        )


class SessionSink(ABC):
    """Callbacks invoked by a :class:`SessionDriver` as a session executes."""

    @abstractmethod
    def on_session_bound(self, session_key: str, session_id: str) -> None:
        """Record the concrete backend ``session_id`` once assigned."""

    @abstractmethod
    def on_status(self, session_key: str, status: str) -> None:
        """Update the session status (``starting``, ``working``, ``idle``, ``error``, ...)."""

    @abstractmethod
    def on_approval(self, session_key: str, pending: PendingApproval | None) -> None:
        """Park or clear a suspended approval request."""

    @abstractmethod
    def on_question(self, session_key: str, pending: PendingQuestion | None) -> None:
        """Park or clear a suspended question request."""

    @abstractmethod
    def on_usage(self, session_key: str, usage: Usage) -> None:
        """Update cumulative token/spend counters for the session."""

    def on_external_usage(
        self, session_key: str, usage: Any, *, model: str | None = None, effort: str | None = None
    ) -> None:
        """Update cumulative external harness telemetry for the session."""
        del session_key, usage, model, effort

    @abstractmethod
    def on_title(self, session_key: str, title: str, *, provisional: bool = False) -> None:
        """Update the session title when auto-named or renamed."""

    @abstractmethod
    def on_finished(self, session_key: str, completed: bool, outcome: str, turn: TurnContext | None) -> None:
        """Notify that the active turn settled."""

    @abstractmethod
    def on_commands(
        self, harness_id: str, commands: tuple[HarnessCommand, ...], *, workspace: Path | None = None
    ) -> None:
        """Report dynamic slash commands announced by an external harness."""

    def on_tasks(self, session_key: str, tasks: tuple[tuple[str, str], ...]) -> None:
        """Update the plan/task items for ``session_key`` (optional for callers)."""
        del session_key, tasks

    def format_turn(self, session_key: str, turn: TurnContext) -> tuple[str, ...]:
        """Format settled wait-row segments for a finished turn (optional for callers)."""
        del session_key, turn
        return ()

    def on_steered(self, session_key: str, text: str) -> None:
        """Notify that a queued steering message was adopted by the running turn."""
        del session_key, text

    def on_steering_interrupted(self, session_key: str, text: str) -> None:
        """Notify that a queued steering message was superseded before completion."""
        del session_key, text

    def on_permission(self, session_key: str, permission: str) -> None:
        """Record the target session's effective shell permission level reported by the worker."""
        del session_key, permission

    @abstractmethod
    def on_changed(self, session_key: str) -> None:
        """Notify the UI to schedule a repaint for ``session_key``."""


class SessionDriver(ABC):
    """Abstract runtime driver for one concurrent session in the TUI workbench."""

    @property
    @abstractmethod
    def session_id(self) -> str | None:
        """Return the backend session id, or ``None`` for an unstarted draft."""

    @abstractmethod
    async def send_prompt(
        self,
        text: str,
        parts: Sequence[PromptPart] = (),
        *,
        shown: str | None = None,
        instructions: str | None = None,
        cache: str | None = None,
    ) -> None:
        """Start a turn in this session and stream results into its transcript."""

    @abstractmethod
    async def steer(self, text: str, parts: Sequence[PromptPart] = ()) -> str | None:
        """Send a steering message into a running turn, or return ``None`` if not adopted."""

    @abstractmethod
    async def cancel(self) -> bool:
        """Cancel the turn currently running in this session."""

    @abstractmethod
    async def resolve_approval(
        self,
        pending: PendingApproval,
        *,
        approve: bool,
        remember: bool = False,
        decision: ApprovalDecision | None = None,
    ) -> bool:
        """Resolve a suspended approval request."""

    @abstractmethod
    async def resolve_question(
        self,
        pending: PendingQuestion,
        *,
        answer: str | None = None,
        external_answers: tuple[QuestionAnswer, ...] | None = None,
    ) -> bool:
        """Resolve or decline a suspended question request."""

    @abstractmethod
    async def close(self) -> None:
        """Cancel any active work and release driver-owned handles."""


_usage_from_dict = usage_from_payload


def _extract_bot_set_title(output: object) -> str | None:
    """Return the persisted title from a successful ``bot_set_title`` JSON tool payload, else ``None``."""
    if not isinstance(output, str):
        return None
    text = output.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or parsed.get("error"):
        return None
    title = parsed.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    return None


def _encode_images(parts: Sequence[PromptPart]) -> list[dict[str, str]]:
    encoded: list[dict[str, str]] = []
    for part in parts:
        if isinstance(part, str):
            continue
        if isinstance(part, tuple) and len(part) == 2 and isinstance(part[0], bytes) and isinstance(part[1], str):
            encoded.append(
                {
                    "data": base64.b64encode(part[0]).decode("ascii"),
                    "media_type": part[1],
                }
            )
            continue
        data = getattr(part, "data", None)
        media_type = getattr(part, "media_type", None)
        if isinstance(data, bytes) and media_type is not None:
            encoded.append(
                {
                    "data": base64.b64encode(data).decode("ascii"),
                    "media_type": str(media_type),
                }
            )
    return encoded


def _relay_from_steered(payload: dict[str, Any], text: str) -> Any:
    """Build a :class:`Relayed` object for a steered broker message, stripping internal prompt framing."""
    from zettcode.messaging.relayed import Relayed
    from zettcode.wire import VIA_AGENT, VIA_EXTERNAL, VIA_USER, ImageData

    raw_relay = payload.get("relay")
    if isinstance(raw_relay, dict):
        raw_images = raw_relay.get("images")
        wire_images: list[ImageData] = []
        if isinstance(raw_images, list):
            for item in raw_images[:4]:
                if not isinstance(item, dict):
                    continue
                b64 = item.get("data")
                mt = item.get("media_type")
                if isinstance(b64, str) and isinstance(mt, str) and b64 and mt:
                    with contextlib.suppress(ValueError):
                        wire_images.append(ImageData(media_type=mt, data=base64.b64decode(b64)))
        return Relayed(
            sender_id=str(raw_relay.get("sender_id") or ""),
            sender=str(raw_relay.get("sender") or "peer"),
            text=str(raw_relay.get("text") or ""),
            via=str(raw_relay.get("via") or VIA_AGENT),
            hops=int(raw_relay.get("hops", 1) or 1),
            group=str(raw_relay.get("group") or ""),
            images=tuple(wire_images),
        )
    # Defensive fallback if an older/external emitter sent the framed inter-agent string directly.
    if text.startswith("[") and "]\n\n" in text:
        header, _, body = text.partition("]\n\n")
        if "sent you this message" in header or "messages from other sessions waited" in header:
            import re

            via = (
                VIA_USER
                if "through its user" in header
                else (VIA_EXTERNAL if "External source" in header else VIA_AGENT)
            )
            match = re.search(r'"([^"]+)"\s*\(session\s+([^)]+)\)', header)
            sender = match.group(1) if match else "peer"
            sender_id = match.group(2) if match else ""
            return Relayed(sender_id=sender_id, sender=sender, text=body, via=via, hops=1)
    return None


def _build_server_projector(
    session_key: str,
    transcript: Transcript,
    *,
    sink: SessionSink,
    current_payload: list[dict[str, Any]],
    expected_session_id: str | None = None,
    on_steered: Callable[[str], None] | None = None,
    on_steering_interrupted: Callable[[str], None] | None = None,
) -> TranscriptProjector:
    """Build a :class:`TranscriptProjector` wired to ``sink`` for server-streamed events."""

    def _on_approval(event: ApprovalRequested) -> None:
        sink.on_approval(
            session_key,
            PendingApproval(
                session_key=session_key,
                call_id=event.call_id,
                command=event.command,
                work_dir=event.work_dir,
                remember_supported=event.remember_supported,
                kind="native",
            ),
        )

    def _on_ask(event: QuestionAsked) -> None:
        sink.on_question(
            session_key,
            PendingQuestion(
                session_key=session_key,
                call_id=event.call_id,
                question=event.question,
                options=event.options,
                allow_multiple=event.allow_multiple,
                kind="native",
            ),
        )

    def _on_usage(usage: Usage, event_sid: str) -> None:
        raw_sid = current_payload[0].get("session_id")
        if raw_sid is None or expected_session_id is None or event_sid == expected_session_id:
            sink.on_usage(session_key, usage)

    def _on_steering_started(text: str) -> Any:
        if on_steered is not None:
            on_steered(text)
        return _relay_from_steered(current_payload[0], text)

    return TranscriptProjector(
        transcript,
        on_approval=_on_approval,
        on_ask=_on_ask,
        on_usage=_on_usage,
        on_steering_started=_on_steering_started,
        on_steering_interrupted=on_steering_interrupted,
    )


def project_server_event(
    session_key: str,
    transcript: Transcript,
    event_name: str,
    payload: dict[str, Any],
    *,
    sink: SessionSink,
    expected_session_id: str | None = None,
    on_steered: Callable[[str], None] | None = None,
    on_steering_interrupted: Callable[[str], None] | None = None,
    projector: TranscriptProjector | None = None,
    payload_slot: list[dict[str, Any]] | None = None,
) -> None:
    """Project one SSE-over-stdio event from ``zettcode-server`` onto ``transcript``."""
    if projector is None:
        slot = [payload]
        projector = _build_server_projector(
            session_key,
            transcript,
            sink=sink,
            current_payload=slot,
            expected_session_id=expected_session_id,
            on_steered=on_steered,
            on_steering_interrupted=on_steering_interrupted,
        )
    elif payload_slot is not None:
        payload_slot[0] = payload
    projector.project_server_payload(event_name, payload)
    sink.on_changed(session_key)


class NativeServerDriver(SessionDriver):
    """Drives one native ZettCode session through a workspace's ``StdioServerClient``."""

    def __init__(
        self,
        session_key: str,
        workspace: Path,
        transcript: Transcript,
        pool: WorkspaceWorkerPool,
        sink: SessionSink,
        *,
        session_id: str | None = None,
        permission: str | None = None,
        approvals_mode: str | None = "ask",
        model: str | None = None,
        effort: str | None = None,
        mode: str | None = None,
        bot_id: str | None = None,
    ) -> None:
        self.session_key = session_key
        self.workspace = workspace
        self.transcript = transcript
        self.pool = pool
        self.sink = sink
        self._session_id = session_id
        self._persisted = session_id is not None
        self._bound_worker: StdioServerClient | None = None
        self.permission = permission
        self._resolve_permission_from_worker = permission is None and approvals_mode is None
        raw_mode = approvals_mode if approvals_mode is not None else (permission or "ask")
        self.approvals_mode = approval_mode_for_permission(raw_mode)
        self.model = model
        self.effort = effort
        self.mode = mode
        self.bot_id = bot_id
        self._synced_settings: tuple[int, str, str | None, str | None, str | None] | None = None
        self._worker: StdioServerClient | None = None
        self._running = False
        self._cancelled = False
        self._closing = False
        self._opened = False
        self._last_session_usage = Usage()

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def is_running(self) -> bool:
        return self._running

    async def _sync_session_settings(self, worker: StdioServerClient, session_id: str) -> None:
        """Sync explicit overrides and resolve the target session's effective approval mode."""
        fingerprint = (id(worker), session_id, self.permission, self.model, self.effort)
        if self._synced_settings == fingerprint:
            return
        body: dict[str, Any] = {}
        if self.permission is not None or self.model is not None or self.effort is not None:
            body = await worker.patch_settings(
                session_id=session_id,
                permission=self.permission,
                model=self.model,
                effort=self.effort,
            )
        elif self._resolve_permission_from_worker:
            body = await worker.get_settings(session_id=session_id)
        effective_perm = body.get("permission")
        if isinstance(effective_perm, str) and effective_perm:
            self.approvals_mode = approval_mode_for_permission(effective_perm)
            self.sink.on_permission(self.session_key, effective_perm)
        self._synced_settings = fingerprint

    async def _ensure_worker_and_session(self) -> tuple[StdioServerClient, str]:
        from .worker_pool import StdioServerError

        worker = await self.pool.acquire(self.workspace)
        self._worker = worker
        if self._cancelled or self._closing:
            raise asyncio.CancelledError
        if (
            not self._persisted
            and self._session_id is not None
            and self._bound_worker is not None
            and self._bound_worker is not worker
        ):
            self._session_id = None
            self._bound_worker = None
            self._synced_settings = None
        if self._session_id is None:
            created = await worker.new_session(pin=True, mode=self.mode, bot_id=self.bot_id)
            self._session_id = created
            self._bound_worker = worker
            self._opened = True
            self._last_session_usage = Usage()
            if self._cancelled or self._closing:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(worker.close_session(created), timeout=1.0)
                self._session_id = None
                self._bound_worker = None
                self._opened = False
                self._synced_settings = None
                raise asyncio.CancelledError
            self.sink.on_session_bound(self.session_key, created)
        elif self._persisted:
            # Reuse the worker's current slot/client for an existing session so its runtime
            # (including MCP servers and tool caches) survives between turns instead of being
            # rebuilt as an ephemeral aside slot on every prompt. Pin atomically so another
            # open cannot reuse or tidy the slot before this driver records it.
            opened = await worker.open_session(self._session_id, pin=True)
            self._opened = True
            if self.mode is not None and (
                not isinstance(opened, dict) or opened.get("mode") != self.mode or opened.get("bot_id") != self.bot_id
            ):
                await worker.set_session_mode(self._session_id, self.mode, bot_id=self.bot_id)
            raw_usage = opened.get("usage") if isinstance(opened, dict) else None
            if isinstance(raw_usage, dict):
                snap = _usage_from_dict(raw_usage)
                self._last_session_usage = snap
                self.sink.on_usage(self.session_key, snap)
            if self._cancelled or self._closing:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(worker.close_session(self._session_id), timeout=1.0)
                self._opened = False
                raise asyncio.CancelledError
        try:
            await self._sync_session_settings(worker, self._session_id)
        except StdioServerError as error:
            if not self._persisted and (error.status == 404 or error.code == "not_found"):
                self._session_id = None
                self._bound_worker = None
                self._synced_settings = None
            raise
        if self._cancelled or self._closing:
            raise asyncio.CancelledError
        return worker, self._session_id

    async def send_prompt(
        self,
        text: str,
        parts: Sequence[PromptPart] = (),
        *,
        shown: str | None = None,
        instructions: str | None = None,
        cache: str | None = None,
    ) -> None:
        self._cancelled = False
        attached_images = tuple(part for part in parts if isinstance(part, tuple))[:4]
        self.transcript.begin_turn(shown or text, images=attached_images)
        await self._execute_stream(
            lambda worker, sid: worker.run_prompt(
                sid,
                text,
                images=_encode_images(parts) if carries_image(parts) else [],
                mentions=True,
                instructions=instructions,
                cache=cache,
                approvals_mode=self.approvals_mode,
                questions_mode="ask",
                answer_timeout=None,
            ),
            record_turn_context=True,
        )

    async def run_broker_message(
        self,
        message_id: str,
        sender: str,
        text: str,
        *,
        sender_id: str = "",
        via: str = "agent",
        hops: int = 1,
        group: str = "",
        images: Sequence[tuple[bytes, str]] = (),
    ) -> None:
        """Execute an incoming broker message queued on this session's server slot."""
        from zettcode.messaging.relayed import Relayed
        from zettcode.wire import ImageData

        self._cancelled = False
        wire_images = tuple(ImageData(media_type=mt, data=data) for data, mt in images[:4])
        relayed = Relayed(
            sender_id=sender_id,
            sender=sender,
            text=text,
            via=via,
            hops=hops,
            group=group,
            images=wire_images,
        )
        self.transcript.begin_turn(text, relayed=relayed, images=tuple(images[:4]))
        await self._execute_stream(
            lambda worker, sid: worker.answer_message(sid, message_id),
            record_turn_context=True,
        )

    async def resume_turn(self) -> None:
        """Continue an interrupted turn in this session via ``POST /runs/resume``."""
        self._cancelled = False
        self.transcript.begin_turn("/continue")
        await self._execute_stream(
            lambda worker, sid: worker.resume_run(
                sid,
                approvals_mode=self.approvals_mode,
                questions_mode="ask",
                answer_timeout=None,
            ),
            record_turn_context=True,
        )

    async def _execute_stream(
        self,
        make_stream: Callable[[StdioServerClient, str], Any],
        *,
        record_turn_context: bool,
    ) -> None:
        self.sink.on_status(self.session_key, "working")
        self.sink.on_changed(self.session_key)
        started = asyncio.get_running_loop().time()
        completed = False
        failed = False
        outcome = "stopped"
        turn_usage = Usage()
        has_turn_usage = False
        baseline_usage: Usage = self._last_session_usage
        latest_usage: Usage | None = None
        event_tools = 0
        event_failed = 0
        result_tools: int | None = None
        result_failed = 0
        self._cancelled = False
        self._running = True
        try:
            worker, sid = await self._ensure_worker_and_session()
            baseline_usage = self._last_session_usage
            payload_slot: list[dict[str, Any]] = [{}]
            projector = _build_server_projector(
                self.session_key,
                self.transcript,
                sink=self.sink,
                current_payload=payload_slot,
                expected_session_id=sid,
                on_steered=lambda steered_text: self.sink.on_steered(self.session_key, steered_text),
                on_steering_interrupted=lambda steered_text: self.sink.on_steering_interrupted(
                    self.session_key, steered_text
                ),
            )
            async for event_name, payload in make_stream(worker, sid):
                if event_name == "result":
                    self._persisted = True
                    completed = True
                    raw_usage = payload.get("usage")
                    if isinstance(raw_usage, dict):
                        # The result's usage is this turn's alone, for the turn footer. The sink's usage is the
                        # session's running total, which the `usage_updated` events already carry.
                        turn_usage = _usage_from_dict(raw_usage)
                        has_turn_usage = True
                    tools = payload.get("tools")
                    if isinstance(tools, list):
                        result_tools = len(tools)
                        result_failed = sum(1 for item in tools if isinstance(item, dict) and not item.get("ok", True))
                elif event_name == "cancelled":
                    self._cancelled = True
                    raw_usage = payload.get("usage")
                    if isinstance(raw_usage, dict):
                        turn_usage = _usage_from_dict(raw_usage)
                        has_turn_usage = True
                    self.transcript.complete_thinking()
                elif event_name == "error":
                    failed = True
                    if not self._persisted and payload.get("error") == "not_found":
                        self._session_id = None
                        self._bound_worker = None
                        self._synced_settings = None
                    self.transcript.complete_thinking()
                    self.transcript.error(str(payload.get("message", "Run failed")))
                else:
                    self._persisted = True
                    if event_name == "event":
                        kind = payload.get("type")
                        if kind == "usage_updated" and isinstance(payload.get("usage"), dict):
                            raw_sid = payload.get("session_id")
                            if raw_sid is None or raw_sid == sid:
                                snap = _usage_from_dict(payload["usage"])
                                self._last_session_usage = snap
                                latest_usage = snap
                        elif kind == "tool_started":
                            event_tools += 1
                        elif kind == "tool_finished":
                            if not payload.get("ok", True) and not payload.get("skipped"):
                                event_failed += 1
                            elif (
                                payload.get("name") == "bot_set_title"
                                and payload.get("ok", True)
                                and not payload.get("skipped")
                            ):
                                updated_title = _extract_bot_set_title(payload.get("output"))
                                if updated_title:
                                    self.sink.on_title(self.session_key, updated_title)
                    project_server_event(
                        self.session_key,
                        self.transcript,
                        event_name,
                        payload,
                        sink=self.sink,
                        expected_session_id=sid,
                        projector=projector,
                        payload_slot=payload_slot,
                    )
        except asyncio.CancelledError:
            self._cancelled = True
            if self._worker is not None and self._session_id is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._worker.cancel(self._session_id), timeout=1.5)
            self.transcript.complete_thinking()
            raise
        except Exception as error:  # noqa: BLE001 - report worker error inside session transcript
            failed = True
            logger.exception("native_driver.prompt_failed", extra={"session": self._session_id})
            self.transcript.complete_thinking()
            self.transcript.error(str(error))
        finally:
            self._running = False
            self.sink.on_approval(self.session_key, None)
            self.sink.on_question(self.session_key, None)
            self.transcript.finish_running_rows("Result unavailable (request ended)")
            elapsed = max(0.0, asyncio.get_running_loop().time() - started)
            clock = clock_text()
            tool_calls = event_tools if result_tools is None else result_tools
            failed_tools = event_failed if result_tools is None else result_failed
            if not has_turn_usage and latest_usage is not None:
                turn_usage = latest_usage.since(baseline_usage)
            turn_ctx: TurnContext | None = None
            parts: tuple[str, ...] = ()
            if completed:
                outcome = f"Processed for {elapsed_text(elapsed)} {DEFAULT_SEPARATOR} {clock}"
                if self.transcript.turn_said_nothing():
                    self.transcript.notice("The model sent back an empty reply.")
                self.transcript.summarize_changes(self.workspace)
                if record_turn_context:
                    turn_ctx = TurnContext("Processed", elapsed, clock, turn_usage, tool_calls, failed_tools)
                    parts = self.sink.format_turn(self.session_key, turn_ctx)
            elif self._cancelled and not self._closing:
                outcome = f"Stopped for {elapsed_text(elapsed)} {DEFAULT_SEPARATOR} {clock}"
                self.transcript.summarize_changes(self.workspace)
                if record_turn_context:
                    turn_ctx = TurnContext("Stopped", elapsed, clock, turn_usage, tool_calls, failed_tools)
                    parts = self.sink.format_turn(self.session_key, turn_ctx)
            elif failed:
                outcome = f"Failed for {elapsed_text(elapsed)} {DEFAULT_SEPARATOR} {clock}"
                self.transcript.summarize_changes(self.workspace)
                if record_turn_context:
                    turn_ctx = TurnContext("Failed", elapsed, clock, turn_usage, tool_calls, failed_tools)
                    parts = self.sink.format_turn(self.session_key, turn_ctx)
            if not self.transcript.settle_wait(outcome, parts):
                self.transcript.notice(f" {DEFAULT_SEPARATOR} ".join(parts) or outcome)
            self.sink.on_status(self.session_key, "idle")
            self.sink.on_finished(self.session_key, completed, outcome, turn_ctx)

    async def steer(self, text: str, parts: Sequence[PromptPart] = ()) -> str | None:
        if self._worker is None or self._session_id is None or not self._running:
            return None
        images = _encode_images(parts) if carries_image(parts) else ()
        return await self._worker.steer(self._session_id, text, images=images, mentions=True)

    async def cancel(self) -> bool:
        if not self._running:
            return False
        self._cancelled = True
        if self._worker is None or self._session_id is None:
            return True
        return await self._worker.cancel(self._session_id)

    async def resolve_approval(
        self,
        pending: PendingApproval,
        *,
        approve: bool,
        remember: bool = False,
        decision: ApprovalDecision | None = None,
    ) -> bool:
        if self._worker is None or self._session_id is None:
            return False
        resolved = await self._worker.resolve_approval(self._session_id, pending.call_id, approve, remember)
        if resolved:
            self.sink.on_approval(self.session_key, None)
            self.sink.on_status(self.session_key, "working")
        return resolved

    async def resolve_question(
        self,
        pending: PendingQuestion,
        *,
        answer: str | None = None,
        external_answers: tuple[QuestionAnswer, ...] | None = None,
    ) -> bool:
        if self._worker is None or self._session_id is None:
            return False
        resolved = await self._worker.resolve_question(self._session_id, pending.call_id, answer)
        if resolved:
            self.sink.on_question(self.session_key, None)
            self.sink.on_status(self.session_key, "working")
        return resolved

    def mark_opened(self, worker: StdioServerClient) -> None:
        """Record that ``worker`` has opened and pinned this session so :meth:`close` releases its lock."""
        self._worker = worker
        self._opened = True

    async def close(self) -> None:
        self._closing = True
        self._cancelled = True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 1.5
        if self._running:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.cancel(), timeout=min(1.0, max(0.0, deadline - loop.time())))
        sid = self._session_id
        worker = self._worker or self.pool.get(self.workspace)
        if sid is not None and worker is not None and worker.usable and self._opened:
            close_fn = getattr(worker, "close_session", None)
            if callable(close_fn):
                closed = False
                pause = 0.05
                while True:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    try:
                        closed = await asyncio.wait_for(close_fn(sid), timeout=min(1.0, remaining))
                    except Exception:
                        break
                    if closed:
                        break
                    pause = min(pause, max(0.0, deadline - loop.time()))
                    if pause <= 0:
                        break
                    await asyncio.sleep(pause)
                    pause = min(pause * 1.5, 0.25)
                if not closed:
                    unpin_fn = getattr(worker, "unpin_session", None)
                    if callable(unpin_fn):
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(unpin_fn(sid), timeout=0.5)
                    logger.warning("driver.close_incomplete", extra={"session": sid})


def _format_compaction_text(text: str, tokens_before: int | None, tokens_after: int | None) -> str:
    base = text.strip() or "Context compacted"
    if isinstance(tokens_before, int) and isinstance(tokens_after, int):
        return f"{base} ({tokens_before:,} → {tokens_after:,} tokens)"
    if isinstance(tokens_before, int):
        return f"{base} (from {tokens_before:,} tokens)"
    if isinstance(tokens_after, int):
        return f"{base} ({tokens_after:,} tokens)"
    return base


def _format_subagent_activity(name: str, status: str, detail: str) -> str:
    summary = detail.strip()
    if summary:
        return f"{name} ({status}): {summary}" if status != "progress" else summary
    return f"{name} ({status})"


def draw_external_event(
    transcript: Transcript,
    event: VisibleEvent,
    *,
    harness: str,
    on_plan: Callable[[tuple[tuple[str, str], ...]], None] | None = None,
) -> None:
    """Project one external harness visible event onto ``transcript``."""
    from zettcode.harness import (
        AssistantText,
        Compaction,
        PlanUpdate,
        ReasoningText,
        SubagentActivity,
        ToolCall,
        ToolOutcome,
        ToolUpdate,
    )

    transcript.heard()
    if isinstance(event, AssistantText):
        transcript.complete_thinking()
        transcript.append_answer(event.text)
    elif isinstance(event, ReasoningText):
        transcript.append_thinking(event.text)
    elif isinstance(event, PlanUpdate):
        if on_plan is not None:
            on_plan(event.items)
    elif isinstance(event, ToolCall):
        transcript.complete_thinking()
        transcript.start_external_tool(harness, event.call_id, event.name, event.arguments)
        if on_plan is not None and (plan := extract_external_plan(harness, event.name, event.arguments)) is not None:
            on_plan(plan)
    elif isinstance(event, ToolUpdate):
        transcript.update_external_tool(event.call_id, harness=harness, title=event.title, arguments=event.arguments)
    elif isinstance(event, ToolOutcome):
        status = (
            EntryStatus.FAILED if event.error else EntryStatus.SKIPPED if event.cancelled else EntryStatus.COMPLETED
        )
        transcript.complete_tool(event.call_id, event.text or "", status=status, wait=False)
    elif isinstance(event, Compaction):
        transcript.complete_thinking()
        transcript.restore_compaction(_format_compaction_text(event.text, event.tokens_before, event.tokens_after))
    elif isinstance(event, SubagentActivity):
        label = _format_subagent_activity(event.name, event.status, event.detail)
        if event.call_id:
            transcript.update_external_task_activity(event.call_id, label)
        else:
            synth_id = f"subagent:{event.agent_id}"
            if transcript.find_turn_tool(synth_id) is None:
                transcript.start_external_subagent(synth_id, event.name, event.detail)
            if event.status in ("completed", "failed"):
                transcript.complete_tool(
                    synth_id,
                    event.detail or event.status,
                    status=EntryStatus.FAILED if event.status == "failed" else EntryStatus.COMPLETED,
                    wait=False,
                )
            else:
                transcript.update_external_task_activity(synth_id, label)


@dataclass
class ExternalSessionDriver(SessionDriver):
    """Drives one concurrent external harness session via :class:`ForegroundSession`."""

    session_key: str
    workspace: Path
    harness_id: str
    model: str
    transcript: Transcript
    sink: SessionSink
    session: ForegroundSession | None = None
    workspace_write: bool = False
    collaboration_mode: Literal["default", "plan"] = "default"
    effort: str | None = None
    title: str | None = None
    external_usage: Any = None
    permission: str | None = None
    permission_getter: Callable[[], str | None] | None = None
    _stop: ForegroundStop | None = field(default=None, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)
    _running: bool = field(default=False, init=False, repr=False)
    _pending_approval_future: asyncio.Future[ApprovalDecision] | None = field(default=None, init=False, repr=False)
    _pending_question_future: asyncio.Future[tuple[QuestionAnswer, ...] | None] | None = field(
        default=None, init=False, repr=False
    )

    def _abort_pending_interactions(self) -> None:
        if self._pending_approval_future is not None and not self._pending_approval_future.done():
            self._pending_approval_future.set_result(ApprovalDecision.DENY)
        self._pending_approval_future = None
        if self._pending_question_future is not None and not self._pending_question_future.done():
            self._pending_question_future.set_result(None)
        self._pending_question_future = None

    @property
    def session_id(self) -> str | None:
        return None if self.session is None else self.session.id

    def _effective_permission(self) -> str:
        raw = self.permission
        if not raw and self.permission_getter is not None:
            raw = self.permission_getter()
        return raw.strip().lower() if isinstance(raw, str) else ""

    async def _ensure_session_async(self) -> ForegroundSession:
        if self.session is None:
            from zettcode.sdk.external_session import ForegroundSession

            title_kw: dict[str, Any] = {"title": self.title} if self.title is not None else {}
            if self.effort:
                self.session = await ForegroundSession.create_with_effort(
                    self.workspace,
                    self.harness_id,
                    self.model,
                    self.effort,
                    workspace_write=self.workspace_write,
                    collaboration_mode=self.collaboration_mode,
                    **title_kw,
                )
            else:
                self.session = ForegroundSession.create(
                    self.workspace,
                    self.harness_id,
                    self.model,
                    workspace_write=self.workspace_write,
                    collaboration_mode=self.collaboration_mode,
                    **title_kw,
                )
            self.sink.on_session_bound(self.session_key, self.session.id)
        return self.session

    async def send_prompt(
        self,
        text: str,
        parts: Sequence[PromptPart] = (),
        *,
        shown: str | None = None,
        instructions: str | None = None,
        cache: str | None = None,
    ) -> None:
        del cache
        import base64

        from zettcode.daemon.external_usage import ExternalUsage, generation_seconds, tokens
        from zettcode.harness import Image as HarnessImage
        from zettcode.plugin_api import TurnContext
        from zettcode.sdk.external_session import ForegroundStop
        from zettcode.sdk.harnesses import external_backends

        effective_text = (
            f"{text}\n\n{instructions}" if (instructions and instructions.strip() and instructions != text) else text
        )
        raw_images = tuple(part for part in parts if isinstance(part, tuple))
        prompt_images = tuple(
            HarnessImage(media_type=media_type, data=base64.b64encode(data).decode("ascii"))
            for data, media_type in raw_images
        )
        stop = ForegroundStop()
        self._stop = stop
        self._running = True
        self.transcript.user_message(shown or text, images=raw_images)
        self.transcript.wait_for_model()
        self.sink.on_status(self.session_key, "working")
        self.sink.on_changed(self.session_key)
        started = asyncio.get_running_loop().time()
        completed = False
        streamed = False
        tool_calls = 0
        failed_tools = 0
        interrupted = False
        turn_summary: TurnContext | None = None
        before_usage = (
            self.external_usage if isinstance(self.external_usage, ExternalUsage) else ExternalUsage(complete=True)
        )
        preview: MarkdownEntry | None = None
        thinking_preview: ThinkingEntry | None = None
        session: ForegroundSession | None = None

        def on_preview(delta: str | None) -> None:
            nonlocal preview
            if preview is not None or delta is not None:
                preview = self.transcript.preview_answer(preview, delta)
                self.sink.on_changed(self.session_key)

        def clear_thinking_preview() -> None:
            nonlocal thinking_preview
            if thinking_preview is not None:
                thinking_preview = self.transcript.preview_thinking(thinking_preview, None)
                self.sink.on_changed(self.session_key)

        def on_ephemeral(event: EphemeralEvent) -> None:
            nonlocal thinking_preview
            from zettcode.harness import ReasoningPreview, ToolProgress, UsageUpdated

            if isinstance(event, ReasoningPreview):
                if thinking_preview is not None or event.delta is not None:
                    thinking_preview = self.transcript.preview_thinking(thinking_preview, event.delta)
                    self.sink.on_changed(self.session_key)
            elif isinstance(event, ToolProgress):
                self.transcript.append_tool_progress(event.call_id, event.text)
                self.sink.on_changed(self.session_key)
            elif isinstance(event, UsageUpdated):
                current = self.external_usage if isinstance(self.external_usage, ExternalUsage) else before_usage
                updated = current.with_live(event)
                if updated != self.external_usage:
                    self.external_usage = updated
                    self.sink.on_external_usage(self.session_key, updated)
                    self.sink.on_changed(self.session_key)

        def on_plan(items: tuple[tuple[str, str], ...]) -> None:
            self.sink.on_tasks(self.session_key, items)

        def on_event(event: VisibleEvent) -> None:
            nonlocal streamed, tool_calls, failed_tools
            from zettcode.harness import AssistantText, ToolCall, ToolOutcome

            on_preview(None)
            clear_thinking_preview()
            if isinstance(event, AssistantText) and event.text:
                streamed = True
            elif isinstance(event, ToolCall):
                tool_calls += 1
            elif isinstance(event, ToolOutcome) and event.error:
                failed_tools += 1
            draw_external_event(self.transcript, event, harness=self.harness_id, on_plan=on_plan)
            self.sink.on_changed(self.session_key)

        async def on_approval(request: ApprovalRequest, capability: ApprovalCapability) -> ApprovalDecision:
            perm = self._effective_permission()
            if perm == "full":
                return ApprovalDecision.FULL if capability is ApprovalCapability.FULL else ApprovalDecision.ALLOW_ONCE
            if perm == "deny":
                return ApprovalDecision.DENY
            loop = asyncio.get_running_loop()
            future: asyncio.Future[ApprovalDecision] = loop.create_future()
            self._pending_approval_future = future
            pending = PendingApproval(
                session_key=self.session_key,
                call_id=request.request_id,
                command=request.details,
                work_dir=request.work_dir,
                remember_supported=capability is ApprovalCapability.FULL,
                kind="external",
                harness_id=self.harness_id,
                external_request=request,
                external_capability=capability,
                external_future=future,
            )
            self.sink.on_approval(self.session_key, pending)
            self.sink.on_status(self.session_key, "waiting_approval")
            try:
                return await future
            finally:
                if self._pending_approval_future is future:
                    self._pending_approval_future = None
                self.sink.on_approval(self.session_key, None)
                if not stop.is_set() and not self._closed:
                    self.sink.on_status(self.session_key, "working")

        async def on_question(request: QuestionRequest) -> tuple[QuestionAnswer, ...] | None:
            loop = asyncio.get_running_loop()
            future: asyncio.Future[tuple[QuestionAnswer, ...] | None] = loop.create_future()
            self._pending_question_future = future
            first_q = request.questions[0]
            pending = PendingQuestion(
                session_key=self.session_key,
                call_id=request.request_id,
                question=f"{first_q.title}\n{first_q.text}".strip(),
                options=tuple(opt.label for opt in first_q.options),
                allow_multiple=first_q.multi_select,
                kind="external",
                harness_id=self.harness_id,
                external_request=request,
                external_future=future,
            )
            self.sink.on_question(self.session_key, pending)
            self.sink.on_status(self.session_key, "waiting_question")
            try:
                return await future
            finally:
                if self._pending_question_future is future:
                    self._pending_question_future = None
                self.sink.on_question(self.session_key, None)
                if not stop.is_set() and not self._closed:
                    self.sink.on_status(self.session_key, "working")

        observed = False
        try:
            session = await self._ensure_session_async()

            def sync_auto_title() -> None:
                if session is None:
                    return
                read_title = getattr(session, "saved_title", None)
                saved = read_title() if callable(read_title) else None
                if isinstance(saved, str) and saved and self.title is None:
                    self.title = saved
                    is_auto_fn = getattr(session, "is_title_auto", None)
                    is_provisional = bool(callable(is_auto_fn) and is_auto_fn())
                    self.sink.on_title(self.session_key, saved, provisional=is_provisional)

            backend = external_backends().get(self.harness_id)
            present_preview = (
                on_preview if backend is not None and backend.descriptor.capabilities.foreground_preview else None
            )
            end = await session.prompt(
                Prompt(effective_text, prompt_images),
                on_event=on_event,
                on_preview=present_preview,
                on_ephemeral=on_ephemeral,
                on_ready=sync_auto_title,
                on_commands=lambda cmds: self.sink.on_commands(self.harness_id, cmds, workspace=self.workspace),
                on_approval=on_approval,
                on_question=on_question,
                stop=stop,
                is_current=lambda: not self._closed,
            )
            sync_auto_title()
            self.external_usage = before_usage.observe(end.telemetry)
            observed = True
            reported_model = end.telemetry.model if end.telemetry is not None else None
            reported_effort = end.telemetry.effort if end.telemetry is not None else None
            self.sink.on_external_usage(
                self.session_key, self.external_usage, model=reported_model, effort=reported_effort
            )

            def _extract_ext_usage(telemetry: Any) -> Usage:
                if telemetry is None:
                    return Usage()
                inp = tokens(telemetry.input_tokens)
                out = tokens(telemetry.output_tokens)
                cached = tokens(telemetry.cached_input_tokens)
                if telemetry.thread_totals:
                    baseline = before_usage.thread_baseline()
                    if baseline is not None:
                        inp = max(0, inp - baseline[0]) if inp is not None else None
                        out = max(0, out - baseline[1]) if out is not None else None
                        if before_usage.cache is None and baseline[0] > 0:
                            cached = None
                        elif cached is not None:
                            prev_cached = before_usage.cache.read_tokens if before_usage.cache is not None else 0
                            cached = max(0, cached - prev_cached)
                    else:
                        inp = out = cached = None
                if inp is None and out is None:
                    return Usage()
                input_total = inp or 0
                cache_ok = cached is not None and input_total > 0 and cached <= input_total
                seconds = generation_seconds(telemetry.generation_seconds)
                if seconds is None and not telemetry.thread_totals:
                    seconds = before_usage.cumulative_window(generation_seconds(telemetry.generation_total_seconds))
                calls = tokens(telemetry.requests)
                requests = calls if calls is not None and calls > 0 and not telemetry.thread_totals else 1
                return Usage(
                    input_tokens=input_total,
                    output_tokens=out or 0,
                    cache_read_tokens=cached if cache_ok and cached is not None else 0,
                    seconds=seconds or 0.0,
                    requests=requests,
                    cache_reported=cache_ok,
                )

            if not end.interrupted:
                if end.error:
                    self.transcript.complete_thinking()
                    self.transcript.error(end.error)
                    elapsed_done = max(0.0, asyncio.get_running_loop().time() - started)
                    turn_usage = _extract_ext_usage(end.telemetry)
                    turn_summary = TurnContext(
                        "Failed", elapsed_done, clock_text(), turn_usage, tool_calls, failed_tools
                    )
                else:
                    completed = True
                    self.transcript.complete_thinking()
                    if end.text and not streamed:
                        self.transcript.append_answer(end.text)
                    if self.transcript.turn_said_nothing():
                        self.transcript.notice(f"{self.harness_id} returned no reply.")
                    self.transcript.summarize_changes(self.workspace)
                    elapsed_done = max(0.0, asyncio.get_running_loop().time() - started)
                    turn_usage = _extract_ext_usage(end.telemetry)
                    turn_summary = TurnContext(
                        "Processed", elapsed_done, clock_text(), turn_usage, tool_calls, failed_tools
                    )
            else:
                interrupted = True
                self.transcript.complete_thinking()
                self.transcript.summarize_changes(self.workspace)
                elapsed_done = max(0.0, asyncio.get_running_loop().time() - started)
                turn_usage = _extract_ext_usage(end.telemetry)
                turn_summary = TurnContext("Stopped", elapsed_done, clock_text(), turn_usage, tool_calls, failed_tools)
        except asyncio.CancelledError:
            interrupted = True
            self._abort_pending_interactions()
            elapsed_cancel = max(0.0, asyncio.get_running_loop().time() - started)
            turn_summary = TurnContext("Stopped", elapsed_cancel, clock_text(), Usage(), tool_calls, failed_tools)
            raise
        except Exception as error:  # noqa: BLE001
            logger.exception("external_driver.prompt_failed", extra={"session": session.id if session else None})
            self.transcript.error(str(error))
            elapsed_fail = max(0.0, asyncio.get_running_loop().time() - started)
            turn_summary = TurnContext("Failed", elapsed_fail, clock_text(), Usage(), tool_calls, failed_tools)
        finally:
            if not observed and self.external_usage is not None:
                if isinstance(self.external_usage, ExternalUsage):
                    self.external_usage = before_usage.observe(None)
                    self.sink.on_external_usage(self.session_key, self.external_usage)
            self._running = False
            self._stop = None
            self._abort_pending_interactions()
            on_preview(None)
            clear_thinking_preview()
            self.transcript.finish_running_rows("Result unavailable (request ended)")
            elapsed = max(0.0, asyncio.get_running_loop().time() - started)
            clock = clock_text()
            label = "Processed" if completed else ("Stopped" if interrupted else "Failed")
            outcome = f"{label} for {elapsed_text(elapsed)} {DEFAULT_SEPARATOR} {clock}"
            turn_parts = self.sink.format_turn(self.session_key, turn_summary) if turn_summary is not None else ()
            if not self.transcript.settle_wait(outcome, turn_parts):
                self.transcript.notice(f" {DEFAULT_SEPARATOR} ".join(turn_parts) or outcome)
            self.sink.on_status(self.session_key, "idle")
            self.sink.on_finished(self.session_key, completed, outcome, turn_summary)

    async def steer(self, text: str, parts: Sequence[PromptPart] = ()) -> str | None:
        del text, parts
        return None

    async def cancel(self) -> bool:
        if not self._running or self._stop is None:
            return False
        self._stop.set()
        self._abort_pending_interactions()
        return True

    async def resolve_approval(
        self,
        pending: PendingApproval,
        *,
        approve: bool,
        remember: bool = False,
        decision: ApprovalDecision | None = None,
    ) -> bool:
        fut = pending.external_future
        if fut is None or fut.done():
            return False
        chosen = (
            decision
            if decision is not None
            else (
                ApprovalDecision.FULL
                if approve and remember
                else ApprovalDecision.ALLOW_ONCE
                if approve
                else ApprovalDecision.DENY
            )
        )
        fut.set_result(chosen)
        return True

    async def resolve_question(
        self,
        pending: PendingQuestion,
        *,
        answer: str | None = None,
        external_answers: tuple[QuestionAnswer, ...] | None = None,
    ) -> bool:
        fut = pending.external_future
        if fut is None or fut.done():
            return False
        if external_answers is not None:
            fut.set_result(external_answers)
        elif answer is None:
            fut.set_result(None)
        else:
            fut.set_result((answer,))
        return True

    async def close(self) -> None:
        self._closed = True
        if self._stop is not None:
            self._stop.set()
        self._abort_pending_interactions()
