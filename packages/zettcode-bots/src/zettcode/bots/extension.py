"""Mode-gated :class:`AgentExtension` for Bot orchestrator sessions.

When a session runs with ``AgentRunContext.metadata["mode"] == "bot"``, this extension:
1. Injects the Bot's role instructions, workspace/concurrency context, and a live task queue snapshot into the
   request's system messages (``on_state``).
2. Dynamically registers worktree task orchestration tools (``bot_dispatch_task``, ``bot_list_tasks``,
   ``bot_get_task``, ``bot_cancel_task``, ``bot_review_task``) on top of the normal coding tools (``on_tool``).

In ``mode="general"`` sessions or coding subagents, both hooks are zero-overhead no-ops.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

from zett_agent.agent import AgentRunContext
from zett_agent.extensions.base import AgentExtension
from zett_agent.messages import SystemMessage
from zett_agent.tools.base import AgentTool, tool

from zettcode.sdk.bot_runner import BotCoordinator
from zettcode.sdk.bot_tasks import VALID_REVIEW_STATUSES, VALID_TASK_STATUSES, BotTask
from zettcode.sdk.errors import ZettCodeError
from zettcode.session_mode import BotRole, is_bot_mode, session_bot_id, session_bot_role

from .roles import ORCHESTRATOR_ROLE, find_builtin_role
from .runtime import get_bot_coordinator

__all__ = [
    "BOT_CANCEL_TASK_TOOL",
    "BOT_DISPATCH_TASK_TOOL",
    "BOT_GET_TASK_TOOL",
    "BOT_LIST_TASKS_TOOL",
    "BOT_REVIEW_TASK_TOOL",
    "BotOrchestratorExtension",
]

BOT_DISPATCH_TASK_TOOL = "bot_dispatch_task"
BOT_LIST_TASKS_TOOL = "bot_list_tasks"
BOT_GET_TASK_TOOL = "bot_get_task"
BOT_CANCEL_TASK_TOOL = "bot_cancel_task"
BOT_REVIEW_TASK_TOOL = "bot_review_task"


def _format_task_brief(task: BotTask) -> dict[str, Any]:
    return {
        "task_id": task.task_id,
        "title": task.title,
        "status": task.status,
        "depends_on": list(task.depends_on),
        "branch": task.branch,
        "worktree_path": str(task.worktree_path) if task.worktree_path is not None else None,
        "daemon_session_id": task.daemon_session_id,
        "model": task.model,
        "effort": task.effort,
        "summary": task.summary,
        "error": task.error,
        "review_status": task.review_status,
        "review_note": task.review_note,
    }


def _format_task_detail(task: BotTask) -> dict[str, Any]:
    payload = _format_task_brief(task)
    payload["prompt"] = task.prompt
    payload["output_excerpt"] = task.output_excerpt
    payload["created_at"] = task.created_at
    payload["started_at"] = task.started_at
    payload["finished_at"] = task.finished_at
    return payload


class BotOrchestratorExtension(AgentExtension):
    """Mode-gated Bot role prompt injector and worktree task dispatch toolset."""

    def __init__(
        self,
        *,
        coordinator_provider: Callable[[], BotCoordinator] = get_bot_coordinator,
        role_lookup: Callable[[str], BotRole | None] | None = None,
    ) -> None:
        self._coordinator_provider = coordinator_provider
        self._role_lookup = role_lookup

    @staticmethod
    def _is_subagent(context: AgentRunContext) -> bool:
        return bool(getattr(context.config, "parent_session_id", None))

    def _resolve_role(self, role_name: str | None) -> BotRole:
        if role_name and self._role_lookup is not None:
            found = self._role_lookup(role_name)
            if found is not None:
                return found
        if role_name:
            builtin = find_builtin_role(role_name)
            if builtin is not None:
                return builtin
        return ORCHESTRATOR_ROLE

    def _build_system_prompt(self, context: AgentRunContext) -> str:
        coordinator = self._coordinator_provider()
        bot_id = session_bot_id(context)
        bot = coordinator.registry.find(bot_id) if bot_id else None
        role_name = bot.role if bot is not None else session_bot_role(context)
        role = self._resolve_role(role_name)
        effective_role_slug = role_name or role.name
        display_title = role.title if effective_role_slug == role.name else effective_role_slug

        lines: list[str] = [f"# Bot Mode ({display_title})", ""]
        if bot is not None:
            lines.extend(
                [
                    f"- Bot: **{bot.name}** (`{bot.bot_id}`)",
                    f"- Role: `{effective_role_slug}`",
                    f"- Target workspace: `{bot.workspace}`",
                    f"- Worker permission: `{bot.worker_permission}` | Max concurrency: `{bot.max_concurrency}`",
                    "",
                ]
            )
        elif bot_id:
            lines.extend([f"- Bot ID: `{bot_id}` (not yet registered in bots.json)", ""])

        lines.append(role.system_prompt.strip())
        if bot is not None and bot.custom_prompt:
            lines.extend(["", "## Bot-Specific Instructions", bot.custom_prompt.strip()])

        if bot is not None:
            counts = coordinator.counts(bot.bot_id)
            tasks = coordinator.list_tasks(bot.bot_id)
            lines.extend(
                [
                    "",
                    "## Current Worktree Task Queue",
                    f"Running: {counts.running}/{bot.max_concurrency} | Pending: {counts.pending} | "
                    f"Completed: {counts.completed} | Failed: {counts.failed} | Cancelled: {counts.cancelled}",
                ]
            )
            recent = [t for t in tasks if t.status in ("running", "pending")] + [t for t in tasks if t.is_terminal][-5:]
            for task in recent:
                dep_note = f" (depends_on: {', '.join(task.depends_on)})" if task.depends_on else ""
                branch_note = f" [{task.branch}]" if task.branch else ""
                review_note = f" (review: {task.review_status})" if task.review_status else ""
                lines.append(f"- `{task.task_id}` [{task.status}] {task.title}{branch_note}{dep_note}{review_note}")

        return "\n".join(lines)

    async def on_state(self, context: AgentRunContext) -> None:
        """Inject Bot role and live task-queue instructions when running in ``mode="bot"``."""
        if not is_bot_mode(context) or self._is_subagent(context):
            return
        prompt = await asyncio.to_thread(self._build_system_prompt, context)
        instructions = [m for m in context.state.messages if isinstance(m, SystemMessage)]
        context.add_message(SystemMessage(content=prompt), index=len(instructions))

    async def on_tool(self, context: AgentRunContext) -> None:
        """Register worktree task orchestration tools when running in ``mode="bot"``."""
        if not is_bot_mode(context) or self._is_subagent(context):
            return
        bot_id = session_bot_id(context)
        context.register_tool(self._dispatch_tool(bot_id))
        context.register_tool(self._list_tool(bot_id))
        context.register_tool(self._get_tool(bot_id))
        context.register_tool(self._cancel_tool(bot_id))
        context.register_tool(self._review_tool(bot_id))

    def _require_bot_id(self, bot_id: str | None) -> str:
        if not bot_id:
            raise ValueError(
                "This session is in bot mode without an associated bot_id. Create or open a Bot with `/bot new`."
            )
        return bot_id

    def _dispatch_tool(self, bot_id: str | None) -> AgentTool:
        coordinator_provider = self._coordinator_provider

        @tool(
            name=BOT_DISPATCH_TASK_TOOL,
            guidelines=(
                "Use to delegate a scoped implementation or verification task to an isolated git worktree daemon.",
                "Pass depends_on with existing task IDs whenever a task relies on another task's changes.",
                "Pass model or effort only when this task should override the Bot's configured model or reasoning effort.",
            ),
        )
        async def bot_dispatch_task(
            title: str,
            prompt: str,
            depends_on: list[str] | None = None,
            branch: str | None = None,
            base_ref: str | None = None,
            permission: str | None = None,
            model: str | None = None,
            effort: str | None = None,
        ) -> str:
            """Dispatch a scoped coding or verification task to an isolated git worktree daemon.

            Args:
                title: Short human-readable title shown in the Bot Tasks sidebar.
                prompt: Complete instructions for the worktree daemon (context, files, checks to run).
                depends_on: Optional list of existing task IDs that must complete before this task starts.
                branch: Optional git branch name; defaults to ``bot/<bot_id>/<task_id>``.
                base_ref: Optional git base ref/branch; defaults to the Bot's base_branch or repo HEAD.
                permission: Optional worker shell permission override (``deny``, ``ask``, ``safe``, ``full``).
                model: Optional model override for this task's worker daemon; defaults to the Bot's configured model.
                effort: Optional reasoning effort override for this task's worker daemon (e.g. low/medium/high/ultra);
                    defaults to the Bot's configured effort.
            """
            try:
                resolved = self._require_bot_id(bot_id)
                coordinator = coordinator_provider()
                task = await coordinator.submit_task(
                    resolved,
                    title,
                    prompt,
                    depends_on=depends_on or (),
                    branch=branch,
                    base_ref=base_ref,
                    permission=permission,
                    model=model,
                    effort=effort,
                )
                return json.dumps(_format_task_brief(task), indent=2)
            except (ZettCodeError, ValueError) as error:
                return json.dumps({"error": str(error)})

        return bot_dispatch_task

    def _list_tool(self, bot_id: str | None) -> AgentTool:
        coordinator_provider = self._coordinator_provider

        @tool(
            name=BOT_LIST_TASKS_TOOL,
            guidelines=("Use to inspect current running, pending, completed, failed, and cancelled Bot tasks.",),
        )
        async def bot_list_tasks(status: str | None = None) -> str:
            """List worktree tasks tracked for this Bot, optionally filtered by status.

            Args:
                status: Optional filter: ``pending``, ``running``, ``completed``, ``failed``, or ``cancelled``.
            """
            try:
                resolved = self._require_bot_id(bot_id)
                coordinator = coordinator_provider()
                filter_status = None
                if status is not None and status.strip():
                    cleaned = status.strip().lower()
                    if cleaned not in VALID_TASK_STATUSES:
                        return json.dumps(
                            {"error": f"Invalid status {status!r}; expected {sorted(VALID_TASK_STATUSES)}"}
                        )
                    filter_status = cleaned
                tasks = await asyncio.to_thread(coordinator.list_tasks, resolved, status=filter_status)  # type: ignore[arg-type]
                counts = await asyncio.to_thread(coordinator.counts, resolved)
                return json.dumps(
                    {
                        "bot_id": resolved,
                        "counts": {
                            "running": counts.running,
                            "pending": counts.pending,
                            "completed": counts.completed,
                            "failed": counts.failed,
                            "cancelled": counts.cancelled,
                            "total": counts.total,
                        },
                        "tasks": [_format_task_brief(task) for task in tasks],
                    },
                    indent=2,
                )
            except (ZettCodeError, ValueError) as error:
                return json.dumps({"error": str(error)})

        return bot_list_tasks

    def _get_tool(self, bot_id: str | None) -> AgentTool:
        coordinator_provider = self._coordinator_provider

        @tool(
            name=BOT_GET_TASK_TOOL,
            guidelines=("Use to inspect full prompt, summary, error, branch, and daemon output excerpt for one task.",),
        )
        async def bot_get_task(task_id: str) -> str:
            """Inspect full details, summary, error, and daemon output excerpt for one Bot task.

            Args:
                task_id: Task ID returned by ``bot_dispatch_task`` or ``bot_list_tasks``.
            """
            try:
                resolved = self._require_bot_id(bot_id)
                coordinator = coordinator_provider()
                task = await asyncio.to_thread(coordinator.get_task, resolved, task_id)
                return json.dumps(_format_task_detail(task), indent=2)
            except (ZettCodeError, ValueError) as error:
                return json.dumps({"error": str(error)})

        return bot_get_task

    def _cancel_tool(self, bot_id: str | None) -> AgentTool:
        coordinator_provider = self._coordinator_provider

        @tool(
            name=BOT_CANCEL_TASK_TOOL,
            guidelines=("Use to stop a running or pending Bot worktree task that is no longer needed.",),
        )
        async def bot_cancel_task(
            task_id: str,
            reason: str = "Cancelled by Bot orchestrator",
            cleanup_worktree: bool = False,
        ) -> str:
            """Cancel a pending or running worktree task, stopping its daemon if running.

            Args:
                task_id: Task ID to cancel.
                reason: Short cancellation reason recorded in the task ledger.
                cleanup_worktree: When True, also removes the task's git worktree directory.
            """
            from zettcode.sdk.bot_runner import TaskCancelWorktreeError

            try:
                resolved = self._require_bot_id(bot_id)
                coordinator = coordinator_provider()
                task = await coordinator.cancel_task(
                    resolved,
                    task_id,
                    reason=reason,
                    cleanup_worktree=cleanup_worktree,
                )
                return json.dumps(_format_task_brief(task), indent=2)
            except TaskCancelWorktreeError as error:
                payload = _format_task_brief(error.task)
                payload["warning"] = str(error)
                payload["worktree_error"] = str(error.worktree_error)
                return json.dumps(payload, indent=2)
            except (ZettCodeError, ValueError) as error:
                return json.dumps({"error": str(error)})

        return bot_cancel_task

    def _review_tool(self, bot_id: str | None) -> AgentTool:
        coordinator_provider = self._coordinator_provider

        @tool(
            name=BOT_REVIEW_TASK_TOOL,
            guidelines=(
                "Use after reviewing a completed worktree task to record accepted or needs_changes with a concise note.",
                "Only this Bot's completed tasks can be reviewed; needs_changes should be followed by a fix task.",
            ),
        )
        async def bot_review_task(task_id: str, review_status: str, review_note: str = "") -> str:
            """Record the review verdict for one completed Bot task.

            Args:
                task_id: Completed task ID returned by ``bot_list_tasks`` or a completion wakeup.
                review_status: ``accepted`` or ``needs_changes``.
                review_note: Optional concise findings, verification evidence, or follow-up instructions.
            """
            try:
                resolved = self._require_bot_id(bot_id)
                cleaned_status = review_status.strip().lower() if isinstance(review_status, str) else ""
                if cleaned_status not in VALID_REVIEW_STATUSES:
                    return json.dumps(
                        {
                            "error": (
                                f"Invalid review_status {review_status!r}; expected {sorted(VALID_REVIEW_STATUSES)}"
                            )
                        }
                    )
                coordinator = coordinator_provider()
                reviewed = await coordinator.review_task(
                    resolved,
                    task_id,
                    review_status=cleaned_status,
                    review_note=review_note,
                )
                return json.dumps(_format_task_detail(reviewed), indent=2)
            except (ZettCodeError, ValueError) as error:
                return json.dumps({"error": str(error)})

        return bot_review_task
