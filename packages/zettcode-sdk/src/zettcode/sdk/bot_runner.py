"""Worktree daemon orchestrator and completion wakeup coordinator for Bots.

Connects :class:`~zettcode.sdk.bots.BotRegistry`, :class:`~zettcode.sdk.bot_tasks.BotTaskStore`,
:class:`~zettcode.sdk.worktrees.WorktreeManager`, and worktree daemons (:mod:`zettcode.sdk.daemons`).

:class:`BotCoordinator` dispatches a task through the Bot session's own client (or a host-supplied dispatcher), and
each finished worktree daemon replies directly back to that session. The worker also writes its outcome to a
per-launch result file, so a returning Bot can reconcile a finished worker from the persistent ledger. The coordinator
updates the ledger, stops the finished daemon, schedules queued/dependent tasks up to ``bot.max_concurrency`` while the
Bot session is hosted by this process, and delivers a structured ``via="agent"`` completion wakeup to the Bot.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from zettcode.filelock import SingletonLock
from zettcode.session_mode import normalize_bot_id

from .bot_tasks import BotTask, BotTaskCounts, BotTaskStore, TaskStatus
from .bots import BotRecord, BotRegistry, detach_bot_session_metadata
from .errors import BotNotFoundError, BotTaskNotFoundError, ConfigurationError, SendError, SessionNotFoundError
from .types import DaemonInfo, IncomingMessage
from .worktrees import WorktreeInfo, WorktreeManager

if TYPE_CHECKING:
    from .client import Client

__all__ = [
    "BOT_WAKEUP_SENDER_ID",
    "BotCoordinator",
    "TaskCancelWorktreeError",
    "WorkerMessage",
    "WorkerTranscript",
    "format_completion_wakeup",
    "format_worker_prompt",
    "get_default_coordinator",
    "read_worker_transcript",
    "reset_default_coordinator",
    "set_default_coordinator",
    "use_bot_coordinator",
]

logger = logging.getLogger("zettcode.sdk.bots")

#: Who a completion wakeup is delivered as when a host hands it to the Bot conversation. It is not a session id, so
#: no worker-reply interception mistakes a wakeup for a worktree daemon.
BOT_WAKEUP_SENDER_ID = "bot-tasks"

SpawnWorker = Callable[..., Awaitable[DaemonInfo]]
StopWorker = Callable[..., Awaitable[str]]
DispatchPrompt = Callable[[str, str | None, str], Awaitable[None]]
NotifyBot = Callable[[BotRecord, str], Awaitable[None]]
ListWorkers = Callable[[], list[DaemonInfo]]
BotClient = Callable[[BotRecord], "Client | None"]

_DEFAULT_LOCK = threading.Lock()
_DEFAULT_COORDINATOR: BotCoordinator | None = None
#: The coordinator the current context was handed, or ``None`` for the process-shared one.
_COORDINATOR_OVERRIDE: ContextVar[BotCoordinator | None] = ContextVar("zettcode_bot_coordinator", default=None)


@contextlib.contextmanager
def use_bot_coordinator(coordinator: BotCoordinator | None) -> Iterator[None]:
    """Make ``coordinator`` the one :func:`get_default_coordinator` returns inside this context.

    A host that owns its own coordinator (the server's injected one) scopes this around what it builds, so the Bot
    plugins that resolve the coordinator while they activate bind to that instance instead of the process-shared
    singleton. ``None`` leaves the process-shared one in place. The override is context-local: it is visible to what
    runs inside the ``with`` block and to tasks started there, and to nothing else.
    """
    token = _COORDINATOR_OVERRIDE.set(coordinator)
    try:
        yield
    finally:
        _COORDINATOR_OVERRIDE.reset(token)


def get_default_coordinator() -> BotCoordinator:
    """Return the context's :class:`BotCoordinator` override, else the process-shared one, created lazily."""
    override = _COORDINATOR_OVERRIDE.get()
    if override is not None:
        return override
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
        f"You are an isolated worktree execution worker dispatched by Bot '{bot.name}' ({bot.bot_id}).",
        f"Task ID: {task.task_id}",
        f"Title: {task.title}",
        f"Worktree: {worktree.path}",
        f"Branch: {worktree.branch} (base: {worktree.base_ref})",
        "",
        "Execution & reply rules:",
        "- Work strictly inside this git worktree and branch; never modify files outside this worktree.",
        "- Keep changes scoped to the task, run relevant lint/typecheck/tests, and commit (or leave a clean, "
        "verifiable diff) on this branch.",
        "- Your final reply is automatically sent back to the orchestrator Bot for review. End with a clear, "
        "structured report containing: (1) changed files & summary, (2) verification commands & results, "
        "(3) git branch/commit state, and (4) any remaining risks or follow-ups.",
        "",
        "Task instructions:",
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
    """Build the structured completion wakeup delivered to the Bot session when a task finishes."""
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
    if task.status == "completed":
        lines.append(
            "Review reminder: inspect the branch diff / verification results (or dispatch a review task) before "
            "accepting this task or reporting completion to the user."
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
    result_file: str | None = None,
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
        result_file=result_file,
    )


async def _default_stop_worker(session_id: str, *, force: bool = True, keep: bool = False) -> str:
    from .daemons import stop_daemon

    return await stop_daemon(session_id, force=force, keep=keep)


def _default_list_workers() -> list[DaemonInfo]:
    from .daemons import list_daemons

    return list_daemons()


@dataclass(frozen=True, slots=True)
class WorkerMessage:
    """One formatted message from a worktree daemon's persisted conversation transcript."""

    role: Literal["user", "assistant", "tool", "system"]
    text: str
    tool_calls: tuple[str, ...] = ()
    tool_name: str = ""
    is_error: bool = False


@dataclass(frozen=True, slots=True)
class WorkerTranscript:
    """Live worker daemon status, conversation messages, and log tail for a :class:`BotTask`."""

    daemon_session_id: str | None
    daemon_status: str | None = None
    messages: tuple[WorkerMessage, ...] = ()
    log_tail: str = ""


def _stringify_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif hasattr(item, "text") and isinstance(item.text, str):
                parts.append(item.text)
        return "\n".join(p for p in parts if p).strip()
    return str(content).strip() if content is not None else ""


def _format_tool_call_summary(call: Any) -> str:
    name = str(getattr(call, "name", "") or "tool")
    args = getattr(call, "arguments", None)
    if isinstance(args, dict) and args:
        pairs = []
        for k, v in list(args.items())[:3]:
            val = str(v).replace("\n", " ").strip()
            if len(val) > 48:
                val = val[:47] + "…"
            pairs.append(f"{k}={val}")
        return f"{name}({', '.join(pairs)})"
    return f"{name}()"


def read_worker_transcript(
    task: BotTask,
    *,
    max_messages: int = 60,
    log_lines: int = 120,
    store_root: Path | None = None,
) -> WorkerTranscript:
    """Read live worker daemon status, conversation messages, and log tail for ``task``."""
    sid = task.daemon_session_id
    if not sid:
        return WorkerTranscript(daemon_session_id=None)

    daemon_status: str | None = None
    with contextlib.suppress(Exception):
        for info in _default_list_workers():
            if info.session_id == sid:
                daemon_status = info.status
                break

    log_tail = ""
    try:
        from .daemons import daemon_log

        log_tail = daemon_log(sid, lines=log_lines)
    except Exception:  # noqa: BLE001 - daemon record may already be gone after completion
        log_tail = ""

    messages: list[WorkerMessage] = []
    if task.worktree_path is not None:
        with contextlib.suppress(Exception):
            from zett_agent.messages import AssistantMessage, SystemMessage, ToolMessage, UserMessage

            from zettcode.engine.storage.store import SessionPersistenceMixin

            persistence = (
                SessionPersistenceMixin(workspace=task.worktree_path, root=store_root, move=False)
                if store_root is not None
                else SessionPersistenceMixin(workspace=task.worktree_path, move=False)
            )
            session = persistence.read(sid)
            for line in session.branch():
                for msg in line.message:
                    if isinstance(msg, UserMessage):
                        text = _stringify_content(getattr(msg, "content", ""))
                        if text:
                            messages.append(WorkerMessage(role="user", text=text))
                    elif isinstance(msg, AssistantMessage):
                        text = _stringify_content(getattr(msg, "content", ""))
                        raw_calls = getattr(msg, "tool_calls", None) or ()
                        calls = tuple(_format_tool_call_summary(c) for c in raw_calls)
                        if text or calls:
                            messages.append(WorkerMessage(role="assistant", text=text, tool_calls=calls))
                    elif isinstance(msg, ToolMessage):
                        tool_name = str(getattr(msg, "name", "") or "tool")
                        text = _stringify_content(getattr(msg, "content", ""))
                        if len(text) > 600:
                            text = text[:599].rstrip() + "…"
                        is_err = bool(getattr(msg, "is_error", False))
                        messages.append(WorkerMessage(role="tool", text=text, tool_name=tool_name, is_error=is_err))
                    elif isinstance(msg, SystemMessage):
                        continue
    if len(messages) > max_messages:
        messages = messages[-max_messages:]
    return WorkerTranscript(
        daemon_session_id=sid,
        daemon_status=daemon_status,
        messages=tuple(messages),
        log_tail=log_tail,
    )


def _extract_summary(text: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        return "Completed with no output."
    paragraphs = [part.strip() for part in cleaned.split("\n\n") if part.strip()]
    if not paragraphs:
        return cleaned[:400]
    first = paragraphs[-1] if len(paragraphs) > 1 and len(paragraphs[-1]) <= 600 else paragraphs[0]
    return first[:600]


class TaskCancelWorktreeError(ConfigurationError):
    """Raised when a task was cancelled successfully but removing its worktree failed."""

    def __init__(self, task: BotTask, worktree_error: Exception) -> None:
        self.task = task
        self.worktree_error = worktree_error
        super().__init__(
            f"Cancelled task {task.task_id}, but failed to remove worktree {task.worktree_path}: {worktree_error}"
        )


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
        bot_client: BotClient | None = None,
        store_root: Path | None = None,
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
        self._bot_client = bot_client
        self._store_root = store_root
        self._bg_cancel_tasks: set[asyncio.Task[object]] = set()
        #: Per-Bot lock around wakeup persistence and delivery, separate from the ledger lock callers may hold.
        self._wakeup_locks: dict[str, asyncio.Lock] = {}
        self._main_loop: asyncio.AbstractEventLoop | None = self._running_loop_or_none()
        self._listeners: list[tuple[Callable[[str], None], asyncio.AbstractEventLoop | None, int]] = []
        if on_change is not None:
            self._listeners.append((on_change, self._main_loop, threading.get_ident()))
        self._bot_locks: dict[str, asyncio.Lock] = {}
        self._active_daemons: dict[str, tuple[str, str]] | None = None
        self._active_daemons_mtime_ns: int = -1
        self._active_daemons_lock = threading.RLock()
        self._pending_wakeups: dict[str, list[str]] = {}

    @property
    def store_root(self) -> Path | None:
        """Return the configured custom session store root, or ``None`` for the default store."""
        return self._store_root

    def bind_host(self, *, bot_client: BotClient | None = None, notify_bot: NotifyBot | None = None) -> None:
        """Replace this host's Bot client and notifier; omitted values clear them."""
        self._bot_client = bot_client
        self._custom_notify = notify_bot

    def _hosting_client(self, bot: BotRecord) -> Client | None:
        """Return the Bot's client when this host dispatches through it, else ``None``."""
        if self._custom_dispatch is not None or self._bot_client is None:
            return None
        try:
            client = self._bot_client(bot)
        except Exception as error:  # noqa: BLE001 - a stale or closed client is not a host
            logger.warning(
                "bot_coordinator.bot_client_failed",
                extra={"bot_id": bot.bot_id, "reason": str(error)},
            )
            return None
        if client is None or client.session.id != bot.session_id:
            return None
        return client

    def hosted(self, bot: BotRecord) -> bool:
        """Return whether this process hosts ``bot``: a custom dispatcher, or its own live Bot client."""
        if self._custom_dispatch is not None:
            return True
        return self._hosting_client(bot) is not None

    def _remember_loop(self) -> None:
        loop = self._running_loop_or_none()
        if loop is not None:
            self._main_loop = loop

    @staticmethod
    def _running_loop_or_none() -> asyncio.AbstractEventLoop | None:
        try:
            return asyncio.get_running_loop()
        except RuntimeError:
            return None

    def _tasks_dir_mtime_ns(self) -> int:
        try:
            return self.tasks.tasks_dir.stat().st_mtime_ns
        except OSError:
            return -1

    def _ensure_active_daemons(self, *, check_disk: bool = False) -> dict[str, tuple[str, str]]:
        with self._active_daemons_lock:
            mtime_ns = self._tasks_dir_mtime_ns() if (self._active_daemons is None or check_disk) else -1
            if self._active_daemons is None or (check_disk and mtime_ns != self._active_daemons_mtime_ns):
                self._active_daemons = self.tasks.list_running_daemons()
                self._active_daemons_mtime_ns = mtime_ns
            return self._active_daemons

    def _track_daemon(self, daemon_session_id: str | None, bot_id: str, task_id: str) -> None:
        if not daemon_session_id:
            return
        with self._active_daemons_lock:
            if self._active_daemons is None:
                self._active_daemons = {}
            self._active_daemons[daemon_session_id] = (bot_id, task_id)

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
        """Return whether ``sender_session_id`` belongs to a currently running Bot worktree daemon.

        Hits the in-memory cache in O(1); on a miss, checks the ledger directory's ``st_mtime_ns`` (single ``stat``)
        and refreshes only when another process has modified a ledger file.
        """
        if not sender_session_id:
            return False
        with self._active_daemons_lock:
            if sender_session_id in self._ensure_active_daemons():
                return True
            return sender_session_id in self._ensure_active_daemons(check_disk=True)

    def is_known_active_worker(self, sender_session_id: str | None) -> bool:
        """Return whether ``sender_session_id`` is a worker this coordinator tracks in memory right now.

        Reads only the in-process map: no lock, no ``stat``, no ledger parse, so a synchronous delivery callback can
        ask it on the event loop without stalling it. It answers for the workers this process tracks; a worker
        another process launched answers that process's coordinator, and :meth:`is_active_worker`, which may refresh
        from disk, remains for callers that can afford it.
        """
        if not sender_session_id:
            return False
        tracked = self._active_daemons
        return tracked is not None and sender_session_id in tracked

    def prime_worker_cache(self) -> int:
        """Load the ledger's running workers into memory and return how many are now tracked.

        A host calls this before it starts accepting mail, so a reply from a worker this process did not launch
        (one that was already running before a restart) is recognised as a worker reply instead of being held as
        an ordinary message for the Bot to answer.
        """
        with self._active_daemons_lock:
            self._active_daemons = self.tasks.list_running_daemons()
            self._active_daemons_mtime_ns = self._tasks_dir_mtime_ns()
            return len(self._active_daemons)

    async def _dispatch_prompt(
        self,
        daemon_session_id: str,
        bot_session_id: str | None,
        prompt: str,
        *,
        bot: BotRecord | None = None,
    ) -> None:
        if self._custom_dispatch is not None:
            await self._custom_dispatch(daemon_session_id, bot_session_id, prompt)
            return
        from zettcode.modes import MODE_FOLLOWUP

        client = self._hosting_client(bot) if bot is not None else None
        if client is None:
            raise SendError("offline", f"Bot session {bot_session_id!r} is not hosted in this process")
        delivered = await client.send(daemon_session_id, prompt, direct=True, mode=MODE_FOLLOWUP)
        if not delivered.direct:
            raise SendError(
                "rejected",
                f"Worker daemon {daemon_session_id} did not accept direct prompt dispatch",
            )

    def _wakeup_lock_for(self, bot_id: str) -> asyncio.Lock:
        """Return the lock that serializes one Bot's wakeup persistence and delivery.

        Delivery runs while a caller may already hold the Bot's ledger lock, so it cannot wait for that one; this
        lock is what keeps a completion and a host's resume from handing the same wakeup over twice.
        """
        key = normalize_bot_id(bot_id) or bot_id.strip()
        lock = self._wakeup_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._wakeup_locks[key] = lock
        return lock

    async def _deliver_wakeup(self, bot: BotRecord, text: str) -> bool:
        """Hand one wakeup to this host's notifier; ``False`` when there is none or it could not take it."""
        if self._custom_notify is None:
            return False
        try:
            await self._custom_notify(bot, text)
            return True
        except Exception as error:  # noqa: BLE001 - the wakeup stays persisted for the next attempt
            logger.warning(
                "bot_coordinator.wakeup_not_delivered",
                extra={"bot_id": bot.bot_id, "session_id": bot.session_id, "reason": str(error)},
            )
            return False

    def _buffer_wakeup(self, bot_id: str, text: str) -> None:
        """Keep a wakeup the ledger could not take in memory, so this process can still replay it."""
        norm_id = normalize_bot_id(bot_id) or bot_id.strip()
        buf = self._pending_wakeups.setdefault(norm_id, [])
        buf.append(text)
        if len(buf) > 20:
            del buf[:-20]

    def pending_wakeups(self, bot_id: str) -> list[str]:
        """Synchronously inspect buffered wakeups, including those on disk. Async callers should offload this read."""
        norm_id = normalize_bot_id(bot_id) or bot_id.strip()
        persisted = self.tasks.peek_pending_wakeups(norm_id)
        mem = list(self._pending_wakeups.get(norm_id, ()))
        return [*persisted, *mem]

    async def deliver_pending_wakeups(self, bot_id: str) -> int:
        """Deliver buffered completion wakeups through this host's notifier and return how many it took.

        The whole pass runs under the Bot's wakeup lock, so a completion being notified and a host resuming the
        same Bot never hand the same wakeup over twice. Persisted wakeups stay on disk until each individual send
        succeeds and is acknowledged, so a crash mid-delivery never drops one; with no notifier nothing is sent and
        every wakeup remains where it is.
        """
        self._remember_loop()
        norm_id = normalize_bot_id(bot_id) or bot_id.strip()
        async with self._wakeup_lock_for(norm_id):
            if self._custom_notify is None:
                return 0
            try:
                bot = await asyncio.to_thread(self.registry.get, norm_id)
            except BotNotFoundError:
                return 0
            persisted = await asyncio.to_thread(self.tasks.peek_pending_wakeups, norm_id)
            mem = self._pending_wakeups.pop(norm_id, None) or []
            queued: list[tuple[bool, str]] = [*((True, text) for text in persisted), *((False, text) for text in mem)]
            delivered = 0
            for idx, (is_persisted, text) in enumerate(queued):
                if await self._deliver_wakeup(bot, text):
                    delivered += 1
                    if is_persisted:
                        await self._ack_wakeup(norm_id, text)
                    # The task this announces is announced: its result file must not make a later reconcile
                    # replay it.
                    await asyncio.to_thread(self._unlink_result_for_wakeup, norm_id, text)
                    continue
                # Stop at the first refusal so wakeups keep their order: persisted ones stay on disk, in-memory
                # ones go back for this process to retry.
                remaining_mem = [item for persisted_flag, item in queued[idx:] if not persisted_flag]
                if remaining_mem:
                    buf = self._pending_wakeups.setdefault(norm_id, [])
                    self._pending_wakeups[norm_id] = [*remaining_mem, *buf][-20:]
                break
            return delivered

    async def aclose(self) -> None:
        """Await pending cancel finalizers."""
        cancel_tasks = [task for task in self._bg_cancel_tasks if not task.done()]
        if cancel_tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*cancel_tasks, return_exceptions=True), timeout=5.0)
            except asyncio.TimeoutError:
                for task in cancel_tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*cancel_tasks, return_exceptions=True)
        self._bg_cancel_tasks.clear()

    def subscribe(self, listener: Callable[[str], None]) -> Callable[[], None]:
        """Register a callback invoked with ``bot_id`` whenever Bot or task state changes."""
        loop = self._running_loop_or_none()
        if loop is not None:
            self._main_loop = loop
        entry = (listener, loop, threading.get_ident())
        self._listeners.append(entry)

        def _unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(entry)

        return _unsubscribe

    def _emit_change(self, bot_id: str) -> None:
        current_tid = threading.get_ident()
        for listener, loop, reg_tid in list(self._listeners):

            def _invoke(cb: Callable[[str], None] = listener) -> None:
                try:
                    cb(bot_id)
                except Exception as error:  # noqa: BLE001 - isolate UI listeners from orchestration
                    logger.warning("bot_coordinator.listener_failed", extra={"bot_id": bot_id, "reason": str(error)})

            target_loop = loop if (loop is not None and not loop.is_closed()) else self._main_loop
            if reg_tid != current_tid and target_loop is not None and not target_loop.is_closed():
                try:
                    target_loop.call_soon_threadsafe(_invoke)
                    continue
                except RuntimeError:
                    pass
            _invoke()

    def _lock_for(self, bot_id: str) -> asyncio.Lock:
        try:
            key = normalize_bot_id(bot_id) or bot_id.strip()
        except ValueError:
            key = bot_id.strip()
        lock = self._bot_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._bot_locks[key] = lock
        return lock

    def unbind_session(self, workspace: Path | str, session_id: str) -> tuple[str, ...]:
        """Atomically clear ``session_id`` from any Bot bound to ``(workspace, session_id)``."""
        cleared = self.registry.compare_and_clear_session(workspace, session_id)
        for bid in cleared:
            self._emit_change(bid)
        return cleared

    def _verify_bot_alive(self, bot_id: str, expected_generation: str) -> None:
        current = self.registry.find(bot_id)
        if current is None or current.deleting:
            raise BotNotFoundError(f"Bot {bot_id!r} is deleted or being deleted")
        if expected_generation and current.generation and current.generation != expected_generation:
            raise BotNotFoundError(f"Bot {bot_id!r} was recreated with a new generation")

    def list_bots(self, *, include_deleting: bool = False) -> list[BotRecord]:
        return self.registry.list(include_deleting=include_deleting)

    def get_bot(self, bot_id: str) -> BotRecord:
        return self.registry.get(bot_id)

    def create_bot(self, name: str, workspace: Path | str, **kwargs: Any) -> BotRecord:
        record = self.registry.create(name, workspace, **kwargs)
        self._emit_change(record.bot_id)
        return record

    def _unlink_result_file(self, result_path: str | None) -> None:
        """Delete a task's persisted result file best-effort, refusing paths outside ``results_dir``."""
        if not result_path:
            return
        path = Path(result_path)
        try:
            path.resolve().relative_to(self.tasks.results_dir)
        except (OSError, ValueError):
            return
        with contextlib.suppress(OSError):
            path.unlink()

    async def _flag_stop_pending(self, bot_id: str, task_id: str, daemon_session_id: str) -> None:
        """Record that a finished task's worker could not be stopped, so reconcile stops it later; never raises."""
        with contextlib.suppress(Exception):
            await asyncio.to_thread(
                self.tasks.flag_worker_stop_pending, bot_id, task_id, daemon_session_id=daemon_session_id
            )

    async def _ack_wakeup(self, bot_id: str, text: str) -> None:
        """Forget a delivered wakeup. A ledger that cannot say so leaves it to be delivered again; never raises."""
        try:
            await asyncio.to_thread(self.tasks.ack_pending_wakeup, bot_id, text)
        except Exception as error:  # noqa: BLE001 - a duplicate later is better than a failed completion
            logger.warning("bot_coordinator.wakeup_ack_failed", extra={"bot_id": bot_id, "reason": str(error)})

    def _wakeup_recorded(self, bot_id: str, task: BotTask) -> bool:
        """Return whether a wakeup announcing ``task``'s ending is already in the ledger or in memory."""
        header = f"[Bot Task {task.status.upper()}] {task.task_id}:"
        try:
            texts = [*self.tasks.peek_pending_wakeups(bot_id), *self._pending_wakeups.get(bot_id, ())]
        except (OSError, ValueError):
            return False
        return any(text.startswith(header) for text in texts)

    def _unlink_result_for_wakeup(self, bot_id: str, text: str) -> None:
        """Remove the result file of the finished task a delivered wakeup announces, so it is not replayed."""
        match = re.match(r"\[Bot Task (?:COMPLETED|FAILED)\] ([^:\s]+):", text)
        if match is None:
            return
        with contextlib.suppress(BotTaskNotFoundError, OSError, ValueError):
            task = self.tasks.get_task(bot_id, match.group(1))
            if task.is_terminal:
                self._unlink_result_file(task.result_path)

    def _read_result_file(self, task: BotTask) -> dict[str, Any] | None:
        """Return a parsed result file when it is this launch's outcome, else ``None``.

        A file counts only when it names the task's own worker and the session whose direct turn produced it. The
        worker records only a turn from the session that started it, so a file that names no sender did not come
        from such a turn; the Bot's session may have moved on since the launch, so it is not compared with that.
        """
        if not task.result_path or not task.daemon_session_id:
            return None
        try:
            raw = json.loads(Path(task.result_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        status = raw.get("status")
        text = raw.get("text")
        daemon_session_id = raw.get("daemon_session_id")
        if status not in ("completed", "failed") or not isinstance(text, str) or not isinstance(daemon_session_id, str):
            return None
        if daemon_session_id != task.daemon_session_id:
            return None
        if not isinstance(raw.get("sender_id"), str) or not raw["sender_id"]:
            return None
        return raw

    async def _apply_result_file(
        self,
        bot: BotRecord,
        task: BotTask,
        result: dict[str, Any],
        live_status: str | None,
    ) -> BotTask | None:
        """Apply a worker's persisted result through the CAS writers and stop the worker if still live."""
        sid = task.daemon_session_id
        if sid is None:
            return None
        text = str(result.get("text") or "")
        expected_gen = bot.generation or None
        if result.get("status") == "failed":
            finished = await asyncio.to_thread(
                self.tasks.mark_failed,
                bot.bot_id,
                task.task_id,
                error=_extract_summary(text) if text.strip() else "Worktree daemon reported failure",
                output_excerpt=text,
                expected_daemon_session_id=sid,
                expected_bot_generation=expected_gen,
                require_running=True,
            )
        else:
            finished = await asyncio.to_thread(
                self.tasks.mark_completed,
                bot.bot_id,
                task.task_id,
                summary=_extract_summary(text),
                output_excerpt=text,
                expected_daemon_session_id=sid,
                expected_bot_generation=expected_gen,
                require_running=True,
            )
        if finished is None:
            return None
        self._untrack_daemon(sid)
        if live_status in ("idle", "starting", "working"):
            try:
                await self._stop_worker(sid, force=True, keep=False)
            except SessionNotFoundError:
                pass
            except Exception as error:  # noqa: BLE001 - the task is terminal; the mark brings reconcile back
                logger.warning(
                    "bot_coordinator.stop_finished_worker_failed",
                    extra={
                        "bot_id": bot.bot_id,
                        "task_id": task.task_id,
                        "daemon": sid,
                        "reason": str(error),
                    },
                )
                await self._flag_stop_pending(bot.bot_id, task.task_id, sid)
        return finished

    def _teardown_lock(self, bot_id: str) -> SingletonLock:
        norm = normalize_bot_id(bot_id) or bot_id.strip()
        self.tasks.tasks_dir.mkdir(parents=True, exist_ok=True)
        return SingletonLock(self.tasks.tasks_dir / f".{norm}.teardown.lock")

    @contextlib.asynccontextmanager
    async def _hold_teardown_fence(
        self,
        bot_id: str,
        *,
        timeout: float = 5.0,
        label: str = "teardown lock",
    ) -> AsyncIterator[None]:
        """Acquire the per-Bot cross-process fence without leaking the OS lock if the task is cancelled.

        Polling non-blocking ``acquire(wait=0.0)`` between ``asyncio.sleep`` points guarantees that
        ``CancelledError`` can only interrupt while the lock is unheld, never inside a background thread
        that might acquire the lock after the coroutine has already exited.
        """
        lock = self._teardown_lock(bot_id)
        deadline = time.monotonic() + max(0.0, timeout)
        acquired = False
        while True:
            if lock.acquire(wait=0.0):
                acquired = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            await asyncio.sleep(min(0.02, remaining))
        if not acquired:
            norm = normalize_bot_id(bot_id) or bot_id.strip()
            raise ConfigurationError(f"Timed out waiting for {label} for Bot '{norm}'")
        try:
            yield
        finally:
            lock.release()

    def _resolve_store_root(self, workspace: Path, *, explicit: Path | None = None) -> Path | None:
        if explicit is not None:
            return explicit
        if self._store_root is not None:
            return self._store_root
        try:
            from zettcode.config import load_config

            return load_config(workspace, require_models=False).store
        except Exception:  # noqa: BLE001
            return None

    def _worker_runs_for_bot(self, worker: DaemonInfo, bot_id: str) -> bool:
        """Return whether a worker's workspace lies inside ``bot_id``'s managed worktrees, so it is no other Bot's."""
        try:
            Path(worker.workspace).expanduser().resolve().relative_to(self.worktrees.root / bot_id)
        except (OSError, ValueError):
            return False
        return True

    def update_bot(self, bot_id: str, *, store_root: Path | None = None, **kwargs: Any) -> BotRecord:
        """Validate and persist Bot updates; detaches previous workspace session only after all validation passes."""

        def _detach_if_moved(existing: BotRecord, updated: BotRecord) -> None:
            # Any move to another workspace gives the old workspace's session back to its owner, whatever the
            # update binds the Bot to in the new one; only the same session carried over stays bound.
            if (
                existing.session_id
                and existing.workspace != updated.workspace
                and existing.session_id != updated.session_id
            ):
                resolved_root = self._resolve_store_root(existing.workspace, explicit=store_root)
                detach_bot_session_metadata(
                    existing.workspace,
                    existing.session_id,
                    existing.bot_id,
                    root=resolved_root,
                    strict=True,
                )

        record = self.registry.update(bot_id, before_commit=_detach_if_moved, **kwargs)
        self._emit_change(record.bot_id)
        return record

    async def delete_bot(self, bot_id: str, *, cleanup_worktrees: bool = False) -> BotRecord:
        """Stop running workers, optionally remove their worktrees, remove ledger, and delete the Bot record.

        Acquires a per-Bot cross-process teardown fence and marks the Bot ``deleting=True`` first so concurrent
        processes cannot enqueue, launch, or interleave with a recreated generation during teardown. Only ignores
        explicit ``SessionNotFoundError`` / ``FileNotFoundError``; any real worker stop, worktree removal, or ledger
        deletion failure raises :class:`ConfigurationError` while keeping the Bot in retryable ``deleting`` state.
        """
        self._remember_loop()
        norm_id = normalize_bot_id(bot_id) or bot_id.strip()
        async with self._lock_for(norm_id), self._hold_teardown_fence(norm_id, timeout=5.0, label="teardown lock"):
            record = await asyncio.to_thread(self.registry.mark_deleting, norm_id)
            tasks = await asyncio.to_thread(self.tasks.list_tasks, record.bot_id)
            live_workers = await asyncio.to_thread(self._list_workers)
            live_by_id = {d.session_id: d for d in live_workers}
            live_by_name = {d.name: d for d in live_workers if d.name}
            stop_errors: list[str] = []
            worktree_errors: list[str] = []
            stopped_by_task: dict[str, bool] = {}
            stopped_sids: set[str] = set()

            # Phase 1: Stop all workers recorded on tasks or visible in the initial snapshot.
            for task in tasks:
                if task.bot_generation and record.generation and task.bot_generation != record.generation:
                    continue
                worker_stopped = True
                target_sid = task.daemon_session_id
                if target_sid is None and task.status == "running" and task.worker_name:
                    orphan = live_by_name.get(task.worker_name)
                    if orphan is not None:
                        target_sid = orphan.session_id
                should_stop = target_sid is not None and (
                    task.status == "running"
                    or (target_sid in live_by_id and live_by_id[target_sid].status in ("idle", "starting", "working"))
                )
                if should_stop and target_sid is not None:
                    try:
                        await self._stop_worker(target_sid, force=True, keep=False)
                        self._untrack_daemon(target_sid)
                        stopped_sids.add(target_sid)
                    except SessionNotFoundError:
                        self._untrack_daemon(target_sid)
                        stopped_sids.add(target_sid)
                    except Exception as error:  # noqa: BLE001
                        worker_stopped = False
                        stop_errors.append(f"task {task.task_id} worker {target_sid}: {error}")
                stopped_by_task[task.task_id] = worker_stopped

            # Phase 2: Re-scan live workers by exact recorded `worker_name` (and the legacy fallback name) BEFORE
            # removing any worktree so a daemon spawned in the claim -> mark_deleting window is stopped first and
            # another Bot whose id shares a prefix (e.g. `a` vs `a-b`) is never touched.
            task_by_worker_name: dict[str, BotTask] = {}
            fallback_by_name: dict[str, BotTask] = {}
            for t in tasks:
                if t.bot_generation and record.generation and t.bot_generation != record.generation:
                    continue
                if t.worker_name:
                    task_by_worker_name[t.worker_name] = t
                fallback_by_name.setdefault(f"bot-{record.bot_id}-{t.task_id}", t)
            if task_by_worker_name or fallback_by_name:
                late_workers = await asyncio.to_thread(self._list_workers)
                for worker in late_workers:
                    if worker.session_id in stopped_sids:
                        continue
                    if worker.status not in ("idle", "starting", "working"):
                        continue
                    wname = worker.name or ""
                    matched_task = task_by_worker_name.get(wname)
                    if matched_task is None:
                        # The fallback name `bot-<id>-<task>` is ambiguous across Bots (`a` with task `b-t1` and
                        # `a-b` with task `t1` spell it the same), so it matches only a worker that runs inside this
                        # Bot's own managed worktrees.
                        candidate = fallback_by_name.get(wname)
                        if candidate is not None and self._worker_runs_for_bot(worker, record.bot_id):
                            matched_task = candidate
                    if matched_task is None:
                        continue
                    try:
                        await self._stop_worker(worker.session_id, force=True, keep=False)
                        self._untrack_daemon(worker.session_id)
                        stopped_sids.add(worker.session_id)
                    except SessionNotFoundError:
                        self._untrack_daemon(worker.session_id)
                        stopped_sids.add(worker.session_id)
                    except Exception as error:  # noqa: BLE001
                        stopped_by_task[matched_task.task_id] = False
                        stop_errors.append(
                            f"task {matched_task.task_id} late worker {worker.session_id} ({wname}): {error}"
                        )

            # Phase 3: Remove worktrees ONLY for tasks whose workers are confirmed stopped.
            if cleanup_worktrees:
                for task in tasks:
                    if task.bot_generation and record.generation and task.bot_generation != record.generation:
                        continue
                    if task.worktree_path is None:
                        continue
                    if not stopped_by_task.get(task.task_id, True):
                        worktree_errors.append(
                            f"skipped worktree {task.worktree_path} because its worker could not be stopped"
                        )
                        continue
                    removed = False
                    last_wt_error: Exception | None = None
                    try:
                        await self.worktrees.remove(record.workspace, task.worktree_path, force=True)
                        removed = True
                    except Exception as error:  # noqa: BLE001
                        last_wt_error = error
                    if not removed and task.worktree_path.exists():
                        # Handle worktrees created under a prior workspace before `/bot edit --workspace`.
                        try:
                            wt_repo = await self.worktrees.repo_root(task.worktree_path)
                            await self.worktrees.remove(wt_repo, task.worktree_path, force=True)
                            removed = True
                        except Exception as error:  # noqa: BLE001
                            last_wt_error = error
                    if not removed and task.worktree_path.exists():
                        worktree_errors.append(f"worktree {task.worktree_path}: {last_wt_error}")
            if stop_errors or worktree_errors:
                details = "; ".join([*stop_errors, *worktree_errors])
                raise ConfigurationError(f"Partial failure deleting Bot '{record.bot_id}': {details}")
            self._untrack_bot_daemons(record.bot_id)
            self._pending_wakeups.pop(record.bot_id, None)
            for task in tasks:
                self._unlink_result_file(task.result_path)
            try:
                ledger_deleted = await asyncio.to_thread(
                    self.tasks.delete_bot_tasks,
                    record.bot_id,
                    expected_generation=record.generation or None,
                )
            except OSError as error:
                raise ConfigurationError(f"Failed to remove task ledger for Bot '{record.bot_id}': {error}") from error
            if not ledger_deleted and self.tasks._ledger_path(record.bot_id).exists():
                raise ConfigurationError(
                    f"Refusing to finalize deletion of Bot '{record.bot_id}': task ledger generation mismatch"
                )
            deleted = await asyncio.to_thread(
                self.registry.delete,
                record.bot_id,
                include_deleting=True,
                expected_generation=record.generation or None,
            )
        self._emit_change(record.bot_id)
        return deleted

    def list_tasks(self, bot_id: str, *, status: TaskStatus | None = None) -> list[BotTask]:
        self.registry.get(bot_id)
        return self.tasks.list_tasks(bot_id, status=status)

    def get_task(self, bot_id: str, task_id: str) -> BotTask:
        self.registry.get(bot_id)
        return self.tasks.get_task(bot_id, task_id)

    def counts(self, bot_id: str) -> BotTaskCounts:
        return self.tasks.counts(bot_id)

    async def review_task(self, bot_id: str, task_id: str, *, review_status: str, review_note: str = "") -> BotTask:
        """Record an execution's review separately from its lifecycle and refresh listeners."""
        self._remember_loop()
        norm_id = normalize_bot_id(bot_id) or bot_id.strip()
        async with self._lock_for(norm_id):
            bot = await asyncio.to_thread(self.registry.get, norm_id)
            reviewed = await asyncio.to_thread(
                self.tasks.review_task,
                bot.bot_id,
                task_id,
                review_status=review_status,
                review_note=review_note,
                expected_bot_generation=bot.generation or None,
                verify_bot=lambda: self._verify_bot_alive(bot.bot_id, bot.generation),
            )
            if reviewed is None:
                raise ConfigurationError(f"Task {task_id!r} belongs to an older Bot generation")
            self._emit_change(bot.bot_id)
            return reviewed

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
        self._remember_loop()
        norm_id = normalize_bot_id(bot_id) or bot_id.strip()
        async with self._lock_for(norm_id):
            bot = await asyncio.to_thread(self.registry.get, norm_id)
            created = await asyncio.to_thread(
                self.tasks.enqueue,
                bot.bot_id,
                title,
                prompt,
                task_id=task_id,
                depends_on=depends_on,
                branch=branch,
                base_ref=base_ref,
                permission=permission,
                model=model,
                effort=effort,
                bot_generation=bot.generation,
                verify_bot=lambda: self._verify_bot_alive(bot.bot_id, bot.generation),
            )
            self._emit_change(bot.bot_id)
            if auto_start:
                # The task is already persisted: a failed auto-start is reported in the log, not as a failed submit
                # (a retry with the same task id would otherwise collide with the task that exists).
                await self._schedule_after_change(bot.bot_id)
            return await asyncio.to_thread(self.tasks.get_task, bot.bot_id, created.task_id)

    async def schedule(self, bot_id: str) -> list[BotTask]:
        """Start any eligible pending tasks for ``bot_id`` up to ``bot.max_concurrency``."""
        self._remember_loop()
        norm_id = normalize_bot_id(bot_id) or bot_id.strip()
        async with self._lock_for(norm_id):
            return await self._schedule_locked(norm_id)

    def _can_cleanup_launch_worktree(
        self,
        bot_id: str,
        bot_generation: str,
        task_id: str,
        claim_token: str,
        worktree_path: Path,
        *,
        daemon_session_id: str | None = None,
    ) -> bool:
        """Return whether a failed/cancelled launcher still owns ``worktree_path`` and may remove it.

        Prevents a stale launcher from an older Bot generation, an expired claim, or a pre-attach rollback
        from deleting a worktree/branch currently owned by an active attached/dispatched task or a newer generation.

        Since a launch scopes its directory and default branch to that one attempt (see ``WorktreeManager.create``),
        a launcher can only ever name the path it created itself: this check is a second line of defence, kept for
        worktrees laid out by an older release, rather than what keeps a live worktree safe.
        """
        current_bot = self.registry.find(bot_id, include_deleting=True)
        if (
            current_bot is not None
            and bot_generation
            and current_bot.generation
            and current_bot.generation != bot_generation
        ):
            return False
        try:
            current_task = self.tasks.get_task(bot_id, task_id)
        except BotTaskNotFoundError:
            # Ledger was deleted alongside an older generation; only safe if no newer Bot recreated this id.
            return current_bot is None or not bot_generation or current_bot.generation == bot_generation
        if bot_generation and current_task.bot_generation and current_task.bot_generation != bot_generation:
            return False
        if current_task.status == "running":
            same_path = current_task.worktree_path is None or current_task.worktree_path == worktree_path
            if same_path:
                if daemon_session_id is not None:
                    # Only allow cleanup of an attached running task when it still matches our exact daemon id.
                    if current_task.daemon_session_id not in (None, daemon_session_id):
                        return False
                    if current_task.daemon_session_id is None and (
                        current_task.dispatched
                        or current_task.claim_token is None
                        or (claim_token and current_task.claim_token != claim_token)
                    ):
                        return False
                else:
                    # Pre-attach rollback must NEVER remove a task that is already attached/dispatched or reclaimed.
                    if (
                        current_task.daemon_session_id is not None
                        or current_task.dispatched
                        or current_task.claim_token is None
                        or (claim_token and current_task.claim_token != claim_token)
                    ):
                        return False
        return True

    async def _safe_remove_launch_worktree(
        self,
        bot: BotRecord,
        task_id: str,
        claim_token: str,
        worktree: WorktreeInfo,
        *,
        daemon_session_id: str | None = None,
    ) -> None:
        if daemon_session_id is None:
            # A launch that never attached owns a directory and branch of its own (its generation and claim token
            # are in their names) and the ledger does not name them, so no teardown can be removing them: clean up
            # without the fence rather than leak them when a concurrent teardown holds it.
            await self._remove_launch_worktree(bot, task_id, claim_token, worktree, daemon_session_id=None)
            return
        try:
            async with self._hold_teardown_fence(bot.bot_id, timeout=2.0, label="cleanup fence"):
                await self._remove_launch_worktree(
                    bot, task_id, claim_token, worktree, daemon_session_id=daemon_session_id
                )
        except ConfigurationError as error:
            # The fence stayed held (a concurrent teardown is still running): the worktree is left in place rather
            # than removed without its ownership check, and the ledger still names it so it can be cleaned later.
            logger.warning(
                "bot_coordinator.launch_worktree_cleanup_skipped",
                extra={
                    "bot_id": bot.bot_id,
                    "task_id": task_id,
                    "worktree": str(worktree.path),
                    "reason": str(error),
                },
            )

    async def _remove_launch_worktree(
        self,
        bot: BotRecord,
        task_id: str,
        claim_token: str,
        worktree: WorktreeInfo,
        *,
        daemon_session_id: str | None,
    ) -> None:
        can_remove = await asyncio.to_thread(
            self._can_cleanup_launch_worktree,
            bot.bot_id,
            bot.generation,
            task_id,
            claim_token,
            worktree.path,
            daemon_session_id=daemon_session_id,
        )
        if not can_remove:
            return
        try:
            await self.worktrees.remove(
                bot.workspace,
                worktree.path,
                force=True,
                delete_branch=worktree.branch if worktree.branch_created else None,
            )
        except Exception as error:  # noqa: BLE001 - launch rollback must not mask the launch failure
            logger.warning(
                "bot_coordinator.launch_worktree_cleanup_failed",
                extra={
                    "bot_id": bot.bot_id,
                    "task_id": task_id,
                    "worktree": str(worktree.path),
                    "reason": str(error),
                },
            )

    async def _schedule_locked(self, bot_id: str) -> list[BotTask]:
        bot = await asyncio.to_thread(self.registry.get, bot_id)
        norm_id = bot.bot_id
        cascaded = await asyncio.to_thread(self.tasks.fail_blocked_dependents, norm_id)
        for blocked in cascaded:
            counts = await asyncio.to_thread(self.tasks.counts, norm_id)
            await self._safe_notify(bot, format_completion_wakeup(bot, blocked, counts=counts))
        if not self.hosted(bot):
            if cascaded:
                self._emit_change(norm_id)
            return []

        started: list[BotTask] = []
        changed = bool(cascaded)
        # Atomically claim runnable slots under the ledger file lock with a launch lease token.
        runnable = await asyncio.to_thread(
            self.tasks.claim_next_runnable,
            norm_id,
            max_concurrency=bot.max_concurrency,
            verify_bot=lambda: self._verify_bot_alive(norm_id, bot.generation),
        )
        for idx, task in enumerate(runnable):
            claim_token = task.claim_token or ""
            worktree: WorktreeInfo | None = None
            daemon: DaemonInfo | None = None
            result_path: Path | None = None
            attached = False
            try:
                # Serialize worktree creation + worker spawn against `delete_bot` via the per-Bot teardown fence
                # so a stale generation never creates an orphan worktree and deletion never misses a newly spawned daemon.
                # The directory and the default branch are scoped to this launch (Bot generation + claim token), so
                # nothing an earlier generation or attempt left behind can block or be inherited by it.
                async with self._hold_teardown_fence(norm_id, timeout=5.0, label="launch fence"):
                    await asyncio.to_thread(self._verify_bot_alive, norm_id, bot.generation)
                    # The batch shares one lease expiry: renew this task's as its own launch begins, and skip it
                    # when the claim is no longer ours (cancelled, failed, or already attached elsewhere).
                    renewed = await asyncio.to_thread(
                        self.tasks.refresh_claim, norm_id, task.task_id, claim_token=claim_token
                    )
                    if renewed is None:
                        continue
                    if not self.hosted(bot):
                        released = await asyncio.to_thread(
                            self.tasks.release_claim, norm_id, task.task_id, claim_token=claim_token, error=None
                        )
                        if released is not None:
                            changed = True
                        continue
                    result_path = self.tasks.result_path(norm_id, task.task_id, claim_token)
                    worktree = await self.worktrees.create(
                        norm_id,
                        task.task_id,
                        bot.workspace,
                        branch=task.branch,
                        base_ref=task.base_ref or bot.base_branch,
                        generation=bot.generation,
                        attempt=claim_token,
                    )
                    # The worker is the Bot session's whoever dispatches the brief: it records a result only for a
                    # direct turn from that session, so a custom dispatcher must send from it too. Without a Bot
                    # session there is nobody to answer to, and no result to reconcile from.
                    spawn_extra: dict[str, str] = {}
                    if bot.session_id:
                        spawn_extra["parent_session_id"] = bot.session_id
                        spawn_extra["result_file"] = str(result_path)
                    daemon = await self._spawn_worker(
                        worktree.path,
                        name=task.worker_name or f"bot-{norm_id}-{task.task_id}",
                        title=f"{bot.name}: {task.title}",
                        permission=task.permission or bot.worker_permission,
                        model=task.model or bot.model,
                        effort=task.effort or bot.effort,
                        **spawn_extra,
                    )
                if not self.hosted(bot):
                    # The Bot session vanished mid-launch: stop the worker, drop the worktree, and return the
                    # task to pending so a returning Bot can launch it later instead of seeing a failure.
                    if daemon is not None:
                        self._untrack_daemon(daemon.session_id)
                        stopped_worker = False
                        try:
                            await self._stop_worker(daemon.session_id, force=True, keep=False)
                            stopped_worker = True
                        except SessionNotFoundError:
                            stopped_worker = True
                        except Exception as error:  # noqa: BLE001 - release the claim; teardown still sees the worker
                            logger.warning(
                                "bot_coordinator.unhosted_launch_stop_failed",
                                extra={
                                    "bot_id": norm_id,
                                    "task_id": task.task_id,
                                    "daemon": daemon.session_id,
                                    "reason": str(error),
                                },
                            )
                    else:
                        stopped_worker = True
                    if not stopped_worker and daemon is not None and worktree is not None:
                        # A live worker that was never attached: releasing the claim would erase the only record
                        # of it. Attach it to the task and fail the task instead, so reconcile stops the worker
                        # and teardown can still remove its worktree.
                        recorded = await asyncio.to_thread(
                            self.tasks.attach_running,
                            norm_id,
                            task.task_id,
                            claim_token=claim_token,
                            worktree_path=worktree.path,
                            branch=worktree.branch,
                            daemon_session_id=daemon.session_id,
                            result_path=str(result_path) if result_path is not None else None,
                            verify_bot=lambda: self._verify_bot_alive(norm_id, bot.generation),
                        )
                        if recorded is not None:
                            unhosted_failed = await asyncio.to_thread(
                                self.tasks.mark_failed,
                                norm_id,
                                task.task_id,
                                error="Bot session left before dispatch and its worker could not be stopped",
                                expected_daemon_session_id=daemon.session_id,
                                expected_bot_generation=bot.generation or None,
                                require_running=True,
                            )
                            if unhosted_failed is not None:
                                changed = True
                                await self._flag_stop_pending(norm_id, task.task_id, daemon.session_id)
                                counts = await asyncio.to_thread(self.tasks.counts, norm_id)
                                await self._safe_notify(
                                    bot, format_completion_wakeup(bot, unhosted_failed, counts=counts)
                                )
                                for blocked in await asyncio.to_thread(self.tasks.fail_blocked_dependents, norm_id):
                                    counts = await asyncio.to_thread(self.tasks.counts, norm_id)
                                    await self._safe_notify(bot, format_completion_wakeup(bot, blocked, counts=counts))
                            continue
                        # The claim no longer accepts an attach (its lease ran out or the Bot was replaced): leave
                        # it as it is. Reconcile stops the orphan by its recorded name once the lease expires.
                        changed = True
                        continue
                    if worktree is not None:
                        await self._safe_remove_launch_worktree(
                            bot,
                            task.task_id,
                            claim_token,
                            worktree,
                            daemon_session_id=None,
                        )
                    released = await asyncio.to_thread(
                        self.tasks.release_claim, norm_id, task.task_id, claim_token=claim_token, error=None
                    )
                    if released is not None:
                        changed = True
                    continue
                running = await asyncio.to_thread(
                    self.tasks.attach_running,
                    norm_id,
                    task.task_id,
                    claim_token=claim_token,
                    worktree_path=worktree.path,
                    branch=worktree.branch,
                    daemon_session_id=daemon.session_id,
                    result_path=str(result_path) if result_path is not None else None,
                    verify_bot=lambda: self._verify_bot_alive(norm_id, bot.generation),
                )
                if running is None:
                    # Bot was deleted/recreated or claim expired while launching — tear down immediately.
                    with contextlib.suppress(Exception):
                        await self._stop_worker(daemon.session_id, force=True, keep=False)
                    await self._safe_remove_launch_worktree(
                        bot,
                        task.task_id,
                        claim_token,
                        worktree,
                        daemon_session_id=None,
                    )
                    # Nobody else can own this claim, so a task still holding it has waited in vain: fail it and
                    # tell the Bot, rather than leave it `running` with no daemon until the next reconcile.
                    lease_failed = await asyncio.to_thread(
                        self.tasks.mark_failed,
                        norm_id,
                        task.task_id,
                        error="Worker launch did not attach before its lease expired",
                        expected_claim_token=claim_token,
                        expected_bot_generation=bot.generation or None,
                        require_running=True,
                    )
                    if lease_failed is not None:
                        changed = True
                        counts = await asyncio.to_thread(self.tasks.counts, norm_id)
                        await self._safe_notify(bot, format_completion_wakeup(bot, lease_failed, counts=counts))
                        for blocked in await asyncio.to_thread(self.tasks.fail_blocked_dependents, norm_id):
                            counts = await asyncio.to_thread(self.tasks.counts, norm_id)
                            await self._safe_notify(bot, format_completion_wakeup(bot, blocked, counts=counts))
                    continue
                attached = True
                self._track_daemon(daemon.session_id, norm_id, task.task_id)
                brief = format_worker_prompt(bot, running, worktree)
                await self._dispatch_prompt(daemon.session_id, bot.session_id, brief, bot=bot)
                confirmed = await asyncio.to_thread(
                    self.tasks.confirm_dispatched,
                    norm_id,
                    task.task_id,
                    daemon_session_id=daemon.session_id,
                    expected_bot_generation=bot.generation or None,
                )
                if confirmed is None:
                    # Task was cancelled, failed, or recreated concurrently during dispatch — tear down the worker.
                    self._untrack_daemon(daemon.session_id)
                    stopped_after_cas = False
                    try:
                        await self._stop_worker(daemon.session_id, force=True, keep=False)
                        stopped_after_cas = True
                    except SessionNotFoundError:
                        stopped_after_cas = True
                    except Exception as error:  # noqa: BLE001
                        logger.warning(
                            "bot_coordinator.confirm_dispatched_cas_stop_failed",
                            extra={
                                "bot_id": norm_id,
                                "task_id": task.task_id,
                                "daemon": daemon.session_id,
                                "reason": str(error),
                            },
                        )
                    if stopped_after_cas:
                        await self._safe_remove_launch_worktree(
                            bot,
                            task.task_id,
                            claim_token,
                            worktree,
                            daemon_session_id=daemon.session_id,
                        )
                    changed = True
                    continue
                started.append(confirmed)
                changed = True
            except asyncio.CancelledError:
                stopped_ok = daemon is None
                if daemon is not None:
                    self._untrack_daemon(daemon.session_id)
                    try:
                        await asyncio.shield(self._stop_worker(daemon.session_id, force=True, keep=False))
                        stopped_ok = True
                    except SessionNotFoundError:
                        stopped_ok = True
                    except Exception:  # noqa: BLE001
                        stopped_ok = False
                if worktree is not None and stopped_ok:
                    with contextlib.suppress(Exception):
                        await asyncio.shield(
                            self._safe_remove_launch_worktree(
                                bot,
                                task.task_id,
                                claim_token,
                                worktree,
                                daemon_session_id=daemon.session_id if attached and daemon is not None else None,
                            )
                        )
                if attached:
                    if stopped_ok:
                        with contextlib.suppress(Exception):
                            await asyncio.to_thread(
                                self.tasks.mark_cancelled,
                                norm_id,
                                task.task_id,
                                reason="Launch cancelled",
                                expected_daemon_session_id=daemon.session_id if daemon is not None else None,
                                expected_bot_generation=bot.generation or None,
                            )
                elif claim_token and stopped_ok:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(
                            self.tasks.release_claim, norm_id, task.task_id, claim_token=claim_token, error=None
                        )
                # Release any remaining unstarted claims in this batch so no slots stay leaked.
                for remaining in runnable[idx + 1 :]:
                    if remaining.claim_token:
                        with contextlib.suppress(Exception):
                            await asyncio.to_thread(
                                self.tasks.release_claim,
                                norm_id,
                                remaining.task_id,
                                claim_token=remaining.claim_token,
                                error=None,
                            )
                self._emit_change(norm_id)
                raise
            except Exception as error:  # noqa: BLE001 - isolate launch failures per task
                stopped_ok = daemon is None
                if daemon is not None:
                    self._untrack_daemon(daemon.session_id)
                    try:
                        await self._stop_worker(daemon.session_id, force=True, keep=False)
                        stopped_ok = True
                    except SessionNotFoundError:
                        stopped_ok = True
                    except Exception:  # noqa: BLE001
                        stopped_ok = False
                if worktree is not None and stopped_ok:
                    await self._safe_remove_launch_worktree(
                        bot,
                        task.task_id,
                        claim_token,
                        worktree,
                        daemon_session_id=daemon.session_id if attached and daemon is not None else None,
                    )
                err_msg = f"Failed to start task: {error}"
                failed: BotTask | None = None
                if not attached and claim_token:
                    failed = await asyncio.to_thread(
                        self.tasks.release_claim, norm_id, task.task_id, claim_token=claim_token, error=err_msg
                    )
                if failed is None and attached:
                    with contextlib.suppress(BotTaskNotFoundError):
                        failed = await asyncio.to_thread(
                            self.tasks.mark_failed,
                            norm_id,
                            task.task_id,
                            error=err_msg,
                            expected_daemon_session_id=daemon.session_id if daemon is not None else None,
                            expected_bot_generation=bot.generation or None,
                            require_running=True,
                        )
                if failed is not None:
                    changed = True
                    if not stopped_ok and daemon is not None:
                        # The task ended but its worker is still alive: the mark makes reconcile stop that worker.
                        await self._flag_stop_pending(norm_id, task.task_id, daemon.session_id)
                    counts = await asyncio.to_thread(self.tasks.counts, norm_id)
                    await self._safe_notify(bot, format_completion_wakeup(bot, failed, counts=counts))
                    for blocked in await asyncio.to_thread(self.tasks.fail_blocked_dependents, norm_id):
                        counts = await asyncio.to_thread(self.tasks.counts, norm_id)
                        await self._safe_notify(bot, format_completion_wakeup(bot, blocked, counts=counts))

        if changed:
            self._emit_change(norm_id)
        return started

    async def _schedule_after_change(self, bot_id: str) -> list[BotTask]:
        """Advance the queue after a change that is already committed; a scheduling failure must not hide it.

        The change (a finished task, a cancellation, a failed reconciliation, a new task) stands in the ledger
        whatever happens next, so a Bot another process deleted or a ledger lock timeout while launching must not
        turn it into an error or cost its notification.
        """
        try:
            return await self._schedule_locked(bot_id)
        except Exception as error:  # noqa: BLE001 - the change stands; only the next launches are missing
            logger.warning(
                "bot_coordinator.schedule_after_change_failed",
                extra={"bot_id": bot_id, "reason": str(error)},
            )
            return []

    async def handle_worker_message(
        self,
        sender_session_id: str,
        text: str,
        *,
        failed: bool = False,
    ) -> BotTask | None:
        """Process a completion or failure message returned by a worktree daemon.

        Returns the updated :class:`BotTask` when ``sender_session_id`` belongs to the currently running task
        (matching ``daemon_session_id`` and Bot generation via CAS), else ``None``. Once the terminal write starts,
        cancellation waits for finalization before propagating.
        """
        self._remember_loop()
        known = self._active_daemons
        tracked = known.get(sender_session_id) if known is not None else None
        if tracked is not None:
            bot_id, task_id = tracked
        else:
            matched = await asyncio.to_thread(self.tasks.find_by_daemon, sender_session_id)
            if matched is None or matched.status != "running":
                return None
            bot_id, task_id = matched.bot_id, matched.task_id

        async with self._lock_for(bot_id):
            try:
                bot = await asyncio.to_thread(self.registry.get, bot_id)
                current = await asyncio.to_thread(self.tasks.get_task, bot_id, task_id)
            except (BotNotFoundError, BotTaskNotFoundError):
                self._untrack_daemon(sender_session_id)
                return None
            if (
                current.status != "running"
                or current.daemon_session_id != sender_session_id
                or (current.bot_generation and bot.generation and current.bot_generation != bot.generation)
            ):
                self._untrack_daemon(sender_session_id)
                return None

            cleaned = text.strip()
            is_failure = failed or cleaned.lower().startswith("the turn failed")
            git_summary = ""
            if current.worktree_path is not None:
                with contextlib.suppress(Exception):
                    git_summary = await self.worktrees.status_summary(current.worktree_path)

            async def _finish_reply() -> BotTask | None:
                expected_gen = bot.generation or None
                if is_failure:
                    finished = await asyncio.to_thread(
                        self.tasks.mark_failed,
                        bot_id,
                        current.task_id,
                        error=_extract_summary(cleaned) if cleaned else "Worktree daemon reported failure",
                        output_excerpt=cleaned,
                        expected_daemon_session_id=sender_session_id,
                        expected_bot_generation=expected_gen,
                        require_running=True,
                    )
                else:
                    finished = await asyncio.to_thread(
                        self.tasks.mark_completed,
                        bot_id,
                        current.task_id,
                        summary=_extract_summary(cleaned),
                        output_excerpt=cleaned,
                        expected_daemon_session_id=sender_session_id,
                        expected_bot_generation=expected_gen,
                        require_running=True,
                    )
                self._untrack_daemon(sender_session_id)
                if finished is None:
                    # Lost race against cancellation, reconciliation, or Bot recreation.
                    return None

                try:
                    await self._stop_worker(sender_session_id, force=True, keep=False)
                except SessionNotFoundError:
                    pass
                except Exception as error:  # noqa: BLE001 - the task is terminal; the mark brings reconcile back
                    logger.warning(
                        "bot_coordinator.stop_finished_worker_failed",
                        extra={
                            "bot_id": bot_id,
                            "task_id": current.task_id,
                            "daemon": sender_session_id,
                            "reason": str(error),
                        },
                    )
                    await self._flag_stop_pending(bot_id, current.task_id, sender_session_id)

                started_next = await self._schedule_after_change(bot_id)
                counts = await asyncio.to_thread(self.tasks.counts, bot_id)
                wakeup = format_completion_wakeup(
                    bot,
                    finished,
                    started_next=started_next,
                    counts=counts,
                    git_summary=git_summary,
                )
                if await self._safe_notify(bot, wakeup):
                    # The notification is in the ledger or already delivered, so the result file is no longer the
                    # only record of how this task ended.
                    self._unlink_result_file(current.result_path)
                self._emit_change(bot_id)
                return finished

            # A ledger write on a worker thread can commit even if the await is cancelled.
            # Keep the Bot lock until its finalizer settles, and let callers join us during shutdown.
            finalizer = asyncio.create_task(_finish_reply())
            try:
                return await asyncio.shield(finalizer)
            except asyncio.CancelledError:
                while not finalizer.done():
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await asyncio.shield(finalizer)
                if not finalizer.cancelled() and (error := finalizer.exception()) is not None:
                    logger.warning(
                        "bot_coordinator.reply_finalizer_failed",
                        extra={"bot_id": bot_id, "task_id": task_id, "reason": str(error)},
                    )
                raise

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
        """Cancel a pending or running task, stopping its daemon and scheduling any freed slot.

        Only ignores ``SessionNotFoundError`` when stopping a running daemon. If stopping the daemon fails for any
        other reason, raises :class:`ConfigurationError` without removing its worktree, marking the task cancelled,
        or releasing its concurrency slot so the operation stays safely retryable. If the caller cancels the await
        mid-stop, the shielded finalizer still finishes stopping, writing ``cancelled``, and advancing the queue.
        """
        self._remember_loop()
        norm_id = normalize_bot_id(bot_id) or bot_id.strip()

        async def _finish_cancel() -> BotTask:
            async with self._lock_for(norm_id):
                bot = await asyncio.to_thread(self.registry.get, norm_id)
                task = await asyncio.to_thread(self.tasks.get_task, bot.bot_id, task_id)
                if task.is_terminal:
                    return task
                target_sid = task.daemon_session_id
                if target_sid is None and task.status == "running" and task.worker_name:
                    live = await asyncio.to_thread(self._list_workers)
                    for worker in live:
                        if worker.name == task.worker_name:
                            target_sid = worker.session_id
                            break
                if task.status == "running" and target_sid:
                    try:
                        await self._stop_worker(target_sid, force=True, keep=False)
                        self._untrack_daemon(target_sid)
                    except SessionNotFoundError:
                        self._untrack_daemon(target_sid)
                    except Exception as error:  # noqa: BLE001 - refuse to mark cancelled or delete worktree while live
                        raise ConfigurationError(
                            f"Failed to stop worker daemon {target_sid} for task {task_id}: {error}"
                        ) from error
                cancelled = await asyncio.to_thread(
                    self.tasks.mark_cancelled,
                    bot.bot_id,
                    task_id,
                    reason=reason,
                    expected_daemon_session_id=task.daemon_session_id,
                    expected_bot_generation=bot.generation or None,
                    # The snapshot saw no worker: if one attached since, nobody here stopped it, so refuse rather
                    # than cancel a task whose daemon is still running (the caller retries and stops it).
                    require_unattached=task.status == "running" and task.daemon_session_id is None,
                )
                if cancelled is None:
                    raise ConfigurationError(
                        f"Task {task_id} changed state concurrently while cancelling; please retry"
                    )
                self._unlink_result_file(cancelled.result_path)
                worktree_error: Exception | None = None
                if cleanup_worktree and task.worktree_path is not None and cancelled.status == "cancelled":
                    removed = False
                    try:
                        await self.worktrees.remove(bot.workspace, task.worktree_path, force=True)
                        removed = True
                    except Exception as error:  # noqa: BLE001
                        worktree_error = error
                    if not removed and task.worktree_path.exists():
                        try:
                            wt_repo = await self.worktrees.repo_root(task.worktree_path)
                            await self.worktrees.remove(wt_repo, task.worktree_path, force=True)
                            removed = True
                            worktree_error = None
                        except Exception as error:  # noqa: BLE001
                            worktree_error = error
                    if not removed and not task.worktree_path.exists():
                        worktree_error = None
                # The task is already cancelled: a failed reschedule must not turn that into a failed cancel.
                await self._schedule_after_change(bot.bot_id)
            self._emit_change(bot.bot_id)
            if worktree_error is not None:
                raise TaskCancelWorktreeError(cancelled, worktree_error) from worktree_error
            return cancelled

        finalizer = asyncio.create_task(_finish_cancel())
        self._bg_cancel_tasks.add(finalizer)

        def _cleanup_finalizer(done_task: asyncio.Task[BotTask]) -> None:
            self._bg_cancel_tasks.discard(done_task)
            if not done_task.cancelled():
                exc = done_task.exception()
                if exc is not None:
                    logger.debug(
                        "bot_coordinator.cancel_finalizer_error",
                        extra={"bot_id": norm_id, "task_id": task_id, "reason": str(exc)},
                    )

        finalizer.add_done_callback(_cleanup_finalizer)
        return await asyncio.shield(finalizer)

    def needs_reconcile(self, bot_id: str) -> bool:
        """Return whether ``bot_id`` has work a reconcile would advance.

        That is a queued or running task, a buffered wakeup, a finished task whose result file is still on disk,
        or a worker recorded as left to stop. Synchronous and cheap enough for a host to call on every mount or
        roster change, because it only reads the ledger.
        """
        norm_id = normalize_bot_id(bot_id) or bot_id.strip()
        try:
            counts = self.tasks.counts(norm_id)
            if counts.running or counts.pending:
                return True
            if self.tasks.peek_pending_wakeups(norm_id) or self._pending_wakeups.get(norm_id):
                return True
            for task in self.tasks.list_tasks(norm_id):
                if task.is_terminal and (task.stop_pending or (task.result_path and Path(task.result_path).is_file())):
                    return True
        except (BotNotFoundError, OSError, ValueError):
            return False
        return False

    async def reconcile(self, bot_id: str) -> list[BotTask]:
        """Apply finished result files, replay unrecorded notifications, fail orphaned running tasks, and resume
        queued work for a hosted Bot."""
        self._remember_loop()
        norm_id = normalize_bot_id(bot_id) or bot_id.strip()
        async with self._lock_for(norm_id):
            bot = await asyncio.to_thread(self.registry.get, norm_id)
            if not self.hosted(bot):
                return []
            all_tasks = await asyncio.to_thread(self.tasks.list_tasks, bot.bot_id)
            running = [task for task in all_tasks if task.status == "running"]
            workers = await asyncio.to_thread(self._list_workers) if all_tasks else []
            live = {d.session_id: d.status for d in workers}
            live_by_name = {d.name: d for d in workers if d.name}
            now = time.time()
            reconciled: list[BotTask] = []
            #: Terminal tasks whose result file is still there: their notification was never recorded.
            replay: list[BotTask] = []
            for task in running:
                sid = task.daemon_session_id
                if sid is None:
                    # Respect an active launch lease owned by a concurrent process before failing.
                    if task.claim_expires_at is not None and task.claim_expires_at > now:
                        continue
                    orphan = live_by_name.get(task.worker_name) if task.worker_name else None
                    if orphan is not None and orphan.status in ("idle", "starting", "working"):
                        try:
                            await self._stop_worker(orphan.session_id, force=True, keep=False)
                        except SessionNotFoundError:
                            pass
                        except Exception as error:  # noqa: BLE001 - retry on next reconcile; do not leak live worker
                            logger.warning(
                                "bot_coordinator.reconcile_stop_orphan_failed",
                                extra={"bot_id": bot.bot_id, "task_id": task.task_id, "reason": str(error)},
                            )
                            continue
                    err = "Worker launch did not complete before lease expired"
                    failed = await asyncio.to_thread(
                        self.tasks.mark_failed,
                        bot.bot_id,
                        task.task_id,
                        error=err,
                        expected_claim_token=task.claim_token,
                        expected_bot_generation=bot.generation or None,
                        require_running=True,
                    )
                    if failed is not None:
                        reconciled.append(failed)
                    continue
                if not task.dispatched and task.claim_expires_at is not None and task.claim_expires_at > now:
                    # Prompt dispatch is still in flight within its lease window; leave alone.
                    continue
                result = self._read_result_file(task)
                if result is not None:
                    finished = await self._apply_result_file(bot, task, result, live.get(sid))
                    if finished is not None:
                        # The file stays until the wakeup is durable; the tail of this pass removes it.
                        reconciled.append(finished)
                        continue
                if task.result_path and Path(task.result_path).is_file():
                    # The result is for another daemon, does not parse, or lost its race to a terminal write:
                    # nothing will ever apply it, so it must not stay on disk.
                    self._unlink_result_file(task.result_path)
                status = live.get(sid)
                if status not in ("starting", "working"):
                    if status in ("idle", "starting", "working"):
                        try:
                            await self._stop_worker(sid, force=True, keep=False)
                        except SessionNotFoundError:
                            pass
                        except Exception as error:  # noqa: BLE001 - keep running so next reconcile/delete retries stop
                            logger.warning(
                                "bot_coordinator.reconcile_stop_failed",
                                extra={
                                    "bot_id": bot.bot_id,
                                    "task_id": task.task_id,
                                    "daemon": sid,
                                    "reason": str(error),
                                },
                            )
                            continue
                    self._untrack_daemon(sid)
                    if status == "idle":
                        err = "Worker daemon returned to idle without delivering completion"
                    else:
                        err = "Worker daemon is no longer running"
                    failed = await asyncio.to_thread(
                        self.tasks.mark_failed,
                        bot.bot_id,
                        task.task_id,
                        error=err,
                        expected_daemon_session_id=sid,
                        expected_bot_generation=bot.generation or None,
                        require_running=True,
                    )
                    if failed is not None:
                        reconciled.append(failed)
                else:
                    self._track_daemon(sid, bot.bot_id, task.task_id)
            current_generation = bot.generation or ""
            for task in all_tasks:
                if not task.is_terminal:
                    continue
                same_generation = (task.bot_generation or "") == current_generation
                sid = task.daemon_session_id
                if task.stop_pending and same_generation:
                    # Only a worker whose stop was recorded as failed is still this task's to stop. A session
                    # that merely reuses the id later is somebody else's, so the mark is cleared as soon as the
                    # worker it named is gone.
                    if sid is None or sid not in live:
                        await asyncio.to_thread(self.tasks.clear_worker_stop_pending, bot.bot_id, task.task_id)
                    else:
                        try:
                            await self._stop_worker(sid, force=True, keep=False)
                        except SessionNotFoundError:
                            pass
                        except Exception as error:  # noqa: BLE001 - retried on the next reconcile
                            logger.warning(
                                "bot_coordinator.reconcile_stop_terminal_worker_failed",
                                extra={
                                    "bot_id": bot.bot_id,
                                    "task_id": task.task_id,
                                    "daemon": sid,
                                    "reason": str(error),
                                },
                            )
                            continue
                        self._untrack_daemon(sid)
                        await asyncio.to_thread(self.tasks.clear_worker_stop_pending, bot.bot_id, task.task_id)
                if not task.result_path or not Path(task.result_path).is_file():
                    continue
                if not same_generation or task.status == "cancelled":
                    # Nothing will ever apply or announce it again.
                    self._unlink_result_file(task.result_path)
                elif await asyncio.to_thread(self._wakeup_recorded, bot.bot_id, task):
                    # The crash came after the wakeup was written: it is already waiting in the ledger, and a
                    # second copy would be delivered twice.
                    self._unlink_result_file(task.result_path)
                else:
                    # The task ended and no wakeup announcing it was ever recorded (a crash between the terminal
                    # write and the wakeup): the result file is the proof, so derive the wakeup from the ledger.
                    replay.append(task)
            started = await self._schedule_after_change(bot.bot_id)
            if reconciled or replay:
                counts = await asyncio.to_thread(self.tasks.counts, bot.bot_id)
                for finished in reconciled:
                    if await self._safe_notify(
                        bot,
                        format_completion_wakeup(bot, finished, started_next=started, counts=counts),
                    ):
                        self._unlink_result_file(finished.result_path)
                for task in replay:
                    if await self._safe_notify(bot, format_completion_wakeup(bot, task, counts=counts)):
                        self._unlink_result_file(task.result_path)
                self._emit_change(bot.bot_id)
            return reconciled

    async def reconcile_all(self) -> dict[str, list[BotTask]]:
        """Reconcile every hosted Bot: apply results, replay unrecorded notifications, and resume queued work."""
        results: dict[str, list[BotTask]] = {}
        for bot in await asyncio.to_thread(self.registry.list):
            if not self.hosted(bot):
                continue
            with contextlib.suppress(BotNotFoundError):
                dead = await self.reconcile(bot.bot_id)
                if dead:
                    results[bot.bot_id] = dead
        return results

    async def _safe_notify(self, bot: BotRecord, text: str) -> bool:
        """Make a completion wakeup durable, then hand it to the host; return whether it is durably recorded.

        The wakeup is written to the ledger before any delivery is attempted, so a crash between a task's terminal
        write and its notification leaves it to be replayed rather than lost. It is forgotten only once the host has
        taken it; a host that cannot take it leaves it for the next resume. ``False`` means only this process
        remembers it.
        """
        async with self._wakeup_lock_for(bot.bot_id):
            try:
                await asyncio.to_thread(self.tasks.add_pending_wakeup, bot.bot_id, text)
            except Exception as error:  # noqa: BLE001 - a ledger that cannot take it must not stop the turn
                logger.warning(
                    "bot_coordinator.wakeup_persist_failed",
                    extra={"bot_id": bot.bot_id, "reason": str(error)},
                )
                self._buffer_wakeup(bot.bot_id, text)
                return False
            if not await self._deliver_wakeup(bot, text):
                return True
            await self._ack_wakeup(bot.bot_id, text)
            return True
