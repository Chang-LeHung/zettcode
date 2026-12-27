"""Consume and record the visible part of an external turn without broker or UI policy."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

from zettcode.harness import (
    AssistantPreview,
    AssistantText,
    Compaction,
    Conversation,
    EphemeralEvent,
    PlanUpdate,
    Prompt,
    ReasoningPreview,
    ReasoningText,
    SubagentActivity,
    ToolCall,
    ToolOutcome,
    ToolProgress,
    ToolUpdate,
    TurnEnd,
    UsageUpdated,
    VisibleEvent,
)

from .external_history import ExternalHistory


async def interruptible_external_turn(
    conversation: Conversation,
    stream: Coroutine[Any, Any, TurnEnd],
    stop: asyncio.Event,
    timeout: float,
    *,
    revoke: Callable[[], None] | None = None,
) -> TurnEnd:
    """Do not release the connection until interrupt is acknowledged and the stream terminates."""
    result = asyncio.create_task(stream)
    requested = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait((result, requested), return_when=asyncio.FIRST_COMPLETED)
        if not result.done():
            if revoke is not None:
                revoke()
            await asyncio.wait_for(conversation.interrupt(), timeout)
            return await asyncio.wait_for(asyncio.shield(result), timeout)
        return await result
    finally:
        if revoke is not None:
            revoke()
        requested.cancel()
        if not result.done():
            result.cancel()
        await asyncio.gather(requested, result, return_exceptions=True)


async def read_external_turn(
    conversation: Conversation,
    prompt: Prompt,
    history: ExternalHistory,
    turn: int,
    *,
    on_event: Callable[[VisibleEvent], None] | None = None,
    on_preview: Callable[[str | None], None] | None = None,
    on_ephemeral: Callable[[EphemeralEvent], None] | None = None,
    on_terminal: Callable[[], None] | None = None,
) -> TurnEnd:
    """Record visible events and return the terminal event only after validating the stream has ended.

    The caller owns conversation lifetime and commits the terminal result. In particular, a daemon may still
    need to wait for the interrupt acknowledgement before it can record an interrupted turn.

    ``on_preview`` receives ``AssistantPreview.delta``; ``on_ephemeral`` receives the other non-journaled
    ephemeral events (``ReasoningPreview``, ``ToolProgress``, ``UsageUpdated``). Neither channel duplicates
    the other.
    """
    end = None
    with history.open_writer():
        async for event in conversation.turn(prompt):
            if end is not None:
                raise RuntimeError("external harness emitted an event after its terminal result")
            if isinstance(event, TurnEnd):
                end = event
                if on_terminal is not None:
                    on_terminal()
                continue
            if isinstance(event, AssistantPreview):
                if on_preview is not None:
                    on_preview(event.delta)
                continue
            if isinstance(event, (ReasoningPreview, ToolProgress, UsageUpdated)):
                if on_ephemeral is not None:
                    on_ephemeral(event)
                continue
            if isinstance(event, AssistantText):
                history.append(turn, "assistant", text=event.text)
            elif isinstance(event, ReasoningText):
                history.append(turn, "reasoning", text=event.text)
            elif isinstance(event, PlanUpdate):
                history.append(turn, "plan", items=[list(pair) for pair in event.items])
            elif isinstance(event, (ToolCall, ToolOutcome)):
                history.append_tool(turn, event)
            elif isinstance(event, ToolUpdate):
                update_payload: dict[str, object] = {"call_id": event.call_id}
                if event.title is not None:
                    update_payload["title"] = event.title
                if event.status is not None:
                    update_payload["status"] = event.status
                if event.arguments is not None:
                    update_payload["arguments"] = event.arguments
                history.append(turn, "tool_update", **update_payload)
            elif isinstance(event, Compaction):
                compaction_payload: dict[str, object] = {"text": event.text}
                if event.tokens_before is not None:
                    compaction_payload["tokens_before"] = event.tokens_before
                if event.tokens_after is not None:
                    compaction_payload["tokens_after"] = event.tokens_after
                history.append(turn, "compaction", **compaction_payload)
            elif isinstance(event, SubagentActivity):
                activity_payload: dict[str, object] = {
                    "agent_id": event.agent_id,
                    "name": event.name,
                    "status": event.status,
                    "detail": event.detail,
                }
                if event.call_id is not None:
                    activity_payload["call_id"] = event.call_id
                history.append(turn, "subagent_activity", **activity_payload)
            else:
                raise RuntimeError("external harness emitted an unknown turn event")
            if on_event is not None:
                on_event(event)
    if end is None:
        raise RuntimeError("external harness closed its stream without a result")
    return end
