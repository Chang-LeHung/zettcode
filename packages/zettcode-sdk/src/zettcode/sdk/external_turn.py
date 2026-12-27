"""Consume and record the visible part of an external turn without broker or UI policy."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

from zettcode.harness import (
    AssistantPreview,
    AssistantText,
    Conversation,
    PlanUpdate,
    Prompt,
    ReasoningText,
    ToolCall,
    ToolOutcome,
    TurnEnd,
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
    on_terminal: Callable[[], None] | None = None,
) -> TurnEnd:
    """Record visible events and return the terminal event only after validating the stream has ended.

    The caller owns conversation lifetime and commits the terminal result. In particular, a daemon may still
    need to wait for the interrupt acknowledgement before it can record an interrupted turn.
    """
    end = None
    buffered_kind: str | None = None
    buffered_parts: list[str] = []

    def flush_buffered() -> None:
        nonlocal buffered_kind
        if buffered_kind is not None and buffered_parts:
            text = "".join(buffered_parts)
            buffered_parts.clear()
            kind = buffered_kind
            buffered_kind = None
            if kind == "assistant":
                history.append(turn, "assistant", text=text)
            elif kind == "reasoning":
                history.append(turn, "reasoning", text=text)
        else:
            buffered_kind = None
            buffered_parts.clear()

    try:
        async for event in conversation.turn(prompt):
            if end is not None:
                raise RuntimeError("external harness emitted an event after its terminal result")
            if isinstance(event, TurnEnd):
                flush_buffered()
                end = event
                if on_terminal is not None:
                    on_terminal()
                continue
            if isinstance(event, AssistantPreview):
                if on_preview is not None:
                    on_preview(event.delta)
                continue
            if isinstance(event, AssistantText):
                if buffered_kind != "assistant":
                    flush_buffered()
                    buffered_kind = "assistant"
                buffered_parts.append(event.text)
            elif isinstance(event, ReasoningText):
                if buffered_kind != "reasoning":
                    flush_buffered()
                    buffered_kind = "reasoning"
                buffered_parts.append(event.text)
            elif isinstance(event, PlanUpdate):
                flush_buffered()
                history.append(turn, "plan", items=[list(pair) for pair in event.items])
            elif isinstance(event, (ToolCall, ToolOutcome)):
                flush_buffered()
                history.append_tool(turn, event)
            else:
                flush_buffered()
                raise RuntimeError("external harness emitted an unknown turn event")
            if on_event is not None:
                on_event(event)
    finally:
        flush_buffered()
    if end is None:
        raise RuntimeError("external harness closed its stream without a result")
    return end
