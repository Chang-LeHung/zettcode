"""Workspace-scoped JIT harnesses: storage, metadata, workspace default, and cross-process write locking.

A workspace holds any number of named harnesses under ``<harness_dir>/<workspace-hash>/<name>/``, each containing
a Python tool repository (``<repo>/__init__.py`` + ``MANIFEST``) and an optional ``HARNESS.json`` metadata file.
This layout is identical to ``<harness_dir>/library/<name>/<repo>/`` and to legacy per-session folders
``<harness_dir>/<workspace-hash>/<session-id>/<repo>/``, so existing session harnesses are recognised without
losing files and ``zett_agent.jit_harness.JITHarness`` loads them unchanged.

Multiple sessions (or processes) may load the same workspace harness simultaneously for read-only tool execution,
while mutations (creating/editing tools, renaming, deleting) are guarded by cross-process lock files stored under
``<workspace-root>/.locks/<name>.lock`` so harness directories themselves stay clean.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from zettcode.config_edit import write_text_atomically
from zettcode.processes import still_there

from .harness_paths import harness_root, workspace_harness_path

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.config import ZettCodeConfig

#: Optional harness-level metadata file beside the repository directory.
HARNESS_META_FILE = "HARNESS.json"
#: Workspace default pointer file under ``<harness_dir>/<workspace-hash>/.default``.
WORKSPACE_DEFAULT_FILE = ".default"
#: Sibling directory holding cross-process write-lock files (``<parent>/.locks/<name>.lock``).
HARNESS_LOCKS_DIR = ".locks"
#: Grace window (seconds) before an unreadable lock file is considered corrupt/stale.
_CORRUPT_LOCK_GRACE_SECONDS = 2.0

#: Valid harness name: 1-64 ASCII letters, digits, underscores, or hyphens, starting with alphanumeric.
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
#: Legacy session IDs are UUIDs or ``s-...`` hex identifiers; used only as a UI hint.
_LEGACY_SESSION_RE = re.compile(
    r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|s-[0-9a-f]{8,})\Z",
    re.IGNORECASE,
)

HarnessScope = Literal["workspace", "library"]

_HELD_LOCKS_GUARD = threading.Lock()
#: Map of resolved lock-file path -> ``(session_id, token)`` held by the current process for atexit cleanup.
_HELD_LOCKS: dict[Path, tuple[str, str]] = {}


class WorkspaceHarnessError(Exception):
    """Raised when a workspace harness operation is invalid or blocked (e.g. name clash or active lock)."""


@dataclass(frozen=True, slots=True)
class HarnessLockInfo:
    """Owner of a workspace harness write lock."""

    pid: int
    session_id: str
    acquired_at: str
    token: str = ""

    @property
    def is_current_process(self) -> bool:
        """Whether this lock belongs to the running process."""
        return self.pid == os.getpid()

    def is_owner(self, session_id: str) -> bool:
        """Whether ``session_id`` in the current process holds this lock."""
        return self.pid == os.getpid() and bool(session_id) and self.session_id == session_id

    def describe(self) -> str:
        """Return a short human-readable owner label."""
        who = f"session {self.session_id}" if self.session_id else "another session"
        if self.pid == os.getpid():
            return f"{who} (this process)"
        return f"pid {self.pid} ({who})"


@dataclass(frozen=True, slots=True)
class WorkspaceDefault:
    """The workspace's default harness pointer."""

    scope: HarnessScope
    name: str


@dataclass(frozen=True, slots=True)
class WorkspaceHarnessEntry:
    """One named harness belonging to a workspace."""

    name: str
    path: Path
    repositories: tuple[str, ...]
    description: str = ""
    created_by: str = ""
    created_at: str = ""
    updated_at: str = ""
    legacy_session: bool = False
    lock: HarnessLockInfo | None = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def valid_harness_name(name: str) -> str:
    """Validate and return a workspace harness name, or raise :class:`WorkspaceHarnessError`."""
    cleaned = name.strip()
    if _NAME_RE.fullmatch(cleaned) is None:
        raise WorkspaceHarnessError(
            f"`{name}` is not a valid harness name: use letters, digits, `_` and `-`, "
            "starting with a letter or digit (at most 64 characters)."
        )
    return cleaned


