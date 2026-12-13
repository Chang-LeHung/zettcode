"""Bounded read-only recovery of status-line cache counters from local native history."""

from __future__ import annotations

import os
import stat
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path
from threading import Lock

from zettcode.engine.storage.index_io import BINARY_READ_FLAGS, file_stamp, same_open_file
from zettcode.wire import BranchCache

# This is an optional Hub reading, not a reason to load an unbounded conversation into memory.
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_READ_BYTES = 32 * 1024 * 1024
MAX_ROWS = 512
_Stamp = tuple[int, int, int, int, int]
_Target = tuple[str, str]  # (workspace, exact session ID)
_Folder = tuple[Path, os.stat_result]


class BranchCacheReader:
    """Keep one small summary per recent file, including a negative result for malformed history.

    Never write an index or retain transcript data. The stamp comes from before the read and must still match
    afterwards. Each refresh works through the targets in order until its byte budget is spent; on the next pass
    already-read files are cheap, so the reader can pick up more. Concurrent refreshes share the same bounded cache.
    """

    def __init__(self) -> None:
        self._found: OrderedDict[Path, tuple[_Stamp, BranchCache | None]] = OrderedDict()
        self._lock = Lock()

    def read(
        self,
        own_root: Path,
        own_workspace: Path,
        history: Sequence[str],
        daemons: Sequence[_Target],
    ) -> tuple[dict[str, BranchCache], dict[_Target, BranchCache]]:
        """Read this client's History rows and local native daemon rows from their respective stores.

        Daemon targets name a saved conversation by absolute workspace and exact ID. The answer is the saved
        branch, not a report from that daemon. No broker-only peer is a trusted local target.
        """
        from zettcode.paths import DEFAULT_STORE

        stored: dict[str, BranchCache] = {}
        records: dict[_Target, BranchCache] = {}
        with self._lock:
            folders: dict[tuple[Path, str], _Folder | None] = {}
            remaining = MAX_READ_BYTES
            for session_id in dict.fromkeys(history):
                value, remaining = self._one(own_root, str(own_workspace), session_id, folders, remaining)
                if value is not None:
                    stored[session_id] = value
            for workspace, session_id in dict.fromkeys(daemons):
                value, remaining = self._one(DEFAULT_STORE, workspace, session_id, folders, remaining)
                if value is not None:
                    records[workspace, session_id] = value
        return stored, records

    def _one(
        self,
        root: Path,
        workspace: str,
        session_id: str,
        folders: dict[tuple[Path, str], _Folder | None],
        remaining: int,
    ) -> tuple[BranchCache | None, int]:
        from zettcode.engine.storage.layout import find_owned_workspace_with_stamp
        from zettcode.engine.storage.records import SAFE_SESSION_ID, STORE_FILE
        from zettcode.engine.storage.store import SessionStore

        if not (SAFE_SESSION_ID.fullmatch(session_id) and ".." not in session_id and Path(workspace).is_absolute()):
            return None, remaining
        try:
            key = (root, workspace)
            if key not in folders:
                folders[key] = find_owned_workspace_with_stamp(root, Path(workspace))
            location = folders[key]
            if location is None:
                return None, remaining
            folder, verified = location
            if file_stamp(folder.lstat()) != file_stamp(verified):
                return None, remaining
            directory = folder / session_id
            if directory.is_symlink():
                return None, remaining
            path = directory / STORE_FILE
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or file_stamp(folder.lstat()) != file_stamp(verified):
                return None, remaining
            stamp = file_stamp(info)
            cached = self._found.get(path)
            if cached is not None and cached[0] == stamp:
                self._found.move_to_end(path)
                return cached[1], remaining
            size = info.st_size
            if size > MAX_FILE_BYTES or size > remaining:
                return None, remaining
            with os.fdopen(os.open(path, BINARY_READ_FLAGS), "rb") as handle:
                opened = os.fstat(handle.fileno())
                if not same_open_file(info, opened):
                    return None, remaining
                remaining -= size
                data = handle.read(size)
                if (
                    len(data) != size
                    or file_stamp(os.fstat(handle.fileno())) != file_stamp(opened)
                    or file_stamp(path.lstat()) != stamp
                    or file_stamp(folder.lstat()) != file_stamp(verified)
                ):
                    return None, remaining
        except (OSError, ValueError, RuntimeError):
            return None, remaining
        try:
            cache = SessionStore.parse_branch_cache(path, session_id, data)
        except (ValueError, TypeError, OverflowError):
            cache = None  # An unreadable history is not a cache miss.
        self._found[path] = (stamp, cache)
        self._found.move_to_end(path)
        if len(self._found) > MAX_ROWS:
            self._found.popitem(last=False)
        return cache, remaining
