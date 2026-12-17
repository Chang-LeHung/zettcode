"""Relay a child's shell approvals and a bounded activity summary to the parent run.

Approvals go out under the parent's session id, but the payload still names the child's session and tool call so
an answer reaches the waiting extension. Activity instead names the parent's ``task`` call so a front end can update
that one row. The child's text, reasoning, and tool results are not relayed by this module.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from contextlib import aclosing
from typing import cast

from zett_agent.agent import Agent, AgentRunConfig, AgentRunContext
from zett_agent.events import AgentEvent, AgentEventType
from zett_agent.extensions.base import AgentExtension, ToolCallNext
from zett_agent.extensions.shell_approval import SHELL_APPROVAL_EVENT_NAME
from zett_agent.json_types import JsonValue
from zett_agent.messages import ToolCall, UserMessage
from zett_agent.model import AgentModel, ReasoningEffort
from zett_agent.tools.base import ToolResult

from ..server_tools import not_reported

SUBAGENT_ACTIVITY = "zettcode.subagent_activity"
MAX_ACTIVITY = 200
_SHELL_RUNNING = "zettcode.subagent_shell_running"
_TOOL_END = frozenset({AgentEventType.TOOL_COMPLETED, AgentEventType.TOOL_FAILED, AgentEventType.TOOL_SKIPPED})
_SERVER_END = frozenset({AgentEventType.SERVER_TOOL_COMPLETED, AgentEventType.SERVER_TOOL_FAILED})
_WAITING = "Waiting for model"
_FILE_ACTIONS = {
    "read": ("Reading", "Read"),
    "read_file": ("Reading", "Read"),
    "edit": ("Editing", "Edited"),
    "write_file": ("Writing", "Wrote"),
}
_TOOL_ACTIONS = {
    "grep": ("Searching files", "Searched files", "file_pattern", " in "),
    "glob": ("Finding files", "Looked for files", "pattern", " matching "),
    "read_skill": ("Reading skill", "Read skill", "name", " "),
}

Relay = Callable[[AgentEvent], Awaitable[None]]


def _label(value: object, limit: int = 120) -> str:
    """Keep untrusted display text short and on one line."""
    if not isinstance(value, str):
        return ""
    text = " ".join("".join(char if char.isprintable() else " " for char in value[:limit]).split())
    return f"{text}…" if text and len(value) > limit else text


def _command_detail(call: ToolCall) -> str:
    """Use the display description and location, never the raw shell command."""
    description = _label(call.arguments.get("description"), 84)
    directory = _label(call.arguments.get("work_dir"), 32)
    detail = f": {description}" if description else ""
    return f"{detail} ({directory})" if directory else detail


def _tool_activity(call: ToolCall) -> tuple[str, str]:
    """Describe a call using selected display fields, not raw arguments or output."""
    if call.name == "bash":
        detail = _command_detail(call)
        return f"Running command{detail}", f"Ran command{detail}"
    if actions := _FILE_ACTIONS.get(call.name):
        target = _label(call.arguments.get("file_path")) or "file"
        running, completed = actions
        return f"{running} {target}", f"{completed} {target}"
    if details := _TOOL_ACTIONS.get(call.name):
        running, completed, field, separator = details
        detail = _label(call.arguments.get(field))
        suffix = f"{separator}{detail}" if detail else ""
        return running + suffix, completed + suffix
    name = _label(call.name) or "tool"
    return f"Using {name}", f"Used {name}"


class SubagentShellActivity(AgentExtension):
    """Mark when bash reaches the inner middleware, after any shell approval has resolved."""

    # Shell approval is at the framework's default (100). Its middleware wraps this one.
    priority = 101

    async def on_tool_call(self, context: AgentRunContext, call: ToolCall, call_next: ToolCallNext) -> ToolResult:
        if call.name == "bash":
            await context.emit(
                AgentEvent(AgentEventType.CUSTOM, context.session_id, name=_SHELL_RUNNING, payload={"call_id": call.id})
            )
        return await call_next()


def relay_to(parent: AgentRunContext, call_id: str | None) -> Relay:
    """Summarize one child, keeping its latest tool outcome visible during model calls."""
    tools: dict[tuple[bool, str], tuple[str, str]] = {}  # hosted/local calls have separate identities
    approvals: dict[str, str] = {}
    phase = _WAITING
    recent = ""
    last = ""

    def finish_tool(key: tuple[bool, str], *, ok: bool, skipped: bool = False) -> None:
        nonlocal recent
        labels = tools.pop(key, None)
        if labels is not None and not skipped:
            running, completed = labels
            recent = completed if ok else f"Failed: {running}"

    async def relay(event: AgentEvent) -> None:
        nonlocal phase
        kind = event.type
        if kind is AgentEventType.CUSTOM and event.name == SHELL_APPROVAL_EVENT_NAME:
            payload = dict(event.payload or {})
            owner = payload.get("tool_call_id")
            if isinstance(owner, str):
                call = next((item for item in event.tool_calls if item.id == owner and item.name == "bash"), None)
                approvals[owner] = _command_detail(call) if call is not None else ""
            # Publish the activity first: a consumer may suspend while answering the approval event.
            await publish()
            await parent.emit(
                AgentEvent(kind, parent.session_id, tool_calls=list(event.tool_calls), name=event.name, payload=payload)
            )
            return
        if call_id is None:
            return
        if kind in (AgentEventType.MODEL_STARTED, AgentEventType.MODEL_COMPLETED, AgentEventType.COMPACTION_COMPLETED):
            phase = _WAITING
        elif kind is AgentEventType.REASONING_STARTED:
            phase = "Thinking"
        elif kind is AgentEventType.CONTENT_STARTED:
            phase = "Writing response"
        elif kind is AgentEventType.COMPACTION_STARTED:
            phase = "Compacting context"
        elif kind is AgentEventType.TOOL_STARTED:
            for call in event.tool_calls:
                tools[False, call.id] = _tool_activity(call)
        elif kind in _TOOL_END:
            ok = kind is AgentEventType.TOOL_COMPLETED and getattr(event.message, "success", True) is not False
            for call in event.tool_calls:
                finish_tool((False, call.id), ok=ok, skipped=kind is AgentEventType.TOOL_SKIPPED)
                approvals.pop(call.id, None)
        elif kind is AgentEventType.SERVER_TOOL_STARTED and event.server_tool_call is not None:
            hosted = event.server_tool_call
            name = _label(hosted.name) or "hosted tool"
            tools[True, hosted.id] = f"Using {name}", f"Used {name}"
        elif kind in _SERVER_END and event.server_tool_result is not None:
            result = event.server_tool_result
            ok = kind is AgentEventType.SERVER_TOOL_COMPLETED and not not_reported(result.output)
            finish_tool((True, result.call_id), ok=ok)
        elif kind is AgentEventType.CUSTOM and event.name == _SHELL_RUNNING:
            owner = (event.payload or {}).get("call_id")
            if isinstance(owner, str):
                approvals.pop(owner, None)
        else:
            return
        await publish()

    async def publish() -> None:
        nonlocal last
        if call_id is None:
            return
        if approvals:
            activity = "Waiting for command approval" + approvals[next(reversed(approvals))]
            if len(approvals) > 1:
                activity += f" (+{len(approvals) - 1} more)"
        elif tools:
            activity = tools[next(reversed(tools))][0]
            if len(tools) > 1:
                activity += f" (+{len(tools) - 1} more)"
        else:
            activity = f"{recent} · {phase}" if recent else phase
        # Bound the whole line too: the SDK rejects overlong activity instead of drawing it.
        if len(activity) > MAX_ACTIVITY:
            activity = f"{activity[: MAX_ACTIVITY - 1].rstrip()}…"
        if activity != last:
            last = activity
            await parent.emit(
                AgentEvent(
                    AgentEventType.CUSTOM,
                    parent.session_id,
                    name=SUBAGENT_ACTIVITY,
                    payload={"call_id": call_id, "activity": activity},
                )
            )

    return relay


class RelayingAgent(Agent):
    """An agent that lets its parent summarize the stream it consumes for its final report."""

    relay: Relay | None = None

    async def stream(
        self,
        message: UserMessage | str,
        *,
        config: AgentRunConfig | None = None,
        model: AgentModel | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        parallel_tool_call: bool | None = None,
        metadata: Mapping[str, JsonValue] | None = None,
        tags: Mapping[str, JsonValue] | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """Stream one child run unchanged while the relay reports approvals and activity to the parent."""
        # ``Agent.stream`` is declared as an iterator and is an async generator: closing it is what stops the run
        # underneath when the caller stops reading.
        events = cast(
            AsyncGenerator[AgentEvent, None],
            super().stream(
                message,
                config=config,
                model=model,
                reasoning_effort=reasoning_effort,
                parallel_tool_call=parallel_tool_call,
                metadata=metadata,
                tags=tags,
            ),
        )
        async with aclosing(events):
            async for event in events:
                if self.relay is not None:
                    await self.relay(event)
                yield event
