"""Worktree daemon orchestrator and broker completion wakeup coordinator for Bots.

Connects :class:`~zettcode.sdk.bots.BotRegistry`, :class:`~zettcode.sdk.bot_tasks.BotTaskStore`,
:class:`~zettcode.sdk.worktrees.WorktreeManager`, and worktree daemons (:mod:`zettcode.sdk.daemons`).
Each dispatched task runs in an isolated git worktree daemon; when the daemon finishes and replies over the broker,
the coordinator updates the task ledger, schedules dependent or queued tasks up to ``bot.max_concurrency``, and
delivers a structured completion wakeup to the Bot's orchestrator session.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from .bot_tasks import BotTask, BotTaskCounts, BotTaskStore, TaskStatus
from .bots import BotRecord, BotRegistry
from .errors import SessionNotFoundError
from .types import DaemonInfo, IncomingMessage
from .worktrees import WorktreeInfo, WorktreeManager

__all__ = [
    "BotCoordinator",
    "format_completion_wakeup",
    "format_worker_prompt",
]

logger = logging.getLogger("zettcode.sdk.bots")

SpawnWorker = Callable[..., Awaitable[DaemonInfo]]
StopWorker = Callable[..., Awaitable[str]]
DispatchPrompt = Callable[[str, str | None, str], Awaitable[None]]
NotifyBot = Callable[[BotRecord, str], Awaitable[None]]
ListWorkers = Callable[[], list[DaemonInfo]]


def format_worker_prompt(bot: BotRecord, task: BotTask, worktree: WorktreeInfo) -> str:
    """Format the initial execution brief sent to a task's worktree daemon."""
    lines = [
        f"You are a worktree execution worker dispatched by Bot '{bot.name}' ({bot.bot_id}).",
        f"Task ID: {task.task_id}",
        f"Title: {task.title}",
        f"Worktree: {worktree.path}",
        f"Branch: {worktree.branch} (base: {worktree.base_ref})",
        "",
        "Complete the following task in this worktree. Keep changes scoped to the task, run relevant checks/tests, "
        "commit or leave clean verifiable work on this branch, and finish with a concise summary of what changed and "
        "verification results:",
        "",
        task.prompt,
    ]
    return "\n".join(lines)


def format_completion_wakeup(
    bot: BotRecord,
    task: BotTask,
    *,
    started_next: Sequence[BotTask] = (),
    counts: BotTaskCounts | None = None,
    git_summary: str = "",
) -> str:
    """Build the structured broker wakeup delivered to the Bot session when a task finishes."""
    header = f"[Bot Task {task.status.upper()}] {task.task_id}: {task.title}"
    lines = [header]
    if task.branch:
        lines.append(f"Branch: {task.branch}")
    if task.worktree_path is not None:
        lines.append(f"Worktree: {task.worktree_path}")
    if task.status == "completed" and task.summary:
        lines.extend(["", "Summary:", task.summary])
    elif task.error:
        lines.extend(["", f"Reason: {task.error}"])
    if git_summary:
        lines.extend(["", git_summary])
    if started_next:
        started_str = ", ".join(f"{item.task_id} ({item.title})" for item in started_next)
        lines.extend(["", f"Auto-started queued tasks: {started_str}"])
    if counts is not None:
        lines.append(
            f"Queue status ({bot.name}): {counts.running} running, {counts.pending} pending, "
            f"{counts.completed} completed, {counts.failed} failed, {counts.cancelled} cancelled."
        )
    return "\n".join(lines)


async def _default_spawn_worker(
    workspace: Path,
    *,
    name: str,
    title: str,
    permission: str,
    model: str | None = None,
    effort: str | None = None,
    parent_session_id: str | None = None,
) -> DaemonInfo:
    from .daemons import spawn_daemon

    return await spawn_daemon(
        workspace,
        name=name,
        title=title,
        permission=permission,
        model=model,
        effort=effort,
        parent_session_id=parent_session_id,
    )


async def _default_stop_worker(session_id: str, *, force: bool = True, keep: bool = False) -> str:
    from .daemons import stop_daemon

    return await stop_daemon(session_id, force=force, keep=keep)


def _default_list_workers() -> list[DaemonInfo]:
    from .daemons import list_daemons

    return list_daemons()


