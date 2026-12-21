"""Worktree daemon orchestrator and broker completion wakeup coordinator for Bots.

Connects :class:`~zettcode.sdk.bots.BotRegistry`, :class:`~zettcode.sdk.bot_tasks.BotTaskStore`,
:class:`~zettcode.sdk.worktrees.WorktreeManager`, and worktree daemons (:mod:`zettcode.sdk.daemons`).

When running against the local session broker, :class:`BotCoordinator` registers a dedicated external broker session
so it can dispatch prompts with ``raw=True`` (which the broker promotes to ``direct=True`` for worktree daemons).
Each finished worktree daemon then replies directly back to the coordinator via ``send_back()``, avoiding duplicate
raw turns in the Bot's conversation. The coordinator updates the persistent task ledger, stops the finished daemon,
schedules queued/dependent tasks up to ``bot.max_concurrency``, and delivers a single structured ``via="agent"``
completion wakeup to the Bot's orchestrator session.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import uuid
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from .bot_tasks import BotTask, BotTaskCounts, BotTaskStore, TaskStatus
from .bots import BotRecord, BotRegistry
from .errors import BotNotFoundError, BotTaskNotFoundError, SendError, SessionNotFoundError
from .types import DaemonInfo, IncomingMessage
from .worktrees import WorktreeInfo, WorktreeManager

__all__ = [
    "BotCoordinator",
    "format_completion_wakeup",
    "format_worker_prompt",
    "get_default_coordinator",
    "reset_default_coordinator",
    "set_default_coordinator",
]

logger = logging.getLogger("zettcode.sdk.bots")

SpawnWorker = Callable[..., Awaitable[DaemonInfo]]
StopWorker = Callable[..., Awaitable[str]]
DispatchPrompt = Callable[[str, str | None, str], Awaitable[None]]
NotifyBot = Callable[[BotRecord, str], Awaitable[None]]
ListWorkers = Callable[[], list[DaemonInfo]]

_DEFAULT_LOCK = threading.Lock()
_DEFAULT_COORDINATOR: BotCoordinator | None = None


def get_default_coordinator() -> BotCoordinator:
    """Return the process-shared :class:`BotCoordinator`, creating it lazily on first use."""
    global _DEFAULT_COORDINATOR
    with _DEFAULT_LOCK:
        if _DEFAULT_COORDINATOR is None:
            _DEFAULT_COORDINATOR = BotCoordinator()
        return _DEFAULT_COORDINATOR


def set_default_coordinator(coordinator: BotCoordinator) -> BotCoordinator:
    """Replace the process-shared :class:`BotCoordinator` (used by tests and custom hosts)."""
    global _DEFAULT_COORDINATOR
    with _DEFAULT_LOCK:
        _DEFAULT_COORDINATOR = coordinator
        return coordinator


def reset_default_coordinator() -> None:
    """Clear the process-shared :class:`BotCoordinator` so the next lookup constructs a fresh instance."""
    global _DEFAULT_COORDINATOR
    with _DEFAULT_LOCK:
        _DEFAULT_COORDINATOR = None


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
        broker_directory: Path | None = None,
        on_change: Callable[[str], None] | None = None,
    ) -> None:
        self.registry = registry if registry is not None else BotRegistry()
        self.tasks = tasks if tasks is not None else BotTaskStore()
        self.worktrees = worktrees if worktrees is not None else WorktreeManager()
        self._spawn_worker = spawn_worker or _default_spawn_worker
        self._stop_worker = stop_worker or _default_stop_worker
        self._list_workers = list_workers or _default_list_workers
        self._custom_dispatch = dispatch_prompt
        self._custom_notify = notify_bot
        self._broker_directory = broker_directory
        self._broker_client: Any | None = None
        self._broker_lock: asyncio.Lock | None = None
        self._broker_tasks: set[asyncio.Task[object]] = set()
        self._listeners: list[Callable[[str], None]] = []
        if on_change is not None:
            self._listeners.append(on_change)
        self._bot_locks: dict[str, asyncio.Lock] = {}
        self._active_daemons: dict[str, tuple[str, str]] | None = None
        self._active_daemons_lock = threading.RLock()

    def _ensure_active_daemons(self) -> dict[str, tuple[str, str]]:
        with self._active_daemons_lock:
            if self._active_daemons is None:
                self._active_daemons = self.tasks.list_running_daemons()
            return self._active_daemons

    def _track_daemon(self, daemon_session_id: str | None, bot_id: str, task_id: str) -> None:
        if not daemon_session_id:
            return
        with self._active_daemons_lock:
            self._ensure_active_daemons()[daemon_session_id] = (bot_id, task_id)

    def _untrack_daemon(self, daemon_session_id: str | None) -> None:
        if not daemon_session_id:
            return
        with self._active_daemons_lock:
            if self._active_daemons is not None:
                self._active_daemons.pop(daemon_session_id, None)

    def _untrack_bot_daemons(self, bot_id: str) -> None:
        with self._active_daemons_lock:
            if self._active_daemons is not None:
                stale = [sid for sid, (bid, _tid) in self._active_daemons.items() if bid == bot_id]
                for sid in stale:
                    self._active_daemons.pop(sid, None)

    def is_active_worker(self, sender_session_id: str | None) -> bool:
        """Return whether ``sender_session_id`` belongs to a currently running Bot worktree daemon (O(1))."""
        if not sender_session_id:
            return False
        with self._active_daemons_lock:
            return sender_session_id in self._ensure_active_daemons()

    async def _ensure_broker_client(self) -> Any:
        """Lazily connect a registered external broker session so ``raw=True`` dispatch and replies work."""
        from zettcode.broker.client import BrokerClient
        from zettcode.broker.files import broker_dir
        from zettcode.broker.models import Incoming, Receipt, SessionInfo
        from zettcode.broker.protocol import KIND_EXTERNAL

        if self._broker_lock is None:
            self._broker_lock = asyncio.Lock()
        async with self._broker_lock:
            if self._broker_client is not None and self._broker_client.connected:
                return self._broker_client
            if self._broker_client is not None:
                with contextlib.suppress(Exception):
                    await self._broker_client.close()
                self._broker_client = None

            def _on_incoming(incoming: Incoming) -> Receipt:
                sender_id = incoming.sender.session_id
                if not sender_id:
                    return Receipt(False, "missing sender id")
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    return Receipt(False, "coordinator event loop is not running")
                task = loop.create_task(self._handle_broker_reply(sender_id, incoming.text))
                self._broker_tasks.add(task)
                task.add_done_callback(self._broker_tasks.discard)
                return Receipt(True, disposition="received")

            client = BrokerClient(
                on_message=_on_incoming,
                directory=self._broker_directory or broker_dir(),
            )
            client.set_session(
                SessionInfo(
                    session_id=f"bot-coordinator-{os.getpid()}-{uuid.uuid4().hex[:6]}",
                    title="Bot Coordinator",
                    workspace="",
                    status="idle",
                    kind=KIND_EXTERNAL,
                    direct=False,
                )
            )
            await client.start()
            if not await client.wait_connected(5.0):
                reason = client.last_error or "No session broker answered"
                await client.close()
                raise SendError("offline", reason)
            if not await client.wait_registered(5.0):
                conflict = client.conflict or "Coordinator failed to register with session broker"
                await client.close()
                raise SendError("offline", conflict)
            self._broker_client = client
            return client

    async def _handle_broker_reply(self, sender_session_id: str, text: str) -> None:
        try:
            await self.handle_worker_message(sender_session_id, text)
        except Exception as error:  # noqa: BLE001 - isolate background reply errors
            logger.warning(
                "bot_coordinator.broker_reply_failed",
                extra={"sender_id": sender_session_id, "reason": str(error)},
            )

    async def _dispatch_prompt(self, daemon_session_id: str, bot_session_id: str | None, prompt: str) -> None:
        if self._custom_dispatch is not None:
            await self._custom_dispatch(daemon_session_id, bot_session_id, prompt)
            return
        from zettcode.broker.models import SendError as BrokerSendError
        from zettcode.broker.protocol import VIA_EXTERNAL
        from zettcode.modes import MODE_FOLLOWUP

        broker = await self._ensure_broker_client()
        try:
            delivered = await broker.send(
                daemon_session_id,
                prompt,
                via=VIA_EXTERNAL,
                raw=True,
                mode=MODE_FOLLOWUP,
                exact=True,
            )
        except BrokerSendError as error:
            raise SendError(error.reason, str(error)) from error
        if not delivered.direct:
            raise SendError(
                "rejected",
                f"Worker daemon {daemon_session_id} did not accept direct prompt dispatch",
            )

    async def _notify_bot(self, bot: BotRecord, text: str) -> None:
        if self._custom_notify is not None:
            await self._custom_notify(bot, text)
            return
        if not bot.session_id:
            return
        from zettcode.broker.protocol import VIA_AGENT
        from zettcode.modes import MODE_FOLLOWUP

        with contextlib.suppress(Exception):
            broker = await self._ensure_broker_client()
            await broker.send(
                bot.session_id,
                text,
                via=VIA_AGENT,
                mode=MODE_FOLLOWUP,
                exact=True,
            )

    async def aclose(self) -> None:
        """Disconnect the coordinator's broker session and await pending reply handlers."""
        pending = list(self._broker_tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._broker_tasks.clear()
        client, self._broker_client = self._broker_client, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()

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
                    self._untrack_daemon(task.daemon_session_id)
                if cleanup_worktrees and task.worktree_path is not None:
                    with contextlib.suppress(Exception):
                        await self.worktrees.remove(record.workspace, task.worktree_path, force=True)
            self._untrack_bot_daemons(bot_id)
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
        async with self._lock_for(bot_id):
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
                await self._schedule_locked(bot_id)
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
        changed = bool(cascaded)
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
                self._track_daemon(daemon.session_id, bot_id, task.task_id)
                brief = format_worker_prompt(bot, running, worktree)
                await self._dispatch_prompt(daemon.session_id, bot.session_id, brief)
                started.append(running)
                changed = True
            except Exception as error:  # noqa: BLE001 - isolate launch failures per task
                if daemon is not None:
                    self._untrack_daemon(daemon.session_id)
                    with contextlib.suppress(Exception):
                        await self._stop_worker(daemon.session_id, force=True, keep=False)
                if worktree is not None:
                    with contextlib.suppress(Exception):
                        await self.worktrees.remove(
                            bot.workspace,
                            worktree.path,
                            force=True,
                            delete_branch=worktree.branch if worktree.branch_created else None,
                        )
                failed = self.tasks.mark_failed(bot_id, task.task_id, error=f"Failed to start task: {error}")
                changed = True
                await self._safe_notify(
                    bot,
                    format_completion_wakeup(bot, failed, counts=self.tasks.counts(bot_id)),
                )
                for blocked in self.tasks.fail_blocked_dependents(bot_id):
                    await self._safe_notify(
                        bot,
                        format_completion_wakeup(bot, blocked, counts=self.tasks.counts(bot_id)),
                    )

        if changed:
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
        tracked = self._ensure_active_daemons().get(sender_session_id)
        if tracked is not None:
            bot_id, task_id = tracked
        else:
            matched = self.tasks.find_by_daemon(sender_session_id)
            if matched is None or matched.status != "running":
                return None
            bot_id, task_id = matched.bot_id, matched.task_id

        async with self._lock_for(bot_id):
            try:
                bot = self.registry.get(bot_id)
                current = self.tasks.get_task(bot_id, task_id)
            except (BotNotFoundError, BotTaskNotFoundError):
                self._untrack_daemon(sender_session_id)
                return None
            if current.status != "running":
                self._untrack_daemon(sender_session_id)
                return current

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

            self._untrack_daemon(current.daemon_session_id)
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
                self._untrack_daemon(task.daemon_session_id)
                try:
                    await asyncio.shield(self._stop_worker(task.daemon_session_id, force=True, keep=False))
                except (SessionNotFoundError, Exception):
                    pass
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
            live = {d.session_id: d.status for d in self._list_workers()} if running else {}
            dead_tasks: list[BotTask] = []
            for task in running:
                sid = task.daemon_session_id
                if sid is None or live.get(sid) not in ("starting", "idle", "working"):
                    self._untrack_daemon(sid)
                    failed = self.tasks.mark_failed(
                        bot_id,
                        task.task_id,
                        error="Worker daemon is no longer running",
                    )
                    dead_tasks.append(failed)
                else:
                    self._track_daemon(sid, bot_id, task.task_id)
            started = await self._schedule_locked(bot_id)
            if dead_tasks:
                counts = self.tasks.counts(bot_id)
                for failed in dead_tasks:
                    await self._safe_notify(
                        bot,
                        format_completion_wakeup(bot, failed, started_next=started, counts=counts),
                    )
                self._emit_change(bot_id)
            return dead_tasks

    async def reconcile_all(self) -> dict[str, list[BotTask]]:
        """Reconcile dead worker daemons and resume queued work across all registered Bots."""
        results: dict[str, list[BotTask]] = {}
        for bot in self.registry.list():
            counts = self.tasks.counts(bot.bot_id)
            if counts.running == 0 and counts.pending == 0:
                continue
            with contextlib.suppress(BotNotFoundError):
                dead = await self.reconcile(bot.bot_id)
                if dead:
                    results[bot.bot_id] = dead
        return results

    async def _safe_notify(self, bot: BotRecord, text: str) -> None:
        try:
            await self._notify_bot(bot, text)
        except Exception as error:  # noqa: BLE001 - wakeup failure must not corrupt task ledger
            logger.warning("bot_coordinator.notify_failed", extra={"bot_id": bot.bot_id, "reason": str(error)})
