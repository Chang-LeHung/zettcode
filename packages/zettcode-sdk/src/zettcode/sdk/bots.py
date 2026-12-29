"""Durable registry of first-class Bots stored in ``~/.zettcode/bots.json``.

A Bot is a named, persistent orchestrator targeting a workspace directory with a configured role (e.g.
``"orchestrator"``), worker daemon shell permission level (default ``"full"``), concurrency limit (default ``5``),
and a primary ``mode="bot"`` conversation session.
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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zettcode.filelock import SingletonLock
from zettcode.paths import DEFAULT_BOTS_FILE
from zettcode.session_mode import MODE_BOT, MODE_GENERAL, normalize_bot_id
from zettcode.wire import HARNESS_ZETTCODE

from .errors import BotNotFoundError, ConfigurationError
from .harnesses import daemon_default_permission, daemon_permissions, harness_ids

__all__ = [
    "DEFAULT_BOT_HARNESS",
    "DEFAULT_BOT_MAX_CONCURRENCY",
    "DEFAULT_BOT_ROLE",
    "DEFAULT_BOT_WORKER_PERMISSION",
    "VALID_BOT_WORKER_PERMISSIONS",
    "BotRecord",
    "BotRegistry",
    "create_bot",
    "delete_bot",
    "detach_bot_session_metadata",
    "get_bot",
    "list_bots",
    "update_bot",
    "verify_bot_session_ownership",
]

DEFAULT_BOT_HARNESS = HARNESS_ZETTCODE
DEFAULT_BOT_ROLE = "orchestrator"
DEFAULT_BOT_WORKER_PERMISSION = "full"
DEFAULT_BOT_MAX_CONCURRENCY = 5
VALID_BOT_WORKER_PERMISSIONS = frozenset({"deny", "ask", "safe", "full"})

_ROLE_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_SLUG_STRIP = re.compile(r"[^a-z0-9]+")
_SCHEMA_VERSION = 1


class _UnsetType:
    pass


_UNSET = _UnsetType()


def _normalize_workspace(path: Path | str) -> Path:
    return Path(path).expanduser().resolve()


def _normalize_role(role: str | None) -> str:
    cleaned = (role or DEFAULT_BOT_ROLE).strip().lower()
    if not cleaned:
        return DEFAULT_BOT_ROLE
    if not _ROLE_PATTERN.fullmatch(cleaned):
        raise ConfigurationError(
            f"Invalid Bot role {role!r}: expected lowercase letters, digits, '-' or '_' starting with a letter"
        )
    return cleaned


def _normalize_permission(permission: str | None) -> str:
    cleaned = (permission or DEFAULT_BOT_WORKER_PERMISSION).strip().lower()
    if cleaned == "auto":
        cleaned = "full"
    if cleaned not in VALID_BOT_WORKER_PERMISSIONS:
        raise ConfigurationError(
            f"Invalid worker permission {permission!r}: expected one of {sorted(VALID_BOT_WORKER_PERMISSIONS)}"
        )
    return cleaned


def _normalize_harness(harness: str | None) -> str:
    cleaned = (harness or DEFAULT_BOT_HARNESS).strip().lower()
    if not cleaned:
        return DEFAULT_BOT_HARNESS
    allowed = harness_ids()
    if cleaned not in allowed:
        raise ConfigurationError(f"Unknown harness {harness!r}: expected one of {', '.join(allowed)}")
    return cleaned


def _normalize_permission_for_harness(permission: str | None, harness: str) -> str:
    if harness == HARNESS_ZETTCODE:
        return _normalize_permission(permission)
    from .harnesses import translate_external_permission

    modes = daemon_permissions(harness)
    if not modes:
        raise ConfigurationError(f"Harness {harness!r} cannot run background worker daemons on this platform")
    cleaned = permission.strip().lower() if isinstance(permission, str) else ""
    if not cleaned:
        default = daemon_default_permission(harness)
        if default is None:
            raise ConfigurationError(f"Harness {harness!r} has no default daemon permission on this platform")
        return default
    if cleaned in modes:
        return cleaned
    vendor_mode, auto_approve = translate_external_permission(cleaned, harness=harness)
    if auto_approve and vendor_mode in modes:
        return "full"
    if vendor_mode is not None and vendor_mode in modes:
        return vendor_mode
    raise ConfigurationError(
        f"Invalid worker permission {permission!r} for harness {harness!r}: expected one of {list(modes)}"
    )


def _normalize_concurrency(value: int | None) -> int:
    if value is None:
        return DEFAULT_BOT_MAX_CONCURRENCY
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > 32:
        raise ConfigurationError("Bot max_concurrency must be an integer between 1 and 32")
    return value


def _slugify_bot_id(name: str, existing: set[str]) -> str:
    base = _SLUG_STRIP.sub("-", name.strip().lower()).strip("-")[:48] or "bot"
    if not base[0].isalnum():
        base = f"bot-{base}"
    if base not in existing:
        return base
    suffix = 2
    while f"{base}-{suffix}" in existing:
        suffix += 1
    return f"{base}-{suffix}"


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


def _backup_corrupt(path: Path) -> None:
    """Preserve a corrupted JSON file beside itself before a fresh write can replace it."""
    stamp = int(time.time())
    backup = path.with_name(f"{path.name}.corrupt.{stamp}")
    if not backup.exists():
        with contextlib.suppress(OSError):
            os.replace(path, backup)


def _require_workspace_dir(path: Path | str) -> Path:
    ws = _normalize_workspace(path)
    if not ws.is_dir():
        raise ConfigurationError(f"Workspace directory does not exist: {ws}")
    return ws


def verify_bot_session_ownership(
    workspace: Path | str,
    session_id: str,
    bot_id: str,
    *,
    root: Path | None = None,
) -> bool:
    """Return whether ``session_id`` in ``workspace`` is a persisted native Bot session owned by ``bot_id``."""
    from zettcode.engine.storage.store import SessionPersistenceMixin

    norm_bot = normalize_bot_id(bot_id)
    cleaned_sid = session_id.strip() if isinstance(session_id, str) else ""
    if not norm_bot or not cleaned_sid:
        return False
    ws = _normalize_workspace(workspace)
    store = (
        SessionPersistenceMixin(workspace=ws, root=root) if root is not None else SessionPersistenceMixin(workspace=ws)
    )
    try:
        folder = store.session_dir(cleaned_sid)
    except ValueError:
        return False
    if folder.is_symlink() or not folder.is_dir():
        return False
    try:
        mode = store.session_mode(cleaned_sid)
        owner = store.session_bot_id(cleaned_sid)
    except (OSError, ValueError):
        return False
    return mode == MODE_BOT and owner == norm_bot


def detach_bot_session_metadata(
    workspace: Path | str,
    session_id: str,
    bot_id: str,
    *,
    root: Path | None = None,
    strict: bool = False,
) -> bool:
    """Reset a persisted Bot session's mode back to ``general`` under its session locks when owned by ``bot_id``.

    Used when a Bot moves to a different workspace so the old workspace's session history is preserved as an ordinary
    session rather than remaining an orphaned ``mode="bot"`` conversation. When ``strict=True``, lock contention or
    write failures raise :class:`ConfigurationError` instead of returning ``False`` silently.
    """
    from zettcode.engine.storage.locks import LOCK_FILE, session_lifecycle_lock
    from zettcode.engine.storage.store import SessionPersistenceMixin

    norm_bot = normalize_bot_id(bot_id)
    cleaned_sid = session_id.strip() if isinstance(session_id, str) else ""
    if not norm_bot or not cleaned_sid:
        return False
    ws = _normalize_workspace(workspace)
    store = (
        SessionPersistenceMixin(workspace=ws, root=root) if root is not None else SessionPersistenceMixin(workspace=ws)
    )
    try:
        folder = store.session_dir(cleaned_sid)
    except ValueError:
        return False
    if folder.is_symlink() or not folder.is_dir():
        return False
    lifecycle = session_lifecycle_lock(folder)
    if not lifecycle.acquire(wait=1.0):
        if strict:
            raise ConfigurationError(
                f"Cannot detach Bot session {cleaned_sid} in {ws}: timed out waiting for session lifecycle lock"
            )
        return False
    try:
        if folder.is_symlink() or not folder.is_dir():
            return False
        lock = SingletonLock(folder / LOCK_FILE)
        if not lock.acquire():
            if strict:
                raise ConfigurationError(
                    f"Cannot detach Bot session {cleaned_sid} in {ws}: session is currently open or locked; "
                    "detach or close it first"
                )
            return False
        try:
            mode = store.session_mode(cleaned_sid)
            owner = store.session_bot_id(cleaned_sid)
            if mode != MODE_BOT or owner != norm_bot:
                return False
            store.set_mode(cleaned_sid, MODE_GENERAL, bot_id=None)
            return True
        except (OSError, ValueError) as error:
            if strict:
                raise ConfigurationError(f"Cannot detach Bot session {cleaned_sid} in {ws}: {error}") from error
            return False
        finally:
            lock.release()
    finally:
        lifecycle.release()


@dataclass(frozen=True, slots=True)
class BotRecord:
    """Durable definition of one registered Bot."""

    bot_id: str
    name: str
    workspace: Path
    role: str = DEFAULT_BOT_ROLE
    session_id: str | None = None
    worker_permission: str = DEFAULT_BOT_WORKER_PERMISSION
    max_concurrency: int = DEFAULT_BOT_MAX_CONCURRENCY
    model: str | None = None
    effort: str | None = None
    custom_prompt: str = ""
    base_branch: str | None = None
    pinned: bool = False
    deleting: bool = False
    generation: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    harness: str = DEFAULT_BOT_HARNESS

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "bot_id": self.bot_id,
            "name": self.name,
            "workspace": str(self.workspace),
            "role": self.role,
            "session_id": self.session_id,
            "worker_permission": self.worker_permission,
            "max_concurrency": self.max_concurrency,
            "model": self.model,
            "effort": self.effort,
            "custom_prompt": self.custom_prompt,
            "base_branch": self.base_branch,
            "pinned": self.pinned,
            "deleting": self.deleting,
            "generation": self.generation,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.harness != DEFAULT_BOT_HARNESS:
            payload["harness"] = self.harness
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BotRecord | None:
        raw_id = data.get("bot_id")
        raw_name = data.get("name")
        raw_workspace = data.get("workspace")
        if not isinstance(raw_id, str) or not isinstance(raw_name, str) or not isinstance(raw_workspace, str):
            return None
        try:
            bot_id = normalize_bot_id(raw_id)
        except ValueError:
            return None
        name = raw_name.strip()
        if not bot_id or not name or not raw_workspace.strip():
            return None
        raw_harness = _optional_str(data.get("harness"))
        harness = raw_harness.lower() if raw_harness is not None else DEFAULT_BOT_HARNESS
        try:
            role = _normalize_role(data.get("role") if isinstance(data.get("role"), str) else None)
        except ConfigurationError:
            role = DEFAULT_BOT_ROLE
        raw_perm = data.get("worker_permission") if isinstance(data.get("worker_permission"), str) else None
        if harness == DEFAULT_BOT_HARNESS:
            try:
                permission = _normalize_permission(raw_perm)
            except ConfigurationError:
                permission = DEFAULT_BOT_WORKER_PERMISSION
        else:
            try:
                permission = _normalize_permission_for_harness(raw_perm, harness)
            except ConfigurationError:
                default_ext = daemon_default_permission(harness)
                if default_ext is not None:
                    permission = default_ext
                else:
                    # Preserve a stored permission if the external harness plugin is currently uninstalled.
                    permission = raw_perm.strip().lower() if raw_perm and raw_perm.strip() else "auto"
        try:
            concurrency = _normalize_concurrency(
                data.get("max_concurrency") if isinstance(data.get("max_concurrency"), int) else None
            )
        except ConfigurationError:
            concurrency = DEFAULT_BOT_MAX_CONCURRENCY
        created = data.get("created_at")
        updated = data.get("updated_at")
        raw_prompt = data.get("custom_prompt")
        raw_gen = data.get("generation")
        return cls(
            bot_id=bot_id,
            name=name,
            workspace=_normalize_workspace(raw_workspace),
            role=role,
            session_id=_optional_str(data.get("session_id")),
            worker_permission=permission,
            max_concurrency=concurrency,
            model=_optional_str(data.get("model")),
            effort=_optional_str(data.get("effort")),
            custom_prompt=raw_prompt if isinstance(raw_prompt, str) else "",
            base_branch=_optional_str(data.get("base_branch")),
            pinned=bool(data.get("pinned", False)),
            deleting=bool(data.get("deleting", False)),
            generation=raw_gen.strip() if isinstance(raw_gen, str) else "",
            created_at=float(created) if isinstance(created, (int, float)) else 0.0,
            updated_at=float(updated) if isinstance(updated, (int, float)) else 0.0,
            harness=harness,
        )


class BotRegistry:
    """Thread-safe JSON-backed registry of Bots (default ``~/.zettcode/bots.json``)."""

    def __init__(self, path: Path | None = None, *, clock: Callable[[], float] | None = None) -> None:
        self._path = path
        self._clock = clock or time.time
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return self._path if self._path is not None else DEFAULT_BOTS_FILE

    @contextlib.contextmanager
    def _file_lock(self) -> Iterator[None]:
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        flock = SingletonLock(lock_path)
        acquired = flock.acquire(wait=5.0)
        if not acquired:
            raise OSError(f"Timed out waiting for lock on {self.path}")
        try:
            yield
        finally:
            flock.release()

    def _load_map(self) -> dict[str, BotRecord]:
        target = self.path
        if not target.is_file():
            return {}
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            _backup_corrupt(target)
            return {}
        except OSError:
            return {}
        if not isinstance(raw, dict):
            _backup_corrupt(target)
            return {}
        entries = raw.get("bots")
        if not isinstance(entries, list):
            _backup_corrupt(target)
            return {}
        result: dict[str, BotRecord] = {}
        for item in entries:
            if not isinstance(item, dict):
                continue
            record = BotRecord.from_dict(item)
            if record is not None:
                result[record.bot_id] = record
        return result

    def _save_map(self, records: dict[str, BotRecord]) -> None:
        ordered = sorted(records.values(), key=lambda r: (0 if r.pinned else 1, r.name.casefold(), r.bot_id))
        payload = {"version": _SCHEMA_VERSION, "bots": [record.to_dict() for record in ordered]}
        _atomic_write_json(self.path, payload)

    def list(self, *, include_deleting: bool = False) -> list[BotRecord]:
        """Return all registered Bots sorted pinned-first, then by name."""
        with self._lock:
            records = self._load_map()
            values = [r for r in records.values() if include_deleting or not r.deleting]
            return sorted(values, key=lambda r: (0 if r.pinned else 1, r.name.casefold(), r.bot_id))

    def find(self, bot_id: str, *, include_deleting: bool = False) -> BotRecord | None:
        """Return the Bot with ``bot_id``, or ``None`` if not registered (or deleting unless requested)."""
        try:
            cleaned = normalize_bot_id(bot_id)
        except ValueError:
            return None
        if not cleaned:
            return None
        with self._lock:
            record = self._load_map().get(cleaned)
            if record is None or (record.deleting and not include_deleting):
                return None
            return record

    def get(self, bot_id: str, *, include_deleting: bool = False) -> BotRecord:
        """Return the Bot with ``bot_id``, raising :class:`BotNotFoundError` if missing."""
        record = self.find(bot_id, include_deleting=include_deleting)
        if record is None:
            raise BotNotFoundError(f"Unknown bot: {bot_id!r}")
        return record

    @staticmethod
    def _ensure_session_unique(
        records: dict[str, BotRecord],
        *,
        bot_id: str,
        workspace: Path,
        session_id: str | None,
    ) -> None:
        if not session_id:
            return
        for other in records.values():
            if other.bot_id != bot_id and other.workspace == workspace and other.session_id == session_id:
                raise ConfigurationError(f"Session {session_id!r} is already bound to Bot {other.bot_id!r}")

    def create(
        self,
        name: str,
        workspace: Path | str,
        *,
        bot_id: str | None = None,
        role: str = DEFAULT_BOT_ROLE,
        session_id: str | None = None,
        worker_permission: str | None = None,
        max_concurrency: int = DEFAULT_BOT_MAX_CONCURRENCY,
        model: str | None = None,
        effort: str | None = None,
        custom_prompt: str = "",
        base_branch: str | None = None,
        pinned: bool = False,
        harness: str = DEFAULT_BOT_HARNESS,
    ) -> BotRecord:
        """Create and persist a new Bot record."""
        cleaned_name = name.strip() if isinstance(name, str) else ""
        if not cleaned_name:
            raise ConfigurationError("Bot name must not be empty")
        ws = _require_workspace_dir(workspace)
        norm_role = _normalize_role(role)
        norm_harness = _normalize_harness(harness)
        norm_perm = _normalize_permission_for_harness(worker_permission, norm_harness)
        norm_conc = _normalize_concurrency(max_concurrency)
        norm_session = _optional_str(session_id)
        now = float(self._clock())

        with self._lock, self._file_lock():
            records = self._load_map()
            if bot_id is not None:
                try:
                    resolved_id = normalize_bot_id(bot_id)
                except ValueError as error:
                    raise ConfigurationError(str(error)) from error
                if not resolved_id:
                    raise ConfigurationError("Bot id must not be empty")
                if resolved_id in records:
                    raise ConfigurationError(f"Bot {resolved_id!r} already exists")
            else:
                resolved_id = _slugify_bot_id(cleaned_name, set(records))

            self._ensure_session_unique(records, bot_id=resolved_id, workspace=ws, session_id=norm_session)
            record = BotRecord(
                bot_id=resolved_id,
                name=cleaned_name,
                workspace=ws,
                role=norm_role,
                session_id=norm_session,
                worker_permission=norm_perm,
                max_concurrency=norm_conc,
                model=_optional_str(model),
                effort=_optional_str(effort),
                custom_prompt=custom_prompt.strip() if isinstance(custom_prompt, str) else "",
                base_branch=_optional_str(base_branch),
                pinned=bool(pinned),
                deleting=False,
                generation=uuid.uuid4().hex[:12],
                created_at=now,
                updated_at=now,
                harness=norm_harness,
            )
            records[resolved_id] = record
            self._save_map(records)
            return record

    def update(
        self,
        bot_id: str,
        *,
        name: str | _UnsetType = _UNSET,
        workspace: Path | str | _UnsetType = _UNSET,
        role: str | _UnsetType = _UNSET,
        session_id: str | None | _UnsetType = _UNSET,
        worker_permission: str | _UnsetType = _UNSET,
        max_concurrency: int | _UnsetType = _UNSET,
        model: str | None | _UnsetType = _UNSET,
        effort: str | None | _UnsetType = _UNSET,
        custom_prompt: str | _UnsetType = _UNSET,
        base_branch: str | None | _UnsetType = _UNSET,
        pinned: bool | _UnsetType = _UNSET,
        harness: str | _UnsetType = _UNSET,
        before_commit: Callable[[BotRecord, BotRecord], None] | None = None,
    ) -> BotRecord:
        """Update one or more fields of an existing Bot and persist atomically."""
        with self._lock, self._file_lock():
            records = self._load_map()
            try:
                cleaned_id = normalize_bot_id(bot_id)
            except ValueError as error:
                raise BotNotFoundError(f"Unknown bot: {bot_id!r}") from error
            existing = records.get(cleaned_id or "")
            if existing is None or existing.deleting:
                raise BotNotFoundError(f"Unknown bot: {bot_id!r}")

            next_name = existing.name
            if not isinstance(name, _UnsetType):
                if not isinstance(name, str) or not name.strip():
                    raise ConfigurationError("Bot name must be a non-empty string")
                next_name = name.strip()

            if isinstance(workspace, _UnsetType):
                next_ws = existing.workspace
            else:
                if not isinstance(workspace, (str, Path)):
                    raise ConfigurationError("Bot workspace must be a directory path")
                next_ws = _require_workspace_dir(workspace)

            if isinstance(role, _UnsetType):
                next_role = existing.role
            else:
                if not isinstance(role, str) or not role.strip():
                    raise ConfigurationError("Bot role must be a non-empty string")
                next_role = _normalize_role(role)

            if isinstance(session_id, _UnsetType):
                # Moving a Bot to a different workspace detaches any session bound to the old workspace.
                next_session = None if next_ws != existing.workspace else existing.session_id
            else:
                next_session = _optional_str(session_id)

            self._ensure_session_unique(records, bot_id=existing.bot_id, workspace=next_ws, session_id=next_session)

            if isinstance(harness, _UnsetType):
                next_harness = existing.harness
            else:
                if not isinstance(harness, str) or not harness.strip():
                    raise ConfigurationError("Bot harness must be a non-empty string")
                next_harness = _normalize_harness(harness)

            if isinstance(worker_permission, _UnsetType):
                if next_harness != existing.harness:
                    try:
                        next_perm = _normalize_permission_for_harness(existing.worker_permission, next_harness)
                    except ConfigurationError:
                        next_perm = _normalize_permission_for_harness(None, next_harness)
                else:
                    next_perm = existing.worker_permission
            else:
                if not isinstance(worker_permission, str) or not worker_permission.strip():
                    raise ConfigurationError("Bot worker_permission must be a non-empty string")
                next_perm = _normalize_permission_for_harness(worker_permission, next_harness)

            if isinstance(max_concurrency, _UnsetType):
                next_conc = existing.max_concurrency
            else:
                if max_concurrency is None:
                    raise ConfigurationError("Bot max_concurrency must be an integer between 1 and 32")
                next_conc = _normalize_concurrency(max_concurrency)

            next_model = existing.model if isinstance(model, _UnsetType) else _optional_str(model)
            next_effort = existing.effort if isinstance(effort, _UnsetType) else _optional_str(effort)

            if isinstance(custom_prompt, _UnsetType):
                next_prompt = existing.custom_prompt
            else:
                if not isinstance(custom_prompt, str):
                    raise ConfigurationError("Bot custom_prompt must be a string")
                next_prompt = custom_prompt.strip()

            next_base = existing.base_branch if isinstance(base_branch, _UnsetType) else _optional_str(base_branch)

            if isinstance(pinned, _UnsetType):
                next_pinned = existing.pinned
            else:
                if not isinstance(pinned, bool):
                    raise ConfigurationError("Bot pinned must be a boolean")
                next_pinned = pinned

            updated = BotRecord(
                bot_id=existing.bot_id,
                name=next_name,
                workspace=next_ws,
                role=next_role,
                session_id=next_session,
                worker_permission=next_perm,
                max_concurrency=next_conc,
                model=next_model,
                effort=next_effort,
                custom_prompt=next_prompt,
                base_branch=next_base,
                pinned=next_pinned,
                deleting=existing.deleting,
                generation=existing.generation,
                created_at=existing.created_at,
                updated_at=float(self._clock()),
                harness=next_harness,
            )
            if before_commit is not None:
                before_commit(existing, updated)
            records[existing.bot_id] = updated
            self._save_map(records)
            return updated

    def mark_deleting(self, bot_id: str) -> BotRecord:
        """Persist ``deleting=True`` atomically so no process can dispatch or launch work while deleting."""
        with self._lock, self._file_lock():
            records = self._load_map()
            try:
                cleaned_id = normalize_bot_id(bot_id)
            except ValueError as error:
                raise BotNotFoundError(f"Unknown bot: {bot_id!r}") from error
            existing = records.get(cleaned_id or "")
            if existing is None:
                raise BotNotFoundError(f"Unknown bot: {bot_id!r}")
            if existing.deleting:
                return existing
            updated = BotRecord(
                bot_id=existing.bot_id,
                name=existing.name,
                workspace=existing.workspace,
                role=existing.role,
                session_id=existing.session_id,
                worker_permission=existing.worker_permission,
                max_concurrency=existing.max_concurrency,
                model=existing.model,
                effort=existing.effort,
                custom_prompt=existing.custom_prompt,
                base_branch=existing.base_branch,
                pinned=existing.pinned,
                deleting=True,
                generation=existing.generation,
                created_at=existing.created_at,
                updated_at=float(self._clock()),
                harness=existing.harness,
            )
            records[existing.bot_id] = updated
            self._save_map(records)
            return updated

    def compare_and_clear_session(self, workspace: Path | str, session_id: str) -> tuple[str, ...]:
        """Atomically clear ``session_id`` on any Bot bound to ``(workspace, session_id)``, returning affected ids."""
        cleaned_sid = session_id.strip() if isinstance(session_id, str) else ""
        if not cleaned_sid:
            return ()
        norm_ws = _normalize_workspace(workspace)
        cleared: list[str] = []
        with self._lock, self._file_lock():
            records = self._load_map()
            now = float(self._clock())
            for bid, rec in list(records.items()):
                if rec.workspace == norm_ws and rec.session_id == cleaned_sid:
                    records[bid] = BotRecord(
                        bot_id=rec.bot_id,
                        name=rec.name,
                        workspace=rec.workspace,
                        role=rec.role,
                        session_id=None,
                        worker_permission=rec.worker_permission,
                        max_concurrency=rec.max_concurrency,
                        model=rec.model,
                        effort=rec.effort,
                        custom_prompt=rec.custom_prompt,
                        base_branch=rec.base_branch,
                        pinned=rec.pinned,
                        deleting=rec.deleting,
                        generation=rec.generation,
                        created_at=rec.created_at,
                        updated_at=now,
                        harness=rec.harness,
                    )
                    cleared.append(bid)
            if cleared:
                self._save_map(records)
        return tuple(cleared)

    def delete(
        self,
        bot_id: str,
        *,
        include_deleting: bool = True,
        expected_generation: str | None = None,
    ) -> BotRecord:
        """Remove a Bot from the registry and return the deleted record.

        When ``expected_generation`` is provided, performs a compare-and-swap check under the registry lock so a
        delayed teardown from an older generation can never delete a freshly recreated Bot with the same ``bot_id``.
        """
        with self._lock, self._file_lock():
            records = self._load_map()
            try:
                cleaned_id = normalize_bot_id(bot_id)
            except ValueError as error:
                raise BotNotFoundError(f"Unknown bot: {bot_id!r}") from error
            existing = records.get(cleaned_id or "")
            if existing is None or (existing.deleting and not include_deleting):
                raise BotNotFoundError(f"Unknown bot: {bot_id!r}")
            if expected_generation is not None and existing.generation != expected_generation:
                raise BotNotFoundError(
                    f"Bot {bot_id!r} generation mismatch (expected {expected_generation!r}, found {existing.generation!r})"
                )
            removed = records.pop(existing.bot_id)
            self._save_map(records)
            return removed


def list_bots(*, path: Path | None = None) -> list[BotRecord]:
    """Return every registered Bot from ``path`` (default ``~/.zettcode/bots.json``)."""
    return BotRegistry(path).list()


def get_bot(bot_id: str, *, path: Path | None = None) -> BotRecord:
    """Return one registered Bot, raising :class:`BotNotFoundError` if missing."""
    return BotRegistry(path).get(bot_id)


def create_bot(
    name: str,
    workspace: Path | str,
    *,
    path: Path | None = None,
    bot_id: str | None = None,
    role: str = DEFAULT_BOT_ROLE,
    session_id: str | None = None,
    worker_permission: str | None = None,
    max_concurrency: int = DEFAULT_BOT_MAX_CONCURRENCY,
    model: str | None = None,
    effort: str | None = None,
    custom_prompt: str = "",
    base_branch: str | None = None,
    pinned: bool = False,
    harness: str = DEFAULT_BOT_HARNESS,
) -> BotRecord:
    """Create and persist a Bot in ``path`` (default ``~/.zettcode/bots.json``)."""
    return BotRegistry(path).create(
        name,
        workspace,
        bot_id=bot_id,
        role=role,
        session_id=session_id,
        worker_permission=worker_permission,
        max_concurrency=max_concurrency,
        model=model,
        effort=effort,
        custom_prompt=custom_prompt,
        base_branch=base_branch,
        pinned=pinned,
        harness=harness,
    )


def update_bot(bot_id: str, *, path: Path | None = None, **fields: Any) -> BotRecord:
    """Update fields on an existing Bot in ``path``."""
    return BotRegistry(path).update(bot_id, **fields)


def delete_bot(bot_id: str, *, path: Path | None = None) -> BotRecord:
    """Delete an existing Bot from ``path``."""
    return BotRegistry(path).delete(bot_id)
