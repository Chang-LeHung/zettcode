"""Translate only supported Claude SDK escalations, without changing vendor permissions."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import deque
from math import isfinite
from pathlib import Path
from typing import Any

from claude_agent_sdk.types import (
    PermissionResult,
    PermissionResultAllow,
    PermissionResultDeny,
    PermissionUpdate,
    ToolPermissionContext,
)

from zettcode.harness import ApprovalDecision, ApprovalHandler, ApprovalRequest

# Keep specialized scope checks for foreground file and shell tools. Other tools use literal review.
_SCOPED_TOOLS = frozenset({"Read", "Edit", "Write", "Bash"})
_BASH_KNOWN_KEYS = frozenset({"command", "description", "timeout", "run_in_background", "dangerouslyDisableSandbox"})
_PRIORITY_INPUT_KEYS = ("file_path", "command", "path", "description", "run_in_background")
_PROMPT_METADATA = ("blocked_path", "title", "display_name", "description", "decision_reason")
_TIMEOUT = 300.0
_DETAILS_LIMIT = 4096
_MAX_INPUT_NODES = 100_000
_MAX_INPUT_CHARS = 10 * 1024 * 1024


def _json_value(value: Any, node_budget: list[int], char_budget: list[int], depth: int = 0) -> bool:
    # Do not let json.dumps silently coerce an SDK input (e.g. tuples, integer keys, or NaN).
    if depth > 32 or node_budget[0] <= 0:
        return False
    node_budget[0] -= 1
    if type(value) is dict:
        return len(value) <= node_budget[0] and all(
            type(key) is str
            and _json_value(key, node_budget, char_budget, depth + 1)
            and _json_value(item, node_budget, char_budget, depth + 1)
            for key, item in value.items()
        )
    if type(value) is list:
        return len(value) <= node_budget[0] and all(
            _json_value(item, node_budget, char_budget, depth + 1) for item in value
        )
    if type(value) is str:
        char_budget[0] -= len(value)
        if char_budget[0] < 0:
            return False
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True
    if type(value) is float:
        return isfinite(value)
    if type(value) is int:
        return value.bit_length() <= _DETAILS_LIMIT
    return value is None or type(value) is bool


def _text(value: object, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit and bool(value.strip()) and "\0" not in value


def _nonempty_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _resolve_path(path: object) -> Path | None:
    if not isinstance(path, str) or not _text(path, _DETAILS_LIMIT):
        return None
    target = Path(path)
    if not target.is_absolute():
        return None
    try:
        return target.resolve()
    except (OSError, RuntimeError):
        return None


def _file_input(name: str, arguments: dict[str, Any]) -> bool:
    if name == "Read":
        return arguments.keys() <= {"file_path", "offset", "limit"} and all(
            type(arguments[key]) is int and arguments[key] > 0 for key in ("offset", "limit") if key in arguments
        )
    if name == "Write":
        return (
            arguments.keys() == {"file_path", "content"}
            and isinstance(content := arguments["content"], str)
            and "\0" not in content
        )
    if name == "Edit":
        return (
            arguments.keys() <= {"file_path", "old_string", "new_string", "replace_all"}
            and _nonempty_text(arguments.get("old_string"))
            and isinstance(new := arguments.get("new_string"), str)
            and "\0" not in new
            and type(arguments.get("replace_all", False)) is bool
        )
    return False


def _bash_input(arguments: dict[str, Any]) -> bool:
    # Review the command as supplied by Claude, not a parsed subset. Do not approve explicit
    # sandbox overrides in this turn-scoped foreground review; run_in_background and extra
    # benign parameters are routed to the operator with explicit scope details.
    return (
        _nonempty_text(arguments.get("command"))
        and ("description" not in arguments or _nonempty_text(arguments["description"]))
        and ("timeout" not in arguments or type(arguments["timeout"]) is int and arguments["timeout"] > 0)
        and type(arguments.get("run_in_background", False)) is bool
        and arguments.get("dangerouslyDisableSandbox", False) is False
    )


def _json_len(value: str) -> int:
    return len(json.dumps(value, ensure_ascii=True))


def _truncate_string(value: str, max_json_chars: int) -> str:
    if _json_len(value) <= max_json_chars:
        return value
    chars = len(value)
    num_bytes = len(value.encode("utf-8"))
    marker = f"... [truncated; {chars} chars, {num_bytes} bytes]"
    if _json_len(marker) > max_json_chars:
        marker = f"[truncated; {chars}c/{num_bytes}B]"
        if _json_len(marker) > max_json_chars:
            return "[...]"
        return marker
    head = value[:max_json_chars]
    lo, hi = 0, len(head)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _json_len(head[:mid] + marker) <= max_json_chars:
            lo = mid
        else:
            hi = mid - 1
    return head[:lo] + marker


def _count_long_strings(value: Any, threshold: int) -> int:
    if type(value) is str:
        return 1 if len(value) > threshold or _json_len(value) > threshold else 0
    if type(value) is dict:
        return sum(_count_long_strings(item, threshold) for item in value.values())
    if type(value) is list:
        return sum(_count_long_strings(item, threshold) for item in value)
    return 0


def _bound_value(value: Any, str_budget: int, max_items: int) -> Any:
    if type(value) is str:
        return _truncate_string(value, str_budget)
    if type(value) is list:
        items = [_bound_value(item, str_budget, max_items) for item in value[:max_items]]
        if len(value) > max_items:
            items.append(f"... [{len(value) - max_items} more items; {len(value)} total]")
        return items
    if type(value) is dict:
        keys = list(value.keys())
        if len(keys) > max_items:
            priority = [k for k in _PRIORITY_INPUT_KEYS if k in value]
            rest = [k for k in keys if k not in priority]
            selected = (priority + rest)[:max_items]
        else:
            selected = keys
        key_budget = min(str_budget, 128)
        bounded: dict[str, Any] = {}
        for index, k in enumerate(selected):
            display_key = _truncate_string(k, key_budget)
            if display_key in bounded:
                digest = hashlib.sha256(k.encode("utf-8")).hexdigest()[:6]
                display_key = f"{_truncate_string(k, max(16, key_budget - 12))}#{index}:{digest}"
                while display_key in bounded:
                    display_key += "_"
            bounded[display_key] = _bound_value(value[k], str_budget, max_items)
        if len(keys) > max_items:
            marker = "__truncated_keys__"
            while marker in bounded:
                marker += "_"
            bounded[marker] = f"{len(keys) - max_items} more keys ({len(keys)} total)"
        return bounded
    return value


def _dump_scope(scope: dict[str, Any], *, compact: bool) -> str:
    if compact:
        return json.dumps(scope, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    return json.dumps(scope, ensure_ascii=True, allow_nan=False, sort_keys=True)


def _render_details(scope: dict[str, Any], *, compact: bool, input_wrapped: bool) -> str:
    # Keep every field visible as ASCII-printable JSON data, including newlines and control characters.
    rendered = _dump_scope(scope, compact=compact)
    if len(rendered) <= _DETAILS_LIMIT:
        return rendered
    envelope: dict[str, Any] = dict(scope) if input_wrapped else {"input": scope}
    raw_input = envelope["input"]
    envelope["truncated"] = True
    raw_meta = {key: val for key, val in envelope.items() if key != "input"}
    meta: dict[str, Any] = {}
    for key, val in raw_meta.items():
        if type(val) is list:
            meta[key] = _bound_value(val, 128, 8)
        elif type(val) is dict:
            meta[key] = _bound_value(val, 128, 8)
        else:
            meta[key] = val
    meta_len = len(_dump_scope({**meta, "input": {}}, compact=compact))
    avail = _DETAILS_LIMIT - meta_len
    if avail >= 128:
        long_count = max(1, _count_long_strings(raw_input, 128))
        first_budget = max(64, (avail - 128) // min(long_count, 8))
        for str_budget, max_items in (
            (first_budget, 32),
            (max(64, first_budget // 2), 16),
            (512, 16),
            (256, 8),
            (128, 4),
            (64, 2),
        ):
            candidate = {**meta, "input": _bound_value(raw_input, str_budget, max_items)}
            rendered = _dump_scope(candidate, compact=compact)
            if len(rendered) <= _DETAILS_LIMIT:
                return rendered
    raw_json = json.dumps(raw_input, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    safe_meta: dict[str, Any] = {}
    for key, val in raw_meta.items():
        if type(val) is str:
            safe_meta[key] = _truncate_string(val, 256)
        elif type(val) in (dict, list):
            safe_meta[key] = _bound_value(val, 128, 4)
        else:
            safe_meta[key] = val
    safe_meta["truncated"] = True
    overhead = len(_dump_scope({**safe_meta, "input_preview": ""}, compact=compact))
    safe_meta["input_preview"] = _truncate_string(raw_json, max(32, _DETAILS_LIMIT - overhead))
    rendered = _dump_scope(safe_meta, compact=compact)
    if len(rendered) <= _DETAILS_LIMIT:
        return rendered
    minimal: dict[str, Any] = {"truncated": True}
    for key in (
        "outside_workspace",
        "run_in_background",
        "auto_mode_unchecked",
        "agent_id",
        "effective_cwd",
        "effective_sandbox",
        "blocked_path",
        "file_path",
    ):
        if key in raw_meta:
            val = raw_meta[key]
            minimal[key] = _truncate_string(val, 128) if type(val) is str else val
    minimal["input_preview"] = ""
    minimal_overhead = len(_dump_scope(minimal, compact=True))
    minimal["input_preview"] = _truncate_string(raw_json, max(32, _DETAILS_LIMIT - minimal_overhead))
    return _dump_scope(minimal, compact=True)


def _generic_scope(arguments: dict[str, Any], context: ToolPermissionContext) -> tuple[dict[str, Any], str] | None:
    if type(arguments) is not dict or not _json_value(arguments, [_MAX_INPUT_NODES], [_MAX_INPUT_CHARS]):
        return None
    scope: dict[str, Any] = {"input": arguments}
    for key in (*_PROMPT_METADATA, "agent_id"):
        value = getattr(context, key)
        if value is not None:
            if not _text(value, _DETAILS_LIMIT):
                return None
            scope[key] = value
    # SDK 0.2.205+ marks calls whose Auto safety check did not run; keep that visible to the human.
    if getattr(context, "auto_mode_unchecked", False) is True:
        scope["auto_mode_unchecked"] = True
    canonical = json.dumps(scope, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    return scope, canonical


def _consume_failure(task: asyncio.Future[ApprovalDecision]) -> None:
    if not task.cancelled():
        task.exception()


class ClaudeApprovals:
    """One callback and one set of tool IDs per open connection."""

    def __init__(
        self,
        session_id: str,
        workspace: Path,
        present: ApprovalHandler,
        *,
        operator: bool = False,
        auto: bool = False,
    ) -> None:
        self.operator = operator
        # Vendor Auto escalations are reviewed literally, not as restricted-mode foreground tools.
        self.auto = auto or operator
        self.session_id = session_id
        self.workspace = workspace.resolve()
        self.present = present
        self.turn: object | None = None
        self.seen: set[str] = set()
        self.pending: asyncio.Task[ApprovalDecision] | None = None
        self._slot_held = False
        self._waiters: deque[asyncio.Future[bool]] = deque()
        # Full access was confirmed for this connection: the vendor gets a session-scoped mode
        # update for this and later calls, and any residual callback is allowed without another review.
        self.full = False

    def end_turn(self) -> None:
        self.turn = None
        if self.pending is not None:
            self.pending.cancel()
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(False)

    def _release_slot(self) -> None:
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(True)
                return
        self._slot_held = False

    async def _acquire_slot(self, turn: object, timeout: float | None) -> bool:
        if self.turn is not turn:
            return False
        if not self._slot_held:
            self._slot_held = True
            return True
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[bool] = loop.create_future()
        self._waiters.append(waiter)
        acquired = False
        timed_out = False
        try:
            done, _ = await asyncio.wait((waiter,), timeout=timeout)
            timed_out = not done
            if waiter.done() and not waiter.cancelled():
                acquired = waiter.result()
        finally:
            try:
                self._waiters.remove(waiter)
            except ValueError:
                pass
            if not waiter.done():
                waiter.cancel()
            elif not waiter.cancelled() and waiter.result() is True and not acquired:
                self._release_slot()
        if not acquired:
            return False
        if timed_out or self.turn is not turn:
            self._release_slot()
            return False
        return True

    async def can_use_tool(
        self, name: str, arguments: dict[str, Any], context: ToolPermissionContext
    ) -> PermissionResult:
        denial = PermissionResultDeny(message="ZettCode did not approve this Claude Code tool request.")
        turn = self.turn
        if turn is None or not isinstance(context, ToolPermissionContext):
            return denial
        unchecked = getattr(context, "auto_mode_unchecked", False)
        if type(unchecked) is not bool:
            return denial
        name_limit = 100 if self.operator else 256  # Foreground uses the host's action label limit.
        if (
            not isinstance(name, str)
            or not 1 <= len(name) <= name_limit
            or not all(char.isascii() and (char.isalnum() or char in "_-.:") for char in name)
            or name == "AskUserQuestion"  # Answers are handled by the separate question callback.
            or (self.operator and name in {"EnterPlanMode", "ExitPlanMode"})
        ):
            return denial
        request_id = context.tool_use_id
        if (
            not isinstance(request_id, str)
            or not _text(request_id, 256)
            or not request_id.isprintable()
            or request_id.startswith("confirm_")
            or request_id in self.seen
        ):
            return denial
        self.seen.add(request_id)
        agent_id = context.agent_id
        if (
            (agent_id is not None and not _text(agent_id, _DETAILS_LIMIT))
            or context.signal is not None
            or not isinstance(context.suggestions, list)
            or any(not isinstance(update, PermissionUpdate) for update in context.suggestions)
        ):
            return denial
        if self.full:
            # Full access was confirmed for this connection: no sandbox and no further approvals.
            return PermissionResultAllow()
        action = f"Subagent: {name}" if not self.operator and agent_id is not None else name
        if len(action) > name_limit:
            return denial

        try:
            file_scope: list[tuple[str, Path]] = []
            in_workspace = False
            blocked_path = context.blocked_path
            generic = self.auto or name not in _SCOPED_TOOLS
            digest: str | None = None
            if generic:
                parsed = _generic_scope(arguments, context)
                if parsed is None:
                    return denial
                scope, canonical = parsed
                digest = hashlib.sha256(canonical.encode("ascii")).hexdigest()
                # Use the exact input shown, never the caller's mutable object after the await.
                reviewed = json.loads(canonical)["input"]
                details = _render_details(scope, compact=True, input_wrapped=True)
            else:
                if type(arguments) is not dict or not _json_value(arguments, [_MAX_INPUT_NODES], [_MAX_INPUT_CHARS]):
                    return denial
                for key in _PROMPT_METADATA:
                    value = getattr(context, key)
                    if value is not None and not _text(value, _DETAILS_LIMIT):
                        return denial
                # Deep snapshot before presenting, so a later mutation cannot change the authorized action.
                reviewed = json.loads(json.dumps(arguments, ensure_ascii=True, allow_nan=False, separators=(",", ":")))
                if name == "Bash":
                    if not _bash_input(reviewed):
                        return denial
                    extra_bash_keys = sorted(reviewed.keys() - _BASH_KNOWN_KEYS)
                    scope = {
                        "input": reviewed,
                        "effective_cwd": "not reported by Claude Code",
                        "effective_sandbox": "not reported by Claude Code",
                    }
                    if reviewed.get("run_in_background") is True:
                        scope["run_in_background"] = True
                    if extra_bash_keys:
                        scope["extra_parameters"] = extra_bash_keys
                    if blocked_path is not None:
                        scope["blocked_path"] = blocked_path
                    if agent_id is not None:
                        scope["agent_id"] = agent_id
                    if unchecked:
                        scope["auto_mode_unchecked"] = True
                    details = _render_details(scope, compact=False, input_wrapped=True)
                else:
                    if not _file_input(name, reviewed):
                        return denial
                    file_path = reviewed.get("file_path")
                    if not isinstance(file_path, str):
                        return denial
                    for path in (file_path,) if blocked_path is None else (file_path, blocked_path):
                        resolved = _resolve_path(path)
                        if resolved is None:
                            return denial
                        file_scope.append((path, resolved))
                    in_workspace = all(resolved.is_relative_to(self.workspace) for _, resolved in file_scope)
                    aliases = {path: str(resolved) for path, resolved in file_scope if Path(path) != resolved}
                    wrapped = (
                        blocked_path is not None
                        or bool(aliases)
                        or agent_id is not None
                        or not in_workspace
                        or unchecked
                    )
                    if wrapped:
                        scope = {"input": reviewed}
                        if aliases:
                            scope["resolved_paths"] = aliases
                        if not in_workspace:
                            scope["outside_workspace"] = True
                        if blocked_path is not None:
                            scope["blocked_path"] = blocked_path
                        if agent_id is not None:
                            scope["agent_id"] = agent_id
                        if unchecked:
                            scope["auto_mode_unchecked"] = True
                    else:
                        scope = reviewed
                    details = _render_details(scope, compact=False, input_wrapped=wrapped)
            # Only checked in-workspace file paths establish a foreground directory scope.
            work_dir = str(self.workspace) if self.operator or (file_scope and in_workspace) else None
            if len(details) > _DETAILS_LIMIT or (work_dir is not None and not _text(work_dir, _DETAILS_LIMIT)):
                return denial
            request = ApprovalRequest(self.session_id, request_id, action, details, work_dir, context.decision_reason)

            if not await self._acquire_slot(turn, None if self.operator else _TIMEOUT):
                return denial
            try:
                if self.turn is not turn:
                    return denial
                if (
                    context.tool_use_id != request_id
                    or context.agent_id != agent_id
                    or context.signal is not None
                    or getattr(context, "auto_mode_unchecked", False) is not unchecked
                ):
                    return denial
                if self.full:
                    # Full access was confirmed while this request waited in the queue.
                    return PermissionResultAllow()
                if generic:
                    rechecked = _generic_scope(arguments, context)
                    if rechecked is None or hashlib.sha256(rechecked[1].encode("ascii")).hexdigest() != digest:
                        return denial
                elif not all(_resolve_path(path) == resolved for path, resolved in file_scope):
                    return denial

                loop = asyncio.get_running_loop()
                deadline = None if self.operator else loop.time() + _TIMEOUT
                task = self.pending = asyncio.create_task(self._present(request))
                task.add_done_callback(_consume_failure)
                try:
                    done, _ = await asyncio.wait((task,), timeout=None if self.operator else _TIMEOUT)
                    valid = (
                        bool(done)
                        and not task.cancelled()
                        and self.turn is turn
                        and (deadline is None or loop.time() < deadline)
                        and (
                            self.operator
                            or (
                                context.tool_use_id == request_id
                                and context.agent_id == agent_id
                                and context.signal is None
                                and (
                                    not generic
                                    or (
                                        (after := _generic_scope(arguments, context)) is not None
                                        and hashlib.sha256(after[1].encode("ascii")).hexdigest() == digest
                                    )
                                )
                            )
                        )
                        # Detect retargeting while the panel was open. The vendor still owns execution;
                        # this does not make the later filesystem operation atomic with review.
                        and all(_resolve_path(path) == resolved for path, resolved in file_scope)
                        and getattr(context, "auto_mode_unchecked", False) is unchecked
                    )
                    if valid:
                        decision = task.result()
                        if decision is ApprovalDecision.ALLOW_ONCE:
                            return PermissionResultAllow(updated_input=reviewed)
                        if decision is ApprovalDecision.FULL:
                            self.full = True
                            # "session" keeps the mode update in memory for this connection only; it is
                            # never written to Claude Code's user, project, or local settings files.
                            return PermissionResultAllow(
                                updated_input=reviewed,
                                updated_permissions=[
                                    PermissionUpdate(type="setMode", mode="bypassPermissions", destination="session")
                                ],
                            )
                finally:
                    if not task.done():
                        task.cancel()
                    self.pending = None
            finally:
                self._release_slot()
        except Exception:  # noqa: BLE001 - validation or presenter failure is never permission
            pass
        return denial

    async def _present(self, request: ApprovalRequest) -> ApprovalDecision:
        return await self.present(request)
