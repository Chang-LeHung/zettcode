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

import os
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path

from zettcode.filelock import SingletonLock, is_held

from .records import SAFE_SESSION_ID, STORE_FILE

#: The file in a session's folder the lock is taken on.
LOCK_FILE = "session.lock"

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
        lock = SingletonLock(self._directory_of(session_id) / LOCK_FILE)
        taken = lock.acquire()
        self.release()
        if taken:
            self._lock, self._session_id = lock, session_id
        return taken

    def release(self) -> None:
        """Let go of the lock; a session that was never written leaves no folder behind."""
        lock, session_id = self._lock, self._session_id
        self._lock = self._session_id = None
        if lock is None or session_id is None:
            return
        path = lock.path
        lock.release()
        # A new session that was left before its first message has a folder with nothing in it but this file;
        # tidying it keeps every launch that was closed unused from leaving one. A session that has data keeps
        # its lock file: the file is how the next process asks, and it is empty.
        if not (path.parent / STORE_FILE).exists():
            _remove_if_empty(path.parent)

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
        if os.name == "nt":
            held_lock.release()
            if not entry.existed and not (entry.folder / STORE_FILE).exists():
                _remove_if_empty(entry.folder)
        else:
            try:
                if not entry.existed and not (entry.folder / STORE_FILE).exists():
                    _remove_if_empty(entry.folder)
            finally:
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
            existed = folder.exists()
            lock = SingletonLock(folder / LOCK_FILE)
            if not lock.acquire():
                raise SessionLocked()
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
        try:
            names = {entry.name for entry in folder.iterdir()}
        except OSError:
            continue  # not a folder, or gone since the listing
        if not names <= {LOCK_FILE} or is_held(folder / LOCK_FILE):
            continue
        removed += _remove_if_empty(folder)
    return removed