async def _post_broker_message(
    to_session_id: str,
    text: str,
    *,
    sender_name: str,
    direct: bool = False,
) -> None:
    """Deliver one message via the local session broker's HTTP ``POST /messages`` endpoint."""
    import httpx

    from zettcode.broker.files import broker_dir, read_note
    from zettcode.broker.protocol import PROTOCOL_VERSION, Refused

    from .errors import SendError

    note = read_note(broker_dir())
    if note is None:
        raise SendError("offline", "No session broker is running, so the worktree daemon cannot be reached")
    if note.version != PROTOCOL_VERSION:
        raise SendError(
            "invalid",
            f"The session broker speaks protocol {note.version}, not {PROTOCOL_VERSION}; restart it",
        )
    body: dict[str, Any] = {
        "to": to_session_id,
        "text": text,
        "via": "external",
        "mode": "followup",
        "from": {"name": sender_name},
    }
    if direct:
        body["direct"] = True
    try:
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as http:
            response = await http.post(
                f"http://127.0.0.1:{note.port}/messages",
                json=body,
                headers={"Authorization": f"Bearer {note.token}"},
            )
    except httpx.HTTPError as error:
        raise SendError("offline", f"The session broker could not be reached: {error}") from error
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if response.status_code != 200 or not isinstance(payload, dict):
        refused = Refused.from_wire(payload.get("error") if isinstance(payload, dict) else None)
        raise SendError(refused.reason, str(refused))


async def _default_dispatch_prompt(daemon_session_id: str, bot_session_id: str | None, prompt: str) -> None:
    """Send the initial task prompt to a worktree daemon over the local session broker."""
    sender = f"bot:{bot_session_id}" if bot_session_id else "zettcode bot coordinator"
    await _post_broker_message(daemon_session_id, prompt, sender_name=sender, direct=True)


async def _default_notify_bot(bot: BotRecord, text: str) -> None:
    """Deliver a task completion wakeup into the Bot's active session via the local broker."""
    if not bot.session_id:
        return
    with contextlib.suppress(Exception):
        await _post_broker_message(bot.session_id, text, sender_name=f"bot-worker:{bot.bot_id}", direct=False)


