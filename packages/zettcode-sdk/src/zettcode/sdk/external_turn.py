"""Consume and record the visible part of an external turn without broker or UI policy."""

from __future__ import annotations

from collections.abc import Callable

from zettcode.harness import AssistantText, Conversation, Prompt, ToolCall, ToolOutcome, TurnEnd

from .external_history import ExternalHistory


async def read_external_turn(
    conversation: Conversation,
    prompt: Prompt,
    history: ExternalHistory,
    turn: int,
    *,
    on_event: Callable[[AssistantText | ToolCall | ToolOutcome], None] | None = None,
    on_terminal: Callable[[], None] | None = None,
) -> TurnEnd:
    """Record visible events and return the terminal event only after validating the stream has ended.

    The caller owns conversation lifetime and commits the terminal result. In particular, a daemon may still
    need to wait for the interrupt acknowledgement before it can record an interrupted turn.
    """
    end = None
    async for event in conversation.turn(prompt):
        if end is not None:
            raise RuntimeError("external harness emitted an event after its terminal result")
        if isinstance(event, TurnEnd):
            end = event
            if on_terminal is not None:
                on_terminal()
            continue
        if isinstance(event, AssistantText):
            history.append(turn, "assistant", text=event.text)
        elif isinstance(event, (ToolCall, ToolOutcome)):
            history.append_tool(turn, event)
        else:
            raise RuntimeError("external harness emitted an unknown turn event")
        if on_event is not None:
            on_event(event)
    if end is None:
        raise RuntimeError("external harness closed its stream without a result")
    return end
