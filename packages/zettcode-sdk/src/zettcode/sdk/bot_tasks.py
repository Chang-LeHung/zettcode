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
from zettcode.paths import DEFAULT_BOT_RESULTS_DIR, DEFAULT_BOT_TASKS_DIR
from zettcode.session_mode import normalize_bot_id

from .bots import VALID_BOT_WORKER_PERMISSIONS
from .errors import BotNotFoundError, BotTaskNotFoundError, ConfigurationError

__all__ = [
    "TERMINAL_TASK_STATUSES",
    "VALID_REVIEW_STATUSES",
    "VALID_TASK_STATUSES",
    "BotTask",
    "BotTaskCounts",
    "BotTaskStore",
    "TaskReviewStatus",
    "TaskStatus",
]

TaskReviewStatus = Literal["accepted", "needs_changes"]
TaskStatus = Literal["pending", "running", "completed", "failed", "cancelled"]
VALID_TASK_STATUSES: frozenset[str] = frozenset({"pending", "running", "completed", "failed", "cancelled"})
VALID_REVIEW_STATUSES: frozenset[str] = frozenset({"accepted", "needs_changes"})
TERMINAL_TASK_STATUSES: frozenset[str] = frozenset({"completed", "failed", "cancelled"})

_TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CLAIM_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SCHEMA_VERSION = 1
_MAX_EXCERPT_CHARS = 8000
_MAX_SUMMARY_CHARS = 1200
_MAX_REVIEW_NOTE_CHARS = 2000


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
    result_path: str | None = None
    permission: str | None = None
    model: str | None = None
    effort: str | None = None
    summary: str = ""
    output_excerpt: str = ""
    error: str = ""
    bot_generation: str = ""
    claim_token: str | None = None
    claim_expires_at: float | None = None
    coordinator_session_id: str | None = None
    worker_name: str | None = None
    dispatched: bool = False
    created_at: float = 0.0
    started_at: float | None = None
    finished_at: float | None = None
    updated_at: float = 0.0
    review_status: TaskReviewStatus | None = None
    review_note: str = ""
    #: A terminal task whose worker could not be stopped: reconcile retries the stop until the worker is gone.
    stop_pending: bool = False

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
            "result_path": self.result_path,
            "permission": self.permission,
            "model": self.model,
            "effort": self.effort,
            "summary": self.summary,
            "output_excerpt": self.output_excerpt,
            "error": self.error,
            "bot_generation": self.bot_generation,
            "claim_token": self.claim_token,
            "claim_expires_at": self.claim_expires_at,
            "coordinator_session_id": self.coordinator_session_id,
            "worker_name": self.worker_name,
            "dispatched": self.dispatched,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "updated_at": self.updated_at,
            "review_status": self.review_status,
            "review_note": self.review_note,
            "stop_pending": self.stop_pending,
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
        raw_gen = data.get("bot_generation")
        claim_exp = data.get("claim_expires_at")
        raw_review = data.get("review_status")
        review_status: TaskReviewStatus | None = (
            cast(TaskReviewStatus, raw_review)
            if isinstance(raw_review, str) and raw_review in VALID_REVIEW_STATUSES
            else None
        )
        raw_review_note = data.get("review_note")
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
            result_path=_optional_str(data.get("result_path")),
            permission=_optional_str(data.get("permission")),
            model=_optional_str(data.get("model")),
            effort=_optional_str(data.get("effort")),
            summary=raw_summary if isinstance(raw_summary, str) else "",
            output_excerpt=raw_excerpt if isinstance(raw_excerpt, str) else "",
            error=raw_error if isinstance(raw_error, str) else "",
            bot_generation=raw_gen.strip() if isinstance(raw_gen, str) else "",
            claim_token=_optional_str(data.get("claim_token")),
            claim_expires_at=float(claim_exp) if isinstance(claim_exp, (int, float)) else None,
            coordinator_session_id=_optional_str(data.get("coordinator_session_id")),
            worker_name=_optional_str(data.get("worker_name")),
            dispatched=bool(data.get("dispatched", False))
            if "dispatched" in data
            else bool(_optional_str(data.get("daemon_session_id"))),
            created_at=float(created) if isinstance(created, (int, float)) else 0.0,
            started_at=float(started) if isinstance(started, (int, float)) else None,
            finished_at=float(finished) if isinstance(finished, (int, float)) else None,
            updated_at=float(updated) if isinstance(updated, (int, float)) else 0.0,
            review_status=review_status,
            review_note=raw_review_note if isinstance(raw_review_note, str) else "",
            stop_pending=bool(data.get("stop_pending")),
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

    def __init__(
        self,
        tasks_dir: Path | None = None,
        *,
        clock: Callable[[], float] | None = None,
        results_dir: Path | None = None,
    ) -> None:
        self._dir = tasks_dir
        self._clock = clock or time.time
        self._results_dir = results_dir
        self._lock = threading.RLock()

    @property
    def tasks_dir(self) -> Path:
        return (self._dir if self._dir is not None else DEFAULT_BOT_TASKS_DIR).expanduser().resolve()

    @property
    def results_dir(self) -> Path:
        """Where worker result files live: explicit, beside a custom tasks dir, or the default."""
        if self._results_dir is not None:
            return self._results_dir.expanduser().resolve()
        if self._dir is not None:
            return (self.tasks_dir.parent / "bot-results").resolve()
        return DEFAULT_BOT_RESULTS_DIR.expanduser().resolve()

    def result_path(self, bot_id: str, task_id: str, claim_token: str) -> Path:
        """Return the per-launch result file path, refusing ids or tokens that could escape ``results_dir``."""
        norm = self._normalize_bot(bot_id)
        if not norm:
            raise ConfigurationError(f"Invalid bot id: {bot_id!r}")
        cleaned_task = task_id.strip() if isinstance(task_id, str) else ""
        if not _TASK_ID_PATTERN.fullmatch(cleaned_task):
            raise ConfigurationError(f"Invalid task id {task_id!r}")
        cleaned_token = claim_token.strip() if isinstance(claim_token, str) else ""
        if not _CLAIM_TOKEN_PATTERN.fullmatch(cleaned_token):
            raise ConfigurationError(f"Invalid claim token for task {cleaned_task!r}")
        base = self.results_dir
        target = (base / norm / f"{cleaned_task}-{cleaned_token}.json").resolve()
        try:
            target.relative_to(base)
        except ValueError as error:
            raise ConfigurationError(f"Bot result path escaped results_dir: {bot_id!r}") from error
        return target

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

    def _load_meta_bundle(self, bot_id: str) -> tuple[dict[str, BotTask], list[str], str]:
        path = self._ledger_path(bot_id)
        if not path.is_file():
            return {}, [], ""
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._backup_corrupt(path)
            return {}, [], ""
        except OSError:
            return {}, [], ""
        if not isinstance(raw, dict):
            self._backup_corrupt(path)
            return {}, [], ""
        items = raw.get("tasks")
        if not isinstance(items, list):
            self._backup_corrupt(path)
            return {}, [], ""
        tasks: dict[str, BotTask] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            task = BotTask.from_dict(item, fallback_bot_id=bot_id)
            if task is not None:
                tasks[task.task_id] = task
        raw_wakeups = raw.get("pending_wakeups")
        wakeups = [w for w in raw_wakeups if isinstance(w, str) and w] if isinstance(raw_wakeups, list) else []
        raw_gen = raw.get("bot_generation")
        ledger_gen = raw_gen.strip() if isinstance(raw_gen, str) else ""
        if not ledger_gen:
            for t in tasks.values():
                if t.bot_generation:
                    ledger_gen = t.bot_generation
                    break
        return tasks, wakeups, ledger_gen

    def _load_bundle(self, bot_id: str) -> tuple[dict[str, BotTask], list[str]]:
        tasks, wakeups, _ = self._load_meta_bundle(bot_id)
        return tasks, wakeups

    def _load(self, bot_id: str) -> dict[str, BotTask]:
        return self._load_meta_bundle(bot_id)[0]

    def _save(
        self,
        bot_id: str,
        tasks: dict[str, BotTask],
        *,
        pending_wakeups: list[str] | None = None,
        bot_generation: str | None = None,
    ) -> None:
        if pending_wakeups is None or bot_generation is None:
            _, existing_wakeups, existing_gen = self._load_meta_bundle(bot_id)
            if pending_wakeups is None:
                pending_wakeups = existing_wakeups
            if bot_generation is None:
                bot_generation = existing_gen
        if not bot_generation:
            for t in tasks.values():
                if t.bot_generation:
                    bot_generation = t.bot_generation
                    break
        ordered = sorted(tasks.values(), key=lambda t: (t.created_at, t.task_id))
        payload: dict[str, Any] = {
            "version": _SCHEMA_VERSION,
            "bot_id": bot_id,
            "bot_generation": bot_generation,
            "tasks": [task.to_dict() for task in ordered],
        }
        if pending_wakeups:
            payload["pending_wakeups"] = list(pending_wakeups[-20:])
        _atomic_write_json(self._ledger_path(bot_id), payload)

    def add_pending_wakeup(self, bot_id: str, text: str) -> None:
        """Persist an undelivered completion wakeup so restarts can replay it once the Bot session reconnects."""
        norm_bot = self._normalize_bot(bot_id)
        if not norm_bot or not text:
            return
        with self._lock, self._file_lock(norm_bot):
            tasks, wakeups = self._load_bundle(norm_bot)
            wakeups.append(text)
            if len(wakeups) > 20:
                del wakeups[:-20]
            self._save(norm_bot, tasks, pending_wakeups=wakeups)

    def peek_pending_wakeups(self, bot_id: str) -> list[str]:
        """Return persisted undelivered wakeups for ``bot_id`` without clearing them."""
        norm_bot = self._normalize_bot(bot_id)
        if not norm_bot:
            return []
        with self._lock:
            return list(self._load_bundle(norm_bot)[1])

    def pop_pending_wakeups(self, bot_id: str) -> list[str]:
        """Atomically take and clear persisted pending wakeups for ``bot_id``."""
        norm_bot = self._normalize_bot(bot_id)
        if not norm_bot:
            return []
        with self._lock, self._file_lock(norm_bot):
            tasks, wakeups = self._load_bundle(norm_bot)
            if not wakeups:
                return []
            self._save(norm_bot, tasks, pending_wakeups=[])
            return wakeups

    def ack_pending_wakeup(self, bot_id: str, text: str) -> bool:
        """Remove one delivered wakeup matching ``text`` from ``bot_id``'s persisted queue."""
        norm_bot = self._normalize_bot(bot_id)
        if not norm_bot or not text:
            return False
        with self._lock, self._file_lock(norm_bot):
            tasks, wakeups = self._load_bundle(norm_bot)
            try:
                idx = wakeups.index(text)
            except ValueError:
                return False
            del wakeups[idx]
            self._save(norm_bot, tasks, pending_wakeups=wakeups)
            return True

    def restore_pending_wakeups(self, bot_id: str, remaining: Sequence[str]) -> None:
        """Prepend undelivered wakeups back to the front of ``bot_id``'s persisted queue."""
        norm_bot = self._normalize_bot(bot_id)
        if not norm_bot or not remaining:
            return
        with self._lock, self._file_lock(norm_bot):
            tasks, current = self._load_bundle(norm_bot)
            merged = [*remaining, *current]
            if len(merged) > 20:
                merged = merged[-20:]
            self._save(norm_bot, tasks, pending_wakeups=merged)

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
        bot_generation: str = "",
        verify_bot: Callable[[], None] | None = None,
    ) -> BotTask:
        """Add a new ``pending`` task to ``bot_id``'s ledger after validating dependencies."""
        norm_bot = self._normalize_bot(bot_id)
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
            if verify_bot is not None:
                verify_bot()
            tasks, wakeups = self._load_bundle(norm_bot)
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
                bot_generation=bot_generation,
                created_at=now,
                updated_at=now,
            )
            tasks[resolved_id] = task
            self._save(norm_bot, tasks, pending_wakeups=wakeups, bot_generation=bot_generation or None)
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

    def claim_next_runnable(
        self,
        bot_id: str,
        *,
        max_concurrency: int,
        lease_seconds: float = 60.0,
        verify_bot: Callable[[], None] | None = None,
    ) -> list[BotTask]:
        """Atomically claim runnable ``pending`` tasks under the ledger lock with a launch lease token.

        Claimed tasks transition immediately to ``running`` with ``daemon_session_id=None``, a unique ``claim_token``,
        and ``claim_expires_at`` so parallel ``reconcile()`` passes do not treat actively launching tasks as dead,
        while :meth:`attach_running` validates ownership via CAS and :meth:`release_claim` rolls back on cancellation.
        """
        now = float(self._clock())
        norm_bot = self._normalize_bot(bot_id) or bot_id.strip()
        with self._lock, self._file_lock(bot_id):
            if verify_bot is not None:
                verify_bot()
            tasks, wakeups = self._load_bundle(bot_id)
            running_count = sum(1 for t in tasks.values() if t.status == "running")
            slots = max(0, max_concurrency - running_count)
            if slots == 0:
                return []
            ordered = sorted(tasks.values(), key=lambda t: (t.created_at, t.task_id))
            claimed: list[BotTask] = []
            for task in ordered:
                if task.status != "pending":
                    continue
                if all(
                    (dep := tasks.get(dep_id)) is not None and dep.status == "completed" for dep_id in task.depends_on
                ):
                    token = uuid.uuid4().hex
                    updated = replace(
                        task,
                        status="running",
                        claim_token=token,
                        claim_expires_at=now + max(5.0, lease_seconds),
                        worker_name=f"bot-{norm_bot}-{task.task_id}-{token[:8]}",
                        dispatched=False,
                        started_at=task.started_at or now,
                        updated_at=now,
                    )
                    tasks[task.task_id] = updated
                    claimed.append(updated)
                    if len(claimed) >= slots:
                        break
            if claimed:
                self._save(bot_id, tasks, pending_wakeups=wakeups)
            return claimed

    def refresh_claim(
        self,
        bot_id: str,
        task_id: str,
        *,
        claim_token: str,
        lease_seconds: float = 60.0,
    ) -> BotTask | None:
        """Extend the lease of an unattached launch claim; ``None`` when the claim is no longer this caller's.

        A batch of claims shares one expiry, so a launch that starts late would find its lease already run out.
        The launcher renews it as the launch begins; a claim another process has since replaced, or a worker has
        attached to, is refused rather than renewed.
        """
        now = float(self._clock())
        with self._lock, self._file_lock(bot_id):
            tasks, wakeups = self._load_bundle(bot_id)
            existing = tasks.get(task_id)
            if (
                existing is None
                or existing.status != "running"
                or existing.daemon_session_id is not None
                or existing.claim_token != claim_token
            ):
                return None
            updated = replace(existing, claim_expires_at=now + max(5.0, lease_seconds), updated_at=now)
            tasks[task_id] = updated
            self._save(bot_id, tasks, pending_wakeups=wakeups)
            return updated

    def attach_running(
        self,
        bot_id: str,
        task_id: str,
        *,
        claim_token: str,
        worktree_path: Path,
        branch: str,
        daemon_session_id: str,
        coordinator_session_id: str | None = None,
        result_path: str | None = None,
        dispatch_lease_seconds: float = 30.0,
        verify_bot: Callable[[], None] | None = None,
    ) -> BotTask | None:
        """Compare-and-swap attach of a spawned worker to a claimed task; returns ``None`` if claim/Bot is stale."""
        now = float(self._clock())
        with self._lock, self._file_lock(bot_id):
            if verify_bot is not None:
                try:
                    verify_bot()
                except Exception:  # noqa: BLE001 - Bot deleted/deleting or generation changed
                    return None
            tasks, wakeups = self._load_bundle(bot_id)
            existing = tasks.get(task_id)
            if (
                existing is None
                or existing.status != "running"
                or existing.daemon_session_id is not None
                or existing.claim_token != claim_token
                or (existing.claim_expires_at is not None and existing.claim_expires_at < now)
            ):
                return None
            updated = replace(
                existing,
                status="running",
                worktree_path=worktree_path.expanduser().resolve(),
                branch=branch,
                daemon_session_id=daemon_session_id,
                coordinator_session_id=coordinator_session_id,
                result_path=result_path if result_path is not None else existing.result_path,
                claim_token=claim_token,
                claim_expires_at=now + max(5.0, dispatch_lease_seconds),
                dispatched=False,
                started_at=existing.started_at or now,
                updated_at=now,
            )
            tasks[task_id] = updated
            self._save(bot_id, tasks, pending_wakeups=wakeups)
            return updated

    def confirm_dispatched(
        self,
        bot_id: str,
        task_id: str,
        *,
        daemon_session_id: str,
        coordinator_session_id: str | None = None,
        expected_bot_generation: str | None = None,
    ) -> BotTask | None:
        """CAS-confirm that the initial prompt was dispatched; never resurrects terminal or replaced tasks."""
        now = float(self._clock())
        with self._lock, self._file_lock(bot_id):
            tasks, wakeups = self._load_bundle(bot_id)
            existing = tasks.get(task_id)
            if (
                existing is None
                or existing.status != "running"
                or existing.daemon_session_id != daemon_session_id
                or (
                    expected_bot_generation
                    and existing.bot_generation
                    and existing.bot_generation != expected_bot_generation
                )
            ):
                return None
            updated = replace(
                existing,
                coordinator_session_id=(
                    coordinator_session_id if coordinator_session_id is not None else existing.coordinator_session_id
                ),
                claim_token=None,
                claim_expires_at=None,
                dispatched=True,
                updated_at=now,
            )
            tasks[task_id] = updated
            self._save(bot_id, tasks, pending_wakeups=wakeups)
            return updated

    def release_claim(
        self,
        bot_id: str,
        task_id: str,
        *,
        claim_token: str,
        error: str | None = None,
    ) -> BotTask | None:
        """Roll back an unattached launch claim to ``pending`` (cancellation) or ``failed`` (launch error)."""
        now = float(self._clock())
        with self._lock, self._file_lock(bot_id):
            tasks, wakeups = self._load_bundle(bot_id)
            existing = tasks.get(task_id)
            if (
                existing is None
                or existing.status != "running"
                or existing.daemon_session_id is not None
                or existing.claim_token != claim_token
            ):
                return None
            if error is None:
                updated = replace(
                    existing,
                    status="pending",
                    claim_token=None,
                    claim_expires_at=None,
                    worker_name=None,
                    dispatched=False,
                    started_at=None,
                    updated_at=now,
                )
            else:
                updated = replace(
                    existing,
                    status="failed",
                    error=_trim_text(error, _MAX_SUMMARY_CHARS),
                    claim_token=None,
                    claim_expires_at=None,
                    dispatched=False,
                    finished_at=now,
                    updated_at=now,
                )
            tasks[task_id] = updated
            self._save(bot_id, tasks, pending_wakeups=wakeups)
            return updated

    def mark_running(
        self,
        bot_id: str,
        task_id: str,
        *,
        worktree_path: Path,
        branch: str,
        daemon_session_id: str,
        coordinator_session_id: str | None = None,
    ) -> BotTask:
        """Transition a non-terminal task into ``running`` with its worktree and daemon session ID."""
        now = float(self._clock())
        with self._lock, self._file_lock(bot_id):
            tasks, wakeups = self._load_bundle(bot_id)
            existing = tasks.get(task_id)
            if existing is None:
                raise BotTaskNotFoundError(f"Unknown task {task_id!r} for bot {bot_id!r}")
            if existing.is_terminal:
                raise ConfigurationError(f"Cannot transition terminal task {task_id!r} ({existing.status}) to running")
            updated = replace(
                existing,
                status="running",
                worktree_path=worktree_path.expanduser().resolve(),
                branch=branch,
                daemon_session_id=daemon_session_id,
                coordinator_session_id=coordinator_session_id,
                claim_token=None,
                claim_expires_at=None,
                dispatched=True,
                started_at=existing.started_at or now,
                updated_at=now,
            )
            tasks[task_id] = updated
            self._save(bot_id, tasks, pending_wakeups=wakeups)
            return updated

    def mark_completed(
        self,
        bot_id: str,
        task_id: str,
        *,
        summary: str,
        output_excerpt: str = "",
        expected_daemon_session_id: str | None = None,
        expected_bot_generation: str | None = None,
        require_running: bool = False,
    ) -> BotTask | None:
        """Mark a task ``completed`` with optional CAS guards; returns ``None`` when CAS fails."""
        now = float(self._clock())
        with self._lock, self._file_lock(bot_id):
            tasks = self._load(bot_id)
            existing = tasks.get(task_id)
            if existing is None:
                if require_running or expected_daemon_session_id is not None or expected_bot_generation is not None:
                    return None
                raise BotTaskNotFoundError(f"Unknown task {task_id!r} for bot {bot_id!r}")
            if require_running and existing.status != "running":
                return None
            if expected_daemon_session_id is not None and existing.daemon_session_id != expected_daemon_session_id:
                return None
            if (
                expected_bot_generation
                and existing.bot_generation
                and existing.bot_generation != expected_bot_generation
            ):
                return None
            updated = replace(
                existing,
                status="completed",
                summary=_trim_text(summary, _MAX_SUMMARY_CHARS),
                output_excerpt=_trim_text(output_excerpt or summary, _MAX_EXCERPT_CHARS),
                error="",
                claim_token=None,
                claim_expires_at=None,
                finished_at=now,
                updated_at=now,
            )
            tasks[task_id] = updated
            self._save(bot_id, tasks)
            return updated

    def review_task(
        self,
        bot_id: str,
        task_id: str,
        *,
        review_status: str,
        review_note: str = "",
        expected_bot_generation: str | None = None,
        verify_bot: Callable[[], None] | None = None,
    ) -> BotTask | None:
        """Atomically record a review verdict for a completed task, with Bot generation and liveness guards.

        Only a task that belongs to ``bot_id`` and is ``completed`` can be reviewed. ``None`` is returned when
        ``expected_bot_generation`` no longer matches the task's Bot generation (a recreated Bot never inherits the
        old task's review). ``verify_bot`` runs under the ledger lock so a caller can refuse a deleted, deleting, or
        replaced Bot before the write lands.
        """
        norm_bot = self._normalize_bot(bot_id)
        if not norm_bot:
            raise ConfigurationError(f"Invalid bot id: {bot_id!r}")
        cleaned_status = review_status.strip().lower() if isinstance(review_status, str) else ""
        if cleaned_status not in VALID_REVIEW_STATUSES:
            raise ConfigurationError(
                f"Invalid review status {review_status!r}: expected one of {sorted(VALID_REVIEW_STATUSES)}"
            )
        cleaned_task_id = task_id.strip() if isinstance(task_id, str) else ""
        cleaned_note = _trim_text(review_note, _MAX_REVIEW_NOTE_CHARS) if isinstance(review_note, str) else ""
        now = float(self._clock())
        with self._lock, self._file_lock(norm_bot):
            if verify_bot is not None:
                verify_bot()
            tasks, wakeups = self._load_bundle(norm_bot)
            existing = tasks.get(cleaned_task_id)
            if existing is None or existing.bot_id != norm_bot:
                raise BotTaskNotFoundError(f"Unknown task {task_id!r} for bot {bot_id!r}")
            if existing.status != "completed":
                raise ConfigurationError(
                    f"Cannot review task {cleaned_task_id!r} with status {existing.status!r}: "
                    "only completed tasks can be reviewed"
                )
            if (
                expected_bot_generation
                and existing.bot_generation
                and existing.bot_generation != expected_bot_generation
            ):
                return None
            updated = replace(
                existing,
                review_status=cast(TaskReviewStatus, cleaned_status),
                review_note=cleaned_note,
                updated_at=now,
            )
            tasks[cleaned_task_id] = updated
            self._save(norm_bot, tasks, pending_wakeups=wakeups)
            return updated

    def flag_worker_stop_pending(
        self, bot_id: str, task_id: str, *, daemon_session_id: str | None = None
    ) -> BotTask | None:
        """Record that a terminal task's worker could not be stopped, so reconcile retries until it is gone.

        Only a task that has ended is marked, and only while it is still bound to ``daemon_session_id`` when one
        is given: the mark names one worker, so a later session that merely reuses the id is never taken for it.
        """
        norm_bot = self._normalize_bot(bot_id)
        if not norm_bot:
            raise ConfigurationError(f"Invalid bot id: {bot_id!r}")
        cleaned_task_id = task_id.strip() if isinstance(task_id, str) else ""
        now = float(self._clock())
        with self._lock, self._file_lock(norm_bot):
            tasks, wakeups = self._load_bundle(norm_bot)
            existing = tasks.get(cleaned_task_id)
            if existing is None or existing.bot_id != norm_bot or not existing.is_terminal:
                return None
            if daemon_session_id is not None and existing.daemon_session_id != daemon_session_id:
                return None
            updated = replace(existing, stop_pending=True, updated_at=now)
            tasks[cleaned_task_id] = updated
            self._save(norm_bot, tasks, pending_wakeups=wakeups)
            return updated

    def clear_worker_stop_pending(self, bot_id: str, task_id: str) -> BotTask | None:
        """Clear the mark once the worker it named is gone."""
        norm_bot = self._normalize_bot(bot_id)
        if not norm_bot:
            raise ConfigurationError(f"Invalid bot id: {bot_id!r}")
        cleaned_task_id = task_id.strip() if isinstance(task_id, str) else ""
        now = float(self._clock())
        with self._lock, self._file_lock(norm_bot):
            tasks, wakeups = self._load_bundle(norm_bot)
            existing = tasks.get(cleaned_task_id)
            if existing is None or existing.bot_id != norm_bot or not existing.stop_pending:
                return None
            updated = replace(existing, stop_pending=False, updated_at=now)
            tasks[cleaned_task_id] = updated
            self._save(norm_bot, tasks, pending_wakeups=wakeups)
            return updated

    def mark_failed(
        self,
        bot_id: str,
        task_id: str,
        *,
        error: str,
        output_excerpt: str = "",
        expected_daemon_session_id: str | None = None,
        expected_claim_token: str | None = None,
        expected_bot_generation: str | None = None,
        require_running: bool = False,
    ) -> BotTask | None:
        """Mark a task ``failed`` with optional CAS guards; returns ``None`` when CAS fails."""
        now = float(self._clock())
        with self._lock, self._file_lock(bot_id):
            tasks = self._load(bot_id)
            existing = tasks.get(task_id)
            if existing is None:
                if (
                    require_running
                    or expected_daemon_session_id is not None
                    or expected_claim_token is not None
                    or expected_bot_generation is not None
                ):
                    return None
                raise BotTaskNotFoundError(f"Unknown task {task_id!r} for bot {bot_id!r}")
            if require_running and existing.status != "running":
                return None
            if expected_daemon_session_id is not None and existing.daemon_session_id != expected_daemon_session_id:
                return None
            if expected_claim_token is not None and existing.claim_token != expected_claim_token:
                return None
            if (
                expected_bot_generation
                and existing.bot_generation
                and existing.bot_generation != expected_bot_generation
            ):
                return None
            updated = replace(
                existing,
                status="failed",
                error=_trim_text(error or "Task failed", _MAX_SUMMARY_CHARS),
                output_excerpt=_trim_text(output_excerpt, _MAX_EXCERPT_CHARS)
                if output_excerpt
                else existing.output_excerpt,
                claim_token=None,
                claim_expires_at=None,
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
        expected_daemon_session_id: str | None = None,
        expected_bot_generation: str | None = None,
        require_unattached: bool = False,
    ) -> BotTask | None:
        """Mark a non-terminal task ``cancelled`` with optional CAS guards.

        Returns the existing task unchanged if it is already terminal, or ``None`` when a CAS guard did not match
        a still-active task so callers never mistake a stale running task for an already-finished one.
        ``require_unattached`` is for a caller that saw no worker: it refuses the task once a worker has attached
        since, so a cancellation never lands on a daemon nobody stopped.
        """
        now = float(self._clock())
        with self._lock, self._file_lock(bot_id):
            tasks = self._load(bot_id)
            existing = tasks.get(task_id)
            if existing is None:
                raise BotTaskNotFoundError(f"Unknown task {task_id!r} for bot {bot_id!r}")
            if existing.is_terminal:
                return existing
            if expected_daemon_session_id is not None and existing.daemon_session_id != expected_daemon_session_id:
                return None
            if require_unattached and existing.daemon_session_id is not None:
                return None
            if (
                expected_bot_generation
                and existing.bot_generation
                and existing.bot_generation != expected_bot_generation
            ):
                return None
            updated = replace(
                existing,
                status="cancelled",
                error=_trim_text(reason, _MAX_SUMMARY_CHARS),
                claim_token=None,
                claim_expires_at=None,
                finished_at=now,
                updated_at=now,
            )
            tasks[task_id] = updated
            self._save(bot_id, tasks)
            return updated

    def delete_bot_tasks(self, bot_id: str, *, expected_generation: str | None = None) -> bool:
        """Delete the task ledger file for ``bot_id`` if present and matching ``expected_generation``."""
        with self._lock, self._file_lock(bot_id):
            path = self._ledger_path(bot_id)
            if not path.exists():
                return False
            if expected_generation is not None:
                tasks, _, ledger_gen = self._load_meta_bundle(bot_id)
                if ledger_gen and ledger_gen != expected_generation:
                    return False
                if any(t.bot_generation and t.bot_generation != expected_generation for t in tasks.values()):
                    return False
            try:
                path.unlink()
                return True
            except FileNotFoundError:
                return False
