"""Translate only supported Claude SDK escalations, without changing vendor permissions."""

from __future__ import annotations

import asyncio
import json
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

# Foreground retains its original review policy and deadline; Auto uses the vendor's tool policy.
_REVIEWABLE_TOOLS = ("Read", "Edit")
_TIMEOUT = 60.0
_DETAILS_LIMIT = 4096


def _json_value(value: Any, budget: list[int], depth: int = 0) -> bool:
    # Do not let json.dumps silently coerce an SDK input (e.g. tuples, integer keys, or NaN).
    if depth > 32 or budget[0] <= 0:
        return False
    budget[0] -= 1
    if type(value) is dict:
        return len(value) <= budget[0] and all(
            type(key) is str and _json_value(key, budget, depth + 1) and _json_value(item, budget, depth + 1)
            for key, item in value.items()
        )
    if type(value) is list:
        return len(value) <= budget[0] and all(_json_value(item, budget, depth + 1) for item in value)
    if type(value) is str:
        budget[0] -= len(value)
        return budget[0] >= 0 and not any(0xD800 <= ord(char) <= 0xDFFF for char in value)
    if type(value) is float:
        return isfinite(value)
    if type(value) is int:
        return value.bit_length() <= _DETAILS_LIMIT
    return value is None or type(value) is bool


def _text(value: object, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit and bool(value.strip()) and "\0" not in value


def _workspace_file(path: object, workspace: Path) -> bool:
    if not isinstance(path, str) or not _text(path, _DETAILS_LIMIT):
        return False
    target = Path(path)
    return target.is_absolute() and target.resolve().is_relative_to(workspace)


def _file_input(name: str, arguments: dict[str, Any], workspace: Path) -> bool:
    if not isinstance(arguments, dict) or not _workspace_file(arguments.get("file_path"), workspace):
        return False
    if name == "Read":
        return arguments.keys() <= {"file_path", "offset", "limit"} and all(
            type(arguments[key]) is int and arguments[key] > 0 for key in ("offset", "limit") if key in arguments
        )
    if name == "Edit":
        return (
            arguments.keys() <= {"file_path", "old_string", "new_string", "replace_all"}
            and _text(arguments.get("old_string"), _DETAILS_LIMIT)
            and isinstance(new := arguments.get("new_string"), str)
            and len(new) <= _DETAILS_LIMIT
            and "\0" not in new
            and type(arguments.get("replace_all", False)) is bool
        )
    return False


def _consume_failure(task: asyncio.Future[ApprovalDecision]) -> None:
    if not task.cancelled():
        task.exception()


class ClaudeApprovals:
    """One callback and one set of tool IDs per open connection."""

    def __init__(self, session_id: str, workspace: Path, present: ApprovalHandler, *, operator: bool = False) -> None:
        self.operator = operator
        self.session_id = session_id
        self.workspace = workspace.resolve()
        self.present = present
        self.turn: object | None = None
        self.seen: set[str] = set()
        self.pending: asyncio.Task[ApprovalDecision] | None = None

    def end_turn(self) -> None:
        self.turn = None
        if self.pending is not None:
            self.pending.cancel()

    async def can_use_tool(
        self, name: str, arguments: dict[str, Any], context: ToolPermissionContext
    ) -> PermissionResult:
        denial = PermissionResultDeny(message="ZettCode did not approve this Claude Code tool request.")
        turn = self.turn
        if turn is None or not isinstance(context, ToolPermissionContext):
            return denial
        if self.operator:
            if (
                not isinstance(name, str)
                or not 1 <= len(name) <= 100
                or not all(char.isascii() and (char.isalnum() or char in "_-.:") for char in name)
                or name in {"AskUserQuestion", "EnterPlanMode", "ExitPlanMode"}
            ):
                return denial
        elif name not in _REVIEWABLE_TOOLS:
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
        if (
            self.pending is not None
            or (not self.operator and context.agent_id is not None)
            or context.signal is not None
            or not isinstance(context.suggestions, list)
            or any(not isinstance(update, PermissionUpdate) for update in context.suggestions)
        ):
            return denial

        try:
            for field in (
                context.blocked_path,
                context.decision_reason,
                context.title,
                context.display_name,
                context.description,
            ):
                if field is not None and not _text(field, _DETAILS_LIMIT):
                    return denial
            if self.operator:
                if type(arguments) is not dict or not _json_value(arguments, [_DETAILS_LIMIT]):
                    return denial
                scope: dict[str, Any] = {"input": arguments}
                for key in ("blocked_path", "agent_id", "title", "display_name", "description", "decision_reason"):
                    value = getattr(context, key)
                    if value is not None:
                        if not _text(value, _DETAILS_LIMIT):
                            return denial
                        scope[key] = value
                # Keep the document literal and terminal-safe without dropping information. Return the exact
                # input represented in the document, not the caller's mutable object after the await.
                details = json.dumps(scope, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
                if len(details) > _DETAILS_LIMIT:
                    return denial
                reviewed = json.loads(details)["input"]
            else:
                if not _file_input(name, arguments, self.workspace) or (
                    context.blocked_path is not None and not _workspace_file(context.blocked_path, self.workspace)
                ):
                    return denial
                reviewed = dict(arguments)
                scope = {"input": reviewed, "blocked_path": context.blocked_path} if context.blocked_path else reviewed
                details = json.dumps(scope, ensure_ascii=False, sort_keys=True)
            work_dir = str(self.workspace)
            if len(details) > _DETAILS_LIMIT or not _text(work_dir, _DETAILS_LIMIT):
                return denial
            request = ApprovalRequest(self.session_id, request_id, name, details, work_dir, context.decision_reason)

            loop = asyncio.get_running_loop()
            deadline = None if self.operator else loop.time() + _TIMEOUT
            task = self.pending = asyncio.create_task(self._present(request))
            task.add_done_callback(_consume_failure)
            try:
                done, _ = await asyncio.wait((task,), timeout=None if self.operator else _TIMEOUT)
                if (
                    done
                    and not task.cancelled()
                    and self.turn is turn
                    and (deadline is None or loop.time() < deadline)
                    and task.result() is ApprovalDecision.ALLOW_ONCE
                ):
                    return PermissionResultAllow(updated_input=reviewed)
            finally:
                if not task.done():
                    task.cancel()
                self.pending = None
        except Exception:  # noqa: BLE001 - validation or presenter failure is never permission
            pass
        return denial

    async def _present(self, request: ApprovalRequest) -> ApprovalDecision:
        return await self.present(request)
