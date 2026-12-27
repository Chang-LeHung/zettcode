"""Mode-gated :class:`AgentExtension` for Bot orchestrator sessions.

When a session runs with ``AgentRunContext.metadata["mode"] == "bot"``, this extension:
1. Injects the Bot's static role instructions and workspace/concurrency context into the request's system messages
   (``on_state``). The system prompt is byte-identical across turns for a given Bot configuration, so the provider's
   prompt cache can extend from one turn to the next.
2. Attaches the mutable current-task snapshot to the pending user message (``on_message``) as model-only text, only
   when the snapshot changed since the last attached one. Dynamic task state therefore lives in the append-only
   conversation instead of the cached system prefix.
3. Dynamically registers worktree task tools (``bot_dispatch_task``, ``bot_list_tasks``, ``bot_get_task``,
   ``bot_update_task``, ``bot_cancel_task``, ``bot_delete_task``) and the conversation title tool
   (``bot_set_title``) on top of the normal coding tools (``on_tool``).

In ``mode="general"`` sessions or coding subagents, all hooks are zero-overhead no-ops.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from zett_agent.agent import AgentRunContext
from zett_agent.extensions.base import AgentExtension
from zett_agent.messages import AnyMessage, SystemMessage, TextContent, UserContent, UserMessage
from zett_agent.tools.base import AgentTool, tool

from zettcode.sdk.bot_runner import BotCoordinator, read_worker_transcript
from zettcode.sdk.bot_tasks import VALID_TASK_STATUSES, BotTask
from zettcode.sdk.bots import BotRecord
from zettcode.sdk.errors import ZettCodeError
from zettcode.session_mode import BotRole, is_bot_mode, session_bot_id, session_bot_role

from .roles import ORCHESTRATOR_ROLE, find_builtin_role
from .runtime import get_bot_coordinator
from .task_info import daemon_fields, find_daemon, latest_assistant_reply, task_brief

__all__ = [
    "BOT_CANCEL_TASK_TOOL",
    "BOT_DELETE_TASK_TOOL",
    "BOT_DISPATCH_TASK_TOOL",
    "BOT_GET_TASK_TOOL",
    "BOT_LIST_TASKS_TOOL",
    "BOT_SET_TITLE_TOOL",
    "BOT_TASKS_ATTRIBUTE",
    "BOT_UPDATE_TASK_TOOL",
    "BotOrchestratorExtension",
]

BOT_DISPATCH_TASK_TOOL = "bot_dispatch_task"
BOT_LIST_TASKS_TOOL = "bot_list_tasks"
BOT_GET_TASK_TOOL = "bot_get_task"
BOT_UPDATE_TASK_TOOL = "bot_update_task"
BOT_CANCEL_TASK_TOOL = "bot_cancel_task"
BOT_DELETE_TASK_TOOL = "bot_delete_task"
BOT_SET_TITLE_TOOL = "bot_set_title"

#: Attribute on a user message recording the digest of the task snapshot attached to it. A later request compares its
#: own snapshot digest against the newest marker restored from the conversation and attaches nothing when they match.
BOT_TASKS_ATTRIBUTE = "bot_tasks"

_TASK_SNAPSHOT_TITLE = "## Current Worktree Tasks"
_TASK_SNAPSHOT_NOTICE = "(Attached automatically as current task context — not typed by the user.)"

_TOOL_ERRORS = (ZettCodeError, ValueError, OSError)


def _format_task_brief(task: BotTask) -> dict[str, Any]:
    return task_brief(task)


def _transcript_store_root(task: BotTask, coordinator: BotCoordinator) -> Path | None:
    """Return the store root holding the worker's transcript: the coordinator override, else the configured store."""
    if coordinator.store_root is not None:
        return coordinator.store_root
    bot = coordinator.registry.find(task.bot_id)
    workspace = bot.workspace if bot is not None else task.worktree_path
    if workspace is None:
        return None
    try:
        from zettcode.config import load_config

        return load_config(workspace, require_models=False).store
    except Exception:  # noqa: BLE001 - task inspection still returns the stored record when configuration is invalid
        return None