def _extract_summary(text: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        return "Completed with no output."
    paragraphs = [part.strip() for part in cleaned.split("\n\n") if part.strip()]
    if not paragraphs:
        return cleaned[:400]
    first = paragraphs[-1] if len(paragraphs) > 1 and len(paragraphs[-1]) <= 600 else paragraphs[0]
    return first[:600]


class BotCoordinator:
    """Coordinates Bot CRUD, task queueing, worktree lifecycle, daemon dispatch, and completion wakeups."""

    def __init__(
        self,
        *,
        registry: BotRegistry | None = None,
        tasks: BotTaskStore | None = None,
        worktrees: WorktreeManager | None = None,
        spawn_worker: SpawnWorker | None = None,
        stop_worker: StopWorker | None = None,
        list_workers: ListWorkers | None = None,
        dispatch_prompt: DispatchPrompt | None = None,
        notify_bot: NotifyBot | None = None,
        on_change: Callable[[str], None] | None = None,
    ) -> None:
        self.registry = registry if registry is not None else BotRegistry()
        self.tasks = tasks if tasks is not None else BotTaskStore()
        self.worktrees = worktrees if worktrees is not None else WorktreeManager()
        self._spawn_worker = spawn_worker or _default_spawn_worker
        self._stop_worker = stop_worker or _default_stop_worker
        self._list_workers = list_workers or _default_list_workers
        self._dispatch_prompt = dispatch_prompt or _default_dispatch_prompt
        self._notify_bot = notify_bot or _default_notify_bot
        self._listeners: list[Callable[[str], None]] = []
        if on_change is not None:
            self._listeners.append(on_change)
        self._bot_locks: dict[str, asyncio.Lock] = {}

    def subscribe(self, listener: Callable[[str], None]) -> Callable[[], None]:
        """Register a callback invoked with ``bot_id`` whenever Bot or task state changes."""
        self._listeners.append(listener)

        def _unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(listener)

        return _unsubscribe

    def _emit_change(self, bot_id: str) -> None:
        for listener in list(self._listeners):
            try:
                listener(bot_id)
            except Exception as error:  # noqa: BLE001 - isolate UI listeners from orchestration
                logger.warning("bot_coordinator.listener_failed", extra={"bot_id": bot_id, "reason": str(error)})

    def _lock_for(self, bot_id: str) -> asyncio.Lock:
        lock = self._bot_locks.get(bot_id)
        if lock is None:
            lock = asyncio.Lock()
            self._bot_locks[bot_id] = lock
        return lock

    def list_bots(self) -> list[BotRecord]:
        return self.registry.list()

    def get_bot(self, bot_id: str) -> BotRecord:
        return self.registry.get(bot_id)

    def create_bot(self, name: str, workspace: Path | str, **kwargs: Any) -> BotRecord:
        record = self.registry.create(name, workspace, **kwargs)
        self._emit_change(record.bot_id)
        return record

    def update_bot(self, bot_id: str, **kwargs: Any) -> BotRecord:
        record = self.registry.update(bot_id, **kwargs)
        self._emit_change(record.bot_id)
        return record

    async def delete_bot(self, bot_id: str, *, cleanup_worktrees: bool = False) -> BotRecord:
        """Stop any running tasks for ``bot_id``, remove its ledger, and delete the Bot record."""
        async with self._lock_for(bot_id):
            record = self.registry.get(bot_id)
            for task in self.tasks.list_tasks(bot_id):
                if task.status == "running" and task.daemon_session_id:
                    with contextlib.suppress(Exception):
                        await self._stop_worker(task.daemon_session_id, force=True, keep=False)
                if cleanup_worktrees and task.worktree_path is not None:
                    with contextlib.suppress(Exception):
                        await self.worktrees.remove(record.workspace, task.worktree_path, force=True)
            self.tasks.delete_bot_tasks(bot_id)
            deleted = self.registry.delete(bot_id)
        self._emit_change(bot_id)
        return deleted

    def list_tasks(self, bot_id: str, *, status: TaskStatus | None = None) -> list[BotTask]:
        self.registry.get(bot_id)
        return self.tasks.list_tasks(bot_id, status=status)

    def get_task(self, bot_id: str, task_id: str) -> BotTask:
        self.registry.get(bot_id)
        return self.tasks.get_task(bot_id, task_id)

    def counts(self, bot_id: str) -> BotTaskCounts:
        return self.tasks.counts(bot_id)

    async def submit_task(
        self,
        bot_id: str,
        title: str,
        prompt: str,
        *,
        task_id: str | None = None,
        depends_on: Sequence[str] = (),
        branch: str | None = None,
        base_ref: str | None = None,
        permission: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        auto_start: bool = True,
    ) -> BotTask:
        """Enqueue a task for ``bot_id`` and immediately start eligible work up to ``max_concurrency``."""
        self.registry.get(bot_id)
        created = self.tasks.enqueue(
            bot_id,
            title,
            prompt,
            task_id=task_id,
            depends_on=depends_on,
            branch=branch,
            base_ref=base_ref,
            permission=permission,
            model=model,
            effort=effort,
        )
        self._emit_change(bot_id)
        if auto_start:
            await self.schedule(bot_id)
        return self.tasks.get_task(bot_id, created.task_id)

    async def schedule(self, bot_id: str) -> list[BotTask]:
        """Start any eligible pending tasks for ``bot_id`` up to ``bot.max_concurrency``."""
        async with self._lock_for(bot_id):
            return await self._schedule_locked(bot_id)

    async def _schedule_locked(self, bot_id: str) -> list[BotTask]:
        bot = self.registry.get(bot_id)
        cascaded = self.tasks.fail_blocked_dependents(bot_id)
        for blocked in cascaded:
            await self._safe_notify(
                bot,
                format_completion_wakeup(bot, blocked, counts=self.tasks.counts(bot_id)),
            )

        started: list[BotTask] = []
        runnable = self.tasks.next_runnable(bot_id, max_concurrency=bot.max_concurrency)
        for task in runnable:
            worktree: WorktreeInfo | None = None
            daemon: DaemonInfo | None = None
            try:
                worktree = await self.worktrees.create(
                    bot.bot_id,
                    task.task_id,
                    bot.workspace,
                    branch=task.branch,
                    base_ref=task.base_ref or bot.base_branch,
                )
                daemon = await self._spawn_worker(
                    worktree.path,
                    name=f"bot-{bot.bot_id}-{task.task_id}",
                    title=f"{bot.name}: {task.title}",
                    permission=task.permission or bot.worker_permission,
                    model=task.model or bot.model,
                    effort=task.effort or bot.effort,
                    parent_session_id=bot.session_id,
                )
                running = self.tasks.mark_running(
                    bot_id,
                    task.task_id,
                    worktree_path=worktree.path,
                    branch=worktree.branch,
                    daemon_session_id=daemon.session_id,
                )
                brief = format_worker_prompt(bot, running, worktree)
                await self._dispatch_prompt(daemon.session_id, bot.session_id, brief)
                started.append(running)
            except Exception as error:  # noqa: BLE001 - isolate launch failures per task
                if daemon is not None:
                    with contextlib.suppress(Exception):
                        await self._stop_worker(daemon.session_id, force=True, keep=False)
                if worktree is not None:
                    with contextlib.suppress(Exception):
                        await self.worktrees.remove(
                            bot.workspace,
                            worktree.path,
                            force=True,
                            delete_branch=worktree.branch if not task.branch else None,
                        )
                failed = self.tasks.mark_failed(bot_id, task.task_id, error=f"Failed to start task: {error}")
                await self._safe_notify(
                    bot,
                    format_completion_wakeup(bot, failed, counts=self.tasks.counts(bot_id)),
                )
                # Cascade any dependents blocked by this launch failure.
                for blocked in self.tasks.fail_blocked_dependents(bot_id):
                    await self._safe_notify(
                        bot,
                        format_completion_wakeup(bot, blocked, counts=self.tasks.counts(bot_id)),
                    )

        if started or cascaded:
            self._emit_change(bot_id)
        return started

    async def handle_worker_message(
        self,
        sender_session_id: str,
        text: str,
        *,
        failed: bool = False,
    ) -> BotTask | None:
        """Process a completion or failure message returned by a worktree daemon over the broker.

        Returns the updated :class:`BotTask` when ``sender_session_id`` belongs to a running task, else ``None``.
        """
        matched = self.tasks.find_by_daemon(sender_session_id)
        if matched is None or matched.status != "running":
            return None

        bot_id = matched.bot_id
        async with self._lock_for(bot_id):
            current = self.tasks.get_task(bot_id, matched.task_id)
            if current.status != "running":
                return current
            bot = self.registry.get(bot_id)
            cleaned = text.strip()
            is_failure = failed or cleaned.lower().startswith("the turn failed")
            git_summary = ""
            if current.worktree_path is not None:
                with contextlib.suppress(Exception):
                    git_summary = await self.worktrees.status_summary(current.worktree_path)

            if is_failure:
                finished = self.tasks.mark_failed(
                    bot_id,
                    current.task_id,
                    error=_extract_summary(cleaned) if cleaned else "Worktree daemon reported failure",
                    output_excerpt=cleaned,
                )
            else:
                finished = self.tasks.mark_completed(
                    bot_id,
                    current.task_id,
                    summary=_extract_summary(cleaned),
                    output_excerpt=cleaned,
                )

            if current.daemon_session_id:
                with contextlib.suppress(Exception):
                    await self._stop_worker(current.daemon_session_id, force=True, keep=False)

            started_next = await self._schedule_locked(bot_id)
            counts = self.tasks.counts(bot_id)
            wakeup = format_completion_wakeup(
                bot,
                finished,
                started_next=started_next,
                counts=counts,
                git_summary=git_summary,
            )
            await self._safe_notify(bot, wakeup)

        self._emit_change(bot_id)
        return finished

    async def on_broker_message(self, message: IncomingMessage) -> BotTask | None:
        """Handle an SDK :class:`IncomingMessage` if it came from a running Bot worktree daemon."""
        if not message.sender_id:
            return None
        return await self.handle_worker_message(message.sender_id, message.text)

    async def cancel_task(
        self,
        bot_id: str,
        task_id: str,
        *,
        reason: str = "Cancelled by user",
        cleanup_worktree: bool = False,
    ) -> BotTask:
        """Cancel a pending or running task, stopping its daemon and scheduling any freed slot."""
        async with self._lock_for(bot_id):
            bot = self.registry.get(bot_id)
            task = self.tasks.get_task(bot_id, task_id)
            if task.is_terminal:
                return task
            if task.status == "running" and task.daemon_session_id:
                with contextlib.suppress(SessionNotFoundError, Exception):
                    await self._stop_worker(task.daemon_session_id, force=True, keep=False)
            if cleanup_worktree and task.worktree_path is not None:
                with contextlib.suppress(Exception):
                    await self.worktrees.remove(bot.workspace, task.worktree_path, force=True)
            cancelled = self.tasks.mark_cancelled(bot_id, task_id, reason=reason)
            await self._schedule_locked(bot_id)
        self._emit_change(bot_id)
        return cancelled

    async def reconcile(self, bot_id: str) -> list[BotTask]:
        """Mark running tasks whose worktree daemons have died as ``failed`` and schedule queued tasks."""
        async with self._lock_for(bot_id):
            bot = self.registry.get(bot_id)
            running = self.tasks.list_tasks(bot_id, status="running")
            if not running:
                return []
            live = {d.session_id: d.status for d in self._list_workers()}
            dead_tasks: list[BotTask] = []
            for task in running:
                sid = task.daemon_session_id
                if sid is None or live.get(sid) not in ("starting", "idle", "working"):
                    failed = self.tasks.mark_failed(
                        bot_id,
                        task.task_id,
                        error="Worker daemon is no longer running",
                    )
                    dead_tasks.append(failed)
            if dead_tasks:
                started = await self._schedule_locked(bot_id)
                counts = self.tasks.counts(bot_id)
                for failed in dead_tasks:
                    await self._safe_notify(
                        bot,
                        format_completion_wakeup(bot, failed, started_next=started, counts=counts),
                    )
                self._emit_change(bot_id)
            return dead_tasks

    async def _safe_notify(self, bot: BotRecord, text: str) -> None:
        try:
            await self._notify_bot(bot, text)
        except Exception as error:  # noqa: BLE001 - wakeup failure must not corrupt task ledger
            logger.warning("bot_coordinator.notify_failed", extra={"bot_id": bot.bot_id, "reason": str(error)})
