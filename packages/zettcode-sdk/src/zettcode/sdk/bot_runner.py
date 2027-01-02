"""Bot coordinator: Bot CRUD, worktree task dispatch, and task record primitives.

Connects :class:`~zettcode.sdk.bots.BotRegistry`, :class:`~zettcode.sdk.bot_tasks.BotTaskStore`,
:class:`~zettcode.sdk.worktrees.WorktreeManager`, and worktree daemons (:mod:`zettcode.sdk.daemons`).

Dispatch is the only program-driven step: allocate a task id, create a worktree, spawn a worker daemon whose parent is
the Bot session, persist the task record, and send the execution brief through the Bot session's own client. Worker
daemons stay idle once a turn ends and reply to the Bot session directly, so the Bot itself updates the task's
``status``/``note`` and decides whether to message the worker again, cancel it, or delete the task.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from zettcode.broker.text import clean_text
from zettcode.engine.storage import MAX_TITLE
from zettcode.engine.storage.locks import LOCK_FILE
from zettcode.filelock import is_held
from zettcode.session_mode import MODE_BOT, normalize_bot_id
from zettcode.wire import HARNESS_ZETTCODE

from .bot_tasks import BotTask, BotTaskStore
from .bots import (
    BotNotFoundError,
    BotRecord,
    BotRegistry,
    _normalize_harness,
    _normalize_permission_for_harness,
    detach_bot_session_metadata,
)
from .errors import ConfigurationError, SendError, SessionLockedError, SessionNotFoundError, ZettCodeError
from .types import DaemonInfo
from .worktrees import WorktreeInfo, WorktreeManager

if TYPE_CHECKING:
    from .client import Client

__all__ = [
    "BotCoordinator",
    "WorkerMessage",
    "WorkerTranscript",
    "format_worker_prompt",
    "get_default_coordinator",
    "read_worker_transcript",
    "reset_default_coordinator",
    "set_default_coordinator",
    "use_bot_coordinator",
]

logger = logging.getLogger("zettcode.sdk.bots")

#: Seconds ``dispatch_task`` waits for the hosting Bot session's own broker connection to finish registering.
_BOT_BROKER_READY_TIMEOUT = 5.0
#: Seconds ``dispatch_task`` retries pre-delivery broker registration races (``unknown`` / ``not_registered``).
_DISPATCH_SEND_TIMEOUT = 3.0
_DISPATCH_RETRY_DELAYS = (0.1, 0.2, 0.3, 0.5, 0.5, 0.7, 0.7)


def _broker_client_of(client: Any) -> Any | None:
    """Return the underlying ``BrokerClient`` of a real SDK ``Client``, or ``None`` for test doubles."""
    link = getattr(client, "_link", None)
    return getattr(link, "client", None)


def _supports_exact_send(client: Any) -> bool:
    """Return whether ``client.send`` accepts the ``exact`` keyword argument."""
    send = getattr(client, "send", None)
    if not callable(send):
        return False
    try:
        params = inspect.signature(send).parameters
    except (TypeError, ValueError):
        return False
    return "exact" in params or any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values())


def _broker_closing(broker_client: Any) -> bool:
    """Return whether ``broker_client`` is closing, supporting both public property and test doubles."""
    return bool(getattr(broker_client, "closing", getattr(broker_client, "_closing", False)))


def _broker_incompatible(broker_client: Any) -> bool:
    """Return whether ``broker_client`` detected an incompatible broker protocol."""
    if hasattr(broker_client, "incompatible"):
        return bool(broker_client.incompatible)
    finder = getattr(broker_client, "_finder", None)
    return bool(finder is not None and getattr(finder, "incompatible", False))


def _broker_started(broker_client: Any) -> bool:
    """Return whether ``broker_client`` has started connecting or registering."""
    if hasattr(broker_client, "started"):
        return bool(broker_client.started)
    return bool(
        getattr(broker_client, "_supervisor", None) is not None
        or getattr(broker_client, "connected", False)
        or getattr(broker_client, "_pusher", None) is not None
    )


def _can_retry_offline(broker_client: Any | None) -> bool:
    """Return whether ``broker_client`` may recover from a transient pre-delivery ``offline`` error."""
    if broker_client is None or _broker_closing(broker_client) or getattr(broker_client, "conflict", None):
        return False
    return not _broker_incompatible(broker_client)


def _is_pre_delivery_retryable(error: SendError, broker_client: Any | None = None) -> bool:
    """Return whether ``error`` is guaranteed to have occurred before the broker handed the message to the worker.

    Only pre-delivery registration races and pre-request ``offline`` disconnects on a live broker client are safe to
    retry: ``timeout``, ``lost``, or mid-delivery ``gone`` mean the broker may already have pushed the message to the
    worker and must never be sent twice.
    """
    if error.reason in ("unknown", "not_registered"):
        return True
    if error.reason == "offline":
        return _can_retry_offline(broker_client)
    return error.reason == "gone" and "no longer registered" in str(error).lower()


SpawnWorker = Callable[..., Awaitable[DaemonInfo]]
StopWorker = Callable[..., Awaitable[str]]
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
        "- Your daemon stays available after this turn and may receive follow-up messages in the same worktree and "
        "branch, so keep the worktree and branch clean and commit your changes.",
        "",
        "Task instructions:",
        task.prompt,
    ]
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
    harness: str = HARNESS_ZETTCODE,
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
        harness=harness,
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


def _read_external_worker_messages(workspace: Path, session_id: str) -> list[WorkerMessage]:
    """Read formatted worker messages from an external daemon's local ``ExternalHistory`` journal."""
    from zettcode.daemon.external import history_for
    from zettcode.daemon.state import Registry

    from .external_history import ASSISTANT, TOOL_CALL, TOOL_RESULT, TURN_END, USER

    journal = history_for(Registry(), str(workspace), session_id)
    if not journal.path.is_file():
        return []
    messages: list[WorkerMessage] = []
    said: list[str] = []
    said_turn: int | None = None
    tool_names: dict[str, str] = {}

    def flush_said() -> None:
        if said:
            joined = "".join(said).strip()
            said.clear()
            if joined:
                messages.append(WorkerMessage(role="assistant", text=joined))

    assistant_turns: set[int] = set()
    for event in journal.events():
        data = event.payload
        if event.kind == ASSISTANT:
            text = data.get("text")
            if isinstance(text, str) and text:
                if said and event.turn != said_turn:
                    flush_said()
                said.append(text)
                said_turn = event.turn
                assistant_turns.add(event.turn)
            continue
        flush_said()
        said_turn = None
        if event.kind == USER:
            text = data.get("text")
            if isinstance(text, str) and text.strip():
                messages.append(WorkerMessage(role="user", text=text.strip()))
        elif event.kind == TOOL_CALL:
            name = str(data.get("name") or "tool")
            call_id = data.get("call_id")
            if isinstance(call_id, str) and call_id:
                tool_names[call_id] = name
            summary = _format_tool_call_summary(type("_Call", (), {"name": name, "arguments": data.get("arguments")})())
            messages.append(WorkerMessage(role="assistant", text="", tool_calls=(summary,)))
        elif event.kind == TOOL_RESULT:
            call_id = data.get("call_id")
            name = tool_names.get(call_id, "tool") if isinstance(call_id, str) else "tool"
            text = str(data.get("text") or "").strip()
            if len(text) > 600:
                text = text[:599].rstrip() + "…"
            is_err = bool(data.get("error")) or bool(data.get("cancelled"))
            messages.append(WorkerMessage(role="tool", text=text, tool_name=name, is_error=is_err))
        elif event.kind == TURN_END:
            if event.turn not in assistant_turns:
                text = data.get("text")
                if isinstance(text, str) and text.strip():
                    messages.append(WorkerMessage(role="assistant", text=text.strip()))
    flush_said()
    return messages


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
        if task.harness != HARNESS_ZETTCODE:
            with contextlib.suppress(Exception):
                messages = _read_external_worker_messages(task.worktree_path, sid)
        if not messages:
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
        if not messages and task.harness == HARNESS_ZETTCODE:
            with contextlib.suppress(Exception):
                messages = _read_external_worker_messages(task.worktree_path, sid)
    if len(messages) > max_messages:
        messages = messages[-max_messages:]
    return WorkerTranscript(
        daemon_session_id=sid,
        daemon_status=daemon_status,
        messages=tuple(messages),
        log_tail=log_tail,
    )