def _safe_folder_name(name: str) -> str | None:
    """Return ``name`` if it is a safe single path segment (no slashes, ``..``, or leading dot), else ``None``."""
    cleaned = name.strip()
    if (
        not cleaned
        or cleaned.startswith(".")
        or "/" in cleaned
        or "\\" in cleaned
        or cleaned in {".", ".."}
        or ".." in cleaned
    ):
        return None
    return cleaned


def _is_strictly_inside(candidate: Path, root: Path) -> bool:
    try:
        resolved_candidate = candidate.resolve()
        resolved_root = root.resolve()
        return resolved_candidate != resolved_root and resolved_candidate.is_relative_to(resolved_root)
    except (OSError, RuntimeError, ValueError):
        return False


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    return still_there(pid)


def _lock_path(directory: Path) -> Path:
    return directory.parent / HARNESS_LOCKS_DIR / f"{directory.name}.lock"


def _read_lock_file(path: Path) -> HarnessLockInfo | None:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        pid = int(data["pid"])
        session_id = str(data.get("session_id", ""))
        acquired_at = str(data.get("acquired_at", ""))
        token = str(data.get("token", ""))
        return HarnessLockInfo(pid=pid, session_id=session_id, acquired_at=acquired_at, token=token)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _is_stale_unreadable(path: Path) -> bool:
    """Return whether an unreadable lock file is old enough to be considered corrupt/abandoned."""
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return False
    return age >= _CORRUPT_LOCK_GRACE_SECONDS


