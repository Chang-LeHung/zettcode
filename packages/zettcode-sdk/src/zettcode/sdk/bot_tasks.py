"""Persistent per-Bot task ledger with dependency validation and concurrency scheduling."""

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
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, cast

from zettcode.filelock import SingletonLock
from zettcode.paths import DEFAULT_BOT_TASKS_DIR
from zettcode.session_mode import normalize_bot_id

from .bots import VALID_BOT_WORKER_PERMISSIONS
from .errors import BotTaskNotFoundError, ConfigurationError

__all__ = [
    "TERMINAL_TASK_STATUSES",
    "VALID_TASK_STATUSES",
    "BotTask",
    "BotTaskCounts",
    "BotTaskStore",
    "TaskStatus",
]

TaskStatus = Literal["pending", "running", "completed", "failed", "cancelled"]
VALID_TASK_STATUSES: frozenset[str] = frozenset({"pending", "running", "completed", "failed", "cancelled"})
TERMINAL_TASK_STATUSES: frozenset[str] = frozenset({"completed", "failed", "cancelled"})

_TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SCHEMA_VERSION = 1
_MAX_EXCERPT_CHARS = 8000
_MAX_SUMMARY_CHARS = 1200


def _optional_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _trim_text(text: str, limit: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 1)].rstrip() + "…"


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
    """One worktree-dispatched task tracked in a Bot's persistent ledger."""

    task_id: str
    bot_id: str
    title: str
    prompt: str
    status: TaskStatus = "pending"
    depends_on: tuple[str, ...] = ()
    branch: str | None = None
    base_ref: str | None = None
    worktree_path: Path | None = None
    daemon_session_id: str | None = None
    permission: str | None = None
    model: str | None = None
    effort: str | None = None
    summary: str = ""
    output_excerpt: str = ""
    error: str = ""
    created_at: float = 0.0
    started_at: float | None = None
    finished_at: float | None = None
    updated_at: float = 0.0

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_TASK_STATUSES

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "bot_id": self.bot_id,
            "title": self.title,
            "prompt": self.prompt,
            "status": self.status,
            "depends_on": list(self.depends_on),
            "branch": self.branch,
            "base_ref": self.base_ref,
            "worktree_path": str(self.worktree_path) if self.worktree_path is not None else None,
            "daemon_session_id": self.daemon_session_id,
            "permission": self.permission,
            "model": self.model,
            "effort": self.effort,
            "summary": self.summary,
            "output_excerpt": self.output_excerpt,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, fallback_bot_id: str) -> BotTask | None:
        raw_id = data.get("task_id")
        raw_title = data.get("title")
        raw_prompt = data.get("prompt")
        if not isinstance(raw_id, str) or not isinstance(raw_title, str) or not isinstance(raw_prompt, str):
            return None
        task_id = raw_id.strip()
        if not _TASK_ID_PATTERN.fullmatch(task_id):
            return None
        raw_bot = data.get("bot_id")
        bot_id = raw_bot.strip() if isinstance(raw_bot, str) and raw_bot.strip() else fallback_bot_id
        raw_status = data.get("status", "pending")
        status: TaskStatus = (
            cast(TaskStatus, raw_status)
            if isinstance(raw_status, str) and raw_status in VALID_TASK_STATUSES
            else "pending"
        )
        raw_deps = data.get("depends_on")
        deps = (
            tuple(str(item).strip() for item in raw_deps if isinstance(item, str) and item.strip())
            if isinstance(raw_deps, list)
            else ()
        )
        raw_wt = _optional_str(data.get("worktree_path"))
        created = data.get("created_at")
        started = data.get("started_at")
        finished = data.get("finished_at")
        updated = data.get("updated_at")
        raw_summary = data.get("summary")
        raw_excerpt = data.get("output_excerpt")
        raw_error = data.get("error")
        return cls(
            task_id=task_id,
            bot_id=bot_id,
            title=raw_title.strip() or task_id,
            prompt=raw_prompt,
            status=status,
            depends_on=deps,
            branch=_optional_str(data.get("branch")),
            base_ref=_optional_str(data.get("base_ref")),
            worktree_path=Path(raw_wt) if raw_wt is not None else None,
            daemon_session_id=_optional_str(data.get("daemon_session_id")),
            permission=_optional_str(data.get("permission")),
            model=_optional_str(data.get("model")),
            effort=_optional_str(data.get("effort")),
            summary=raw_summary if isinstance(raw_summary, str) else "",
            output_excerpt=raw_excerpt if isinstance(raw_excerpt, str) else "",
            error=raw_error if isinstance(raw_error, str) else "",
            created_at=float(created) if isinstance(created, (int, float)) else 0.0,
            started_at=float(started) if isinstance(started, (int, float)) else None,
            finished_at=float(finished) if isinstance(finished, (int, float)) else None,
            updated_at=float(updated) if isinstance(updated, (int, float)) else 0.0,
        )