def _format_task_detail(task: BotTask, coordinator: BotCoordinator) -> dict[str, Any]:
    payload = _format_task_brief(task)
    payload["prompt"] = task.prompt
    daemon = find_daemon(task.daemon_session_id)
    payload.update(daemon_fields(daemon))
    transcript = None
    if task.daemon_session_id:
        try:
            transcript = read_worker_transcript(task, store_root=_transcript_store_root(task, coordinator))
        except Exception:  # noqa: BLE001 - task inspection must still return the record when the transcript is gone
            transcript = None
    if payload["daemon_status"] is None and transcript is not None:
        payload["daemon_status"] = transcript.daemon_status
    payload["last_reply"] = latest_assistant_reply(transcript)
    return payload


def _excerpt(text: str, limit: int = 120) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _render_task_snapshot(bot: BotRecord, tasks: Sequence[BotTask]) -> str:
    """Render the mutable task-state snapshot the Bot reads as conversation context.

    The text is deterministic for the same task records — no timestamps or incidental ordering — so its digest can tell
    whether the conversation already carries the current state. It is attached to the pending user message rather than
    the system prompt, keeping the system prompt byte-identical across turns.
    """
    lines = [
        _TASK_SNAPSHOT_TITLE,
        _TASK_SNAPSHOT_NOTICE,
        f"Keep at most {bot.max_concurrency} worker daemons running at once — you enforce this; the program does not.",
    ]
    running = [task for task in tasks if task.status == "running"]
    recent = running + [task for task in tasks if task.status != "running"][-5:]
    if recent:
        for task in recent:
            model_bits = " · ".join(part for part in (task.model, task.effort) if part)
            meta = f" [{model_bits}]" if model_bits else ""
            branch = f" ({task.branch})" if task.branch else ""
            note = f" — {_excerpt(task.note)}" if task.note.strip() else ""
            lines.append(f"- `{task.task_id}` [{task.status}] {task.title}{meta}{branch}{note}")
    else:
        lines.append("- No tasks recorded yet.")
    return "\n".join(lines)


def _task_snapshot_digest(snapshot: str) -> str:
    """Return the stable content digest stored alongside an attached task snapshot."""
    return hashlib.sha256(snapshot.encode("utf-8")).hexdigest()


def _last_task_snapshot_digest(messages: Sequence[AnyMessage]) -> str | None:
    """Return the digest of the newest task snapshot already attached to the conversation, if any."""
    for message in reversed(messages):
        attributes = getattr(message, "attributes", None)
        if not isinstance(attributes, Mapping):
            continue
        digest = attributes.get(BOT_TASKS_ATTRIBUTE)
        if isinstance(digest, str) and digest:
            return digest
    return None


def _with_task_snapshot(message: UserMessage, snapshot: str, digest: str) -> UserMessage:
    """Return a copy of ``message`` with ``snapshot`` appended as model-only text and its digest marked.

    ``attributes["prompt"]`` keeps the text the reader or sender actually wrote so replay and history views show
    that instead of the attached context. Existing attributes (mentions, relay metadata, side marks) and message
    flags are preserved, and the prior message objects are left untouched.
    """
    attributes = dict(message.attributes)
    if "prompt" not in attributes:
        attributes["prompt"] = message.text
    attributes[BOT_TASKS_ATTRIBUTE] = digest
    content: UserContent
    if isinstance(message.content, str):
        content = f"{message.content}\n\n{snapshot}" if message.content else snapshot
    else:
        content = [*message.content, TextContent(snapshot)]
    return replace(message, content=content, attributes=attributes)


