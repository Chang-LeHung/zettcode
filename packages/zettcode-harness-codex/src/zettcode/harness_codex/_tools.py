"""The compatible App Server's narrow stdio-only host tool surface."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from concurrent.futures import CancelledError, Future
from concurrent.futures import TimeoutError as FutureTimeout
from typing import cast

from openai_codex.models import JsonObject, JsonValue

from zettcode.harness import HarnessUnavailable, Tool, ToolCall, ToolOutcome, ToolResult

TOOL_METHOD = "item/tool/call"
NATIVE_CALL_PREFIX = "codex:commandExecution:"
_HOST_ESCAPE_PREFIX = "codex:host:"
_NAMES = frozenset({"list_sessions", "list_groups", "send_message"})
_ARG_KEYS = frozenset({"to", "group", "message", "mode"})
_MAX_CALLS = 256  # bound the per-turn replay guard


def tool_specs(tools: tuple[Tool, ...]) -> list[JsonValue]:
    if tools and (len(tools) != len(_NAMES) or {tool.name for tool in tools} != _NAMES):
        raise HarnessUnavailable("configuration", "This Codex adapter supports only the three broker messaging tools")
    return [
        {
            "type": "function",
            "name": tool.name,
            "description": tool.description,
            "inputSchema": cast(JsonObject, tool.schema or {"type": "object", "additionalProperties": False}),
        }
        for tool in tools
    ]


def refused(text: str) -> JsonObject:
    return {"success": False, "contentItems": [{"type": "inputText", "text": text}]}


def _host_event_id(call_id: str) -> str:
    # App Server host callIds are opaque printable strings, so escape both reserved prefixes.
    # This affects transcript events only; RPC handling and the replay guard use the wire ID.
    return _HOST_ESCAPE_PREFIX + call_id if call_id.startswith((NATIVE_CALL_PREFIX, _HOST_ESCAPE_PREFIX)) else call_id


class TurnTools:
    """Owned by one App Server connection; methods other than invoke run under its turn lock."""

    def __init__(self, tools: tuple[Tool, ...], loop: asyncio.AbstractEventLoop) -> None:
        self._tools = {tool.name: tool for tool in tools}
        self._loop = loop
        self.seen: set[str] = set()
        self.pending: Future[ToolResult] | None = None
        self.events: list[ToolCall | ToolOutcome] = []

    def begin(self) -> None:
        self.revoke()
        self.seen.clear()
        self.events.clear()

    def revoke(self) -> None:
        if self.pending is not None:
            self.pending.cancel()
            self.pending = None

    def prepare(self, params: JsonObject) -> tuple[str, Future[ToolResult]] | None:
        name, args, call_id = params.get("tool"), params.get("arguments"), params.get("callId")
        if (
            params.get("namespace") is not None
            or not isinstance(name, str)
            or (tool := self._tools.get(name)) is None
            or not isinstance(call_id, str)
            or not call_id.strip()
            or not call_id.isprintable()
            or len(call_id) > 256
            or call_id in self.seen
            or len(self.seen) >= _MAX_CALLS
            or not isinstance(args, dict)
            or (name != "send_message" and args)
            or args.keys() - _ARG_KEYS
            or any(not isinstance(value, str) for value in args.values())
        ):
            return None
        arguments: dict[str, object] = dict(args)
        if any(isinstance(value, str) and len(value) > 32_000 for value in arguments.values()):
            return None
        self.seen.add(call_id)
        self.events.append(ToolCall(_host_event_id(call_id), name, arguments))
        future = self.pending = asyncio.run_coroutine_threadsafe(self.invoke(tool, arguments), self._loop)
        return call_id, future

    @staticmethod
    async def invoke(tool: Tool, args: Mapping[str, object]) -> ToolResult:
        try:
            return await tool.call(args)
        except Exception:  # noqa: BLE001 - a tool failure is neither permission nor a reason to replay a send
            return ToolResult("The host tool failed; delivery was not confirmed.", error=True)

    def finish(self, call_id: str, future: Future[ToolResult], result: ToolResult) -> JsonObject:
        if future is not self.pending:
            return refused("The turn was stopped; delivery was not confirmed.")
        self.pending = None
        self.events.append(ToolOutcome(_host_event_id(call_id), result.text, result.error))
        return {"success": not result.error, "contentItems": [{"type": "inputText", "text": result.text}]}

    @staticmethod
    def wait(future: Future[ToolResult]) -> ToolResult:
        # Bound how long the SDK's sole reader can wait for the host. Broker sends already have a shorter deadline.
        try:
            return future.result(timeout=20)
        except (CancelledError, FutureTimeout):
            future.cancel()
            return ToolResult("The host did not confirm delivery; the message may have arrived.", error=True)