@dataclass(frozen=True, slots=True)
class BotTaskCounts:
    """Task status rollup for a Bot."""

    running: int = 0
    pending: int = 0
    completed: int = 0
    failed: int = 0
    cancelled: int = 0

    @property
    def total(self) -> int:
        return self.running + self.pending + self.completed + self.failed + self.cancelled

    @property
    def finished(self) -> int:
        return self.completed + self.failed + self.cancelled


class BotTaskStore:
    """Durable JSON task ledger per Bot with DAG dependency & concurrency scheduling."""

    def __init__(self, tasks_dir: Path | None = None, *, clock: Callable[[], float] | None = None) -> None:
        self._dir = tasks_dir
        self._clock = clock or time.time
        self._lock = threading.RLock()

    @property
    def tasks_dir(self) -> Path:
        return (self._dir if self._dir is not None else DEFAULT_BOT_TASKS_DIR).expanduser().resolve()

    def _ledger_path(self, bot_id: str) -> Path:
        norm = normalize_bot_id(bot_id)
        if not norm:
            raise ConfigurationError(f"Invalid bot id: {bot_id!r}")
        base = self.tasks_dir
        target = (base / f"{norm}.json").resolve()
        try:
            target.relative_to(base)
        except ValueError as error:
            raise ConfigurationError(f"Bot ledger path escaped tasks_dir: {bot_id!r}") from error
        return target

    @contextlib.contextmanager
    def _file_lock(self, bot_id: str) -> Iterator[None]:
        ledger = self._ledger_path(bot_id)
        flock = SingletonLock(ledger.with_name(f".{ledger.name}.lock"))
        acquired = flock.acquire(wait=5.0)
        try:
            yield
        finally:
            if acquired:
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
        except json.JSONDecodeError:
            self._backup_corrupt(path)
            return {}
        except OSError:
            return {}
        if not isinstance(raw, dict):
            self._backup_corrupt(path)
            return {}
        items = raw.get("tasks")
        if not isinstance(items, list):
            self._backup_corrupt(path)
            return {}
        tasks: dict[str, BotTask] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            task = BotTask.from_dict(item, fallback_bot_id=bot_id)
            if task is not None:
                tasks[task.task_id] = task
        return tasks

    def _save(self, bot_id: str, tasks: dict[str, BotTask]) -> None:
        ordered = sorted(tasks.values(), key=lambda t: (t.created_at, t.task_id))
        payload = {
            "version": _SCHEMA_VERSION,
            "bot_id": bot_id,
            "tasks": [task.to_dict() for task in ordered],
        }
        _atomic_write_json(self._ledger_path(bot_id), payload)

    def list_tasks(self, bot_id: str, *, status: TaskStatus | None = None) -> list[BotTask]:
        """Return tasks for ``bot_id`` ordered by creation time, optionally filtered by ``status``."""
        with self._lock:
            tasks = list(self._load(bot_id).values())
        if status is not None:
            tasks = [t for t in tasks if t.status == status]
        tasks.sort(key=lambda t: (t.created_at, t.task_id))
        return tasks

    def get_task(self, bot_id: str, task_id: str) -> BotTask:
        """Return one task by id, raising :class:`BotTaskNotFoundError` if absent."""
        with self._lock:
            task = self._load(bot_id).get(task_id.strip())
        if task is None:
            raise BotTaskNotFoundError(f"Unknown task {task_id!r} for bot {bot_id!r}")
        return task

    def list_running_daemons(self) -> dict[str, tuple[str, str]]:
        """Map every currently ``running`` task's ``daemon_session_id`` to ``(bot_id, task_id)``."""
        mapping: dict[str, tuple[str, str]] = {}
        with self._lock:
            root = self.tasks_dir
            if not root.is_dir():
                return mapping
            for ledger_file in sorted(root.glob("*.json")):
                if ".corrupt." in ledger_file.name:
                    continue
                try:
                    bot_id = normalize_bot_id(ledger_file.stem)
                except ValueError:
                    continue
                if not bot_id:
                    continue
                try:
                    tasks = self._load(bot_id)
                except (ConfigurationError, ValueError):
                    continue
                for task in tasks.values():
                    if task.status == "running" and task.daemon_session_id:
                        mapping[task.daemon_session_id] = (bot_id, task.task_id)
        return mapping

    def find_by_daemon(self, daemon_session_id: str) -> BotTask | None:
        """Find the task associated with ``daemon_session_id`` across all valid Bot ledgers."""
        target_id = daemon_session_id.strip()
        if not target_id:
            return None
        with self._lock:
            root = self.tasks_dir
            if not root.is_dir():
                return None
            for ledger_file in sorted(root.glob("*.json")):
                if ".corrupt." in ledger_file.name:
                    continue
                try:
                    bot_id = normalize_bot_id(ledger_file.stem)
                except ValueError:
                    continue
                if not bot_id:
                    continue
                try:
                    tasks = self._load(bot_id)
                except (ConfigurationError, ValueError):
                    continue
                for task in tasks.values():
                    if task.daemon_session_id == target_id:
                        return task
        return None

    def counts(self, bot_id: str) -> BotTaskCounts:
        """Return running/pending/completed/failed/cancelled counts for ``bot_id``."""
        with self._lock:
            tasks = self._load(bot_id).values()
            running = pending = completed = failed = cancelled = 0
            for task in tasks:
                if task.status == "running":
                    running += 1
                elif task.status == "pending":
                    pending += 1
                elif task.status == "completed":
                    completed += 1
                elif task.status == "failed":
                    failed += 1
                elif task.status == "cancelled":
                    cancelled += 1
            return BotTaskCounts(
                running=running,
                pending=pending,
                completed=completed,
                failed=failed,
                cancelled=cancelled,
            )

    def enqueue(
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
    ) -> BotTask:
        """Add a new ``pending`` task to ``bot_id``'s ledger after validating dependencies."""
        norm_bot = normalize_bot_id(bot_id)
        if not norm_bot:
            raise ConfigurationError(f"Invalid bot id: {bot_id!r}")
        cleaned_title = title.strip()
        cleaned_prompt = prompt.strip()
        if not cleaned_title:
            raise ConfigurationError("Task title must not be empty")
        if not cleaned_prompt:
            raise ConfigurationError("Task prompt must not be empty")

        norm_perm: str | None = None
        if permission is not None:
            cand = permission.strip().lower()
            if cand == "auto":
                cand = "full"
            if cand:
                if cand not in VALID_BOT_WORKER_PERMISSIONS:
                    raise ConfigurationError(
                        f"Invalid task permission {permission!r}: expected one of {sorted(VALID_BOT_WORKER_PERMISSIONS)}"
                    )
                norm_perm = cand

        now = float(self._clock())
        with self._lock, self._file_lock(norm_bot):
            tasks = self._load(norm_bot)
            if task_id is not None:
                resolved_id = task_id.strip()
                if not _TASK_ID_PATTERN.fullmatch(resolved_id):
                    raise ConfigurationError(f"Invalid task id {task_id!r}")
                if resolved_id in tasks:
                    raise ConfigurationError(f"Task {resolved_id!r} already exists for bot {norm_bot!r}")
            else:
                resolved_id = f"t-{uuid.uuid4().hex[:8]}"
                while resolved_id in tasks:
                    resolved_id = f"t-{uuid.uuid4().hex[:8]}"

            norm_deps: list[str] = []
            seen_deps: set[str] = set()
            for raw_dep in depends_on:
                dep = raw_dep.strip()
                if not dep or dep in seen_deps:
                    continue
                if dep == resolved_id:
                    raise ConfigurationError(f"Task {resolved_id!r} cannot depend on itself")
                if dep not in tasks:
                    raise ConfigurationError(f"Unknown dependency task {dep!r} for bot {norm_bot!r}")
                seen_deps.add(dep)
                norm_deps.append(dep)

            task = BotTask(
                task_id=resolved_id,
                bot_id=norm_bot,
                title=cleaned_title,
                prompt=cleaned_prompt,
                status="pending",
                depends_on=tuple(norm_deps),
                branch=_optional_str(branch),
                base_ref=_optional_str(base_ref),
                permission=norm_perm,
                model=_optional_str(model),
                effort=_optional_str(effort),
                created_at=now,
                updated_at=now,
            )
            tasks[resolved_id] = task
            self._save(norm_bot, tasks)
            return task

    def next_runnable(self, bot_id: str, *, max_concurrency: int) -> list[BotTask]:
        """Return up to ``max_concurrency - running`` pending tasks whose dependencies are all completed."""
        limit = max(1, max_concurrency)
        with self._lock:
            tasks = self._load(bot_id)
        running_count = sum(1 for task in tasks.values() if task.status == "running")
        slots = max(0, limit - running_count)
        if slots == 0:
            return []
        pending = sorted(
            (task for task in tasks.values() if task.status == "pending"),
            key=lambda t: (t.created_at, t.task_id),
        )
        runnable: list[BotTask] = []
        for task in pending:
            if all(tasks.get(dep) is not None and tasks[dep].status == "completed" for dep in task.depends_on):
                runnable.append(task)
                if len(runnable) >= slots:
                    break
        return runnable

    def fail_blocked_dependents(self, bot_id: str) -> list[BotTask]:
        """Cascade-fail pending tasks whose dependencies failed or were cancelled, returning newly failed tasks."""
        now = float(self._clock())
        newly_failed: list[BotTask] = []
        with self._lock, self._file_lock(bot_id):
            tasks = self._load(bot_id)
            changed = True
            while changed:
                changed = False
                for task_id, task in list(tasks.items()):
                    if task.status != "pending" or not task.depends_on:
                        continue
                    for dep_id in task.depends_on:
                        dep = tasks.get(dep_id)
                        if dep is None or dep.status in ("failed", "cancelled"):
                            reason = (
                                f"Dependency {dep_id} {dep.status}"
                                if dep is not None
                                else f"Dependency {dep_id} missing"
                            )
                            failed_task = replace(
                                task,
                                status="failed",
                                error=reason,
                                finished_at=now,
                                updated_at=now,
                            )
                            tasks[task_id] = failed_task
                            newly_failed.append(failed_task)
                            changed = True
                            break
            if newly_failed:
                self._save(bot_id, tasks)
        return newly_failed

    def mark_running(
        self,
        bot_id: str,
        task_id: str,
        *,
        worktree_path: Path,
        branch: str,
        daemon_session_id: str,
    ) -> BotTask:
        """Transition a ``pending`` task into ``running`` with its worktree and daemon session ID."""
        now = float(self._clock())
        with self._lock, self._file_lock(bot_id):
            tasks = self._load(bot_id)
            existing = tasks.get(task_id)
            if existing is None:
                raise BotTaskNotFoundError(f"Unknown task {task_id!r} for bot {bot_id!r}")
            updated = replace(
                existing,
                status="running",
                worktree_path=worktree_path.expanduser().resolve(),
                branch=branch,
                daemon_session_id=daemon_session_id,
                started_at=existing.started_at or now,
                updated_at=now,
            )
            tasks[task_id] = updated
            self._save(bot_id, tasks)
            return updated

    def mark_completed(
        self,
        bot_id: str,
        task_id: str,
        *,
        summary: str,
        output_excerpt: str = "",
    ) -> BotTask:
        """Mark a task ``completed`` with a concise summary and optional output tail."""
        now = float(self._clock())
        with self._lock, self._file_lock(bot_id):
            tasks = self._load(bot_id)
            existing = tasks.get(task_id)
            if existing is None:
                raise BotTaskNotFoundError(f"Unknown task {task_id!r} for bot {bot_id!r}")
            updated = replace(
                existing,
                status="completed",
                summary=_trim_text(summary, _MAX_SUMMARY_CHARS),
                output_excerpt=_trim_text(output_excerpt or summary, _MAX_EXCERPT_CHARS),
                error="",
                finished_at=now,
                updated_at=now,
            )
            tasks[task_id] = updated
            self._save(bot_id, tasks)
            return updated

    def mark_failed(
        self,
        bot_id: str,
        task_id: str,
        *,
        error: str,
        output_excerpt: str = "",
    ) -> BotTask:
        """Mark a task ``failed`` with an error message and optional output tail."""
        now = float(self._clock())
        with self._lock, self._file_lock(bot_id):
            tasks = self._load(bot_id)
            existing = tasks.get(task_id)
            if existing is None:
                raise BotTaskNotFoundError(f"Unknown task {task_id!r} for bot {bot_id!r}")
            updated = replace(
                existing,
                status="failed",
                error=_trim_text(error or "Task failed", _MAX_SUMMARY_CHARS),
                output_excerpt=_trim_text(output_excerpt, _MAX_EXCERPT_CHARS)
                if output_excerpt
                else existing.output_excerpt,
                finished_at=now,
                updated_at=now,
            )
            tasks[task_id] = updated
            self._save(bot_id, tasks)
            return updated

    def mark_cancelled(
        self,
        bot_id: str,
        task_id: str,
        *,
        reason: str = "Cancelled by user",
    ) -> BotTask:
        """Mark a task ``cancelled``."""
        now = float(self._clock())
        with self._lock, self._file_lock(bot_id):
            tasks = self._load(bot_id)
            existing = tasks.get(task_id)
            if existing is None:
                raise BotTaskNotFoundError(f"Unknown task {task_id!r} for bot {bot_id!r}")
            if existing.is_terminal:
                return existing
            updated = replace(
                existing,
                status="cancelled",
                error=_trim_text(reason, _MAX_SUMMARY_CHARS),
                finished_at=now,
                updated_at=now,
            )
            tasks[task_id] = updated
            self._save(bot_id, tasks)
            return updated

    def delete_bot_tasks(self, bot_id: str) -> None:
        """Delete the entire task ledger file for ``bot_id`` if present."""
        with self._lock, self._file_lock(bot_id):
            path = self._ledger_path(bot_id)
            with contextlib.suppress(OSError):
                path.unlink()
