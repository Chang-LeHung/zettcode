"""The lock on a session: only the process that holds it may open the session to write.

A session's file is an append-only tree that "the caller is the single process owning the session" (see
:mod:`.store`) — an assumption nothing enforced. Two terminals resumed on one session each appended to it, each
holding a different idea of where the conversation had got to, and the tree forked behind both of them.

So a session is **locked** by the process that has it open. The lock is an operating-system file lock on a file
in the session's own folder (:data:`LOCK_FILE`), taken when a session becomes the active one and given up when
another does, and it goes with the process however the process ends: a crashed or killed ZettCode leaves no lock
behind to clear by hand, which a pid in a file could not promise. A process that cannot take it still shows the
session — reading is harmless — and does nothing that would write to it.

One process holds at most one session lock: the active one. Starting a new session, resuming or forking moves it.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from zettcode.filelock import SingletonLock, is_held

from .records import SAFE_SESSION_ID, STORE_FILE

#: The file in a session's folder the lock is taken on.
LOCK_FILE = "session.lock"

#: Sibling directory fallback holding the per-session cross-process lifecycle locks.
LIFECYCLE_LOCKS_DIR = ".lifecycle-locks"


def _lifecycle_locks_root(folder: Path) -> Path:
    """Return a store-scoped, never-unlinked directory for per-session lifecycle locks.

    Placing the shard directory beside the session store root (``<store_parent>/.<store_name>-lifecycle-locks``)
    guarantees two processes targeting the same store share the exact same locks even when ``TMPDIR`` differs or
    an OS temp-cleaner runs, while keeping the session store directory itself completely empty when unused sessions
    are pruned. Falls back to a per-UID temp directory only if the store parent is not writable.
    """
    resolved_folder = folder.resolve()
    store_root = resolved_folder.parent.parent
    store_parent = store_root.parent
    if store_parent != store_root and store_root.name:
        preferred = store_parent / f".{store_root.name}-lifecycle-locks"
        try:
            if not preferred.exists():
                if hasattr(os, "getuid"):
                    preferred.mkdir(mode=0o700, parents=True, exist_ok=True)
                else:
                    preferred.mkdir(parents=True, exist_ok=True)
            if not preferred.is_symlink() and preferred.is_dir() and os.access(preferred, os.W_OK | os.X_OK):
                return preferred
        except OSError:
            pass
    if hasattr(os, "getuid"):
        uid = os.getuid()
        candidate = Path(tempfile.gettempdir()) / f"zettcode-session-locks-{uid}"
        try:
            if not candidate.exists():
                candidate.mkdir(mode=0o700, parents=True, exist_ok=True)
            st = candidate.lstat()
            if not candidate.is_symlink() and candidate.is_dir() and st.st_uid == uid:
                return candidate
        except OSError:
            pass
    else:
        candidate = Path(tempfile.gettempdir()) / "zettcode-session-locks"
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            if not candidate.is_symlink() and candidate.is_dir():
                return candidate
        except OSError:
            pass
    return store_root / LIFECYCLE_LOCKS_DIR


def session_lifecycle_lock(folder: Path) -> SingletonLock:
    """Return a stable per-session lock outside ``folder`` coordinating open/claim/release/delete.

    One lock file per session folder, named by the full digest of its resolved path: two sessions never contend
    for each other's lifecycle lock, so a long delete cannot make an unrelated session look locked or hold its
    caller for the acquire timeout. Lock files are never unlinked, eliminating probe-and-unlink inode races while
    keeping session store directories clean when unused sessions are tidied up.

    A process of an older version names this lock by shard, so while both versions run the two do not exclude each
    other here; the lock in the session's own folder still does.
    """
    resolved = str(folder.resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()
    return SingletonLock(_lifecycle_locks_root(folder) / f"session-{digest}.lock")


def delete_session_locked(
    folder: Path,
    *,
    on_removed: Callable[[], None],
    verify: Callable[[], None] | None = None,
) -> bool:
    """Remove a session under its lifecycle lock; on POSIX, reap its detached directory outside both locks.

    ``verify`` runs with both locks held, and ``on_removed`` clears indexes before another writer can claim the
    original path. On Windows an open lock file cannot be removed, so the lifecycle lock alone spans ``rmtree``.
    """
    if folder.is_symlink():
        raise ValueError(f"Refusing to delete symlinked session directory: {folder.name!r}")
    lifecycle = session_lifecycle_lock(folder)
    if not lifecycle.acquire(wait=2.0):
        raise SessionLocked()
    detached = None
    try:
        if folder.is_symlink():
            raise ValueError(f"Refusing to delete symlinked session directory: {folder.name!r}")
        if not folder.exists():
            return False
        lock = SingletonLock(folder / LOCK_FILE)
        if not lock.acquire():
            raise SessionLocked()
        try:
            if verify is not None:
                verify()
            if os.name != "nt":
                # The hidden name is not a valid session ID. A new claimant can only recreate the original path.
                detached = folder.rename(folder.with_name(f".deleted-session-{uuid4().hex}"))
        finally:
            lock.release()
        if detached is None:
            shutil.rmtree(folder)
        on_removed()
    finally:
        lifecycle.release()
    if detached is not None:
        shutil.rmtree(detached)
    return True


#: What a process that cannot write to a session says, for the one reader who asks why.
LOCKED_MESSAGE = "This session is open in another ZettCode process, so it is read-only here."


class SessionLocked(ValueError):
    """An attempt to write to a session that another process has open.

    A ``ValueError`` because the shell already turns one into a line in the conversation, which is what a command
    refused for this reason should be.
    """

    def __init__(self, message: str = LOCKED_MESSAGE) -> None:
        super().__init__(message)


class SessionGuard(ABC):
    """What the runtime asks of a session lock: take it for a session, ask whether it is held, give it up."""

    @abstractmethod
    def claim(self, session_id: str) -> bool:
        """Take the lock for ``session_id``, letting go of any other, and say whether it is held now."""

    @abstractmethod
    def holds(self, session_id: str) -> bool:
        """Return whether this process holds the lock for ``session_id``."""

    @abstractmethod
    def release(self) -> None:
        """Let go of the lock this process holds, if it holds one."""

    @abstractmethod
    def temporary(self, session_id: str) -> AbstractContextManager[None]:
        """Briefly hold an exclusive lock on another session without releasing the active one."""


class NoLocks(SessionGuard):
    """The guard of a runtime with no store on disk: every claim succeeds, because nothing is shared."""

    def claim(self, session_id: str) -> bool:
        """Say that the session is held; there is nobody to hold it against."""
        return True

    def holds(self, session_id: str) -> bool:
        """Say that the session is held."""
        return True

    def release(self) -> None:
        """Hold nothing, so there is nothing to let go of."""

    @contextmanager
    def temporary(self, session_id: str) -> Iterator[None]:
        """Grant the temporary lock; nothing is shared."""
        del session_id
        yield


@dataclass
class _TemporaryLock:
    """State for an active :meth:`SessionLocks.temporary` hold, promotable to primary by :meth:`SessionLocks.claim`."""

    lock: SingletonLock | None
    folder: Path
    existed: bool
    count: int = 1


class SessionLocks(SessionGuard):
    """The lock of the one session a process has open.

    Args:
        directory_of: Returns the folder of a session (the store's own ``session_dir``), which refuses an id
            that would leave the store.
    """

    def __init__(self, directory_of: Callable[[str], Path]) -> None:
        self._directory_of = directory_of
        self._lock: SingletonLock | None = None
        self._session_id: str | None = None
        self._temporary: dict[str, _TemporaryLock] = {}

    @property
    def held(self) -> str | None:
        """The id of the session this process holds, or ``None``."""
        return self._session_id if self._lock is not None and self._lock.held else None

    def holds(self, session_id: str) -> bool:
        """Return whether this process holds the lock for ``session_id`` now (primary or temporary)."""
        if self.held == session_id:
            return True
        entry = self._temporary.get(session_id)
        return entry is not None and entry.lock is not None and entry.lock.held

    def claim(self, session_id: str) -> bool:
        """Take the lock for a session and let go of the one held before, whichever way it goes.

        Asking again for the session already held is a yes and changes nothing. The session being left is
        released even when the new one cannot be had: the process is no longer working in it.

        Raises:
            ValueError: ``session_id`` is not one the store could have written.
        """
        if self.held == session_id:
            return True
        entry = self._temporary.get(session_id)
        if entry is not None and entry.lock is not None and entry.lock.held:
            self.release()
            self._temporary.pop(session_id, None)
            self._lock, self._session_id = entry.lock, session_id
            entry.lock = None
            return True
        folder = self._directory_of(session_id)
        lifecycle = session_lifecycle_lock(folder)
        if not lifecycle.acquire(wait=2.0):
            self.release()
            return False
        try:
            lock = SingletonLock(folder / LOCK_FILE)
            taken = lock.acquire()
        finally:
            lifecycle.release()
        # Release the previous session *after* releasing ``lifecycle`` so two shard locks are never nested.
        old_lock, old_id = self._lock, self._session_id
        self._lock, self._session_id = (lock, session_id) if taken else (None, None)
        if old_lock is not None and old_id is not None:
            self._finish_release(old_lock)
        return taken

    def _finish_release(self, lock: SingletonLock) -> None:
        folder = lock.path.parent
        # A new session left before its first message holds nothing but its lock file; tidy it under the external
        # lifecycle lock so no contender can race between releasing the inner lock and removing the empty folder.
        if not (folder / STORE_FILE).exists():
            lifecycle = session_lifecycle_lock(folder)
            acquired = lifecycle.acquire(wait=1.0)
            try:
                lock.release()
                if acquired and not (folder / STORE_FILE).exists():
                    _remove_if_empty(folder)
            finally:
                if acquired:
                    lifecycle.release()
            return
        lock.release()

    def release(self) -> None:
        """Let go of the lock; a session that was never written leaves no folder behind."""
        lock, session_id = self._lock, self._session_id
        self._lock = self._session_id = None
        if lock is None or session_id is None:
            return
        self._finish_release(lock)

    def _release_temporary(self, session_id: str, entry: _TemporaryLock) -> None:
        entry.count -= 1
        if entry.count > 0:
            return
        if self._temporary.get(session_id) is entry:
            del self._temporary[session_id]
        held_lock = entry.lock
        entry.lock = None
        if held_lock is None:
            return
        needs_cleanup = not entry.existed and not (entry.folder / STORE_FILE).exists()
        if needs_cleanup:
            lifecycle = session_lifecycle_lock(entry.folder)
            acquired = lifecycle.acquire(wait=1.0)
            try:
                if os.name == "nt":
                    held_lock.release()
                    if acquired and not (entry.folder / STORE_FILE).exists():
                        _remove_if_empty(entry.folder)
                else:
                    try:
                        if acquired and not (entry.folder / STORE_FILE).exists():
                            _remove_if_empty(entry.folder)
                    finally:
                        held_lock.release()
            finally:
                if acquired:
                    lifecycle.release()
            return
        held_lock.release()

    @contextmanager
    def temporary(self, session_id: str) -> Iterator[None]:
        """Acquire a re-entrant short-lived exclusive lock on ``session_id``."""
        if self.held == session_id:
            yield
            return
        entry = self._temporary.get(session_id)
        if entry is not None and entry.lock is not None and entry.lock.held:
            entry.count += 1
        else:
            folder = self._directory_of(session_id)
            lifecycle = session_lifecycle_lock(folder)
            if not lifecycle.acquire(wait=2.0):
                raise SessionLocked()
            try:
                existed = folder.exists()
                lock = SingletonLock(folder / LOCK_FILE)
                if not lock.acquire():
                    raise SessionLocked()
            finally:
                lifecycle.release()
            entry = _TemporaryLock(lock=lock, folder=folder, existed=existed)
            self._temporary[session_id] = entry
        try:
            yield
        finally:
            self._release_temporary(session_id, entry)


def _remove_if_empty(folder: Path) -> bool:
    """Remove a session folder that holds nothing but its lock file, and then its workspace folder if that is bare.

    The workspace folder goes only when nothing is left in it, which is what an unused launch in a project
    nobody has stored anything for leaves behind. ``rmdir`` refuses a folder with anything in it, so another
    session, or a process that has just made its own, is never in the way of this.

    Returns:
        Whether the session folder is gone.
    """
    try:
        names = {entry.name for entry in folder.iterdir()}
        if not names <= {LOCK_FILE}:
            return False
        (folder / LOCK_FILE).unlink(missing_ok=True)
        folder.rmdir()
    except OSError:
        return False
    try:
        folder.parent.rmdir()
    except OSError:
        pass
    return True


def prune_empty(workspace_dir: Path) -> int:
    """Remove the session folders in a workspace that never held a conversation and that nobody has open.

    A launch that is closed in the ordinary way tidies its own folder (:meth:`SessionLocks.release`). One
    that is killed, or whose terminal is closed under it, cannot, and leaves a folder with a lock file in
    it and nothing else. Those are what this removes, so a store does not fill up with them. A folder is
    only touched when it has no ``data.jsonl``, holds nothing but the lock file, and the lock is not held:
    a session another process has just begun has its lock, and is left alone.

    Args:
        workspace_dir: The workspace's folder under the store root; a folder that is not there is not an error.

    Returns:
        How many session folders were removed.
    """
    removed = 0
    try:
        candidates = sorted(workspace_dir.iterdir())
    except OSError:
        return 0
    for folder in candidates:
        if not SAFE_SESSION_ID.match(folder.name) or ".." in folder.name:
            continue
        lifecycle = session_lifecycle_lock(folder)
        if not lifecycle.acquire():
            continue
        try:
            try:
                names = {entry.name for entry in folder.iterdir()}
            except OSError:
                continue  # not a folder, or gone since the listing
            if not names <= {LOCK_FILE} or is_held(folder / LOCK_FILE):
                continue
            removed += _remove_if_empty(folder)
        finally:
            lifecycle.release()
    return removed
