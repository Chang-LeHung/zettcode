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

# Keep specialized scope checks for foreground file and shell tools. Other tools use literal review.
_SCOPED_TOOLS = frozenset({"Read", "Edit", "Write", "Bash"})
_PROMPT_METADATA = ("blocked_path", "title", "display_name", "description", "decision_reason")
_TIMEOUT = 300.0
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


def _workspace_file(path: object, workspace: Path) -> Path | None:
    if not isinstance(path, str) or not _text(path, _DETAILS_LIMIT):
        return None
    target = Path(path)
    if not target.is_absolute():
        return None
    resolved = target.resolve()
    return resolved if resolved.is_relative_to(workspace) else None


def _file_input(name: str, arguments: dict[str, Any]) -> bool:
    if name == "Read":
        return arguments.keys() <= {"file_path", "offset", "limit"} and all(
            type(arguments[key]) is int and arguments[key] > 0 for key in ("offset", "limit") if key in arguments
        )
    if name == "Write":
        return (
            arguments.keys() == {"file_path", "content"}
            and isinstance(content := arguments["content"], str)
            and len(content) <= _DETAILS_LIMIT
            and "\0" not in content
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


def _bash_input(arguments: dict[str, Any]) -> bool:
    # Review the command as supplied by Claude, not a parsed subset. Do not approve explicit
    # sandbox overrides or detached tool runs in this turn-scoped foreground review.
    return (
        arguments.keys() <= {"command", "description", "timeout", "run_in_background", "dangerouslyDisableSandbox"}
        and _text(arguments.get("command"), _DETAILS_LIMIT)
        and ("description" not in arguments or _text(arguments["description"], _DETAILS_LIMIT))
        and ("timeout" not in arguments or type(arguments["timeout"]) is int and arguments["timeout"] > 0)
        and arguments.get("run_in_background", False) is False
        and arguments.get("dangerouslyDisableSandbox", False) is False
    )


def _literal_scope(arguments: dict[str, Any], context: ToolPermissionContext) -> str | None:
    if type(arguments) is not dict or not _json_value(arguments, [_DETAILS_LIMIT]):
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
    # Keep every field visible as data, including newlines and terminal control characters.
    details = json.dumps(scope, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    return details if len(details) <= _DETAILS_LIMIT else None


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
        # Full access was confirmed for this connection: the vendor gets a session-scoped mode
        # update for this and later calls, and any residual callback is allowed without another review.
        self.full = False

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
        unchecked = getattr(context, "auto_mode_unchecked", False)
        if type(unchecked) is not bool or (unchecked and not self.operator):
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
            self.pending is not None
            or (agent_id is not None and not _text(agent_id, _DETAILS_LIMIT))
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
            blocked_path = context.blocked_path
            generic = self.auto or name not in _SCOPED_TOOLS
            if generic:
                literal = _literal_scope(arguments, context)
                if literal is None:
                    return denial
                details = literal
                # Use the exact input shown, never the caller's mutable object after the await.
                reviewed = json.loads(details)["input"]
            else:
                if type(arguments) is not dict or not _json_value(arguments, [_DETAILS_LIMIT]):
                    return denial
                for key in _PROMPT_METADATA:
                    value = getattr(context, key)
                    if value is not None and not _text(value, _DETAILS_LIMIT):
                        return denial
                scope: dict[str, Any]
                # The supported inputs contain only scalars. Snapshot before presenting, so a later
                # mutation cannot change the action that a positive answer authorizes.
                reviewed = dict(arguments)
                if name == "Bash":
                    if not _bash_input(reviewed):
                        return denial
                    scope = {
                        "input": reviewed,
                        "effective_cwd": "not reported by Claude Code",
                        "effective_sandbox": "not reported by Claude Code",
                    }
                    if blocked_path is not None:
                        scope["blocked_path"] = blocked_path
                    if agent_id is not None:
                        scope["agent_id"] = agent_id
                else:
                    if not _file_input(name, reviewed):
                        return denial
                    file_path = reviewed.get("file_path")
                    if not isinstance(file_path, str):
                        return denial
                    for path in (file_path,) if blocked_path is None else (file_path, blocked_path):
                        resolved = _workspace_file(path, self.workspace)
                        if resolved is None:
                            return denial
                        file_scope.append((path, resolved))
                    aliases = {path: str(resolved) for path, resolved in file_scope if Path(path) != resolved}
                    if blocked_path is not None or aliases or agent_id is not None:
                        scope = {"input": reviewed}
                        if aliases:
                            scope["resolved_paths"] = aliases
                        if blocked_path is not None:
                            scope["blocked_path"] = blocked_path
                        if agent_id is not None:
                            scope["agent_id"] = agent_id
                    else:
                        scope = reviewed
                details = json.dumps(scope, ensure_ascii=True, sort_keys=True)
            # Only the checked file paths establish a foreground directory scope.
            work_dir = str(self.workspace) if self.operator or file_scope else None
            if len(details) > _DETAILS_LIMIT or (work_dir is not None and not _text(work_dir, _DETAILS_LIMIT)):
                return denial
            request = ApprovalRequest(self.session_id, request_id, action, details, work_dir, context.decision_reason)

            loop = asyncio.get_running_loop()
            deadline = None if self.operator else loop.time() + _TIMEOUT
            task = self.pending = asyncio.create_task(self._present(request))
            task.add_done_callback(_consume_failure)
            try:
                done, _ = await asyncio.wait((task,), timeout=None if self.operator else _TIMEOUT)
                valid = (
                    done
                    and not task.cancelled()
                    and self.turn is turn
                    and (deadline is None or loop.time() < deadline)
                    and (
                        self.operator
                        or (
                            context.tool_use_id == request_id
                            and context.agent_id == agent_id
                            and context.signal is None
                            and (not generic or _literal_scope(arguments, context) == details)
                        )
                    )
                    # Detect retargeting while the panel was open. The vendor still owns execution;
                    # this does not make the later filesystem operation atomic with review.
                    and all(_workspace_file(path, self.workspace) == resolved for path, resolved in file_scope)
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
        except Exception:  # noqa: BLE001 - validation or presenter failure is never permission
            pass
        return denial

    async def _present(self, request: ApprovalRequest) -> ApprovalDecision:
        return await self.present(request)
