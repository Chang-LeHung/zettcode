"""AGY's native ACP sessions, with vendor Auto and turn-scoped operator requests."""

from __future__ import annotations

import asyncio
import difflib
import json
import os
import shutil
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from typing import Any, TypeGuard
from unicodedata import category

from zettcode.harness import (
    ApprovalDecision,
    AssistantText,
    Conversation,
    EffortOption,
    EffortOptions,
    EphemeralEvent,
    Harness,
    HarnessCatalog,
    HarnessCommand,
    HarnessInputCatalog,
    HarnessModel,
    HarnessQuota,
    HarnessUnavailable,
    OpenOptions,
    PlanUpdate,
    Prompt,
    QuotaGroup,
    QuotaWindow,
    ReasoningText,
    ToolCall,
    ToolOutcome,
    ToolUpdate,
    TurnEnd,
    TurnEvent,
    TurnTelemetry,
    UsageUpdated,
    VisibleEvent,
)

from ._interactions import approval, question
from ._mcp import McpBridge
from ._rpc import Answer, Json, Rpc, RpcError, Settlement, connect
from .catalog import AGY

_PROTOCOL_VERSION = 1
_RECOMMENDED_AGY = "1.6.4"
_CANCELLED: Json = {"outcome": {"outcome": "cancelled"}}
_DECLINE: Json = {"action": "decline"}
_CLOSE_TIMEOUT = 2
_CANCEL_TIMEOUT = 3
_BRIDGE_TIMEOUT = 2
_MAX_CONNECTION_SEEN = 16384
_SCOPE_EXCLUDED = {"toolCallId", "sessionUpdate", "status", "content"}
_CALL_SCOPE_EXCLUDED = _SCOPE_EXCLUDED | {"_meta"}
_REVIEW_FIELDS = {"mode", "decision", "trigger"}


class _InvalidMetadata(ValueError):
    pass


def _scope(call: Json) -> str:
    # Compare JSON types, not Python equality (e.g. true vs 1). Include even unknown scope fields.
    return json.dumps(
        {key: value for key, value in call.items() if key not in _SCOPE_EXCLUDED},
        ensure_ascii=True,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
    )


def _call_scope(call: Json) -> str:
    # Vendor review metadata is compared separately so additive fields do not alter tool-call scope.
    return json.dumps(
        {key: value for key, value in call.items() if key not in _CALL_SCOPE_EXCLUDED},
        ensure_ascii=True,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
    )


def _normalized_key(key: str) -> str:
    return key.replace("_", "").replace("-", "").casefold()


def _normalized_metadata(value: object) -> object:
    """Normalize vendor key spelling; reject ambiguous duplicates and non-JSON values."""
    if isinstance(value, dict):
        result: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise _InvalidMetadata
            name = _normalized_key(key)
            if not name or name in result:
                raise _InvalidMetadata
            result[name] = _normalized_metadata(item)
        return result
    if isinstance(value, list):
        return [_normalized_metadata(item) for item in value]
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and isfinite(value):
        return value
    raise _InvalidMetadata


def _compatible(observed: object, reported: object) -> bool:
    # Shared metadata fields must agree; additive fields on either side are tolerated.
    if isinstance(observed, dict) and isinstance(reported, dict):
        return all(_compatible(observed[key], reported[key]) for key in observed.keys() & reported.keys())
    if isinstance(observed, list) and isinstance(reported, list):
        return len(observed) == len(reported) and all(
            _compatible(left, right) for left, right in zip(observed, reported, strict=True)
        )
    return type(observed) is type(reported) and observed == reported


def _review(metadata: object) -> Json | None:
    """Find the one Auto review object in `_meta.antigravity`, tolerating renamed container keys."""
    if not isinstance(metadata, dict):
        return None
    candidates = [value for value in metadata.values() if isinstance(value, dict) and _REVIEW_FIELDS <= value.keys()]
    if _REVIEW_FIELDS <= metadata.keys():
        candidates.append(metadata)
    return candidates[0] if len(candidates) == 1 else None


def _valid_review(review: object) -> bool:
    if not isinstance(review, dict):
        return False
    trigger = review.get("trigger")
    return (
        review.get("mode") == "auto"
        and _text(review.get("decision"))
        and isinstance(trigger, dict)
        and _text(trigger.get("type"))
    )


def _antigravity_review(meta: object) -> Json | None:
    try:
        normalized = _normalized_metadata(meta)
    except (_InvalidMetadata, ValueError, TypeError, RecursionError):
        return None
    if not isinstance(normalized, dict):
        return None
    review = _review(normalized.get("antigravity"))
    return review if _valid_review(review) else None


def _object(value: object) -> Json:
    return value if isinstance(value, dict) else {}


def _approval_scope_matches(observed: Json, call: Json, params: Json) -> bool:
    """Bind a permission request to the exact pending tool call it reports.

    ACP v1 vendors attach Auto review metadata to both the observed tool call and the request envelope.
    Tool-call scope is compared exactly. Review metadata is compared on normalized key spelling and
    shared fields: additive fields are tolerated, while mismatches, ambiguous shapes and any review
    that is not Auto fail closed.
    """
    if "_meta" not in params:
        return _scope(observed) == _scope(call)
    if "_meta" in call or "_meta" not in observed:
        return False
    try:
        if _call_scope(observed) != _call_scope(call):
            return False
        observed_meta = _normalized_metadata(observed["_meta"])
        reported_meta = _normalized_metadata(params["_meta"])
    except (_InvalidMetadata, ValueError, TypeError, RecursionError):
        return False
    if not isinstance(observed_meta, dict) or not isinstance(reported_meta, dict):
        return False
    observed_agy = observed_meta.get("antigravity")
    reported_agy = reported_meta.get("antigravity")
    if not isinstance(observed_agy, dict) or not isinstance(reported_agy, dict):
        return False
    observed_review = _review(observed_agy)
    reported_review = _review(reported_agy)
    return (
        _valid_review(observed_review)
        and _valid_review(reported_review)
        and _compatible(observed_review, reported_review)
        and _compatible(observed_agy, reported_agy)
        and _compatible(observed_meta, reported_meta)
    )


def _text(value: object, bound: int = 256) -> TypeGuard[str]:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= bound
        and not any(category(char).startswith("C") for char in value)
    )