class BotCoordinator:
    """Coordinates Bot CRUD, worktree task dispatch, and task record updates."""

    def __init__(
        self,
        *,
        registry: BotRegistry | None = None,
        tasks: BotTaskStore | None = None,
        worktrees: WorktreeManager | None = None,
        spawn_worker: SpawnWorker | None = None,
        stop_worker: StopWorker | None = None,
        list_workers: ListWorkers | None = None,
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
        self._bot_client = bot_client
        self._store_root = store_root
        self._main_loop = self._running_loop_or_none()
        self._listeners: list[tuple[Callable[[str], None], asyncio.AbstractEventLoop | None, int]] = []
        self._title_listeners: list[tuple[Callable[[str, str, str], None], asyncio.AbstractEventLoop | None, int]] = []
        if on_change is not None:
            self._listeners.append((on_change, self._main_loop, threading.get_ident()))
        self._bot_locks: dict[str, asyncio.Lock] = {}
        self._bot_broker_ready_timeout = _BOT_BROKER_READY_TIMEOUT
        self._dispatch_send_timeout = _DISPATCH_SEND_TIMEOUT
        self._dispatch_retry_delays = _DISPATCH_RETRY_DELAYS

    @property
    def store_root(self) -> Path | None:
        """Return the configured custom session store root, or ``None`` for the default store."""
        return self._store_root

    def bind_host(self, *, bot_client: BotClient | None = None) -> None:
        """Replace this host's Bot client; omitting it clears the host."""
        self._bot_client = bot_client

    def _hosting_client(self, bot: BotRecord) -> Client | None:
        """Return the Bot's client when this host dispatches through it, else ``None``."""
        if self._bot_client is None or not bot.session_id:
            return None
        try:
            client = self._bot_client(bot)
            session_id = None if client is None else client.session.id
        except Exception as error:  # noqa: BLE001 - a stale or closed client is not a host
            logger.warning(
                "bot_coordinator.bot_client_failed",
                extra={"bot_id": bot.bot_id, "reason": str(error)},
            )
            return None
        if session_id != bot.session_id:
            return None
        return client

    def hosted(self, bot: BotRecord) -> bool:
        """Return whether this process hosts ``bot``'s live Bot session client."""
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

    @staticmethod
    def _bot_key(bot_id: str) -> str:
        try:
            return normalize_bot_id(bot_id) or bot_id.strip()
        except ValueError:
            return bot_id.strip()

    async def aclose(self) -> None:
        """Nothing to await; kept for hosts that close the coordinator on shutdown."""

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

    def subscribe_title(self, listener: Callable[[str, str, str], None]) -> Callable[[], None]:
        """Register a callback invoked with ``(bot_id, session_id, title)`` when a Bot renames its own session."""
        loop = self._running_loop_or_none()
        if loop is not None:
            self._main_loop = loop
        entry = (listener, loop, threading.get_ident())
        self._title_listeners.append(entry)

        def _unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._title_listeners.remove(entry)

        return _unsubscribe

    def _emit_title_change(self, bot_id: str, session_id: str, title: str) -> None:
        current_tid = threading.get_ident()
        for listener, loop, reg_tid in list(self._title_listeners):

            def _invoke(cb: Callable[[str, str, str], None] = listener) -> None:
                try:
                    cb(bot_id, session_id, title)
                except Exception as error:  # noqa: BLE001 - isolate UI listeners from orchestration
                    logger.warning(
                        "bot_coordinator.title_listener_failed",
                        extra={"bot_id": bot_id, "session": session_id, "reason": str(error)},
                    )

            target_loop = loop if (loop is not None and not loop.is_closed()) else self._main_loop
            if reg_tid != current_tid and target_loop is not None and not target_loop.is_closed():
                try:
                    target_loop.call_soon_threadsafe(_invoke)
                    continue
                except RuntimeError:
                    pass
            _invoke()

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
        key = self._bot_key(bot_id)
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

    def list_bots(self, *, include_deleting: bool = False) -> list[BotRecord]:
        return self.registry.list(include_deleting=include_deleting)

    def get_bot(self, bot_id: str) -> BotRecord:
        return self.registry.get(bot_id)

    def create_bot(self, name: str, workspace: Path | str, **kwargs: Any) -> BotRecord:
        record = self.registry.create(name, workspace, **kwargs)
        self._emit_change(record.bot_id)
        return record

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
        """Mark the Bot deleting, stop its workers, optionally remove its worktrees, drop its ledger, detach its
        session, and unregister it."""
        self._remember_loop()
        norm_id = self._bot_key(bot_id)
        async with self._lock_for(norm_id):
            record = await asyncio.to_thread(self.registry.mark_deleting, norm_id)
            tasks = await asyncio.to_thread(self.tasks.list_tasks, record.bot_id)
            for task in tasks:
                if not task.daemon_session_id:
                    continue
                try:
                    await self._stop_worker(task.daemon_session_id, force=True, keep=False)
                except SessionNotFoundError:
                    pass
                except Exception as error:  # noqa: BLE001 - deleting the Bot must not fail on one stale worker
                    logger.warning(
                        "bot_coordinator.delete_worker_failed",
                        extra={
                            "bot_id": record.bot_id,
                            "task_id": task.task_id,
                            "daemon": task.daemon_session_id,
                            "reason": str(error),
                        },
                    )
            if cleanup_worktrees:
                for task in tasks:
                    if task.worktree_path is None:
                        continue
                    try:
                        await self.worktrees.remove(record.workspace, task.worktree_path, force=True)
                    except Exception as error:  # noqa: BLE001 - keep deleting; a leftover worktree can be cleaned later
                        logger.warning(
                            "bot_coordinator.delete_worktree_failed",
                            extra={
                                "bot_id": record.bot_id,
                                "task_id": task.task_id,
                                "worktree": str(task.worktree_path),
                                "reason": str(error),
                            },
                        )
            try:
                await asyncio.to_thread(self.tasks.delete_bot_tasks, record.bot_id)
            except OSError as error:
                raise ConfigurationError(f"Failed to remove task ledger for Bot '{record.bot_id}': {error}") from error
            if record.session_id:
                resolved_root = self._resolve_store_root(record.workspace)
                try:
                    await asyncio.to_thread(
                        detach_bot_session_metadata,
                        record.workspace,
                        record.session_id,
                        record.bot_id,
                        root=resolved_root,
                    )
                except Exception as error:  # noqa: BLE001 - deletion stands even if the session stays in bot mode
                    logger.warning(
                        "bot_coordinator.delete_session_detach_failed",
                        extra={"bot_id": record.bot_id, "session_id": record.session_id, "reason": str(error)},
                    )
            deleted = await asyncio.to_thread(self.registry.delete, record.bot_id)
        self._emit_change(record.bot_id)
        return deleted

    def list_tasks(self, bot_id: str) -> list[BotTask]:
        """Return every task in ``bot_id``'s ledger, ordered by creation time."""
        self.registry.get(bot_id)
        return self.tasks.list_tasks(bot_id)

    def get_task(self, bot_id: str, task_id: str) -> BotTask:
        """Return one task from ``bot_id``'s ledger, raising :class:`BotTaskNotFoundError` if absent."""
        self.registry.get(bot_id)
        return self.tasks.get_task(bot_id, task_id)

    async def _ensure_client_registered(self, client: Client, bot: BotRecord) -> None:
        """Wait briefly for the hosting Bot session's own broker registration before spawning a worker.

        A server-hosted or freshly opened Bot session calls ``join_sessions`` asynchronously; waiting here prevents
        ``spawn_daemon(..., parent_session_id=bot.session_id)`` from failing ``_check_live_parent`` or creating a
        worktree only to fail on a disconnected Bot broker line.
        """
        broker_client = _broker_client_of(client)
        if broker_client is None:
            return
        closing = _broker_closing(broker_client)
        if not _broker_started(broker_client) and not closing:
            return
        if not closing:
            deadline = time.monotonic() + max(0.0, self._bot_broker_ready_timeout)
            while True:
                if _broker_closing(broker_client):
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if not broker_client.connected:
                    if not await broker_client.wait_connected(remaining):
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                if await broker_client.wait_registered(remaining):
                    return
                if broker_client.conflict:
                    break
                if _broker_incompatible(broker_client):
                    break
                sleep_for = min(0.05, max(0.0, deadline - time.monotonic()))
                if sleep_for <= 0:
                    break
                await asyncio.sleep(sleep_for)
        detail = (
            broker_client.conflict
            or broker_client.last_error
            or (
                "session broker client is closed"
                if _broker_closing(broker_client)
                else "session broker is not connected"
            )
        )
        raise SendError(
            "offline",
            f"Bot session {bot.session_id!r} is not registered on the session broker ({detail}); "
            "wait for the broker connection before dispatching a task",
        )

    def _worker_status(self, session_id: str) -> str | None:
        """Return the worker daemon's current recorded status, or ``None`` when unknown."""
        with contextlib.suppress(Exception):
            for info in self._list_workers():
                if info.session_id == session_id:
                    return info.status
        return None

    async def _wait_for_peer_or_delay(self, broker_client: Any | None, session_id: str, delay: float) -> None:
        """Sleep up to ``delay`` seconds, waking early only on an absent -> present roster transition."""
        if delay <= 0:
            return
        if broker_client is None:
            await asyncio.sleep(delay)
            return
        roster = getattr(broker_client, "roster", ())
        already_present = any(getattr(peer, "session_id", None) == session_id for peer in roster)
        if already_present:
            # The local roster snapshot is stale relative to the broker HTTP error that just rejected
            # ``session_id``; sleeping the full delay avoids a zero-delay spin loop.
            await asyncio.sleep(delay)
            return
        subscribe = getattr(broker_client, "subscribe_roster", None)
        if callable(subscribe):
            appeared = asyncio.Event()

            def _on_roster(entries: Any) -> None:
                if any(getattr(peer, "session_id", None) == session_id for peer in entries):
                    appeared.set()

            unsubscribe = subscribe(_on_roster)
            try:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(appeared.wait(), delay)
            finally:
                if callable(unsubscribe):
                    unsubscribe()
            return
        deadline = time.monotonic() + delay
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            await asyncio.sleep(min(0.05, remaining))
            roster = getattr(broker_client, "roster", ())
            if any(getattr(peer, "session_id", None) == session_id for peer in roster):
                return

    async def _send_worker_brief(self, client: Client, daemon: DaemonInfo, brief: str) -> Any:
        """Send the initial execution brief to ``daemon``, tolerating brief pre-delivery broker registration races."""
        from zettcode.modes import MODE_FOLLOWUP

        use_exact = _supports_exact_send(client)
        broker_client = _broker_client_of(client)
        deadline = time.monotonic() + max(0.0, self._dispatch_send_timeout)
        attempt = 0
        while True:
            try:
                if use_exact:
                    return await client.send(daemon.session_id, brief, direct=True, mode=MODE_FOLLOWUP, exact=True)
                return await client.send(daemon.session_id, brief, direct=True, mode=MODE_FOLLOWUP)
            except SendError as error:
                if use_exact and error.reason == "protocol":
                    # Older broker lacks ``POST /messages/exact``; fall back to ordinary send without counting a retry.
                    use_exact = False
                    continue
                if not _is_pre_delivery_retryable(error, broker_client):
                    raise
                status = await asyncio.to_thread(self._worker_status, daemon.session_id)
                if status == "dead":
                    raise SendError(
                        error.reason,
                        f"Worker daemon {daemon.session_id} exited before receiving the task brief: {error}",
                    ) from error
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SendError(
                        error.reason,
                        f"Worker daemon {daemon.session_id} did not become reachable on the session broker: {error}",
                    ) from error
                delay = (
                    self._dispatch_retry_delays[min(attempt, len(self._dispatch_retry_delays) - 1)]
                    if self._dispatch_retry_delays
                    else 0.1
                )
                attempt += 1
                wait = min(delay, remaining)
                if error.reason in ("not_registered", "offline") and broker_client is not None:
                    started = time.monotonic()
                    if not getattr(broker_client, "connected", False):
                        wait_connected = getattr(broker_client, "wait_connected", None)
                        if callable(wait_connected):
                            await wait_connected(wait)
                    left = wait - (time.monotonic() - started)
                    registered = False
                    if getattr(broker_client, "connected", False) and left > 0:
                        wait_registered = getattr(broker_client, "wait_registered", None)
                        if callable(wait_registered):
                            registered = bool(await wait_registered(left))
                    if error.reason == "offline" and not _can_retry_offline(broker_client):
                        raise
                    elapsed = time.monotonic() - started
                    if not registered or elapsed < 0.001:
                        left = wait - elapsed
                        if left > 0:
                            await asyncio.sleep(left)
                else:
                    await self._wait_for_peer_or_delay(broker_client, daemon.session_id, wait)

    async def dispatch_task(
        self,
        bot_id: str,
        title: str,
        prompt: str,
        *,
        branch: str | None = None,
        base_ref: str | None = None,
        permission: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        harness: str | None = None,
    ) -> BotTask:
        """Create a task record, its worktree, a worker daemon, and send the initial brief.

        The brief goes through the Bot session's own client, so the Bot session must be open in this process. Any
        failure after the worktree, daemon, or record was created cleans all three up best-effort and re-raises a
        :class:`~zettcode.sdk.errors.ZettCodeError`; cancellation and interpreter-level exits pass through unchanged.
        """
        self._remember_loop()
        norm_id = self._bot_key(bot_id)
        async with self._lock_for(norm_id):
            bot = await asyncio.to_thread(self.registry.get, norm_id)
            if not bot.session_id:
                raise SendError(
                    "offline",
                    f"Bot '{bot.bot_id}' has no session; open the Bot session before dispatching a task",
                )
            client = self._hosting_client(bot)
            if client is None:
                raise SendError(
                    "offline",
                    f"Bot session {bot.session_id!r} is not open in this process; "
                    "open the Bot session before dispatching a task",
                )
            cleaned_title = title.strip() if isinstance(title, str) else ""
            cleaned_prompt = prompt.strip() if isinstance(prompt, str) else ""
            if not cleaned_title:
                raise ConfigurationError("Task title must not be empty")
            if not cleaned_prompt:
                raise ConfigurationError("Task prompt must not be empty")
            await self._ensure_client_registered(client, bot)
            task_id = await asyncio.to_thread(self.tasks.allocate_task_id, bot.bot_id)
            worktree: WorktreeInfo | None = None
            daemon: DaemonInfo | None = None
            task: BotTask | None = None
            try:
                worktree = await self.worktrees.create(
                    bot.bot_id,
                    task_id,
                    bot.workspace,
                    branch=branch,
                    base_ref=base_ref or bot.base_branch,
                )
                resolved_harness = (
                    _normalize_harness(harness)
                    if isinstance(harness, str) and harness.strip()
                    else _normalize_harness(bot.harness)
                )
                explicit_permission = permission.strip() if isinstance(permission, str) else ""
                if explicit_permission:
                    resolved_permission = _normalize_permission_for_harness(explicit_permission, resolved_harness)
                elif resolved_harness == bot.harness:
                    resolved_permission = _normalize_permission_for_harness(bot.worker_permission, resolved_harness)
                else:
                    resolved_permission = _normalize_permission_for_harness(None, resolved_harness)
                resolved_model = model or (bot.model if resolved_harness == bot.harness else None)
                resolved_effort = effort or (bot.effort if resolved_harness == bot.harness else None)
                spawn_kwargs: dict[str, Any] = {}
                if resolved_harness != HARNESS_ZETTCODE:
                    spawn_kwargs["harness"] = resolved_harness
                daemon = await self._spawn_worker(
                    worktree.path,
                    name=f"bot-{bot.bot_id}-{task_id}",
                    title=f"{bot.name}: {cleaned_title}",
                    permission=resolved_permission,
                    model=resolved_model,
                    effort=resolved_effort,
                    parent_session_id=bot.session_id,
                    **spawn_kwargs,
                )
                task = await asyncio.to_thread(
                    self.tasks.create_task,
                    bot.bot_id,
                    cleaned_title,
                    cleaned_prompt,
                    task_id=task_id,
                    branch=worktree.branch,
                    worktree_path=worktree.path,
                    daemon_session_id=daemon.session_id,
                    model=resolved_model,
                    effort=resolved_effort,
                    permission=resolved_permission,
                    base_ref=worktree.base_ref,
                    harness=resolved_harness,
                )
                brief = format_worker_prompt(bot, task, worktree)
                delivered = await self._send_worker_brief(client, daemon, brief)
                if not delivered.direct:
                    raise SendError(
                        "rejected",
                        f"Worker daemon {daemon.session_id} did not accept direct prompt dispatch",
                    )
            except BaseException as error:
                if daemon is not None:
                    try:
                        await self._stop_worker(daemon.session_id, force=True, keep=False)
                    except SessionNotFoundError:
                        pass
                    except Exception as cleanup_error:  # noqa: BLE001 - keep cleaning up the rest
                        logger.warning(
                            "bot_coordinator.dispatch_cleanup_worker_failed",
                            extra={
                                "bot_id": bot.bot_id,
                                "task_id": task_id,
                                "daemon": daemon.session_id,
                                "reason": str(cleanup_error),
                            },
                        )
                if worktree is not None:
                    try:
                        await self.worktrees.remove(
                            bot.workspace,
                            worktree.path,
                            force=True,
                            delete_branch=worktree.branch if worktree.branch_created else None,
                        )
                    except Exception as cleanup_error:  # noqa: BLE001 - keep cleaning up the rest
                        logger.warning(
                            "bot_coordinator.dispatch_cleanup_worktree_failed",
                            extra={
                                "bot_id": bot.bot_id,
                                "task_id": task_id,
                                "worktree": str(worktree.path),
                                "reason": str(cleanup_error),
                            },
                        )
                if task is not None:
                    try:
                        await asyncio.to_thread(self.tasks.delete_task, bot.bot_id, task.task_id)
                    except Exception as cleanup_error:  # noqa: BLE001 - keep the original failure
                        logger.warning(
                            "bot_coordinator.dispatch_cleanup_record_failed",
                            extra={
                                "bot_id": bot.bot_id,
                                "task_id": task.task_id,
                                "reason": str(cleanup_error),
                            },
                        )
                if isinstance(error, ZettCodeError):
                    raise
                if not isinstance(error, Exception):
                    # Cancellation and interpreter-level exits are never wrapped as a dispatch failure.
                    raise
                raise ConfigurationError(
                    f"Failed to dispatch task '{task_id}' for Bot '{bot.bot_id}': {error}"
                ) from error
            self._emit_change(bot.bot_id)
            return task

    async def update_task(
        self, bot_id: str, task_id: str, *, status: str | None = None, note: str | None = None
    ) -> BotTask:
        """Update a task's Bot-owned ``status`` and/or ``note`` and notify change listeners."""
        self._remember_loop()
        norm_id = self._bot_key(bot_id)
        async with self._lock_for(norm_id):
            bot = await asyncio.to_thread(self.registry.get, norm_id)
            updated = await asyncio.to_thread(self.tasks.update_task, bot.bot_id, task_id, status=status, note=note)
        self._emit_change(updated.bot_id)
        return updated

    async def cancel_task(self, bot_id: str, task_id: str, *, cleanup_worktree: bool = False) -> BotTask:
        """Stop the task's worker daemon (if recorded), mark it cancelled, and optionally remove its worktree."""
        self._remember_loop()
        norm_id = self._bot_key(bot_id)
        async with self._lock_for(norm_id):
            bot = await asyncio.to_thread(self.registry.get, norm_id)
            task = await asyncio.to_thread(self.tasks.get_task, bot.bot_id, task_id)
            if task.daemon_session_id:
                try:
                    await self._stop_worker(task.daemon_session_id, force=True, keep=False)
                except SessionNotFoundError:
                    pass
            cancelled = await asyncio.to_thread(self.tasks.update_task, bot.bot_id, task.task_id, status="cancelled")
            if cleanup_worktree and task.worktree_path is not None:
                try:
                    await self.worktrees.remove(bot.workspace, task.worktree_path, force=True)
                except Exception as error:  # noqa: BLE001 - the cancellation stands; log the leftover worktree
                    logger.warning(
                        "bot_coordinator.cancel_worktree_cleanup_failed",
                        extra={
                            "bot_id": bot.bot_id,
                            "task_id": task.task_id,
                            "worktree": str(task.worktree_path),
                            "reason": str(error),
                        },
                    )
        self._emit_change(bot.bot_id)
        return cancelled

    async def delete_task(self, bot_id: str, task_id: str, *, remove_worktree: bool = False) -> BotTask:
        """Stop the task's worker daemon best-effort, optionally remove its worktree, and delete its record."""
        self._remember_loop()
        norm_id = self._bot_key(bot_id)
        async with self._lock_for(norm_id):
            bot = await asyncio.to_thread(self.registry.get, norm_id)
            task = await asyncio.to_thread(self.tasks.get_task, bot.bot_id, task_id)
            if task.daemon_session_id:
                try:
                    await self._stop_worker(task.daemon_session_id, force=True, keep=False)
                except SessionNotFoundError:
                    pass
                except Exception as error:  # noqa: BLE001 - deleting the record must not fail on a stale worker
                    logger.warning(
                        "bot_coordinator.delete_task_worker_failed",
                        extra={
                            "bot_id": bot.bot_id,
                            "task_id": task.task_id,
                            "daemon": task.daemon_session_id,
                            "reason": str(error),
                        },
                    )
            if remove_worktree and task.worktree_path is not None:
                try:
                    await self.worktrees.remove(bot.workspace, task.worktree_path, force=True)
                except Exception as error:  # noqa: BLE001 - deleting the record still proceeds
                    logger.warning(
                        "bot_coordinator.delete_task_worktree_failed",
                        extra={
                            "bot_id": bot.bot_id,
                            "task_id": task.task_id,
                            "worktree": str(task.worktree_path),
                            "reason": str(error),
                        },
                    )
            deleted = await asyncio.to_thread(self.tasks.delete_task, bot.bot_id, task.task_id)
        self._emit_change(bot.bot_id)
        return deleted

    async def set_bot_session_title(
        self,
        bot_id: str,
        title: str,
        *,
        expected_session_id: str | None = None,
        fallback_store: Any | None = None,
        holds_session_lock: Callable[[str], bool] | None = None,
    ) -> tuple[str | None, str]:
        """Persist a new conversation title for ``bot_id``'s own session and notify live listeners.

        Only the Bot's own bound conversation may be renamed. When ``expected_session_id`` is supplied (for example,
        from an active turn's ``AgentRunContext.session_id``), it must match the Bot's bound ``session_id``.
        """
        if not isinstance(title, str):
            raise ValueError(f"Session title must contain between 1 and {MAX_TITLE} characters")
        cleaned = " ".join(clean_text(title).split())
        if not cleaned or len(cleaned) > MAX_TITLE:
            raise ValueError(f"Session title must contain between 1 and {MAX_TITLE} characters")

        self._remember_loop()
        norm_id = self._bot_key(bot_id)
        async with self._lock_for(norm_id):
            bot = await asyncio.to_thread(self.registry.get, norm_id)
            if bot.deleting:
                raise BotNotFoundError(bot.bot_id)
            if not bot.session_id:
                raise SendError("offline", f"Bot {bot.bot_id!r} has no active conversation session to rename.")
            if expected_session_id is not None and expected_session_id != bot.session_id:
                raise ValueError(
                    f"Cannot rename session {expected_session_id!r}: Bot {bot.bot_id!r} only owns session "
                    f"{bot.session_id!r}."
                )

            client = self._hosting_client(bot)
            if client is not None:
                if (
                    getattr(client.session, "mode", None) != MODE_BOT
                    or getattr(client.session, "bot_id", None) != bot.bot_id
                ):
                    raise SendError("offline", f"Hosted session for Bot {bot.bot_id!r} is no longer in bot mode.")
                previous = client.session.title
                stored = await client.session.rename(cleaned)
            elif (
                fallback_store is not None
                and expected_session_id == bot.session_id
                and hasattr(fallback_store, "set_title")
            ):
                stored_mode = (
                    fallback_store.session_mode(bot.session_id)
                    if callable(getattr(fallback_store, "session_mode", None))
                    else None
                )
                stored_bot = (
                    fallback_store.session_bot_id(bot.session_id)
                    if callable(getattr(fallback_store, "session_bot_id", None))
                    else None
                )
                if stored_bot is not None and stored_bot != bot.bot_id:
                    raise ValueError(f"Session {bot.session_id!r} belongs to Bot {stored_bot!r}, not {bot.bot_id!r}.")
                if stored_mode != MODE_BOT or stored_bot != bot.bot_id:
                    raise ValueError(f"Session {bot.session_id!r} is not in bot mode for Bot {bot.bot_id!r}.")
                holds = (
                    bool(holds_session_lock(bot.session_id))
                    if holds_session_lock is not None
                    else (
                        bool(fallback_store.holds_session_lock(bot.session_id))
                        if callable(getattr(fallback_store, "holds_session_lock", None))
                        else False
                    )
                )
                if not holds and callable(getattr(fallback_store, "session_dir", None)):
                    lock_path = fallback_store.session_dir(bot.session_id) / LOCK_FILE
                    if is_held(lock_path):
                        raise SessionLockedError(f"Session {bot.session_id!r} is open in another process.")
                previous = (
                    fallback_store.session_title(bot.session_id)
                    if callable(getattr(fallback_store, "session_title", None))
                    else None
                )
                await fallback_store.set_title(bot.session_id, cleaned)
                stored = cleaned
            else:
                raise SendError("offline", f"Bot {bot.bot_id!r} is not hosted in this process.")

        self._emit_title_change(bot.bot_id, bot.session_id, stored)
        self._emit_change(bot.bot_id)
        return previous, stored
