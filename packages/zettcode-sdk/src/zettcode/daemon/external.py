"""Host an external conversation as a broker daemon; no vendor SDK types cross this boundary."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from threading import Lock
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from zettcode.broker.choices import APPROVAL_OPTIONS, HARNESS_APPROVAL_OPTIONS, Choice, ChoiceAnswer
from zettcode.broker.external import ExternalError, ExternalSession
from zettcode.broker.models import Incoming, Receipt, SendError
from zettcode.broker.protocol import KIND_ZETTCODE, MAX_TEXT, VIA_AGENT, VIA_USER
from zettcode.engine.storage.layout import claim_workspace, find_workspace
from zettcode.harness import (
    ApprovalCapability,
    ApprovalDecision,
    ApprovalRequest,
    AssistantText,
    Conversation,
    EphemeralEvent,
    Harness,
    HarnessUnavailable,
    Image,
    OpenOptions,
    Prompt,
    QuestionAnswer,
    QuestionRequest,
    ReasoningPreview,
    ReasoningText,
    Tool,
    ToolCall,
    ToolOutcome,
    ToolResult,
    TurnEnd,
    VisibleEvent,
)
from zettcode.messaging.history import format_history
from zettcode.messaging.relayed import MERGE_CHARS, MERGE_MESSAGES, REPLY_TOOL, Relayed, merge
from zettcode.modes import MODE_FOLLOWUP, MODE_STEER, MODES
from zettcode.sdk.external_effort import confirm_open_effort, require_effort
from zettcode.sdk.external_history import ExternalHistory, concise_external_title
from zettcode.sdk.external_turn import read_external_turn
from zettcode.sdk.types import DIRECT_EMPTY, DIRECT_FAILED, DIRECT_UNFINISHED, brief_of
from zettcode.wire import HARNESS_CLAUDE_CODE

from . import HARNESS_AGY
from .external_usage import ExternalUsage, effort_id, model_id
from .run import (
    BEAT_SECONDS,
    BROKER_READY_SECONDS,
    EXIT_OK,
    MAX_WAITING,
    RETRY_DELAYS,
    TURN_RETRIES,
    _failed,
    _stop_on_signals,
)
from .state import Registry, State, TitleUpdate

if TYPE_CHECKING:
    from .run import Options

_TRANSIENT_ERROR_RE = re.compile(
    r"\b(?:429|502|503|504|529)\b"
    r"|rate[\s_-]?limit"
    r"|too many requests"
    r"|overloaded"
    r"|temporarily unavailable"
    r"|service unavailable"
    r"|timed?\s*out"
    r"|connection\s+(?:reset|refused|closed|aborted|dropped)"
    r"|network\s+error"
    r"|bad gateway"
    r"|gateway timeout",
    re.IGNORECASE,
)


def _is_transient_turn_error(end: TurnEnd) -> bool:
    """Return whether an open-stream ``TurnEnd`` error is safe to retry before any visible output."""
    if end.error is None or end.conversation_closed or end.interrupted:
        return False
    if end.error_kind in ("rate_limit", "connection"):
        return True
    if end.error_kind in ("authentication", "permission", "quota", "configuration", "unavailable"):
        return False
    return bool(_TRANSIENT_ERROR_RE.search(end.error))


def history_for(registry: Registry, workspace: str, session_id: str) -> ExternalHistory:
    # Keep the conversation separate from the process record, including when a record is killed.
    if str(UUID(session_id)) != session_id:
        raise ValueError("external daemon history needs the daemon's exact UUID")
    folder = find_workspace(registry.root / "external-history", workspace)
    return ExternalHistory((folder / session_id / "events.jsonl").absolute())


class _StopEvent(asyncio.Event):
    def __init__(self, guard: Lock) -> None:
        super().__init__()
        self._guard = guard

    def set(self) -> None:
        with self._guard:
            super().set()


class ExternalDaemon:
    """One broker identity, a bounded priority inbox and one external conversation."""

    def __init__(self, options: Options, session_id: str, harness: Harness) -> None:
        self.options = options
        self.harness = harness
        registry = Registry()
        self.record = registry.record(options.workspace, session_id, create=True)
        self.history = history_for(registry, str(options.workspace), session_id)
        title = options.title or options.name or harness.title
        self.broker = ExternalSession(
            session_id,
            title,
            workspace=str(options.workspace),
            kind=KIND_ZETTCODE,
            harness=harness.id,
            model=options.model,
            direct=True,
            on_message=self.take,
        )
        self.initial = State(
            session_id=session_id,
            workspace=str(options.workspace),
            pid=os.getpid(),
            status="starting",
            token=options.token,
            started_at=time.time(),
            model=options.model,
            title=title,
            name=options.name,
            permission=options.permission,
            collaboration_mode=options.collaboration_mode,
            system_prompt=options.system_prompt,
            parent_session_id=options.parent_session_id,
            harness=harness.id,
            live_title=True,
        )
        self.displaced: State | None = None
        self.confirmed_effort: str | None = None
        self.usage = ExternalUsage()
        self._interaction_guard = Lock()
        # Non-deferred adapters can run where signal handlers must set the event synchronously.
        self.stopping = _StopEvent(self._interaction_guard) if self._deferred_interactions else asyncio.Event()
        self.stream_failed = False
        self.accepting = False
        self.ready = asyncio.Event()
        self.steer = asyncio.Event()
        self.priority: deque[Incoming] = deque()
        self.followups: deque[Incoming] = deque()
        self.active: Incoming | None = None
        self._active_batch: tuple[Incoming, ...] = ()
        self.work_started_at: float | None = None
        self._auto_titled = options.title is not None or options.name is not None
        self._title_result: TitleUpdate | None = None
        self.reply_tool_registered = False
        # The inbox remains busy while publishing status and sending replies. Only the vendor stream can call tools.
        self._tool_turn: Incoming | None = None
        self._tool_batch: tuple[Incoming, ...] = ()
        self._tool_relayed: Relayed | None = None
        self.choice_task: asyncio.Task[ChoiceAnswer | None] | None = None
        self.choice_revoked = asyncio.Event()
        # An answer may have left the broker but still be waiting to commit on the vendor transport.
        self._choice_in_flight = False

    @property
    def _deferred_interactions(self) -> bool:
        from zettcode.sdk.harnesses import translate_external_permission

        vendor_mode, _ = translate_external_permission(
            self.options.permission, harness=self.harness.id, capabilities=self.harness.capabilities
        )
        return vendor_mode == "workspace-write" or self.options.collaboration_mode == "plan"

    def begin_interaction(self) -> None:
        with self._interaction_guard:
            self._choice_in_flight = True

    def commit_interaction(self, send: Callable[[], None] | None) -> bool:
        """Run a nonblocking send, serialized with accepting a steer, withdrawal or stop."""
        with self._interaction_guard:
            self._choice_in_flight = False
            if send is None or self.stopping.is_set() or self.steer.is_set() or self.choice_revoked.is_set():
                return False
            send()
            return True

    def _interaction_turn(self) -> Incoming | None:
        if self.harness.id == HARNESS_AGY:
            return None if self.steer.is_set() else self._tool_turn
        return self.active

    async def approve_tool(self, request: ApprovalRequest) -> ApprovalDecision:
        from zettcode.sdk.harnesses import translate_external_permission

        active = self._interaction_turn()
        vendor_mode, auto_approve = translate_external_permission(
            self.options.permission, harness=self.harness.id, capabilities=self.harness.capabilities
        )
        if auto_approve:
            if (
                active is None
                or request.session_id != self.initial.session_id
                or self.stopping.is_set()
                or self.choice_revoked.is_set()
            ):
                return ApprovalDecision.DENY
            return (
                ApprovalDecision.FULL
                if self.harness.capabilities.foreground_approval is ApprovalCapability.FULL
                else ApprovalDecision.ALLOW_ONCE
            )
        if (
            vendor_mode not in ("auto", "workspace-write")
            or active is None
            or request.session_id != self.initial.session_id
            or self.stopping.is_set()
            or self.choice_revoked.is_set()
            or self.choice_task is not None
        ):
            return ApprovalDecision.DENY
        title, body = request.action, request.details
        if self.harness.id in (HARNESS_AGY, HARNESS_CLAUDE_CODE):
            title = f"{self.harness.title}: {title}"
        # AGY supplies its own literal scope. Keep the directory and details intact for other adapters.
        if self.harness.id != HARNESS_AGY:
            body = f"Working directory: {json.dumps(request.work_dir, ensure_ascii=True)}\n\n{body}"
        options = (
            HARNESS_APPROVAL_OPTIONS
            if self.harness.capabilities.foreground_approval is ApprovalCapability.FULL
            else APPROVAL_OPTIONS
        )
        choice = Choice(
            request.session_id,
            str(uuid4()),
            title,
            body,
            options,
            approval=True,
        )
        if Choice.parse(choice.session_id, choice.line()) != choice:
            return ApprovalDecision.DENY
        selected = await self._request_choice(choice, active)
        if type(selected) is int and selected == 1:
            return ApprovalDecision.ALLOW_ONCE
        if type(selected) is int and selected == 2 and options is HARNESS_APPROVAL_OPTIONS:
            return ApprovalDecision.FULL
        return ApprovalDecision.DENY

    async def ask_question(self, request: QuestionRequest) -> tuple[QuestionAnswer, ...] | None:
        active = self._interaction_turn()
        if (
            active is None
            or request.session_id != self.initial.session_id
            or self.stopping.is_set()
            or self.choice_revoked.is_set()
            or self.choice_task is not None
            or not request.questions
        ):
            return None
        choices: list[Choice] = []
        for number, question in enumerate(request.questions, 1):
            labels = tuple(option.label for option in question.options)
            body = question.text
            if any(option.description for option in question.options):
                body += "\n\n" + "\n".join(
                    f"{i}. {option.label}" + (f" — {option.description}" if option.description else "")
                    for i, option in enumerate(question.options, 1)
                )
            title = question.title
            if len(request.questions) > 1:
                title = f"{number}/{len(request.questions)} · {title}"
            choice = Choice(
                request.session_id,
                str(uuid4()),
                title,
                body,
                labels,
                allow_text=question.allow_text,
                multiple=question.multi_select,
            )
            if Choice.parse(choice.session_id, choice.line()) != choice:
                return None
            choices.append(choice)

        answers: list[QuestionAnswer] = []
        for question, choice in zip(request.questions, choices, strict=True):
            selected = await self._request_choice(choice, active)
            if selected is None:
                return None
            if type(selected) is int and not question.multi_select and 0 <= selected < len(question.options):
                answers.append((selected,))
            elif (question.allow_text and isinstance(selected, str)) or (
                question.multi_select and isinstance(selected, tuple)
            ):
                answers.append(selected)
            else:
                return None
        return tuple(answers)

    async def _request_choice(self, choice: Choice, active: Incoming) -> ChoiceAnswer | None:
        if self._deferred_interactions:
            with self._interaction_guard:
                if not self._choice_in_flight or self.stopping.is_set() or self.steer.is_set():
                    return None
        task = self.choice_task = asyncio.create_task(self.broker.request_choice(choice))
        try:
            # Inbound delivery cancels the child only; vendor cancellation still propagates.
            await asyncio.wait((task,))
        finally:
            if not task.done():
                task.cancel()
            try:
                await asyncio.shield(asyncio.gather(task, return_exceptions=True))
            finally:
                if self.choice_task is task and task.done():
                    self.choice_task = None
        if (
            task.cancelled()
            or self._interaction_turn() is not active
            or self.choice_revoked.is_set()
            or self.stopping.is_set()
        ):
            return None
        return task.result()

    def _withdraw_choice(self) -> asyncio.Task[ChoiceAnswer | None] | None:
        task = self.choice_task
        if task is not None and not self.choice_revoked.is_set():
            self.choice_revoked.set()
            task.cancel()
        return task

    def take(self, message: Incoming) -> Receipt:
        if self.stopping.is_set() or self.stream_failed:
            return Receipt(False, "this daemon is stopping")
        if not self.accepting:
            return Receipt(False, "this daemon is still starting", busy=True)
        capabilities = self.harness.capabilities
        if message.images and (capabilities.text_only or capabilities.daemon_read_only):
            return Receipt(False, f"{self.harness.title} accepts text messages only")
        if len(self.priority) + len(self.followups) >= MAX_WAITING:
            return Receipt(False, "this daemon's inbox is full", busy=True)
        busy = self.active is not None or self.ready.is_set()
        # Like the native daemon, publish work under the same lock that a stop uses, before acknowledging it.
        try:
            with self.record.editing(wait=0) as current:
                if (
                    current is None
                    or current.token != self.options.token
                    or current.pid != os.getpid()
                    or current.status == "stopping"
                ):
                    return Receipt(False, "this daemon is stopping or no longer owns its record")
                if not busy:
                    self.record.save(replace(current, status="working", work_started_at=time.time()))
                with self._interaction_guard:
                    pending = self._choice_in_flight if self._deferred_interactions else self.choice_task is not None
                    can_steer = capabilities.interrupt_timeout is not None
                    if self.active is not None and (pending or (message.mode == MODE_STEER and can_steer)):
                        # A followup stops a turn with an uncommitted reply, not one with only broker cleanup left.
                        self._withdraw_choice()
                        self.steer.set()
                    (self.priority if message.mode == MODE_STEER and busy else self.followups).append(message)
                    self.ready.set()
        except OSError:
            return Receipt(False, "this daemon is updating its state; try again", busy=True)
        return Receipt(True, disposition="queued" if busy else "started")

    def tools(self, *, messaging_only: bool = False) -> tuple[Tool, ...]:
        def active_turn() -> Incoming | None:
            if self.stopping.is_set() or self.choice_revoked.is_set() or self.steer.is_set():
                return None
            return self._tool_turn

        async def list_sessions(_args: Mapping[str, object]) -> ToolResult:
            if active_turn() is None:
                return ToolResult("No active turn.", True)
            return ToolResult(json.dumps([peer.to_wire(include_branch_cache=False) for peer in self.broker.roster]))

        async def list_groups(_args: Mapping[str, object]) -> ToolResult:
            if active_turn() is None:
                return ToolResult("No active turn.", True)
            return ToolResult(json.dumps([group.name for group in self.broker.groups]))

        async def send_message(args: Mapping[str, object]) -> ToolResult:
            active = active_turn()
            if active is None:
                return ToolResult("No active turn.", True)
            target, group = args.get("to", ""), args.get("group", "")
            text, mode = args.get("message", ""), args.get("mode", MODE_STEER)
            if (
                not isinstance(target, str)
                or not isinstance(group, str)
                or not isinstance(text, str)
                or not isinstance(mode, str)
                or bool(target.strip()) == bool(group.strip())
                or not text.strip()
                or mode not in MODES
            ):
                return ToolResult("Provide exactly one of to/group, a nonblank message, and steer or followup.", True)
            try:
                if group.strip():
                    target_group = group.strip().removeprefix("#")
                    hops = (
                        self._tool_relayed.hops_for(group=target_group)
                        if self._tool_relayed is not None
                        else active.hops
                    )
                    sent = await self.broker.send_group(target_group, text, mode=mode, hops=hops)
                    return ToolResult(
                        json.dumps(
                            {
                                "delivered": [(peer.handle, disposition) for peer, disposition in sent.delivered],
                                "failed": sent.failed,
                            }
                        )
                    )
                target = target.strip()
                hops = self._tool_relayed.hops_for(to=target) if self._tool_relayed is not None else active.hops
                batch = self._tool_batch or (active,)
                # Reply guidance's targets are the sender's exact ID: a departed sender must never resolve as another
                # peer's alias, whether the turn came privately or from a group.
                if any(not item.direct and target == item.sender.session_id for item in batch):
                    delivery = await self.broker.send(target, text, mode=mode, hops=hops, exact=True)
                else:
                    delivery = await self.broker.send(target, text, mode=mode, hops=hops)
                return ToolResult(f"{delivery.to.handle}: {delivery.disposition}")
            except (ExternalError, SendError) as error:
                return ToolResult(str(error), True)

        async def message_history(args: Mapping[str, object]) -> ToolResult:
            if active_turn() is None:
                return ToolResult("No active turn.", True)
            session, group, limit = args.get("session", ""), args.get("group", ""), args.get("limit", 20)
            if not isinstance(session, str) or not isinstance(group, str) or type(limit) is not int:
                return ToolResult("Provide session/group names as strings and limit as an integer.", True)
            if session and group:
                return ToolResult("Give 'session' or 'group', not both.", True)
            try:
                messages, _ = await self.broker.history(with_=session, group=group, limit=max(1, min(limit, 100)))
            except (ExternalError, SendError) as error:
                return ToolResult(str(error), True)
            return ToolResult(format_history(messages, self.initial.session_id))

        actions = ("create", "add", "remove", "leave", "delete")

        async def manage_group(args: Mapping[str, object]) -> ToolResult:
            if active_turn() is None:
                return ToolResult("No active turn.", True)
            action, group, members = args.get("action"), args.get("group"), args.get("members", "")
            if not isinstance(action, str) or action not in actions or not isinstance(group, str) or not group.strip():
                return ToolResult("Provide a valid action and a group name.", True)
            if not isinstance(members, str):
                return ToolResult("Provide members as comma-separated session names or ids.", True)
            names = [part.strip() for part in members.split(",") if part.strip()]
            try:
                found = await self.broker.manage_group(action, group, names)
            except (ExternalError, SendError) as error:
                return ToolResult(str(error), True)
            if found is None:
                return ToolResult(f"Group #{group.lstrip('#').lower()} no longer exists.")
            roster = {peer.session_id: peer.handle for peer in self.broker.roster}
            who = ", ".join(roster.get(member, f"{member[:8]} (offline)") for member in found.members)
            return ToolResult(f"Group #{found.name} has {len(found.members)} members: {who}.")

        messaging = (
            Tool("list_sessions", "List the sessions reachable through the local ZettCode broker.", {}, list_sessions),
            Tool("list_groups", "List the broker group chats you belong to.", {}, list_groups),
            Tool(
                REPLY_TOOL,
                "Deliver a broker message to exactly one session or one group. When a private task calls for a "
                "reply, send it once to the original sender's exact session ID with mode=followup. Do not send "
                "courtesy replies or reply when asked not to. A direct chat gets its final answer automatically; "
                "do not send another copy. Steer (default) changes a busy recipient's task; followup waits.",
                {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string", "description": "Exact original session ID when replying privately."},
                        "group": {"type": "string", "description": "Group name for an intentional group send only."},
                        "message": {"type": "string"},
                        "mode": {"type": "string", "enum": list(MODES), "default": MODE_STEER},
                    },
                    "required": ["message"],
                    "additionalProperties": False,
                },
                send_message,
            ),
        )
        if messaging_only:
            return messaging
        return (
            *messaging,
            Tool(
                "message_history",
                "Read your broker messages with one session or in a group. Omit both for your recent messages.",
                {
                    "type": "object",
                    "properties": {
                        "session": {"type": "string"},
                        "group": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    },
                    "additionalProperties": False,
                },
                message_history,
            ),
            Tool(
                "manage_group",
                "Create a group, add/remove members, leave, or delete. Members are comma-separated session names or IDs.",
                {
                    "type": "object",
                    "properties": {
                        "action": {"enum": list(actions)},
                        "group": {"type": "string"},
                        "members": {"type": "string"},
                    },
                    "required": ["action", "group"],
                    "additionalProperties": False,
                },
                manage_group,
            ),
        )

    def mark(self, status: str, *, starting: bool = False) -> None:
        def update(current: State | None) -> State:
            if starting:
                expected = self.options.expected_stopped_token
                if expected is not None and (current is None or current.token != expected or current.remove):
                    raise RuntimeError("the stopped daemon record was removed or replaced; refusing to restart it")
                revision = self.options.expected_permission_revision
                if revision is not None and (current is None or current.permission_revision != revision):
                    raise RuntimeError("another permission update replaced this one; refusing to restart")
                if self.record.is_live(current):
                    raise RuntimeError(f"the {self.harness.title} daemon is already running or starting")
                if current is not None and current.remove:
                    raise RuntimeError("a kill is removing this daemon record; finish the kill before resuming")
                if current is not None and current.harness != self.harness.id:
                    raise RuntimeError("the daemon record belongs to another harness")
                if (
                    self.harness.id == HARNESS_AGY
                    and self.options.session is not None
                    and (current is None or self.options.system_prompt != current.system_prompt)
                ):
                    raise RuntimeError("Antigravity CLI cannot resume without its saved --system setting")
                self.displaced = current
                if current is not None:
                    current.save(self.record.startup_backup(self.options.token))
                state = self.initial
                if current is not None and self.options.title is None and current.title is not None:
                    # Inherit the title at the claim, not the controller's earlier snapshot.
                    state = replace(state, title=current.title)
            else:
                if current is None or current.token != self.options.token or current.pid != os.getpid():
                    raise RuntimeError(f"the {self.harness.title} daemon record was replaced")
                if current.status == "stopping":
                    return current
                state = current
            self.record.beat()
            return replace(
                state,
                status=status,
                broker=self.broker.connected,
                model=self.broker.model,
                effort=self.confirmed_effort,
                input_tokens=self.usage.sent,
                output_tokens=self.usage.made,
                output_rate=self.usage.output_rate,
                requests=self.usage.requests,
                context_tokens=self.usage.context,
                context_window=self.usage.window,
                session_cache=self.usage.cache,
                work_started_at=(self.work_started_at or state.work_started_at or time.time())
                if status == "working"
                else None,
            )

        self.record.change(update, wait=0)
        if self.record.state is not None and self.record.state.title:
            self.broker.title = self.record.state.title

    async def heartbeat(self) -> None:
        while not self.stopping.is_set():
            await asyncio.sleep(BEAT_SECONDS)
            if not self.stopping.is_set():
                if self.accepting:
                    if self.active is None:
                        await self._apply_title()
                    await self.report("working" if self.active is not None or self.ready.is_set() else "idle")
                else:
                    self.refresh("starting")

    async def _apply_title(self) -> None:
        """Apply an online ``title_update`` request when idle/between turns, persisting to ``ExternalHistory``."""
        if self.stopping.is_set() or self.active is not None:
            return
        state = State.load(self.record.folder)
        if state is None or state.title_update is None or state.title_update.done:
            return
        renamed: str | None = None
        try:
            with self.record.editing(wait=0) as current:
                if (
                    current is None
                    or current.token != self.options.token
                    or current.pid != os.getpid()
                    or current.session_id != self.initial.session_id
                    or current.status not in ("idle", "working")
                ):
                    return
                request = current.title_update
                if request is None or request.done:
                    return
                result = self._title_result
                if result is None or result.id != request.id:
                    if time.monotonic() >= request.deadline:
                        return
                    cleaned = request.title.strip()
                    if not cleaned:
                        result = replace(request, done=True, error="a title needs at least one character")
                    else:
                        try:
                            self.history.set_title(cleaned)
                        except (OSError, ValueError) as error:
                            result = replace(request, done=True, error=str(error))
                        else:
                            renamed = cleaned
                            self._auto_titled = True
                            result = replace(request, done=True, title=cleaned)
                    self._title_result = result
                saved_title = result.title if result.error is None else current.title
                self.record.save(replace(current, title=saved_title, title_update=result))
                self._title_result = None
        except OSError as error:
            self.record.log(f"the title update could not be acknowledged: {error}")
        if renamed is not None:
            self.broker.title = renamed
            try:
                await self.broker.set_status(
                    "working" if self.active is not None or self.ready.is_set() else "idle",
                    context_tokens=self.usage.context,
                    context_window=self.usage.window,
                    session_cache=self.usage.cache,
                    work_started_at=self.record.state.work_started_at if self.record.state is not None else None,
                )
            except Exception as error:  # noqa: BLE001 - advertising title must not fail the heartbeat
                self.record.log(f"the title could not be advertised to the broker: {error}")

    def refresh(self, status: str) -> None:
        try:
            self.mark(status)
        except OSError as error:
            self.record.log(f"could not refresh daemon state: {error}")

    async def report(self, status: str) -> None:
        self.refresh(status)
        if self.record.state is not None and self.record.state.status == "stopping":
            self.stopping.set()
            return
        await self.broker.set_status(
            status,
            context_tokens=self.usage.context,
            context_window=self.usage.window,
            session_cache=self.usage.cache,
            work_started_at=self.record.state.work_started_at if self.record.state is not None else None,
        )

    async def tell(self, message: Incoming, text: str) -> None:
        try:
            if not message.sender.session_id.startswith("external:"):
                await self.broker.reply(message, text[:MAX_TEXT])
        except (ExternalError, SendError) as error:
            self.record.log(f"could not reply to {message.sender.handle}: {error}")

    def _write_result(self, status: str, text: str, message: Incoming) -> None:
        """Write a direct turn's outcome to the optional result file, matching native daemon semantics."""
        from .run import write_execution_result

        path = self.options.result_file
        if path is None:
            return
        parent = self.options.parent_session_id
        if parent is None:
            self.record.log(f"no execution result was written to {path}: the worker has no parent session")
            return
        if message.sender.session_id != parent:
            return
        if status == "completed" and not text.strip():
            text = DIRECT_EMPTY
        try:
            written = write_execution_result(
                path,
                status=status,
                text=text,
                daemon_session_id=self.initial.session_id,
                sender_id=message.sender.session_id,
            )
        except Exception as error:  # noqa: BLE001 - a result file must never fail a turn
            self.record.log(f"the execution result could not be written to {path}: {type(error).__name__}: {error}")
            return
        if not written:
            self.record.log(f"the execution result was not written to {path}: it already exists or failed")

    def _pop_next_batch(self) -> tuple[Incoming, ...]:
        """Dequeue the next turn: priority steers, direct prompts, and image messages run alone; plain follow-ups batch."""
        if self.priority:
            return (self.priority.popleft(),)
        first = self.followups[0]
        if first.direct or first.mode == MODE_STEER or first.images:
            return (self.followups.popleft(),)
        count, chars = 0, 0
        for item in self.followups:
            if item.direct or item.mode == MODE_STEER or item.images:
                break
            chars += len(item.text)
            if count and (count >= MERGE_MESSAGES or chars > MERGE_CHARS):
                break
            count += 1
        return tuple(self.followups.popleft() for _ in range(max(1, count)))

    async def _wait_retry(self, delay: float) -> bool:
        """Sleep for ``delay`` seconds unless stopping or steered; return whether it is safe to retry."""
        if delay <= 0:
            return not self.stopping.is_set() and not self.steer.is_set()
        stop_task = asyncio.create_task(self.stopping.wait())
        steer_task = asyncio.create_task(self.steer.wait())
        tasks = (stop_task, steer_task)
        try:
            done, _ = await asyncio.wait(tasks, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
            return not done and not self.stopping.is_set() and not self.steer.is_set()
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def work(self, conversation: Conversation) -> None:
        title = self.harness.title
        while not self.stopping.is_set():
            await self.ready.wait()
            await self._apply_title()
            batch = self._pop_next_batch()
            message = batch[0]
            self.active = message
            self._active_batch = batch
            with self._interaction_guard:
                self.steer.clear()
                self.choice_revoked.clear()
                self._choice_in_flight = False
            if not self.priority and not self.followups:
                self.ready.clear()
            self.work_started_at = time.time()
            self._auto_title(message.text)
            await self.report("working")
            if self.stopping.is_set():
                self.active = None
                self._active_batch = ()
                return
            if len(batch) == 1:
                self.record.log(f"turn from {message.sender.handle} ({message.via})")
            else:
                senders = ", ".join(dict.fromkeys(item.sender.handle for item in batch))
                self.record.log(f"batched turn ({len(batch)} messages) from {senders}")
            try:
                result, interrupted = await self.turn(conversation, batch if len(batch) > 1 else message)
                if result.conversation_closed:
                    self.stream_failed = True
                if interrupted:
                    self.record.log("turn interrupted")
                    if message.direct:
                        self._write_result("failed", DIRECT_UNFINISHED, message)
                        await self.tell(message, DIRECT_UNFINISHED)
                elif result.error is not None:
                    self.record.log(f"{title} turn failed: {result.error}")
                    failed_text = f"{DIRECT_FAILED}{result.error}"[:500]
                    if message.direct:
                        self._write_result("failed", failed_text, message)
                    for item in batch:
                        await self.tell(item, failed_text)
                elif message.direct:
                    answer = result.text if (result.text and result.text.strip()) else DIRECT_EMPTY
                    self._write_result("completed", answer, message)
                    await self.tell(message, answer)
                if result.conversation_closed:
                    self.refresh("working")
                    await self.fail_pending(result.error or f"{title} closed the conversation")
                    return
            except Exception as error:  # noqa: BLE001 - unsafe to continue after a stream or history failure
                self.stream_failed = True
                self.usage = self.usage.observe(None)
                self.refresh("working")
                self.record.log(f"{title} stream failed: {type(error).__name__}: {error}")
                reason = str(error) if isinstance(error, HarnessUnavailable) else f"{title} connection lost"
                advice = (
                    "; resume the daemon to retry."
                    if not isinstance(error, HarnessUnavailable) or error.kind == "connection"
                    else "; resolve the problem before resuming the daemon."
                )
                failed_text = f"{DIRECT_FAILED}{reason.rstrip('.')}{advice}"[:500]
                if message.direct:
                    self._write_result("failed", failed_text, message)
                for item in batch:
                    await self.tell(item, failed_text)
                await self.fail_pending(reason)
                return
            finally:
                self.active = None
                self._active_batch = ()
            await self._apply_title()
            if not self.ready.is_set():
                self.work_started_at = None
                await self.report("idle")

    def _auto_title(self, text: str) -> None:
        """Set a concise initial title from the first non-empty prompt when no explicit title or name was given."""
        if self._auto_titled:
            return
        current = self.record.state
        placeholder = (None, self.harness.title)
        if current is None:
            return
        if current.title not in placeholder:
            self._auto_titled = True
            return
        cleaned = concise_external_title(text)
        if not cleaned:
            return

        def apply_title(state: State | None) -> State:
            if state is None:
                raise RuntimeError("daemon record missing")
            if state.token == self.options.token and state.pid == os.getpid() and state.title in placeholder:
                return replace(state, title=cleaned)
            return state

        try:
            self.record.change(apply_title, wait=0)
            self._auto_titled = True
            if self.record.state is not None and self.record.state.title == cleaned:
                self.broker.title = cleaned
                self.history.set_title(cleaned)
        except (OSError, RuntimeError, ValueError):
            pass

    async def fail_pending(self, reason: str) -> None:
        for pending in (*self.priority, *self.followups):
            await self.tell(pending, f"{DIRECT_FAILED}Message not run: {reason}"[:500])

    def _reply_guidance(self, message: Incoming) -> str:
        local = "Your final answer is recorded locally; the sender does not receive it."
        if not self.reply_tool_registered or not self.broker.connected:
            return f"{local} No broker messaging tool is available for this turn."
        if message.group:
            # A group is where chatter compounds: every member reads every send, and an acknowledgment invites another.
            # The rules are the same whoever wrote it, a ZettCode session or an external harness in the group.
            target = json.dumps(message.sender.session_id)
            everyone = f'{REPLY_TOOL}(group="{message.group}", message=..., mode="{MODE_FOLLOWUP}")'
            sender = f'{REPLY_TOOL}(to={target}, message=..., mode="{MODE_FOLLOWUP}")'
            # Only the current message can redirect this reply; a rule for the model, not a string match on the text.
            where = (
                "this sender may direct this one reply to the group: use the group when the message explicitly "
                "directs this reply to this group, not a past action, a quote, a negation, or a bare or passing "
                f"mention ({everyone}); if it rules out the group while still expecting a reply, send that one reply "
                f"privately to that exact sender only ({sender}); otherwise use the audience fallback: the group only "
                f"when every member needs it, otherwise privately to that exact sender ({sender}); never send both "
                "routes"
            )
            return (
                f"{local} In this group, reply only if the message explicitly asks you for a substantive answer or "
                "result, or the sender must act on a blocker or clarification before the work can continue. Never "
                "reply just to acknowledge, thank, confirm or close, and never answer a result or status report that "
                "asks nothing new. Respect any instruction not to reply or to keep the answer here. If a reply is "
                f"needed, make exactly one actual broker tool call before ending the turn: {where}. Do not "
                "just describe the call in your final text. If the tool fails or is unavailable, leave the result "
                "locally; do not retry or use another route, and do not claim delivery unless the tool confirms it."
            )
        if message.sender.kind != KIND_ZETTCODE or message.via not in (VIA_AGENT, VIA_USER):
            return local
        target = json.dumps(message.sender.session_id)
        call = f'{REPLY_TOOL}(to={target}, message=..., mode="{MODE_FOLLOWUP}")'
        # Agent provenance identifies a route, not a request for a reply. Only the message supplies that intent.
        need = (
            "Reply only if the sender requests a substantive answer or result, or must act on a blocker or "
            "clarification to continue the delegated work. Delegation alone is not a request for a reply."
            if message.via == VIA_AGENT
            else "Reply only if the sender explicitly asks for a substantive answer."
        )
        return (
            f"{local} {need} Respect any instruction not to reply or to keep the answer here. Do not reply just to "
            "acknowledge, thank, confirm or close, or to a result or status report with no new request. "
            f"If a reply is needed, use the actual broker tool before ending the turn: call {call} once. Do not just "
            "describe the call in your final text. If the tool fails or is unavailable, leave the result locally; "
            "do not retry or use another route, and do not claim delivery unless the tool confirms it."
        )

    async def turn(self, conversation: Conversation, message: Incoming | Sequence[Incoming]) -> tuple[TurnEnd, bool]:
        # A live view of the turn for whoever watches this session: ``begin`` when it starts, and exactly one
        # ``end`` in the finally, after the journal's own end event on success and after its last write on a
        # failure, so a watcher that refreshes on ``end`` reads what was stored and a torn turn never stays open.
        # ``stream`` itself is a no-op when nobody watches, the connection is gone or the session is closed.
        items = (message,) if isinstance(message, Incoming) else tuple(message)
        primary = items[0]
        self.broker.stream("begin")
        try:
            merged_relayed: Relayed | None = None
            if len(items) == 1:
                visible = Prompt(primary.text, tuple(Image(**image.to_wire()) for image in primary.images))
                prompt = visible
                if not primary.direct:
                    relayed = Relayed(
                        primary.sender.session_id,
                        primary.sender.handle,
                        primary.text,
                        primary.via,
                        primary.hops,
                        group=primary.group,
                        images=primary.images,
                    )
                    prompt = Prompt(relayed.framed(reply_guidance=self._reply_guidance(primary)), visible.images)
                number = self.history.begin(
                    visible,
                    sender=primary.sender.handle,
                    via=primary.via,
                    group=primary.group,
                    sender_id=primary.sender.session_id,
                )
            else:
                relayed_items = tuple(
                    Relayed(
                        item.sender.session_id,
                        item.sender.handle,
                        item.text,
                        item.via,
                        item.hops,
                        group=item.group,
                        images=item.images,
                    )
                    for item in items
                )
                merged_relayed = merge(relayed_items)
                batch_images = tuple(Image(**image.to_wire()) for item in items for image in item.images)
                visible = Prompt(merged_relayed.text, batch_images)
                framed = merged_relayed.framed()
                if not self.reply_tool_registered or not self.broker.connected:
                    framed += "\n\n[No broker messaging tool is available for this turn.]"
                prompt = Prompt(framed, batch_images)
                batch_records: list[dict[str, object]] = [
                    {
                        "sender": item.sender.handle,
                        "sender_id": item.sender.session_id,
                        "via": item.via,
                        "group": item.group or None,
                        "text": item.text,
                    }
                    for item in items
                ]
                number = self.history.begin(
                    visible,
                    sender=merged_relayed.sender,
                    via=merged_relayed.via,
                    group=merged_relayed.group or None,
                    sender_id=merged_relayed.sender_id,
                    batch=batch_records,
                )
            handle = conversation.resume_handle
            for attempt in range(TURN_RETRIES + 1):
                end, interrupted, emitted_visible = await self._read_turn(
                    conversation, prompt, number, primary, batch=items, relayed=merged_relayed
                )
                if handle is not None and conversation.resume_handle != handle:
                    raise HarnessUnavailable("connection", f"{self.harness.title} changed the open conversation")
                handle = conversation.resume_handle or handle
                if (
                    emitted_visible
                    or interrupted
                    or self.stopping.is_set()
                    or self.steer.is_set()
                    or not _is_transient_turn_error(end)
                    or attempt >= TURN_RETRIES
                ):
                    break
                delay = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
                self.record.log(
                    f"{self.harness.title} transient turn error (attempt {attempt + 1} of {TURN_RETRIES + 1}): "
                    f"{end.error}; retrying in {delay:.1f}s"
                )
                if not await self._wait_retry(delay):
                    interrupted = True
                    end = replace(end, interrupted=True)
                    break
            self.history.set_resume_handle(conversation.resume_handle)
            detail: dict[str, object] = {"error_kind": end.error_kind} if end.error_kind is not None else {}
            if end.stop_reason is not None:
                detail["stop_reason"] = end.stop_reason
            report = end.telemetry
            model = model_id(report.model) if report is not None else None
            if report is not None and model is None:
                # A turn without a known model cannot put a reading under the previous or requested model.
                report = replace(report, context_tokens=None, context_window=None)
            usage = self.usage.observe(report)
            if report is not None and report.quota_windows:
                from zettcode.sdk.external_quotas import record_turn_quota_windows

                record_turn_quota_windows(self.harness.id, report.quota_windows, store=self.record.folder.parents[1])
            if (
                usage.context is not None
                or usage.window is not None
                or usage.cache is not None
                or usage.sent is not None
                or usage.made is not None
                or usage.seconds is not None
                or usage.requests is not None
                or usage.generation_total is not None
                or usage.cost_usd is not None
                or usage.cost_total is not None
                or usage.cache_creation_tokens is not None
                or usage.reasoning_tokens is not None
                or (report is not None and report.thread_totals)
            ):
                # An invalid thread replacement must not resurrect the old tally on resume.
                detail["usage"] = usage.to_wire()
            if model is not None:
                # The record and the listing show what the vendor reported. This is display metadata, written before
                # the end event so a torn turn never looks committed, and it never opens the next conversation: an
                # unidentified turn keeps the saved observation, and an equal one is not a second write.
                self.history.set_effective_model(model)
            self.history.append(number, "end", text=end.text, error=end.error, interrupted=interrupted, **detail)
            self.usage = usage
            if report is not None and model is not None:
                self.broker.model = model
                self.confirmed_effort = effort_id(report.effort)
            return end, interrupted
        finally:
            # Always called: it closes a turn a watcher first saw mid-way (without a ``begin``), and drops a pending
            # text batch when the last watcher left mid-turn; it is a no-op when nobody watches or the connection
            # is gone.
            self.broker.stream("end")

    async def _read_turn(
        self,
        conversation: Conversation,
        prompt: Prompt,
        number: int,
        message: Incoming,
        *,
        batch: tuple[Incoming, ...] = (),
        relayed: Relayed | None = None,
    ) -> tuple[TurnEnd, bool, bool]:
        def close_tools() -> None:
            self._tool_turn = None
            self._tool_batch = ()
            self._tool_relayed = None

        block_started = False
        streaming_current = False
        streamed_uncommitted = ""
        uncommitted_blocks = 0
        emitted_visible = False

        def preview(delta: str | None) -> None:
            nonlocal block_started, streaming_current, streamed_uncommitted, uncommitted_blocks, emitted_visible
            # The broker stream is append-only: stream provisional deltas only for a block whose
            # start was observed while watched and when no earlier uncommitted provisional block
            # (watched or unwatched) is still awaiting its committed AssistantText. This guarantees
            # strict committed ordering, prevents duplicate/out-of-order text when watchers join
            # mid-block or between blocks, and isolates discarded previews across tool boundaries.
            if delta is None:
                block_started = False
                streaming_current = False
                if not self.broker.watched:
                    streamed_uncommitted = ""
                return
            if not delta:
                return
            if not block_started:
                block_started = True
                streaming_current = self.broker.watched and uncommitted_blocks == 0
                uncommitted_blocks += 1
            if not self.broker.watched:
                streaming_current = False
                streamed_uncommitted = ""
                return
            if not streaming_current:
                return
            emitted_visible = True
            streamed_uncommitted += delta
            self.broker.stream("text", text=delta)

        def forward(event: VisibleEvent) -> None:
            nonlocal block_started, streaming_current, streamed_uncommitted, uncommitted_blocks, emitted_visible
            emitted_visible = True
            # The broker stream is a view only; the journal above is what the turn actually left behind.
            if isinstance(event, AssistantText):
                if uncommitted_blocks > 0:
                    uncommitted_blocks -= 1
                shown = streamed_uncommitted
                streamed_uncommitted = ""
                block_started = False
                streaming_current = False
                if not self.broker.watched:
                    return
                if not shown:
                    self.broker.stream("text", text=event.text)
                elif event.text.startswith(shown):
                    tail = event.text[len(shown) :]
                    if tail:
                        self.broker.stream("text", text=tail)
                elif shown.startswith(event.text):
                    pass
                else:
                    self.broker.stream("text", text=event.text)
            elif isinstance(event, ReasoningText):
                if self.broker.watched:
                    self.broker.stream("thinking")
            elif isinstance(event, ToolCall):
                uncommitted_blocks = 0
                streamed_uncommitted = ""
                block_started = False
                streaming_current = False
                if self.broker.watched:
                    self.broker.stream("tool", id=event.call_id, name=event.name, brief=brief_of(event.arguments))
            elif isinstance(event, ToolOutcome):
                uncommitted_blocks = 0
                streamed_uncommitted = ""
                block_started = False
                streaming_current = False
                if self.broker.watched:
                    self.broker.stream("tool_end", id=event.call_id, ok=not (event.error or event.cancelled))

        def ephemeral(event: EphemeralEvent) -> None:
            if not self.broker.watched:
                return
            if isinstance(event, ReasoningPreview) and event.delta:
                self.broker.stream("thinking")

        async def stream() -> TurnEnd:
            self._tool_turn = message
            self._tool_batch = batch or (message,)
            self._tool_relayed = relayed
            try:
                return await read_external_turn(
                    conversation,
                    prompt,
                    self.history,
                    number,
                    on_event=forward,
                    on_preview=preview if self.harness.capabilities.foreground_preview else None,
                    on_ephemeral=ephemeral,
                    on_terminal=close_tools,
                )
            finally:
                close_tools()

        result = asyncio.create_task(stream())
        timeout = self.harness.capabilities.interrupt_timeout
        steer = asyncio.create_task(self.steer.wait()) if timeout is not None else None
        tasks = (steer, result) if steer is not None else (result,)
        try:
            interrupted = False
            if timeout is not None:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if not result.done():
                    await asyncio.wait_for(conversation.interrupt(), timeout)
                    interrupted = True
                    await asyncio.wait_for(asyncio.shield(result), timeout)
            end = await result
            return end, interrupted or end.interrupted, emitted_visible
        finally:
            if (choice := self._withdraw_choice()) is not None:
                await asyncio.shield(asyncio.gather(choice, return_exceptions=True))
                if self.choice_task is choice:
                    self.choice_task = None
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def serve_external(options: Options, harness: Harness) -> int:
    session_id = str(uuid4()) if options.session is None else options.session
    try:
        if str(UUID(session_id)) != session_id or options.parent_session_id == session_id:
            return _failed(f"invalid {harness.title} session or parent id")
    except ValueError:
        return _failed(f"{harness.title} resume needs the daemon's exact UUID")
    from .process import SpawnFailed, _check_external_options

    capabilities = harness.capabilities
    try:
        _check_external_options(
            harness.id,
            harness.title,
            capabilities,
            options.permission,
            options.collaboration_mode,
            options.effort,
            options.compact_percent,
            options.plugin_arguments,
            options.plugin_state,
        )
    except SpawnFailed as error:
        return _failed(str(error))
    from zettcode.sdk.harnesses import translate_external_permission

    vendor_mode, _auto_approve = translate_external_permission(
        options.permission, harness=harness.id, capabilities=capabilities
    )
    auto = vendor_mode == "auto"
    workspace_write = vendor_mode == "workspace-write"
    read_only_mode = vendor_mode == "read-only"
    questions = capabilities.user_questions and (
        options.collaboration_mode == "plan" or not (capabilities.daemon_read_only or capabilities.daemon_plan)
    )
    daemon = ExternalDaemon(options, session_id, harness)
    _stop_on_signals(daemon.stopping)
    beat = None
    startup_watch = None
    journal_lock = daemon.history.writer_lock()
    try:
        claim_workspace(daemon.history.path.parent.parent, options.workspace)
        lifecycle = daemon.history.lifecycle_lock()
        if not lifecycle.acquire(wait=2.0):
            return _failed(f"External session {session_id} is busy")
        try:
            if not journal_lock.acquire():
                return _failed(f"External session {session_id} already has a writer")
        finally:
            lifecycle.release()
        daemon.mark("starting", starting=True)
        beat = asyncio.create_task(daemon.heartbeat())
        exact = capabilities.resume_after_first_turn or capabilities.daemon_read_only
        require_existing = exact and options.session is not None
        saved = daemon.history.daemon_resume(
            session_id, harness.id, require_existing=require_existing, allow_foreground=True
        )
        # Treat the journal title as canonical when no explicit --title override was supplied (e.g. after a
        # foreground cold handoff and rename, even if a stale stopped daemon record kept an older title).
        if saved is not None and saved.title and options.title is None:
            daemon.broker.title = saved.title
            daemon._auto_titled = True
            saved_title = saved.title
            daemon.record.change(
                lambda cur: (
                    replace(cur, title=saved_title)
                    if cur is not None and cur.token == options.token
                    else (cur or daemon.initial)
                ),
                wait=0,
            )
        # A descriptor can lag the journal if an earlier launch committed its configuration but failed
        # before it became ready. Only pre-journal daemons inherit a model from the displaced descriptor.
        previous_model = saved.model if saved is not None else daemon.displaced.model if daemon.displaced else None
        model = options.model if options.model is not None else previous_model
        # What the daemon was asked to run is the only thing that opens the vendor. An observation belongs to the
        # request it was made under, so the same request shows it before the next turn instead of reopening on it.
        observed = (
            model_id(saved.effective_model)
            if saved is not None and not saved.foreground and saved.model == model
            else None
        )
        daemon.broker.model = observed or model
        effort = options.effort if options.effort is not None else saved.effort if saved is not None else None
        require_effort(harness, effort)
        has_turns = saved is not None and daemon.history.has_turns()
        handle = saved.handle if saved is not None else None
        # A fresh foreground journal with no turns and no saved vendor handle has no vendor rollout to resume yet.
        # Once a turn has been journaled (or a handle was already bound), resume the exact vendor conversation.
        fresh_foreground = (
            saved is not None and saved.foreground is True and not has_turns and not (handle and handle.strip())
        )
        resume = options.session is not None and not fresh_foreground and (not exact or has_turns)
        if exact and resume and (not handle or not handle.strip()):
            return _failed(f"No {harness.title} resume handle; refusing to create a replacement")
        saved_messaging = saved is not None and (
            saved.daemon_messaging is True or (saved.foreground is True and saved.foreground_messaging is True)
        )
        messaging = saved_messaging if exact and resume else capabilities.daemon_messaging
        if messaging and not capabilities.daemon_messaging:
            return _failed(f"{harness.title} no longer supports the saved daemon messaging tools")
        # Dynamic messaging adapters get only their advertised trio. Preserve full host tools for
        # the older non-read-only adapter contract unless it explicitly opts into the trio.
        if capabilities.daemon_messaging or capabilities.daemon_read_only:
            tools = daemon.tools(messaging_only=True) if messaging else ()
        else:
            tools = daemon.tools()
        daemon.reply_tool_registered = any(tool.name == REPLY_TOOL for tool in tools)
        instructions = (
            "Use the ZettCode broker tools for messages to other sessions. Printing a reply or a tool call in your "
            "final answer does not deliver a broker message. Follow the incoming message's reply guidance; do not "
            "send unsolicited acknowledgments. Direct chat prompts get your final answer automatically."
            if daemon.reply_tool_registered
            else "Answer the incoming message without sending unsolicited acknowledgments."
        )
        if questions:
            instructions += " Use the built-in question tool for structured user questions, not for tool authorization."
        if options.system_prompt:
            instructions += "\n\n" + options.system_prompt
        opening = OpenOptions(
            session_id,
            options.workspace,
            model,
            instructions,
            resuming=resume,
            resume_handle=handle if resume else None,
            tools=tools,
            has_turns=has_turns,
            request_question=daemon.ask_question if questions else None,
            request_approval=daemon.approve_tool if auto or workspace_write else None,
            operator_approval=auto,
            hosted_approval=auto or workspace_write,
            vendor_managed_tools=auto or workspace_write or read_only_mode,
            effort=effort,
            workspace_write=workspace_write,
            collaboration_mode=options.collaboration_mode,
            preview_text=True,
            begin_interaction=daemon.begin_interaction if daemon._deferred_interactions else None,
            commit_interaction=daemon.commit_interaction if daemon._deferred_interactions else None,
        )
        serving = asyncio.current_task()
        assert serving is not None

        async def stop_while_opening() -> None:
            await daemon.stopping.wait()
            serving.cancel()

        startup_watch = asyncio.create_task(stop_while_opening())
        async with daemon.broker, harness.open(opening) as conversation:
            startup_watch.cancel()
            await asyncio.gather(startup_watch, return_exceptions=True)
            if daemon.stopping.is_set():
                return EXIT_OK
            confirm_open_effort(harness, conversation, effort)
            if resume and handle is not None and conversation.resume_handle != handle:
                raise HarnessUnavailable("connection", f"{harness.title} did not reopen the saved conversation")
            if has_turns and resume and handle is not None:
                previous, unfinished = daemon.history.latest_daemon_usage()
                daemon.usage = ExternalUsage.from_wire(previous)
                if unfinished:
                    daemon.usage = daemon.usage.observe(None)
            else:
                daemon.usage = ExternalUsage(complete=not has_turns)
            daemon.history.initialize(
                session_id,
                harness.id,
                model,
                require_existing=require_existing,
                effort=effort,
                handle=conversation.resume_handle,
                daemon_messaging=messaging,
                parent_session_id=options.parent_session_id,
                title=options.title,
                allow_handoff=True,
            )
            # A model the vendor confirms now is the newest observation; without one the record keeps the saved
            # observation or the request, so a resume shows what it knows before a turn instead of going blank.
            daemon.broker.model = model_id(conversation.confirmed_model) or daemon.broker.model
            daemon.confirmed_effort = effort_id(conversation.confirmed_effort)
            if daemon.stopping.is_set():
                return EXIT_OK
            ensure = getattr(daemon.broker, "ensure_registered", None)
            if callable(ensure):
                ensure_task = asyncio.create_task(ensure(BROKER_READY_SECONDS))
                stop_wait = asyncio.create_task(daemon.stopping.wait())
                try:
                    done, _ = await asyncio.wait((ensure_task, stop_wait), return_when=asyncio.FIRST_COMPLETED)
                    broker_ready = bool(ensure_task.result()) if ensure_task in done else False
                finally:
                    for waiter in (ensure_task, stop_wait):
                        if not waiter.done():
                            waiter.cancel()
                    await asyncio.gather(ensure_task, stop_wait, return_exceptions=True)
                if daemon.stopping.is_set():
                    return EXIT_OK
                if not broker_ready:
                    reason = (
                        getattr(daemon.broker, "conflict", None)
                        or getattr(daemon.broker, "last_error", None)
                        or "the session broker did not register this daemon in time"
                    )
                    daemon.record.log(reason)
                    return _failed(reason)
            # Accept messages before writing `idle` so callers woken by `Daemons._await()` never hit "still starting".
            daemon.accepting = True
            await daemon.report("working" if daemon.ready.is_set() else "idle")
            if daemon.stopping.is_set():
                return EXIT_OK
            worker = asyncio.create_task(daemon.work(conversation))
            stop = asyncio.create_task(daemon.stopping.wait())
            try:
                await asyncio.wait((worker, beat, stop), return_when=asyncio.FIRST_COMPLETED)
                for task in (worker, beat):
                    if task.done():
                        task.result()
                if not daemon.stopping.is_set():
                    return _failed(
                        f"{harness.title} daemon stopped after losing its conversation stream; resume it to retry"
                    )
            finally:
                daemon.stopping.set()
                for pending in (worker, beat, stop):
                    pending.cancel()
                await asyncio.gather(worker, beat, stop, return_exceptions=True)
        return EXIT_OK
    except asyncio.CancelledError:
        if daemon.stopping.is_set():
            return EXIT_OK
        raise
    except HarnessUnavailable as error:
        daemon.record.log(f"{harness.title} unavailable ({error.kind}): {error}")
        return _failed(str(error))
    except Exception as error:  # noqa: BLE001 - report where the daemon controller reads failures
        daemon.record.log(f"{harness.title} daemon: {type(error).__name__}: {error}")
        return _failed(str(error))
    finally:
        if startup_watch is not None:
            startup_watch.cancel()
            await asyncio.gather(startup_watch, return_exceptions=True)
        if beat is not None:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
        try:
            if not daemon.accepting and daemon.displaced is not None:
                with contextlib.suppress(OSError), daemon.record.editing() as current:
                    if current is not None and current.token == options.token and not current.remove:
                        daemon.record.end_beat()
                        daemon.record.save(daemon.displaced)
        finally:
            journal_lock.release()
            daemon.record.end_owned_beat(options.token)