def _controls(result: Json, field: str) -> tuple[str | None, tuple[HarnessModel, ...]]:
    rows = result.get("configOptions")
    candidates = (
        [row for row in rows if isinstance(row, dict) and row.get("id") == field] if isinstance(rows, list) else []
    )
    if len(candidates) != 1 or candidates[0].get("type") != "select":
        return None, ()
    row = candidates[0]
    options = row.get("options")
    if not isinstance(options, list):
        return None, ()
    models: dict[str, HarnessModel] = {}
    for item in options:
        if not isinstance(item, dict):
            return None, ()
        children = item.get("options", [item])
        if not isinstance(children, list):
            return None, ()
        for child in children:
            if not isinstance(child, dict):
                return None, ()
            key, name = child.get("value"), child.get("name")
            if not _text(key) or not _text(name) or key in models or ":" in key or any(c.isspace() for c in key):
                return None, ()
            models[key] = HarnessModel(key, name)
    current = row.get("currentValue")
    return (current if isinstance(current, str) and current in models else None), tuple(models.values())


def _launch() -> tuple[str, dict[str, str]]:
    home = Path.home()
    binary = shutil.which("agy")
    if binary is None:
        candidate = home / ".local" / "bin" / "agy"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            binary = str(candidate)
    if binary is None:
        raise HarnessUnavailable(
            "unavailable", f"Install Antigravity CLI (ACP v1; {_RECOMMENDED_AGY}+ recommended) and make agy available"
        )
    env = {"HOME": str(home), "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    # Keep normal vendor auth/config in place. Never pass the parent process's API keys, broker or Python env.
    env.update({key: os.environ[key] for key in ("PATH", "TMPDIR", "LANG", "LC_ALL") if key in os.environ})
    return str(Path(binary).absolute()), env


async def _setup_request(rpc: Rpc, method: str, params: Json, *, settled: Settlement | None = None) -> Json:
    try:
        return await asyncio.wait_for(rpc.request(method, params, settled=settled), timeout=15)
    except RpcError as exc:
        suffix = f": {exc.message}" if exc.message else ""
        if exc.code == -32000:
            raise HarnessUnavailable(
                "authentication", f"Antigravity CLI needs its existing local login{suffix}"
            ) from exc
        if exc.code == -32002:
            raise HarnessUnavailable(
                "configuration", f"AGY could not find the exact saved conversation{suffix}"
            ) from exc
        raise HarnessUnavailable("configuration", f"AGY rejected {method}{suffix}") from exc
    except asyncio.TimeoutError as exc:
        raise HarnessUnavailable("connection", f"AGY did not respond to {method}") from exc


async def _revoke_bridge(bridge: McpBridge) -> None:
    task = asyncio.create_task(bridge.revoke())
    # revoke() disarms before joining the closure, which may be slow or ignore cancellation.
    # If it does not quiesce, keep the session poisoned and still retire the vendor process.
    task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
    _, pending = await asyncio.wait((task,), timeout=_BRIDGE_TIMEOUT)
    if pending:
        raise HarnessUnavailable("connection", "AGY MCP bridge did not quiesce")
    task.result()


async def _initialize(rpc: Rpc, *, questions: bool) -> Json:
    reply = await _setup_request(
        rpc,
        "initialize",
        {
            "protocolVersion": _PROTOCOL_VERSION,
            "clientCapabilities": {"elicitation": {"form": {}}} if questions else {},
            "clientInfo": {"name": "zettcode", "version": "1"},
        },
    )
    protocol = reply.get("protocolVersion")
    if type(protocol) is not int or protocol != _PROTOCOL_VERSION:
        raise HarnessUnavailable(
            "unavailable",
            f"This adapter requires Antigravity CLI ACP protocol v{_PROTOCOL_VERSION} "
            f"({_RECOMMENDED_AGY}+ recommended); AGY reported {protocol!r}",
        )
    agent = reply.get("agentInfo")
    if not isinstance(agent, dict) or not _text(agent.get("version")):
        raise HarnessUnavailable(
            "unavailable",
            f"Antigravity CLI did not report a valid ACP agentInfo version ({_RECOMMENDED_AGY}+ recommended)",
        )
    caps = reply.get("agentCapabilities")
    if not isinstance(caps, dict):
        raise HarnessUnavailable("configuration", "AGY did not report ACP capabilities")
    return caps


async def _set(
    rpc: Rpc, vendor_id: str, current: Json, config: str, value: str, *, settled: Settlement | None = None
) -> Json:
    _, options = _controls(current, config)
    if value not in {option.id for option in options}:
        raise HarnessUnavailable("configuration", f"AGY did not offer the requested {config} option")
    reply = await _setup_request(
        rpc, "session/set_config_option", {"sessionId": vendor_id, "configId": config, "value": value}, settled=settled
    )
    if _controls(reply, config)[0] != value:
        raise HarnessUnavailable("configuration", f"AGY did not confirm the requested {config} option")
    return reply


class _Interaction:
    def __init__(self, tool_id: str, version: int) -> None:
        self.tool_id = tool_id
        self.version = version
        self.revoked = False
        self.waiter: asyncio.Task[Any] | None = None

    def revoke(self) -> None:
        self.revoked = True
        if self.waiter is not None:
            self.waiter.cancel()


_MAX_QUEUED_EVENTS = 8192


class _EventQueue:
    """Bounded event queue that coalesces adjacent text/reasoning/usage deltas while waiting."""

    def __init__(self, max_events: int = _MAX_QUEUED_EVENTS) -> None:
        self._max_events = max_events
        self._items: deque[VisibleEvent | EphemeralEvent] = deque()
        self._ready = asyncio.Event()

    def empty(self) -> bool:
        return not self._items

    def put_nowait(self, item: VisibleEvent | EphemeralEvent) -> None:
        if self._items:
            tail = self._items[-1]
            if isinstance(item, AssistantText) and isinstance(tail, AssistantText):
                self._items[-1] = AssistantText(tail.text + item.text)
                return
            if isinstance(item, ReasoningText) and isinstance(tail, ReasoningText):
                self._items[-1] = ReasoningText(tail.text + item.text)
                return
            if isinstance(item, UsageUpdated) and isinstance(tail, UsageUpdated):
                self._items[-1] = item
                return
        if len(self._items) >= self._max_events:
            raise asyncio.QueueFull("AGY event queue exceeded limit")
        self._items.append(item)
        self._ready.set()

    def get_nowait(self) -> VisibleEvent | EphemeralEvent:
        item = self._items.popleft()
        if not self._items:
            self._ready.clear()
        return item

    async def get(self) -> VisibleEvent | EphemeralEvent:
        while not self._items:
            await self._ready.wait()
        return self.get_nowait()


def _nonneg_tokens(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**53 else None


def _parse_agy_usage(raw: object) -> tuple[int, int, int | None, int | None, int | None] | None:
    """Parse ``messages.Usage`` from AGY ACP ``usage_update._meta.antigravity.turnUsage`` or ``PromptResult.usage``.

    In Antigravity CLI's ``usageFromModelUsageStats``, ``inputTokens`` is uncached prompt tokens while
    ``cachedReadTokens`` and ``cachedWriteTokens`` are separate (``totalTokens == inputTokens + cachedReadTokens
    + cachedWriteTokens + outputTokens``) and ``outputTokens`` already includes ``thoughtTokens``. If an ACP
    server ever reports OpenAI-style ``inputTokens`` that already includes ``cachedReadTokens`` (``totalTokens ==
    inputTokens + outputTokens``), detect that exact identity so ``sent`` is never double-counted.
    """
    if not isinstance(raw, dict):
        return None
    raw_in = _nonneg_tokens(raw.get("inputTokens", raw.get("input_tokens")))
    out = _nonneg_tokens(raw.get("outputTokens", raw.get("output_tokens")))
    if raw_in is None or out is None:
        return None
    read = _nonneg_tokens(raw.get("cachedReadTokens", raw.get("cache_read_tokens", raw.get("cached_read_tokens"))))
    write = _nonneg_tokens(raw.get("cachedWriteTokens", raw.get("cache_write_tokens", raw.get("cached_write_tokens"))))
    thought = _nonneg_tokens(raw.get("thoughtTokens", raw.get("thinking_tokens")))
    total = _nonneg_tokens(raw.get("totalTokens", raw.get("total_tokens")))
    read_val = read or 0
    written = write or 0
    if total is not None and (read_val > 0 or written > 0) and total == raw_in + out and read_val + written <= raw_in:
        sent = raw_in
    else:
        sent = raw_in + read_val + written
    if sent >= 2**53:
        return None
    return sent, out, read, write, thought


class _Turn:
    def __init__(self, *, preview_text: bool = False) -> None:
        self.preview_text = preview_text
        self.events = _EventQueue()
        self.active = False
        self.interrupted = False
        self.sent = False
        self.settled = False
        self.cancel_sent = False
        self.cancel_task: asyncio.Task[None] | None = None
        self.cancel_deadline: asyncio.TimerHandle | None = None
        self.calls: dict[str, Json] = {}
        self.versions: dict[str, int] = {}
        self.completed: set[str] = set()
        self.interactions: set[str] = set()
        self.pending: _Interaction | None = None
        self.fragments: list[str] = []
        self.text_size = 0
        self.context_tokens: int | None = None
        self.context_window: int | None = None
        self.input_tokens: int | None = None
        self.output_tokens: int | None = None
        self.cached_input_tokens: int | None = None
        self.cache_creation_tokens: int | None = None
        self.thought_tokens: int | None = None
        self.requests: int | None = None
        self._cache_incomplete = False

    def _add_step_usage(self, parsed: tuple[int, int, int | None, int | None, int | None]) -> None:
        sent, out, read, write, thought = parsed
        next_in = (self.input_tokens or 0) + sent
        next_out = (self.output_tokens or 0) + out
        if next_in >= 2**53 or next_out >= 2**53:
            return
        self.input_tokens = next_in
        self.output_tokens = next_out
        self.requests = (self.requests or 0) + 1
        if read is None:
            self._cache_incomplete = True
            self.cached_input_tokens = None
        elif not self._cache_incomplete:
            next_read = (self.cached_input_tokens or 0) + read
            if next_read <= next_in:
                self.cached_input_tokens = next_read
            else:
                self._cache_incomplete = True
                self.cached_input_tokens = None
        if write is not None:
            next_write = (self.cache_creation_tokens or 0) + write
            if next_write < 2**53:
                self.cache_creation_tokens = next_write
        if thought is not None:
            next_thought = (self.thought_tokens or 0) + thought
            if next_thought < 2**53:
                self.thought_tokens = next_thought

    def revoke(self) -> None:
        self.active = False
        if self.pending is not None:
            self.pending.revoke()

    def settle(self) -> None:
        self.settled = True
        self.revoke()
        if self.cancel_deadline is not None:
            self.cancel_deadline.cancel()

    def update(self, update: Json) -> None:
        kind = update.get("sessionUpdate")
        if kind == "usage_update":
            # Standard ACP usage_update reports context occupancy (used/size); Antigravity CLI also attaches
            # incremental per-step token and cache counters under _meta.antigravity.turnUsage.
            updated = False
            used, size = update.get("used"), update.get("size")
            if type(used) is type(size) is int and 0 <= used < 2**53 and 0 < size < 2**53:
                self.context_tokens, self.context_window = used, size
                updated = True
            meta = _object(update.get("_meta"))
            agy_meta = _object(meta.get("antigravity"))
            step_usage = _parse_agy_usage(agy_meta.get("turnUsage") or update.get("turnUsage"))
            if step_usage is not None:
                self._add_step_usage(step_usage)
                updated = True
            if updated and self.preview_text:
                self.events.put_nowait(
                    UsageUpdated(
                        context_tokens=self.context_tokens,
                        context_window=self.context_window,
                        input_tokens=self.input_tokens,
                        output_tokens=self.output_tokens,
                        cached_input_tokens=self.cached_input_tokens,
                    )
                )
            return
        if kind == "agent_message_chunk":
            content = update.get("content")
            if (
                isinstance(content, dict)
                and content.get("type") == "text"
                and isinstance(text := content.get("text"), str)
                and text
            ):
                self.text_size += len(text)
                if self.text_size > 4 * 1024 * 1024:
                    raise ValueError("AGY text exceeds turn limit")
                self.fragments.append(text)
                self.events.put_nowait(AssistantText(text))
            return
        if kind == "agent_thought_chunk":
            content = update.get("content")
            if (
                isinstance(content, dict)
                and content.get("type") == "text"
                and isinstance(text := content.get("text"), str)
                and text
            ):
                self.text_size += len(text)
                if self.text_size > 4 * 1024 * 1024:
                    raise ValueError("AGY text exceeds turn limit")
                self.events.put_nowait(ReasoningText(text))
            return
        if kind == "plan":
            entries = update.get("entries")
            if isinstance(entries, list):
                items: list[tuple[str, str]] = []
                for entry in entries[:200]:
                    if isinstance(entry, dict) and isinstance(content := entry.get("content"), str):
                        text = content.strip()[:1024]
                        if not text:
                            continue
                        self.text_size += len(text)
                        if self.text_size > 4 * 1024 * 1024:
                            raise ValueError("AGY text exceeds turn limit")
                        raw_status = entry.get("status")
                        norm = raw_status if raw_status in ("pending", "in_progress", "completed") else "pending"
                        items.append((norm, text))
                self.events.put_nowait(PlanUpdate(tuple(items)))
            return
        if kind not in ("tool_call", "tool_call_update") or not _text(ident := update.get("toolCallId")):
            return
        if ident in self.completed:
            return
        previous = self.calls.get(ident)
        status = update.get("status")
        if previous is None:
            if kind != "tool_call":
                # Update-only records cannot establish an approval scope. They can still contradict
                # a previously unseen elicitation identity or establish that the call is already over.
                if ident not in self.versions and len(self.versions) >= 1024:
                    raise ValueError("AGY tool call limit exceeded")
                self.versions[ident] = self.versions.get(ident, -1) + 1
                if status in ("completed", "failed", "cancelled"):
                    self.completed.add(ident)
                if self.pending is not None and self.pending.tool_id == ident:
                    self.pending.revoke()
                return
            if ident not in self.versions and len(self.versions) >= 1024:
                raise ValueError("AGY tool call limit exceeded")
            self.calls[ident] = dict(update)
            self.versions[ident] = self.versions.get(ident, -1) + 1
            if self.pending is not None and self.pending.tool_id == ident:
                self.pending.revoke()
            name = update.get("name", update.get("title"))
            args = update.get("rawInput")
            self.events.put_nowait(
                ToolCall(ident, name if _text(name) else "AGY tool", deepcopy(args) if isinstance(args, dict) else {})
            )
        else:
            merged = {**previous, **update}
            if (
                _scope(previous) != _scope(merged)
                or kind == "tool_call"
                or ("status" in update and status not in ("pending", "in_progress"))
            ):
                self.versions[ident] += 1
                if self.pending is not None and self.pending.tool_id == ident:
                    self.pending.revoke()
            self.calls[ident] = merged
            if kind == "tool_call_update" and status not in ("completed", "failed", "cancelled"):
                raw_title = update.get("title")
                updated_title = raw_title if _text(raw_title) and raw_title != previous.get("title") else None
                updated_status = (
                    status if isinstance(status, str) and status and status != previous.get("status") else None
                )
                raw_args = update.get("rawInput")
                updated_args = (
                    deepcopy(raw_args) if isinstance(raw_args, dict) and raw_args != previous.get("rawInput") else None
                )
                if updated_title is not None or updated_status is not None or updated_args is not None:
                    self.events.put_nowait(
                        ToolUpdate(ident, title=updated_title, status=updated_status, arguments=updated_args)
                    )
        if status in ("completed", "failed", "cancelled"):
            if self.pending is not None and self.pending.tool_id == ident:
                self.pending.revoke()
            self.completed.add(ident)
            content = update.get("content")
            parts: list[str] = []
            if isinstance(content, list):
                for item in content:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "content":
                        block = item.get("content")
                        if (
                            isinstance(block, dict)
                            and block.get("type") == "text"
                            and isinstance(text := block.get("text"), str)
                        ):
                            parts.append(text)
                    elif item.get("type") == "diff" and isinstance(path := item.get("path"), str):
                        old_text = item.get("oldText")
                        new_text = item.get("newText")
                        if isinstance(new_text, str) and (old_text is None or isinstance(old_text, str)):
                            diff_lines = list(
                                difflib.unified_diff(
                                    (old_text or "").splitlines(keepends=True),
                                    new_text.splitlines(keepends=True),
                                    fromfile=f"a/{path}",
                                    tofile=f"b/{path}",
                                    n=3,
                                )
                            )
                            parts.append("".join(diff_lines).rstrip("\n") if diff_lines else f"Updated {path}")
                        else:
                            parts.append(f"Updated {path}")
            self.events.put_nowait(
                ToolOutcome(
                    ident,
                    "\n".join(parts)[:32768] if parts else None,
                    error=status == "failed",
                    cancelled=status == "cancelled",
                )
            )


class AgyConversation(Conversation):
    def __init__(self, options: OpenOptions, binary: str, env: dict[str, str]) -> None:
        self.options = options
        self.binary = binary
        self.env = env
        self.vendor_id = options.resume_handle if options.resuming else None
        self.rpc: Rpc | None = None
        self.bridge: McpBridge | None = None
        self.connection: AsyncExitStack | None = None
        self.current: _Turn | None = None
        self._poisoned = False
        self._configured = False
        self._confirmed_model: str | None = None
        self._efforts = EffortOptions()
        self._available_commands: tuple[HarnessCommand, ...] = ()
        self._connection_seen: set[int | str] = set()
        self._interaction_serial = 0
        self._had_turns = False
        # Full access is a host-side property of this open ACP connection only; never saved on resume.
        self._full_access = False

    @property
    def resume_handle(self) -> str | None:
        return self.vendor_id

    @property
    def confirmed_model(self) -> str | None:
        return self._confirmed_model

    @property
    def confirmed_effort(self) -> str | None:
        return self.efforts.current

    @property
    def efforts(self) -> EffortOptions:
        return self._efforts

    @property
    def available_commands(self) -> tuple[HarnessCommand, ...]:
        return self._available_commands

    async def reconfigure(self, *, model: str | None, effort: str | None) -> bool:
        if (
            self.current is not None
            or self._poisoned
            or self._needs_reconnect()
            or self.rpc is None
            or self.vendor_id is None
        ):
            return False
        if effort is None and self.options.effort is not None:
            return False
        target_model = self.options.model if model is None else model
        if (
            target_model == self._confirmed_model
            and target_model == self.options.model
            and (effort is None or (effort == self.confirmed_effort and effort == self.options.effort))
        ):
            return True
        prev_options = self.options
        self._configured = False
        self.options = replace(self.options, model=target_model, effort=effort)
        try:
            reply: Json | None = None
            if target_model is not None and target_model != self._confirmed_model:
                reply = await _setup_request(
                    self.rpc,
                    "session/set_config_option",
                    {"sessionId": self.vendor_id, "configId": "model", "value": target_model},
                )
                if _controls(reply, "model")[0] != target_model:
                    raise HarnessUnavailable("configuration", "AGY did not confirm the requested model")
            if effort is not None and (reply is not None or effort != self.confirmed_effort):
                if reply is not None:
                    reply = await _set(self.rpc, self.vendor_id, reply, "thought_level", effort)
                else:
                    reply = await _setup_request(
                        self.rpc,
                        "session/set_config_option",
                        {"sessionId": self.vendor_id, "configId": "thought_level", "value": effort},
                    )
                    if _controls(reply, "thought_level")[0] != effort:
                        raise HarnessUnavailable("configuration", "AGY did not confirm the requested thought_level")
            if reply is None:
                self._configured = True
                return True

            def watch_settings(result: Json | None) -> None:
                if result is not None and self._settings_match(result):
                    self._read_selection(result)
                    self._configured = True

            if _controls(reply, "mode")[0] != "auto":
                await _set(self.rpc, self.vendor_id, reply, "mode", "auto", settled=watch_settings)
            elif self._settings_match(reply):
                self._read_selection(reply)
                self._configured = True
            if not self._configured or self._poisoned:
                raise HarnessUnavailable("configuration", "AGY did not preserve the requested settings")
            return True
        except BaseException as exc:
            self.options = prev_options
            self._poisoned = True
            try:
                await self.stop()
            except BaseException:
                pass
            if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            return False

    async def set_model(self, model: str) -> bool:
        return await self.reconfigure(model=model, effort=self.options.effort)

    async def set_effort(self, effort: str | None) -> bool:
        return await self.reconfigure(model=self.options.model, effort=effort)

    def _handle(self, method: str, params: Json, rid: int | str | None) -> Json | Answer | None:
        turn = self.current
        same_session = self.vendor_id is not None and params.get("sessionId") == self.vendor_id
        if rid is None:
            if method == "session/update" and same_session and isinstance(update := params.get("update"), dict):
                if update.get("sessionUpdate") == "available_commands_update":
                    self._available_commands = _parse_acp_commands(update.get("availableCommands"))
                if self._configured:
                    match update.get("sessionUpdate"):
                        case "current_mode_update" if update.get("currentModeId") != "auto":
                            self._poisoned = True
                            raise ValueError("AGY left Auto")
                        case "config_option_update":
                            if not self._settings_match(update):
                                self._poisoned = True
                                raise ValueError("AGY changed the configured settings")
                            before = self._confirmed_model
                            self._read_selection(update)
                            if turn is not None and before != self._confirmed_model:
                                turn.context_tokens = turn.context_window = None
                if turn is not None and turn.active:
                    turn.update(update)
            return None
        if method == "session/request_permission":
            call = _object(params.get("toolCall"))
            tool_id = call.get("toolCallId")
            deny = _CANCELLED
        elif method == "elicitation/create":
            tool_id = params.get("toolCallId")
            deny = _DECLINE
        else:
            return None
        if rid in self._connection_seen or len(self._connection_seen) >= _MAX_CONNECTION_SEEN:
            return deny
        self._connection_seen.add(rid)
        if (
            turn is None
            or not turn.active
            or not same_session
            or not _text(tool_id)
            or tool_id in turn.completed
            or tool_id in turn.interactions
        ):
            return deny
        # Consume each tool identity even when it is refused. Retries must not reopen an Inbox request.
        turn.interactions.add(tool_id)
        if turn.pending is not None:
            return deny
        self._interaction_serial += 1
        request_id = f"agy:{self._interaction_serial}"
        observed = turn.calls.get(tool_id)
        if method == "session/request_permission":
            parsed = approval(request_id, self.options.session_id, params)
            if parsed is None:
                return deny
            request, allow, reject = parsed
            rejected = {"outcome": {"outcome": "selected", "optionId": reject}}
            if (
                observed is None
                or observed.get("status") not in ("pending", "in_progress")
                or not _approval_scope_matches(observed, call, params)
            ):
                return rejected
            if self._full_access:
                # The host confirmed Full access for this connection: allow without another review,
                # but only after the same exact scope checks above.
                return {"outcome": {"outcome": "selected", "optionId": allow}}
            auto_review = _antigravity_review(params.get("_meta"))
            bridge = self.bridge
            if (
                bridge is not None
                and bridge.is_active_message_tool(request.action)
                and auto_review is not None
                and auto_review.get("decision") == "escalated"
                and _object(auto_review.get("trigger")).get("type") == "default_fallback"
            ):
                # The bridge already grants this session this exact broker capability. Do not override
                # explicit vendor policy or extend the exception to other tools or MCP servers.
                async def approve_message() -> ApprovalDecision:
                    return (
                        ApprovalDecision.ALLOW_ONCE
                        if bridge.is_active_message_tool(request.action)
                        else ApprovalDecision.DENY
                    )

                invoke: Callable[[], Awaitable[ApprovalDecision]] = approve_message
            else:
                handler = self.options.request_approval
                if handler is None:
                    return rejected

                async def ask() -> ApprovalDecision:
                    return await handler(request)

                invoke = ask
            return self._bind(
                turn,
                tool_id,
                invoke,
                lambda answer: self._approval_result(answer, allow, rejected),
                rejected,
            )
        form = question(request_id, self.options.session_id, params)
        question_handler = self.options.request_question
        # Native form RPC carries its own tool identity and schema and can precede the tool stream.
        # If there is contradictory stream evidence, or no explicit RPC identity, don't show it.
        if form is None or question_handler is None:
            return deny
        if observed is None and tool_id in turn.versions:
            return deny  # An update-only record does not identify a native question tool.
        if observed is not None and (
            observed.get("name") != "ask_question" or observed.get("status") not in ("pending", "in_progress")
        ):
            return deny
        return self._bind(turn, tool_id, lambda: question_handler(form.request), form.answer, deny)

    def _approval_result(self, answer: Any, allow: str, rejected: Json) -> Json:
        # Only the exact parsed vendor options are ever selected; unknown answers fail closed.
        if answer is ApprovalDecision.ALLOW_ONCE:
            return {"outcome": {"outcome": "selected", "optionId": allow}}
        if answer is ApprovalDecision.FULL:
            # Widen this ACP connection only; a resume opens a fresh conversation at vendor Auto.
            self._full_access = True
            return {"outcome": {"outcome": "selected", "optionId": allow}}
        return rejected

    def _bind(
        self,
        turn: _Turn,
        tool_id: str,
        invoke: Callable[[], Awaitable[Any]],
        encode: Callable[[Any], Json],
        deny: Json,
    ) -> Answer:
        binding = turn.pending = _Interaction(tool_id, turn.versions.get(tool_id, -1))

        def live() -> bool:
            return (
                self.current is turn
                and turn.active
                and turn.pending is binding
                and not binding.revoked
                and tool_id not in turn.completed
                and turn.versions.get(tool_id, -1) == binding.version
            )

        async def wait() -> Json:
            if not live():
                return deny
            binding.waiter = asyncio.current_task()
            try:
                answer = await invoke()
                return encode(answer) if live() else deny
            except (Exception, asyncio.CancelledError):
                return deny
            finally:
                binding.waiter = None

        def release() -> None:
            if turn.pending is binding:
                turn.pending = None

        return Answer(wait, release)

    def _settings_match(self, value: Json) -> bool:
        return all(
            requested is None or _controls(value, field)[0] == requested
            for field, requested in self._settings().items()
        )

    def _settings(self) -> dict[str, str | None]:
        return {"model": self.options.model, "thought_level": self.options.effort, "mode": "auto"}

    def _read_selection(self, value: Json) -> None:
        self._confirmed_model = _controls(value, "model")[0]
        effort, choices = _controls(value, "thought_level")
        self._efforts = EffortOptions(tuple(EffortOption(choice.id, choice.label) for choice in choices), effort)

    async def start(self) -> None:
        stack = AsyncExitStack()
        self._connection_seen.clear()
        self._configured = False
        self._full_access = False
        try:
            bridge = None
            if self.options.tools:
                try:
                    bridge = await McpBridge(self.options.tools).__aenter__()
                    stack.push_async_callback(_revoke_bridge, bridge)
                except OSError as exc:
                    raise HarnessUnavailable("permission", "Cannot open the private AGY MCP bridge") from exc
            rpc = await stack.enter_async_context(connect(self.binary, self.options.workspace, self.env, self._handle))
            caps = await _initialize(rpc, questions=self.options.request_question is not None)
            servers = [] if bridge is None else [bridge.server]
            params: Json = {"cwd": str(self.options.workspace), "mcpServers": servers}
            antigravity: Json = {}
            if bridge is not None:
                antigravity["eagerMcpServers"] = [servers[0]["name"]]
            if self.vendor_id is None and self.options.instructions:
                antigravity["systemPrompt"] = {"append": self.options.instructions}
            if antigravity:
                params["_meta"] = {"antigravity": antigravity}
            if self.vendor_id is None:
                opening = await _setup_request(rpc, "session/new", params)
                vendor_id = opening.get("sessionId")
                if not _text(vendor_id):
                    raise HarnessUnavailable("connection", "AGY did not give the new conversation an ID")
                self.vendor_id = vendor_id
            else:
                if not isinstance(_object(caps.get("sessionCapabilities")).get("resume"), dict):
                    raise HarnessUnavailable("configuration", "AGY did not advertise exact session resume")
                opening = await _setup_request(rpc, "session/resume", {**params, "sessionId": self.vendor_id})
                if opening.get("sessionId", self.vendor_id) != self.vendor_id:
                    raise HarnessUnavailable("connection", "AGY changed the saved conversation ID")
            # Re-apply every selected setting in order; AGY resets mode on fresh-process resume.
            settings = self._settings()
            for field in ("model", "thought_level"):
                if (requested := settings[field]) is not None:
                    opening = await _set(rpc, self.vendor_id, opening, field, requested)

            def watch_settings(result: Json | None) -> None:
                # Install the baseline before the reader can consume a subsequent configuration update.
                if result is not None and self._settings_match(result):
                    self._read_selection(result)
                    self._configured = True

            await _set(rpc, self.vendor_id, opening, "mode", "auto", settled=watch_settings)
            if not self._configured or self._poisoned:
                raise HarnessUnavailable("configuration", "AGY did not preserve the requested settings")
        except BaseException:
            await stack.aclose()
            raise
        self.rpc, self.bridge, self.connection = rpc, bridge, stack

    def _needs_reconnect(self) -> bool:
        if self.rpc is not None and self.rpc.closed:
            return True
        if self.bridge is not None and not getattr(self.bridge, "alive", True):
            return True
        return self.connection is not None and self.rpc is None

    async def stop(self) -> None:
        stack, self.connection = self.connection, None
        rpc, self.rpc = self.rpc, None
        bridge, self.bridge = self.bridge, None
        self._full_access = False
        try:
            if bridge is not None:
                await _revoke_bridge(bridge)
            if rpc is not None and not rpc.closed and self.vendor_id is not None and not self._poisoned:
                try:
                    await asyncio.wait_for(rpc.request("session/close", {"sessionId": self.vendor_id}), _CLOSE_TIMEOUT)
                except RpcError as exc:
                    suffix = f": {exc.message}" if exc.message else ""
                    raise HarnessUnavailable("connection", f"AGY did not close its conversation{suffix}") from exc
                except asyncio.TimeoutError as exc:
                    raise HarnessUnavailable("connection", "AGY did not close its conversation") from exc
        finally:
            if stack is not None:
                await stack.aclose()

    async def close(self) -> None:
        await self.stop()

    async def _cancel(self, turn: _Turn, rpc: Rpc, vendor_id: str) -> None:
        if not turn.settled:

            def sent() -> None:
                turn.cancel_sent = True
                turn.cancel_deadline = asyncio.get_running_loop().call_later(_CANCEL_TIMEOUT, rpc.abort)

            await rpc.notify("session/cancel", {"sessionId": vendor_id}, sent=sent)
        if self.bridge is not None:
            await _revoke_bridge(self.bridge)

    async def interrupt(self) -> None:
        turn, rpc = self.current, self.rpc
        if turn is None or turn.settled:
            return
        turn.interrupted = True
        turn.revoke()
        if self.bridge is not None:
            self.bridge.disarm()
        if turn.sent and rpc is not None and self.vendor_id is not None:
            if turn.cancel_task is None:
                turn.cancel_task = asyncio.create_task(self._cancel(turn, rpc, self.vendor_id))
            await asyncio.shield(turn.cancel_task)

    async def turn(self, prompt: Prompt) -> AsyncIterator[TurnEvent]:
        if self.current is not None or self._poisoned:
            raise HarnessUnavailable("connection", "The AGY connection is busy or cannot continue")
        self._had_turns = True
        turn = self.current = _Turn(preview_text=self.options.preview_text)
        pending: asyncio.Task[Json] | None = None
        event: asyncio.Task[VisibleEvent | EphemeralEvent] | None = None
        end: TurnEnd
        keep_alive = False
        try:
            if self._needs_reconnect():
                await self.stop()
                await self.start()
            elif self.rpc is None:
                await self.start()
            assert self.rpc is not None and self.vendor_id is not None
            rpc, sid = self.rpc, self.vendor_id

            def sent() -> None:
                turn.sent = turn.active = True
                if self.bridge is not None:
                    self.bridge.arm()

            def settled(_result: Json | None) -> None:
                turn.settle()
                if self.bridge is not None:
                    self.bridge.disarm()

            async def submit() -> Json:
                # A stop arriving before this task is scheduled must not send a prompt or cancel another RPC.
                if turn.interrupted:
                    settled(None)
                    return {}
                parts = [{"type": "text", "text": prompt.text}]
                parts.extend({"type": "image", "mimeType": i.media_type, "data": i.data} for i in prompt.images)
                return await rpc.request(
                    "session/prompt", {"sessionId": sid, "prompt": parts}, sent=sent, settled=settled
                )

            pending = asyncio.create_task(submit())
            while not pending.done():
                event = asyncio.create_task(turn.events.get())
                await asyncio.wait((event, pending), return_when=asyncio.FIRST_COMPLETED)
                if event.done():
                    yield event.result()
                else:
                    event.cancel()
                    await asyncio.gather(event, return_exceptions=True)
                event = None
            reply = pending.result()
            if turn.cancel_task is not None:
                await asyncio.shield(turn.cancel_task)
            if not turn.sent and turn.interrupted:
                end = TurnEnd(interrupted=True, stop_reason="cancelled")
            else:
                reason = reply.get("stopReason")
                if turn.cancel_sent and reason != "cancelled":
                    raise HarnessUnavailable("connection", "AGY did not acknowledge cancellation")
                if reason not in ("end_turn", "cancelled", "max_tokens", "max_turn_requests", "refusal"):
                    raise HarnessUnavailable("connection", "AGY returned an unknown turn termination")
                while not turn.events.empty():
                    yield turn.events.get_nowait()
                if turn.input_tokens is None and turn.output_tokens is None:
                    fallback_usage = _parse_agy_usage(reply.get("usage"))
                    if fallback_usage is not None:
                        turn._add_step_usage(fallback_usage)
                end = TurnEnd(
                    text="".join(turn.fragments) or None,
                    error="AGY refused the request" if reason == "refusal" else None,
                    error_kind="permission" if reason == "refusal" else None,
                    interrupted=reason == "cancelled",
                    telemetry=TurnTelemetry(
                        model=self.confirmed_model,
                        effort=self.confirmed_effort,
                        context_tokens=turn.context_tokens,
                        context_window=turn.context_window,
                        input_tokens=turn.input_tokens,
                        cached_input_tokens=turn.cached_input_tokens,
                        output_tokens=turn.output_tokens,
                        requests=turn.requests,
                        cache_creation_input_tokens=turn.cache_creation_tokens,
                        reasoning_output_tokens=turn.thought_tokens,
                    ),
                    stop_reason=reason,
                )
            keep_alive = (
                not self._poisoned
                and not turn.interrupted
                and not turn.cancel_sent
                and turn.cancel_task is None
                and turn.settled
                and not end.interrupted
                and not end.conversation_closed
                and self.rpc is not None
                and not self.rpc.closed
                and (
                    self.bridge is None
                    or (not getattr(self.bridge, "busy", False) and getattr(self.bridge, "alive", True))
                )
            )
        except RpcError as exc:
            self._poisoned = True
            suffix = f": {exc.message}" if exc.message else ""
            if exc.code == -32000:
                raise HarnessUnavailable(
                    "authentication", f"Antigravity CLI needs its existing local login{suffix}"
                ) from exc
            raise HarnessUnavailable("connection", f"AGY rejected the prompt{suffix}") from exc
        except BaseException:
            self._poisoned = True
            raise
        finally:
            turn.settle()
            if self.bridge is not None:
                self.bridge.disarm()
            tasks = [task for task in (pending, event, turn.cancel_task) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            try:
                # Keep the live vendor connection across normal turns; retire it on error, interruption or close.
                async def cleanup() -> None:
                    await asyncio.gather(*tasks, return_exceptions=True)
                    if not keep_alive:
                        await self.stop()

                closing = asyncio.create_task(cleanup())
                cancelled = False
                while not closing.done():
                    try:
                        await asyncio.shield(closing)
                    except asyncio.CancelledError:
                        cancelled = True
                closing.result()
                if cancelled:
                    raise asyncio.CancelledError
            except BaseException:
                self._poisoned = True
                raise
            finally:
                self.current = None
        yield end


def _clean_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or any(category(char).startswith("C") for char in text):
        return ""
    return text


def _parse_acp_commands(raw: object) -> tuple[HarnessCommand, ...]:
    if not isinstance(raw, list):
        return ()
    found: dict[str, HarnessCommand] = {}
    for row in raw:
        if not isinstance(row, dict):
            continue
        raw_name = _clean_text(row.get("name"))
        if not raw_name:
            continue
        name = raw_name if raw_name.startswith("/") else f"/{raw_name}"
        if len(name) < 2 or any(char.isspace() for char in name):
            continue
        description = _clean_text(row.get("description"))
        hint = _clean_text(_object(row.get("input")).get("hint"))
        found.setdefault(name, HarnessCommand(name, description, hint))
    return tuple(found.values())


async def _probe_acp_session(workspace: Path, *, wait_commands: bool) -> HarnessCatalog:
    """Open one ephemeral ACP session, read models and optional commands, and close it."""
    binary, env = _launch()
    by_session: dict[str, tuple[HarnessCommand, ...]] = {}
    target_sid: str | None = None
    ready = asyncio.Event()

    def handle(method: str, params: Json, rid: str | int | None) -> Json | None:
        if (
            wait_commands
            and rid is None
            and method == "session/update"
            and isinstance(update := params.get("update"), dict)
            and update.get("sessionUpdate") == "available_commands_update"
        ):
            event_sid = params.get("sessionId")
            if _text(event_sid):
                by_session[event_sid] = _parse_acp_commands(update.get("availableCommands"))
                if target_sid is not None and event_sid == target_sid:
                    ready.set()
            return None
        if method == "session/request_permission":
            return _CANCELLED
        return _DECLINE if method == "elicitation/create" else None

    async with connect(binary, workspace, env, handle) as rpc:
        await _initialize(rpc, questions=False)
        result = await _setup_request(rpc, "session/new", {"cwd": str(workspace), "mcpServers": []})
        sid = result.get("sessionId")
        if not _text(sid):
            return HarnessCatalog()
        target_sid = sid
        if sid in by_session:
            ready.set()
        try:
            models = (
                _controls(result, "model")[1] if "auto" in {item.id for item in _controls(result, "mode")[1]} else ()
            )
            if wait_commands and not ready.is_set():
                try:
                    await asyncio.wait_for(ready.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass
            return HarnessCatalog(models=models, input=HarnessInputCatalog(commands=by_session.get(sid, ())))
        finally:
            await _setup_request(rpc, "session/close", {"sessionId": sid})


async def discover_catalog(workspace: Path) -> HarnessCatalog:
    """Read AGY's models and ACP commands in a single probe session."""
    return await _probe_acp_session(workspace, wait_commands=True)


async def discover_input(workspace: Path) -> HarnessInputCatalog:
    """Read AGY's ACP ``available_commands_update`` for a workspace without running a prompt."""
    return (await _probe_acp_session(workspace, wait_commands=True)).input


async def discover_models(workspace: Path) -> tuple[HarnessModel, ...]:
    """Read AGY's model catalog without running a prompt."""
    return (await _probe_acp_session(workspace, wait_commands=False)).models


def _parse_iso_epoch(raw: object) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        ts = float(raw)
        return ts if isfinite(ts) and ts > 0 else None
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    ts = parsed.timestamp()
    return ts if isfinite(ts) and ts > 0 else None


def _agy_bucket_used_percent(bucket: Json) -> float | None:
    rem_frac = bucket.get("remaining_fraction")
    if isinstance(rem_frac, (int, float)) and not isinstance(rem_frac, bool) and isfinite(float(rem_frac)):
        return max(0.0, min(100.0, (1.0 - float(rem_frac)) * 100.0))
    rem_pct = bucket.get("remaining_percentage")
    if isinstance(rem_pct, (int, float)) and not isinstance(rem_pct, bool) and isfinite(float(rem_pct)):
        return max(0.0, min(100.0, 100.0 - float(rem_pct)))
    used_pct = bucket.get("used_percentage")
    if isinstance(used_pct, (int, float)) and not isinstance(used_pct, bool) and isfinite(float(used_pct)):
        return max(0.0, min(100.0, float(used_pct)))
    return None


def _classify_agy_window(bucket: Json) -> str | None:
    window = _clean_text(bucket.get("window")).lower()
    if window in ("5h", "five_hour", "5-hour"):
        return "5h"
    if window in ("weekly", "7d", "seven_day", "week"):
        return "weekly"
    hint = f"{_clean_text(bucket.get('id'))} {_clean_text(bucket.get('name'))}".lower()
    if "5h" in hint or "five hour" in hint or "5-hour" in hint:
        return "5h"
    if "weekly" in hint or "7d" in hint or "seven day" in hint:
        return "weekly"
    return None


def _parse_agy_quota(payload: object) -> HarnessQuota | None:
    if not isinstance(payload, dict):
        return None
    status = payload.get("status")
    if isinstance(status, str) and status.upper() not in ("SUCCESS", "OK"):
        return None
    data: Json = {}
    command = payload.get("command")
    if isinstance(command, dict) and isinstance(command.get("data"), dict):
        data = command["data"]
    elif isinstance(payload.get("data"), dict):
        data = payload["data"]
    elif isinstance(payload.get("groups"), list):
        data = payload
    raw_groups = data.get("groups")
    if not isinstance(raw_groups, list):
        return None
    plan = _clean_text(data.get("plan_name") or payload.get("plan_name")) or None
    groups: list[QuotaGroup] = []
    for item in raw_groups:
        if not isinstance(item, dict):
            continue
        group_name = _clean_text(item.get("name")) or AGY.title
        raw_buckets = item.get("buckets")
        if not isinstance(raw_buckets, list):
            continue
        five_hour: QuotaWindow | None = None
        weekly: QuotaWindow | None = None
        for bucket in raw_buckets:
            if not isinstance(bucket, dict) or bucket.get("disabled") is True:
                continue
            kind = _classify_agy_window(bucket)
            if kind is None:
                continue
            used = _agy_bucket_used_percent(bucket)
            if used is None:
                continue
            resets_at = _parse_iso_epoch(bucket.get("reset_time"))
            win_status = "rejected" if used >= 100.0 else ("warning" if used >= 80.0 else "allowed")
            if kind == "5h" and five_hour is None:
                five_hour = QuotaWindow("5h", "5h", used, resets_at=resets_at, status=win_status)
            elif kind == "weekly" and weekly is None:
                weekly = QuotaWindow("weekly", "7d", used, resets_at=resets_at, status=win_status)
        if five_hour is not None or weekly is not None:
            groups.append(QuotaGroup(name=group_name, five_hour=five_hour, weekly=weekly))
    if not groups:
        return None
    return HarnessQuota(harness=AGY.id, title=AGY.title, plan=plan, groups=tuple(groups))


async def discover_quota(workspace: Path) -> HarnessQuota | None:
    """Query ``agy usage --json`` for 5-hour and weekly account quota when signed in."""
    try:
        binary, env = _launch()
    except HarnessUnavailable:
        return None
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            binary,
            "usage",
            "--json",
            cwd=str(workspace) if workspace.is_dir() else None,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.5)
    except BaseException as exc:
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError, OSError):
                proc.kill()
            with suppress(Exception):
                await asyncio.shield(proc.wait())
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
            raise
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            return HarnessQuota(harness=AGY.id, title=AGY.title, groups=())
        return None
    if proc.returncode != 0 or not stdout:
        return None
    try:
        parsed = json.loads(stdout.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None
    return _parse_agy_quota(parsed)


class AgyHarness(Harness):
    id = AGY.id
    title = AGY.title
    capabilities = AGY.capabilities

    @asynccontextmanager
    async def open(self, options: OpenOptions) -> AsyncIterator[AgyConversation]:
        if not options.vendor_managed_tools:
            raise HarnessUnavailable("permission", "AGY requires its vendor-managed Auto mode")
        if (options.resuming and not _text(options.resume_handle)) or (options.has_turns and not options.resuming):
            raise HarnessUnavailable("configuration", "Cannot resume AGY without its exact vendor conversation ID")
        conversation = AgyConversation(options, *_launch())
        await conversation.start()
        try:
            yield conversation
        finally:
            # An idle open (no turns run) must preserve its settings through close for readback to count.
            closing_idle = conversation.rpc is not None and not conversation._had_turns
            await conversation.close()
        if closing_idle and conversation._poisoned:
            raise HarnessUnavailable("configuration", "AGY did not preserve the requested settings through close")
