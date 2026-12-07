"""Keep deferred tool discovery consistent with the history a provider can replay."""

from __future__ import annotations

import json
from collections.abc import Set
from contextvars import ContextVar
from dataclasses import replace

from zett_agent.messages import AssistantMessage, ToolMessage
from zett_agent.model import ModelRequest

# Tool search's storage contract is scoped to the caller so fork, rewind and restart
# use the actual transcript instead of a second source of truth keyed by session ID.
search_history: ContextVar[tuple[str, ...]] = ContextVar("zettcode_search_history", default=())


class SearchHistoryStorage:
    """Read the definitions in the active transcript; zett-agent tracks concurrent calls within a run."""

    async def get(self, key: str) -> str:
        return json.dumps(search_history.get())

    async def set(self, key: str, value: str) -> None:
        pass

    async def delete(self, key: str) -> None:
        pass


def _search_result_names(message: ToolMessage) -> tuple[str, ...] | None:
    """Return None for an unusable result, distinct from a successful empty search."""
    if not message.success:
        return None
    try:
        definitions = json.loads(message.text)
    except ValueError:
        return None
    if not isinstance(definitions, list) or not all(
        isinstance(tool, dict)
        and tool.get("type") == "function"
        and isinstance(tool.get("name"), str)
        and isinstance(tool.get("parameters"), dict)
        for tool in definitions
    ):
        return None
    return tuple(tool["name"] for tool in definitions)


def discovered_names(messages: tuple[ToolMessage, ...]) -> tuple[str, ...]:
    """Extract the names Responses has already received in successful search outputs."""
    return tuple(sorted({name for message in messages for name in _search_result_names(message) or ()}))


def client_search_call_ids(message: AssistantMessage) -> set[str]:
    return {
        call_id
        for block in message.replay_blocks
        if block.get("type") == "tool_search_call" and block.get("execution") == "client"
        if isinstance(call_id := block.get("call_id") or block.get("id"), str)
    }


def without_unusable_search_history(
    request: ModelRequest,
    *,
    response_model: str | None = None,
    response_provider: str = "openai",
    anthropic_search: bool = False,
    tool_names: Set[str] = frozenset(),
) -> ModelRequest:
    """Fall back to portable dialogue when this request cannot replay a historical search."""
    results = {message.tool_call_id: message for message in request.messages if isinstance(message, ToolMessage)}
    messages = []
    dropped: set[str] = set()
    for message in request.messages:
        if isinstance(message, AssistantMessage):
            calls = client_search_call_ids(message)
            if response_model is not None and message.provider == response_provider and message.model == response_model:
                calls = {call for call in calls if call not in results or _search_result_names(results[call]) is None}
            if calls:
                dropped.update(calls)
                compatible = message.provider == response_provider and message.model == response_model
                blocks = (
                    tuple(
                        block
                        for block in message.replay_blocks
                        if (block.get("call_id") or block.get("id")) not in calls
                    )
                    if compatible
                    else ()
                )
                message = replace(
                    message,
                    replay_blocks=blocks,
                    tool_calls=tuple(call for call in message.tool_calls if call.id not in calls),
                )
            elif _has_unusable_anthropic_search(message, anthropic_search, tool_names):
                # Keep normalized text/calls; do not edit signed provider blocks piecemeal.
                message = replace(message, replay_blocks=())
        if not isinstance(message, ToolMessage) or message.tool_call_id not in dropped:
            messages.append(message)
    return request if tuple(messages) == tuple(request.messages) else replace(request, messages=tuple(messages))


def _has_unusable_anthropic_search(message: AssistantMessage, search: bool, names: Set[str]) -> bool:
    for block in message.replay_blocks:
        if block.get("type") == "server_tool_use" and str(block.get("name", "")).startswith("tool_search_tool_"):
            if not search:
                return True
        if block.get("type") != "tool_search_tool_result":
            continue
        if not search:
            return True
        content = block.get("content")
        if isinstance(content, dict) and content.get("type") == "tool_search_tool_search_result":
            if any(ref.get("tool_name") not in names for ref in content.get("tool_references", ())):
                return True
    return False