def inspect_lock(directory: Path, *, prune_stale: bool = False) -> HarnessLockInfo | None:
    """Return the active write-lock owner of ``directory``, or ``None`` if unlocked or stale."""
    path = _lock_path(directory)
    if not path.is_file():
        return None
    info = _read_lock_file(path)
    if info is None:
        if prune_stale and _is_stale_unreadable(path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        return None
    if not _pid_alive(info.pid):
        if prune_stale:
            try:
                # Re-read before unlinking to avoid removing a lock freshly claimed by another process.
                current = _read_lock_file(path)
                if current == info:
                    path.unlink(missing_ok=True)
            except OSError:
                pass
        return None
    return info


def holds_lock(directory: Path, session_id: str) -> bool:
    """Return whether ``session_id`` in this process currently holds the write lock for ``directory``."""
    if not session_id:
        return False
    info = inspect_lock(directory)
    return info is not None and info.is_owner(session_id)


def _claim_lock_atomically(path: Path, encoded: bytes) -> bool:
    """Write ``encoded`` to a temp file and atomically link it into ``path`` so no 0-byte lock is ever visible."""
    tmp = path.parent / f".tmp-{os.getpid()}-{uuid.uuid4().hex}.lock"
    try:
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, encoded)
        finally:
            os.close(fd)
        try:
            os.link(tmp, path)
            return True
        except FileExistsError:
            return False
        except OSError:
            # Filesystems without hard-link support: fall back to O_CREAT | O_EXCL.
            try:
                fd2 = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                return False
            try:
                os.write(fd2, encoded)
            finally:
                os.close(fd2)
            return True
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def acquire_lock(directory: Path, session_id: str) -> HarnessLockInfo | None:
    """Acquire the cross-process write lock for ``directory``.

    Returns the :class:`HarnessLockInfo` when acquired (or already held by ``session_id`` in this process),
    or ``None`` when ``session_id`` is empty or another live process/session holds the lock.
    """
    if not session_id:
        return None
    directory.mkdir(parents=True, exist_ok=True)
    path = _lock_path(directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    resolved = path.resolve()
    token = uuid.uuid4().hex
    payload = {
        "pid": os.getpid(),
        "session_id": session_id,
        "acquired_at": _now_iso(),
        "token": token,
    }
    encoded = json.dumps(payload, sort_keys=True).encode("utf-8")

    for _ in range(2):
        try:
            claimed = _claim_lock_atomically(path, encoded)
        except OSError:
            return None
        if claimed:
            info = HarnessLockInfo(
                pid=os.getpid(),
                session_id=session_id,
                acquired_at=str(payload["acquired_at"]),
                token=token,
            )
            with _HELD_LOCKS_GUARD:
                _HELD_LOCKS[resolved] = (session_id, token)
            return info

        existing = _read_lock_file(path)
        if existing is not None:
            if _pid_alive(existing.pid):
                if existing.is_owner(session_id):
                    with _HELD_LOCKS_GUARD:
                        _HELD_LOCKS[resolved] = (existing.session_id, existing.token)
                    return existing
                return None
            # Dead PID: verify it is still the same lock before removing and retrying once.
            try:
                if _read_lock_file(path) == existing:
                    path.unlink(missing_ok=True)
            except OSError:
                return None
            continue

        # Unreadable lock file: only prune if older than the grace window.
        if _is_stale_unreadable(path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                return None
            continue
        return None
    return None


def release_lock(directory: Path, session_id: str) -> bool:
    """Release the write lock for ``directory`` if owned by ``session_id`` in this process."""
    if not session_id:
        return False
    path = _lock_path(directory)
    resolved = path.resolve()
    if not path.is_file():
        with _HELD_LOCKS_GUARD:
            _HELD_LOCKS.pop(resolved, None)
        return False
    info = _read_lock_file(path)
    if info is None or not info.is_owner(session_id):
        return False
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return False
    with _HELD_LOCKS_GUARD:
        _HELD_LOCKS.pop(resolved, None)
    return True


def _move_held_lock(old_dir: Path, new_dir: Path, session_id: str) -> None:
    """Atomically move an owned lock file from ``old_dir`` to ``new_dir`` during a rename."""
    old_lock = _lock_path(old_dir)
    new_lock = _lock_path(new_dir)
    if not old_lock.is_file():
        return
    info = _read_lock_file(old_lock)
    if info is None or not info.is_owner(session_id):
        return
    new_lock.parent.mkdir(parents=True, exist_ok=True)
    os.replace(old_lock, new_lock)
    with _HELD_LOCKS_GUARD:
        old_resolved = old_lock.resolve()
        new_resolved = new_lock.resolve()
        held = _HELD_LOCKS.pop(old_resolved, None)
        _HELD_LOCKS[new_resolved] = held if held is not None else (info.session_id, info.token)


def release_process_locks() -> None:
    """Release all write locks recorded as held by the current process (called at exit / shutdown)."""
    with _HELD_LOCKS_GUARD:
        items = list(_HELD_LOCKS.items())
        _HELD_LOCKS.clear()
    for path, (session_id, token) in items:
        info = _read_lock_file(path)
        if (
            info is not None
            and info.pid == os.getpid()
            and (not token or info.token == token or info.session_id == session_id)
        ):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


atexit.register(release_process_locks)


def _list_repositories(directory: Path) -> tuple[str, ...]:
    if not directory.is_dir():
        return ()
    try:
        return tuple(
            sorted(
                child.name
                for child in directory.iterdir()
                if child.is_dir() and not child.name.startswith(".") and (child / "__init__.py").is_file()
            )
        )
    except OSError:
        return ()


def read_harness_meta(directory: Path) -> dict[str, str]:
    """Read optional ``HARNESS.json`` metadata from a harness folder."""
    path = directory / HARNESS_META_FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}


def write_harness_meta(
    directory: Path,
    *,
    description: str | None = None,
    created_by: str | None = None,
    created_at: str | None = None,
    updated_at: str | None = None,
) -> Path:
    """Create or update ``HARNESS.json`` inside ``directory``."""
    meta = read_harness_meta(directory)
    now = _now_iso()
    if description is not None:
        meta["description"] = description
    if created_by is not None and "created_by" not in meta:
        meta["created_by"] = created_by
    if created_at is not None:
        meta["created_at"] = created_at
    elif "created_at" not in meta:
        meta["created_at"] = now
    meta["updated_at"] = updated_at if updated_at is not None else now
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / HARNESS_META_FILE
    write_text_atomically(path, json.dumps(meta, indent=2, sort_keys=True) + "\n")
    return path


def _entry_from_dir(directory: Path) -> WorkspaceHarnessEntry:
    meta = read_harness_meta(directory)
    repos = _list_repositories(directory)
    has_meta = (directory / HARNESS_META_FILE).is_file()
    legacy = (not has_meta) and bool(_LEGACY_SESSION_RE.fullmatch(directory.name))
    return WorkspaceHarnessEntry(
        name=directory.name,
        path=directory,
        repositories=repos,
        description=meta.get("description", ""),
        created_by=meta.get("created_by", ""),
        created_at=meta.get("created_at", ""),
        updated_at=meta.get("updated_at", ""),
        legacy_session=legacy,
        lock=inspect_lock(directory, prune_stale=True),
    )


def list_workspace_harnesses(config: ZettCodeConfig) -> list[WorkspaceHarnessEntry]:
    """Return every workspace harness under ``<harness_dir>/<workspace-hash>``.

    A subdirectory is recognised when it has ``HARNESS.json`` or at least one repository (``<repo>/__init__.py``).
    Legacy session directories directly under the workspace root are therefore listed automatically.
    """
    root = harness_root(config)
    if not root.is_dir():
        return []
    found: list[WorkspaceHarnessEntry] = []
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for child in children:
        if not child.is_dir() or child.name.startswith("."):
            continue
        has_meta = (child / HARNESS_META_FILE).is_file()
        repos = _list_repositories(child)
        if not has_meta and not repos:
            continue
        found.append(_entry_from_dir(child))
    return found


def get_workspace_harness(config: ZettCodeConfig, name: str) -> WorkspaceHarnessEntry:
    """Return one named workspace harness, or raise :class:`WorkspaceHarnessError` if missing."""
    cleaned = _safe_folder_name(name)
    if cleaned is None:
        raise WorkspaceHarnessError(f"`{name}` is not a valid workspace harness name.")
    directory = workspace_harness_path(config, cleaned)
    if not _is_strictly_inside(directory, harness_root(config)) or not directory.is_dir():
        raise WorkspaceHarnessError(f"Workspace harness `{cleaned}` does not exist.")
    has_meta = (directory / HARNESS_META_FILE).is_file()
    repos = _list_repositories(directory)
    if not has_meta and not repos:
        raise WorkspaceHarnessError(f"Workspace harness `{cleaned}` has no metadata or repository.")
    return _entry_from_dir(directory)


def create_workspace_harness(
    config: ZettCodeConfig,
    name: str,
    *,
    description: str = "",
    created_by: str = "",
) -> WorkspaceHarnessEntry:
    """Create a new named workspace harness, failing if one with that name already exists."""
    valid = valid_harness_name(name)
    directory = workspace_harness_path(config, valid)
    if directory.exists():
        raise WorkspaceHarnessError(f"Workspace harness `{valid}` already exists.")
    directory.mkdir(parents=True, exist_ok=False)
    write_harness_meta(directory, description=description.strip(), created_by=created_by)
    return _entry_from_dir(directory)


def next_workspace_harness_name(config: ZettCodeConfig, base: str = "default") -> str:
    """Return ``base`` if unused in this workspace, else ``<base>-2``, ``<base>-3``, etc."""
    root = harness_root(config)
    if not (root / base).exists():
        return base
    index = 2
    while (root / f"{base}-{index}").exists():
        index += 1
    return f"{base}-{index}"


def rename_workspace_harness(
    config: ZettCodeConfig,
    old_name: str,
    new_name: str,
    *,
    session_id: str = "",
) -> WorkspaceHarnessEntry:
    """Rename a workspace harness when not write-locked by another session/process."""
    entry = get_workspace_harness(config, old_name)
    target_name = valid_harness_name(new_name)
    if target_name == entry.name:
        return entry
    target_dir = workspace_harness_path(config, target_name)
    if target_dir.exists():
        raise WorkspaceHarnessError(f"Workspace harness `{target_name}` already exists.")
    lock = inspect_lock(entry.path, prune_stale=True)
    if lock is not None and not lock.is_owner(session_id):
        raise WorkspaceHarnessError(f"Cannot rename `{entry.name}`: write lock is held by {lock.describe()}.")
    os.replace(entry.path, target_dir)
    if lock is not None and lock.is_owner(session_id):
        _move_held_lock(entry.path, target_dir, session_id)
    write_harness_meta(target_dir)
    default = read_workspace_default(config)
    if default is not None and default.scope == "workspace" and default.name == entry.name:
        write_workspace_default(config, "workspace", target_name)
    return _entry_from_dir(target_dir)


def delete_workspace_harness(config: ZettCodeConfig, name: str, *, session_id: str = "") -> None:
    """Delete a workspace harness when not write-locked by another session/process."""
    entry = get_workspace_harness(config, name)
    lock = inspect_lock(entry.path, prune_stale=True)
    if lock is not None and not lock.is_owner(session_id):
        raise WorkspaceHarnessError(f"Cannot delete `{entry.name}`: write lock is held by {lock.describe()}.")
    if lock is not None and lock.is_owner(session_id):
        release_lock(entry.path, session_id)
    shutil.rmtree(entry.path)
    default = read_workspace_default(config)
    if default is not None and default.scope == "workspace" and default.name == entry.name:
        clear_workspace_default(config)


def fork_to_workspace(
    config: ZettCodeConfig,
    source_dir: Path,
    new_name: str,
    *,
    description: str = "",
    created_by: str = "",
) -> WorkspaceHarnessEntry:
    """Copy repositories from ``source_dir`` into a new workspace harness named ``new_name``."""
    valid = valid_harness_name(new_name)
    if not source_dir.is_dir():
        raise WorkspaceHarnessError(f"Source harness directory does not exist: `{source_dir}`.")
    repos = _list_repositories(source_dir)
    if not repos:
        raise WorkspaceHarnessError(f"Source harness `{source_dir.name}` has no repositories to copy.")
    target_dir = workspace_harness_path(config, valid)
    if target_dir.exists():
        raise WorkspaceHarnessError(f"Workspace harness `{valid}` already exists.")
    target_dir.mkdir(parents=True, exist_ok=False)
    try:
        for repo in repos:
            shutil.copytree(source_dir / repo, target_dir / repo, symlinks=True)
        write_harness_meta(target_dir, description=description.strip(), created_by=created_by)
    except BaseException:
        shutil.rmtree(target_dir, ignore_errors=True)
        raise
    return _entry_from_dir(target_dir)


def _default_file(config: ZettCodeConfig) -> Path:
    return harness_root(config) / WORKSPACE_DEFAULT_FILE


def read_workspace_default(config: ZettCodeConfig) -> WorkspaceDefault | None:
    """Read the workspace's default harness pointer, rejecting unsafe names."""
    path = _default_file(config)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        scope = data.get("scope")
        raw_name = data.get("name")
        if scope in ("workspace", "library") and isinstance(raw_name, str):
            safe = _safe_folder_name(raw_name)
            if safe is not None:
                return WorkspaceDefault(scope=scope, name=safe)
    except (OSError, ValueError):
        return None
    return None


def write_workspace_default(config: ZettCodeConfig, scope: HarnessScope, name: str) -> Path:
    """Set the workspace's default harness pointer."""
    safe = _safe_folder_name(name)
    if safe is None:
        raise WorkspaceHarnessError(f"`{name}` is not a valid harness name.")
    path = _default_file(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomically(path, json.dumps({"scope": scope, "name": safe}, sort_keys=True) + "\n")
    return path


def clear_workspace_default(config: ZettCodeConfig) -> Path:
    """Clear the workspace's default harness pointer."""
    path = _default_file(config)
    path.unlink(missing_ok=True)
    return path


def resolve_workspace_default(config: ZettCodeConfig) -> tuple[HarnessScope, str, Path] | None:
    """Resolve the workspace's default harness to ``(scope, name, directory)`` if valid and contained."""
    default = read_workspace_default(config)
    if default is None:
        return None
    if default.scope == "workspace":
        root = harness_root(config)
        directory = workspace_harness_path(config, default.name)
        return (
            ("workspace", default.name, directory)
            if (_is_strictly_inside(directory, root) and directory.is_dir())
            else None
        )
    from .harness_library import library_root

    root = library_root(config)
    directory = root / default.name
    return (
        ("library", default.name, directory) if (_is_strictly_inside(directory, root) and directory.is_dir()) else None
    )
