"""Persistent per-Bot task record store.

Each Bot owns one JSON ledger of the worktree tasks it has dispatched. A task record is created once, when the
coordinator creates its worktree, spawns the worker daemon, and sends the brief; afterwards only the Bot itself edits
its ``status`` and ``note`` through :meth:`BotTaskStore.update_task`. There is no queue, scheduler, lease, dependency
graph, or result file in the ledger: the Bot decides what to do next from the records it reads.

The on-disk format is versioned. A ledger whose version is not 2 (no version marker, an older version, or a newer
release's format) is discarded on read rather than migrated, and the next write stores the current format.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, cast

from zettcode.filelock import SingletonLock
from zettcode.paths import DEFAULT_BOT_TASKS_DIR
from zettcode.session_mode import normalize_bot_id
from zettcode.wire import HARNESS_ZETTCODE

from .errors import BotNotFoundError, BotTaskNotFoundError, ConfigurationError, ZettCodeError

__all__ = [
    "VALID_TASK_STATUSES",
    "BotTask",
    "BotTaskStore",
    "TaskStatus",
]

TaskStatus = Literal["running", "completed", "failed", "cancelled"]
VALID_TASK_STATUSES: frozenset[str] = frozenset({"running", "completed", "failed", "cancelled"})

_TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SCHEMA_VERSION = 2


def _optional_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(raw)
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


@dataclass(frozen=True, slots=True)
class BotTask:
    """One worktree-dispatched task tracked in a Bot's persistent ledger.

    ``status`` and ``note`` are owned by the Bot through ``bot_update_task``; the program only writes ``running`` when
    it creates the record. Timestamps are Unix seconds.
    """

    bot_id: str
    task_id: str
    title: str
    prompt: str
    status: TaskStatus = "running"
    note: str = ""
    branch: str = ""
    worktree_path: Path | None = None
    daemon_session_id: str | None = None
    model: str | None = None
    effort: str | None = None
    permission: str | None = None
    base_ref: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    harness: str = HARNESS_ZETTCODE

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "bot_id": self.bot_id,
            "task_id": self.task_id,
            "title": self.title,
            "prompt": self.prompt,
            "status": self.status,
            "note": self.note,
            "branch": self.branch,
            "worktree_path": str(self.worktree_path) if self.worktree_path is not None else None,
            "daemon_session_id": self.daemon_session_id,
            "model": self.model,
            "effort": self.effort,
            "permission": self.permission,
            "base_ref": self.base_ref,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.harness != HARNESS_ZETTCODE:
            payload["harness"] = self.harness
        return payload

    @classmethod
    def from_dict(cls, data: Any) -> BotTask | None:
        """Parse one JSON record, returning ``None`` when it is malformed."""
        if not isinstance(data, dict):
            return None
        raw_id = data.get("task_id")
        raw_bot = data.get("bot_id")
        raw_title = data.get("title")
        raw_prompt = data.get("prompt")
        if (
            not isinstance(raw_id, str)
            or not isinstance(raw_bot, str)
            or not isinstance(raw_title, str)
            or not isinstance(raw_prompt, str)
        ):
            return None
        task_id = raw_id.strip()
        if not _TASK_ID_PATTERN.fullmatch(task_id):
            return None
        try:
            bot_id = normalize_bot_id(raw_bot)
        except ValueError:
            return None
        if not bot_id:
            return None
        raw_status = data.get("status", "running")
        status: TaskStatus = (
            cast(TaskStatus, raw_status)
            if isinstance(raw_status, str) and raw_status in VALID_TASK_STATUSES
            else "running"
        )
        raw_wt = _optional_str(data.get("worktree_path"))
        raw_note = data.get("note")
        raw_branch = data.get("branch")
        created = data.get("created_at")
        updated = data.get("updated_at")
        return cls(
            bot_id=bot_id,
            task_id=task_id,
            title=raw_title.strip() or task_id,
            prompt=raw_prompt,
            status=status,
            note=raw_note if isinstance(raw_note, str) else "",
            branch=raw_branch if isinstance(raw_branch, str) else "",
            worktree_path=Path(raw_wt) if raw_wt is not None else None,
            daemon_session_id=_optional_str(data.get("daemon_session_id")),
            model=_optional_str(data.get("model")),
            effort=_optional_str(data.get("effort")),
            permission=_optional_str(data.get("permission")),
            base_ref=_optional_str(data.get("base_ref")),
            created_at=float(created) if isinstance(created, (int, float)) and not isinstance(created, bool) else 0.0,
            updated_at=float(updated) if isinstance(updated, (int, float)) and not isinstance(updated, bool) else 0.0,
            harness=(_optional_str(data.get("harness")) or HARNESS_ZETTCODE).lower(),
        )


class BotTaskStore:
    """Thread-safe JSON task record store, one ledger per Bot (default ``~/.zettcode/bot-tasks``)."""

    def __init__(
        self,
        tasks_dir: Path | None = None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._dir = tasks_dir
        self._clock = clock or time.time
        self._lock = threading.RLock()

    @property
    def tasks_dir(self) -> Path:
        return (self._dir if self._dir is not None else DEFAULT_BOT_TASKS_DIR).expanduser().resolve()

    @staticmethod
    def _normalize_bot(bot_id: str) -> str | None:
        """Return the normalized Bot id, or ``None`` when blank; a malformed id can never name a ledger."""
        try:
            return normalize_bot_id(bot_id)
        except ValueError as error:
            raise BotNotFoundError(f"Unknown bot: {bot_id!r}") from error

    def _ledger_path(self, bot_id: str) -> Path:
        norm = self._normalize_bot(bot_id)
        if not norm:
            raise ConfigurationError(f"Invalid bot id: {bot_id!r}")
        base = self.tasks_dir
        target = (base / f"{norm}.json").resolve()
        try:
            target.relative_to(base)
        except ValueError as error:
            raise ConfigurationError(f"Bot ledger path escaped tasks_dir: {bot_id!r}") from error
        return target

    def ledger_stamp(self, bot_id: str) -> tuple[int, int, int] | None:
        """Return a cheap change fingerprint of ``bot_id``'s ledger file, or ``None`` when it is absent.

        The fingerprint is ``(st_mtime_ns, st_size, st_ino)``. A ledger is replaced atomically on every write, so a
        write from another process (a server hosting the Bot conversation) changes at least the inode and mtime,
        even when the file size happens to stay the same. Nothing here reads or parses the JSON, creates the file,
        or takes the ledger lock; a malformed Bot id or an unreadable file has no fingerprint.
        """
        try:
            info = self._ledger_path(bot_id).stat()
        except (OSError, ZettCodeError):
            return None
        return (info.st_mtime_ns, info.st_size, info.st_ino)

    @contextlib.contextmanager
    def _file_lock(self, bot_id: str) -> Iterator[None]:
        ledger = self._ledger_path(bot_id)
        flock = SingletonLock(ledger.with_name(f".{ledger.name}.lock"))
        acquired = flock.acquire(wait=5.0)
        if not acquired:
            raise OSError(f"Timed out waiting for lock on {ledger}")
        try:
            yield
        finally:
            flock.release()

    @staticmethod
    def _backup_corrupt(path: Path) -> None:
        stamp = int(time.time())
        backup = path.with_name(f"{path.name}.corrupt.{stamp}")
        if not backup.exists():
            with contextlib.suppress(OSError):
                os.replace(path, backup)

    def _load(self, bot_id: str) -> dict[str, BotTask]:
        path = self._ledger_path(bot_id)
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._backup_corrupt(path)
            return {}
        except OSError:
            return {}
        if not isinstance(raw, dict):
            self._backup_corrupt(path)
            return {}
        if raw.get("version") != _SCHEMA_VERSION:
            # A ledger from any other release is incompatible: discard its records rather than migrate them.
            return {}
        items = raw.get("tasks")
        if not isinstance(items, dict):
            self._backup_corrupt(path)
            return {}
        norm_bot = path.stem
        tasks: dict[str, BotTask] = {}
        for key, item in items.items():
            if not isinstance(key, str) or not isinstance(item, dict):
                continue
            task = BotTask.from_dict(item)
            if task is not None and task.task_id == key and task.bot_id == norm_bot:
                tasks[task.task_id] = task
        return tasks

    def _save(self, bot_id: str, tasks: dict[str, BotTask]) -> None:
        ordered = sorted(tasks.values(), key=lambda task: (task.created_at, task.task_id))
        payload: dict[str, Any] = {
            "version": _SCHEMA_VERSION,
            "tasks": {task.task_id: task.to_dict() for task in ordered},
        }
        _atomic_write_json(self._ledger_path(bot_id), payload)

    @staticmethod
    def _allocate_task_id(tasks: dict[str, BotTask]) -> str:
        candidate = f"t-{uuid.uuid4().hex[:8]}"
        while candidate in tasks:
            candidate = f"t-{uuid.uuid4().hex[:8]}"
        return candidate

    def allocate_task_id(self, bot_id: str) -> str:
        """Return a fresh task id not present in ``bot_id``'s ledger yet.

        The coordinator calls this before creating a task's worktree, because the worktree directory and branch are
        named after the task id. Uniqueness is checked again by :meth:`create_task` under the ledger file lock.
        """
        norm_bot = self._normalize_bot(bot_id)
        if not norm_bot:
            raise ConfigurationError(f"Invalid bot id: {bot_id!r}")
        with self._lock:
            return self._allocate_task_id(self._load(norm_bot))

    def list_tasks(self, bot_id: str) -> list[BotTask]:
        """Return tasks for ``bot_id`` ordered by ``created_at`` ascending, then ``task_id``."""
        with self._lock:
            tasks = list(self._load(bot_id).values())
        tasks.sort(key=lambda task: (task.created_at, task.task_id))
        return tasks

    def get_task(self, bot_id: str, task_id: str) -> BotTask:
        """Return one task by id, raising :class:`BotTaskNotFoundError` if absent."""
        cleaned_task = task_id.strip() if isinstance(task_id, str) else ""
        with self._lock:
            task = self._load(bot_id).get(cleaned_task)
        if task is None:
            raise BotTaskNotFoundError(f"Unknown task {task_id!r} for bot {bot_id!r}")
        return task

    def create_task(
        self,
        bot_id: str,
        title: str,
        prompt: str,
        *,
        task_id: str | None = None,
        branch: str = "",
        worktree_path: Path | None = None,
        daemon_session_id: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        permission: str | None = None,
        base_ref: str | None = None,
        harness: str = HARNESS_ZETTCODE,
    ) -> BotTask:
        """Create and persist a ``running`` task record for ``bot_id``.

        ``task_id`` must match ``[A-Za-z0-9][A-Za-z0-9._-]*`` when given; otherwise a fresh ``t-<8 hex chars>`` id is
        allocated. ``created_at`` and ``updated_at`` are both set to the store clock.
        """
        norm_bot = self._normalize_bot(bot_id)
        if not norm_bot:
            raise ConfigurationError(f"Invalid bot id: {bot_id!r}")
        cleaned_title = title.strip() if isinstance(title, str) else ""
        cleaned_prompt = prompt.strip() if isinstance(prompt, str) else ""
        if not cleaned_title:
            raise ConfigurationError("Task title must not be empty")
        if not cleaned_prompt:
            raise ConfigurationError("Task prompt must not be empty")
        resolved_wt = Path(worktree_path).expanduser().resolve() if worktree_path is not None else None
        now = float(self._clock())
        with self._lock, self._file_lock(norm_bot):
            tasks = self._load(norm_bot)
            if task_id is not None:
                resolved_id = task_id.strip() if isinstance(task_id, str) else ""
                if not _TASK_ID_PATTERN.fullmatch(resolved_id):
                    raise ConfigurationError(f"Invalid task id {task_id!r}")
                if resolved_id in tasks:
                    raise ConfigurationError(f"Task {resolved_id!r} already exists for bot {norm_bot!r}")
            else:
                resolved_id = self._allocate_task_id(tasks)
            task = BotTask(
                bot_id=norm_bot,
                task_id=resolved_id,
                title=cleaned_title,
                prompt=cleaned_prompt,
                status="running",
                branch=branch.strip() if isinstance(branch, str) else "",
                worktree_path=resolved_wt,
                daemon_session_id=_optional_str(daemon_session_id),
                model=_optional_str(model),
                effort=_optional_str(effort),
                permission=_optional_str(permission),
                base_ref=_optional_str(base_ref),
                created_at=now,
                updated_at=now,
                harness=(_optional_str(harness) or HARNESS_ZETTCODE).lower(),
            )
            tasks[resolved_id] = task
            self._save(norm_bot, tasks)
            return task

    def update_task(
        self,
        bot_id: str,
        task_id: str,
        *,
        status: str | None = None,
        note: str | None = None,
    ) -> BotTask:
        """Update only a task's Bot-owned ``status`` and/or ``note``; raises on an invalid status or missing task."""
        norm_bot = self._normalize_bot(bot_id)
        if not norm_bot:
            raise ConfigurationError(f"Invalid bot id: {bot_id!r}")
        cleaned_task = task_id.strip() if isinstance(task_id, str) else ""
        cleaned_status: TaskStatus | None = None
        if status is not None:
            candidate = status.strip() if isinstance(status, str) else ""
            if candidate not in VALID_TASK_STATUSES:
                raise ConfigurationError(
                    f"Invalid task status {status!r}: expected one of {sorted(VALID_TASK_STATUSES)}"
                )
            cleaned_status = cast(TaskStatus, candidate)
        if note is not None and not isinstance(note, str):
            raise ConfigurationError("Task note must be a string")
        now = float(self._clock())
        with self._lock, self._file_lock(norm_bot):
            tasks = self._load(norm_bot)
            existing = tasks.get(cleaned_task)
            if existing is None:
                raise BotTaskNotFoundError(f"Unknown task {task_id!r} for bot {bot_id!r}")
            updated = replace(
                existing,
                status=cleaned_status if cleaned_status is not None else existing.status,
                note=note if note is not None else existing.note,
                updated_at=now,
            )
            tasks[cleaned_task] = updated
            self._save(norm_bot, tasks)
            return updated

    def delete_task(self, bot_id: str, task_id: str) -> BotTask:
        """Remove and return one task record, raising :class:`BotTaskNotFoundError` if absent."""
        norm_bot = self._normalize_bot(bot_id)
        if not norm_bot:
            raise ConfigurationError(f"Invalid bot id: {bot_id!r}")
        cleaned_task = task_id.strip() if isinstance(task_id, str) else ""
        with self._lock, self._file_lock(norm_bot):
            tasks = self._load(norm_bot)
            removed = tasks.pop(cleaned_task, None)
            if removed is None:
                raise BotTaskNotFoundError(f"Unknown task {task_id!r} for bot {bot_id!r}")
            self._save(norm_bot, tasks)
            return removed

    def delete_bot_tasks(self, bot_id: str) -> None:
        """Remove the whole task ledger for ``bot_id``; a missing ledger is not an error."""
        norm_bot = self._normalize_bot(bot_id)
        if not norm_bot:
            raise ConfigurationError(f"Invalid bot id: {bot_id!r}")
        with self._lock, self._file_lock(norm_bot):
            path = self._ledger_path(norm_bot)
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