def _optional_arg(value: str | None) -> str | None:
    """Treat a blank string override as absent so the Bot's or repository's default applies."""
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class BotOrchestratorExtension(AgentExtension):
    """Mode-gated Bot role prompt injector and worktree task toolset."""

    def __init__(
        self,
        *,
        coordinator_provider: Callable[[], BotCoordinator] = get_bot_coordinator,
        role_lookup: Callable[[str], BotRole | None] | None = None,
        session_store: Any | None = None,
    ) -> None:
        self._coordinator_provider = coordinator_provider
        self._role_lookup = role_lookup
        self._session_store = session_store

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
            harness_note = f" | Worker harness: `{bot.harness}`" if bot.harness != "zettcode" else ""
            lines.extend(
                [
                    f"- Bot: **{bot.name}** (`{bot.bot_id}`)",
                    f"- Role: `{effective_role_slug}`",
                    f"- Target workspace: `{bot.workspace}`",
                    f"- Worker permission: `{bot.worker_permission}`{harness_note} | Max concurrency (advisory): `{bot.max_concurrency}`",
                    "",
                ]
            )
        elif bot_id:
            lines.extend([f"- Bot ID: `{bot_id}` (not yet registered in bots.json)", ""])

        lines.append(role.system_prompt.strip())
        if bot is not None and bot.custom_prompt:
            lines.extend(["", "## Bot-Specific Instructions", bot.custom_prompt.strip()])

        # Static for a given Bot configuration: the mutable task list rides in the conversation (``on_message``) so
        # this prefix stays byte-identical across turns and the provider's prompt cache can extend.
        if bot is not None:
            lines.extend(
                [
                    "",
                    "## Worktree Task Policy",
                    f"Keep at most {bot.max_concurrency} worker daemons running at once — you enforce this; "
                    "the program does not.",
                ]
            )

        return "\n".join(lines)

    def _task_state(self, context: AgentRunContext) -> tuple[str, str, bool] | None:
        """Return ``(snapshot, digest, has_tasks)`` for this Bot, or ``None`` when the Bot is not registered."""
        coordinator = self._coordinator_provider()
        bot_id = session_bot_id(context)
        bot = coordinator.registry.find(bot_id) if bot_id else None
        if bot is None:
            return None
        tasks = coordinator.tasks.list_tasks(bot.bot_id)
        snapshot = _render_task_snapshot(bot, tasks)
        return snapshot, _task_snapshot_digest(snapshot), bool(tasks)

    async def on_state(self, context: AgentRunContext) -> None:
        """Inject the static Bot role, policy, and concurrency instructions in ``mode="bot"``."""
        if not is_bot_mode(context) or self._is_subagent(context):
            return
        prompt = await asyncio.to_thread(self._build_system_prompt, context)
        instructions = [m for m in context.state.messages if isinstance(m, SystemMessage)]
        context.add_message(SystemMessage(content=prompt), index=len(instructions))

    async def on_message(self, context: AgentRunContext) -> None:
        """Attach the current task snapshot to the pending turn when it changed since the last attached one.

        The append-only conversation carries the mutable task state, so the cached system prompt never changes when a
        task is dispatched or its status/note updates. Marked messages record the snapshot digest; an unchanged
        snapshot is already present in restored history and is not attached again.
        """
        if not is_bot_mode(context) or self._is_subagent(context):
            return
        message = context.input_message
        if not isinstance(message, UserMessage):
            return
        state = await asyncio.to_thread(self._task_state, context)
        if state is None:
            return
        snapshot, digest, has_tasks = state
        previous = _last_task_snapshot_digest(context.state.messages)
        if previous == digest:
            return
        if previous is None and not has_tasks:
            return
        context.input_message = _with_task_snapshot(message, snapshot, digest)

    async def on_tool(self, context: AgentRunContext) -> None:
        """Register worktree task tools and conversation title tool when running in ``mode="bot"``."""
        if not is_bot_mode(context) or self._is_subagent(context):
            return
        bot_id = session_bot_id(context)
        context.register_tool(self._dispatch_tool(bot_id))
        context.register_tool(self._list_tool(bot_id))
        context.register_tool(self._get_tool(bot_id))
        context.register_tool(self._update_tool(bot_id))
        context.register_tool(self._cancel_tool(bot_id))
        context.register_tool(self._delete_tool(bot_id))
        session_id = getattr(context, "session_id", None) or getattr(context.config, "session_id", None)
        context.register_tool(self._set_title_tool(bot_id, session_id if isinstance(session_id, str) else None))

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
                "Use only for a user-assigned task (a deliverable the user asked for): the call records it in the Bot "
                "task ledger / Bot Tasks panel, creates the git worktree, spawns a worker daemon, and sends the "
                "execution brief; the worker's final reply arrives as an ordinary message in this conversation when "
                "its turn ends, and the daemon stays idle for follow-ups via send_message to its daemon_session_id.",
                "Internal quality steps the Bot starts for itself — independent code review, re-review rounds, "
                "verification or fix passes on an existing deliverable — are not user tasks: do not call this tool "
                "and do not create a task record for them. Start a plain daemon directly instead (`daemon spawn "
                "--name <label> --workspace <worktree> --parent-session-id self`, then send_message to that daemon "
                "and wait for its reply, just like /code-review does), keep it read-only where appropriate, and "
                "handle any fixes within the recorded task they belong to.",
                "Pass branch or base_ref to choose the worktree's branch and base, permission to override the "
                "worker's shell permission, harness to select a worker harness (such as claude-code, codex, or agy), "
                "and model or effort to override the Bot's configured defaults.",
                "Track the task with bot_list_tasks / bot_get_task and record its outcome yourself with "
                "bot_update_task.",
            ),
        )
        async def bot_dispatch_task(
            title: str,
            prompt: str,
            branch: str | None = None,
            base_ref: str | None = None,
            permission: str | None = None,
            model: str | None = None,
            effort: str | None = None,
            harness: str | None = None,
        ) -> str:
            """Dispatch a user-assigned task to an isolated git worktree daemon.

            Args:
                title: Short human-readable title shown in the Bot Tasks panel.
                prompt: Complete instructions for the worktree daemon (context, files, checks to run).
                branch: Optional git branch name; defaults to ``bot/<bot_id>/<task_id>``.
                base_ref: Optional git base ref/branch; defaults to the Bot's base_branch or repo HEAD.
                permission: Optional worker shell permission override (``deny``, ``ask``, ``safe``, ``full`` for
                    native workers, or an adapter-supported daemon mode such as ``auto`` or ``workspace-write`` for
                    external harnesses).
                model: Optional model override for this task's worker daemon; defaults to the Bot's configured model.
                effort: Optional reasoning effort override for this task's worker daemon (e.g. low/medium/high/ultra);
                    defaults to the Bot's configured effort.
                harness: Optional worker harness override (e.g. ``zettcode``, ``claude-code``, ``codex``, ``agy``);
                    defaults to the Bot's configured harness.
            """
            try:
                resolved = self._require_bot_id(bot_id)
                coordinator = coordinator_provider()
                task = await coordinator.dispatch_task(
                    resolved,
                    title,
                    prompt,
                    branch=_optional_arg(branch),
                    base_ref=_optional_arg(base_ref),
                    permission=_optional_arg(permission),
                    model=_optional_arg(model),
                    effort=_optional_arg(effort),
                    harness=_optional_arg(harness),
                )
                return json.dumps(_format_task_brief(task), indent=2)
            except _TOOL_ERRORS as error:
                return json.dumps({"error": str(error)})

        return bot_dispatch_task

    def _list_tool(self, bot_id: str | None) -> AgentTool:
        coordinator_provider = self._coordinator_provider

        @tool(
            name=BOT_LIST_TASKS_TOOL,
            guidelines=(
                "Use to list this Bot's user-assigned task records, optionally filtered by stored status "
                "(running, completed, failed, or cancelled).",
                "Tasks are returned in creation order, oldest first; use bot_get_task for live daemon state and the "
                "worker's latest reply.",
            ),
        )
        async def bot_list_tasks(status: str | None = None) -> str:
            """List worktree tasks tracked for this Bot, optionally filtered by stored status.

            Args:
                status: Optional filter: ``running``, ``completed``, ``failed``, or ``cancelled``.
            """
            try:
                resolved = self._require_bot_id(bot_id)
                coordinator = coordinator_provider()
                filter_status: str | None = None
                if status is not None and status.strip():
                    cleaned = status.strip().lower()
                    if cleaned not in VALID_TASK_STATUSES:
                        return json.dumps(
                            {"error": f"Invalid status {status!r}; expected {sorted(VALID_TASK_STATUSES)}"}
                        )
                    filter_status = cleaned
                tasks = await asyncio.to_thread(coordinator.list_tasks, resolved)
                if filter_status is not None:
                    tasks = [task for task in tasks if task.status == filter_status]
                return json.dumps(
                    {
                        "bot_id": resolved,
                        "tasks": [_format_task_brief(task) for task in tasks],
                    },
                    indent=2,
                )
            except _TOOL_ERRORS as error:
                return json.dumps({"error": str(error)})

        return bot_list_tasks

    def _get_tool(self, bot_id: str | None) -> AgentTool:
        coordinator_provider = self._coordinator_provider

        @tool(
            name=BOT_GET_TASK_TOOL,
            guidelines=(
                "Use to inspect one user-assigned task's stored fields, prompt, live worker daemon state (status, "
                "context, tokens, speed, model calls), and the worker's latest assistant reply.",
                "Live daemon fields and last_reply are null when the worker daemon or its transcript is unavailable.",
            ),
        )
        async def bot_get_task(task_id: str) -> str:
            """Inspect one Bot task's record, prompt, live daemon state, and latest worker reply.

            Args:
                task_id: Task ID returned by ``bot_dispatch_task`` or ``bot_list_tasks``.
            """
            try:
                resolved = self._require_bot_id(bot_id)
                coordinator = coordinator_provider()
                task = await asyncio.to_thread(coordinator.get_task, resolved, task_id)
                detail = await asyncio.to_thread(_format_task_detail, task, coordinator)
                return json.dumps(detail, indent=2)
            except _TOOL_ERRORS as error:
                return json.dumps({"error": str(error)})

        return bot_get_task

    def _update_tool(self, bot_id: str | None) -> AgentTool:
        coordinator_provider = self._coordinator_provider

        @tool(
            name=BOT_UPDATE_TASK_TOOL,
            guidelines=(
                "Use after reviewing a task's branch diff and tests yourself to record its outcome: status one of "
                "running, completed, failed, or cancelled, and/or a concise note with evidence.",
                "Apart from bot_cancel_task marking a task cancelled, this is the only way a task's stored status "
                "or note changes after dispatch; the program never transitions them automatically.",
            ),
        )
        async def bot_update_task(task_id: str, status: str | None = None, note: str | None = None) -> str:
            """Update one Bot task's stored status and/or note and return its full detail.

            Args:
                task_id: Task ID returned by ``bot_dispatch_task`` or ``bot_list_tasks``.
                status: Optional new stored status: ``running``, ``completed``, ``failed``, or ``cancelled``.
                note: Optional note (verdict, evidence, or follow-up instructions); pass an empty string to clear it.
            """
            if status is None and note is None:
                return json.dumps({"error": "Pass at least one of status or note to update a task."})
            try:
                resolved = self._require_bot_id(bot_id)
                coordinator = coordinator_provider()
                updated = await coordinator.update_task(resolved, task_id, status=status, note=note)
                detail = await asyncio.to_thread(_format_task_detail, updated, coordinator)
                return json.dumps(detail, indent=2)
            except _TOOL_ERRORS as error:
                return json.dumps({"error": str(error)})

        return bot_update_task

    def _cancel_tool(self, bot_id: str | None) -> AgentTool:
        coordinator_provider = self._coordinator_provider

        @tool(
            name=BOT_CANCEL_TASK_TOOL,
            guidelines=(
                "Use to stop a task's worker daemon and mark the task cancelled.",
                "Pass cleanup_worktree=True only when the task's git worktree and uncommitted state are no longer "
                "needed.",
            ),
        )
        async def bot_cancel_task(task_id: str, cleanup_worktree: bool = False) -> str:
            """Stop a task's worker daemon (if any), mark it cancelled, and optionally remove its worktree.

            Args:
                task_id: Task ID to cancel.
                cleanup_worktree: When True, also removes the task's git worktree directory.
            """
            try:
                resolved = self._require_bot_id(bot_id)
                coordinator = coordinator_provider()
                task = await coordinator.cancel_task(resolved, task_id, cleanup_worktree=cleanup_worktree)
                return json.dumps(_format_task_brief(task), indent=2)
            except _TOOL_ERRORS as error:
                return json.dumps({"error": str(error)})

        return bot_cancel_task

    def _delete_tool(self, bot_id: str | None) -> AgentTool:
        coordinator_provider = self._coordinator_provider

        @tool(
            name=BOT_DELETE_TASK_TOOL,
            guidelines=(
                "Use to remove a task record from this Bot's ledger; its worker daemon is stopped best-effort.",
                "The task's git worktree is kept unless remove_worktree=True.",
            ),
        )
        async def bot_delete_task(task_id: str, remove_worktree: bool = False) -> str:
            """Stop a task's worker daemon best-effort, optionally remove its worktree, and delete its record.

            Args:
                task_id: Task ID to delete.
                remove_worktree: When True, also removes the task's git worktree directory.
            """
            try:
                resolved = self._require_bot_id(bot_id)
                coordinator = coordinator_provider()
                deleted = await coordinator.delete_task(resolved, task_id, remove_worktree=remove_worktree)
                return json.dumps(_format_task_brief(deleted), indent=2)
            except _TOOL_ERRORS as error:
                return json.dumps({"error": str(error)})

        return bot_delete_task

    def _set_title_tool(self, bot_id: str | None, session_id: str | None) -> AgentTool:
        coordinator_provider = self._coordinator_provider
        session_store = self._session_store

        @tool(
            name=BOT_SET_TITLE_TOOL,
            guidelines=(
                "Use to set or rename this Bot's own conversation title (shown in the header, sidebar, and session "
                "lists) when the user asks to name or rename the conversation, or when a concise descriptive title "
                "is clearly useful once the topic is established.",
                "Conversation titles are distinct from worktree task titles (`bot_dispatch_task(title=...)` and the "
                "Bot Tasks panel); this tool only edits this Bot's own current conversation title, never another "
                "session or a task record.",
                "A title set with this tool acts like a user-set manual title and prevents automatic background title "
                "generation from overwriting it. If the user already chose a title, only overwrite it when the user "
                "asks to rename the conversation.",
            ),
        )
        async def bot_set_title(title: str) -> str:
            """Set or rename this Bot's own current conversation title.

            Args:
                title: Short human-readable title for this Bot conversation (1–200 characters after trimming).
            """
            try:
                resolved = self._require_bot_id(bot_id)
                if not session_id:
                    raise ValueError("This Bot session has no session id to rename.")
                coordinator = coordinator_provider()
                previous, stored = await coordinator.set_bot_session_title(
                    resolved,
                    title,
                    expected_session_id=session_id,
                    fallback_store=session_store,
                )
                return json.dumps(
                    {
                        "bot_id": resolved,
                        "session_id": session_id,
                        "previous_title": previous,
                        "title": stored,
                    },
                    indent=2,
                )
            except _TOOL_ERRORS as error:
                return json.dumps({"error": str(error)})

        return bot_set_title
