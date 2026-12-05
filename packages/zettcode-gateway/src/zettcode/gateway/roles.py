"""The daemon session IDs that this gateway created as private chat roles.

The daemon record still owns the name and system prompt. Neither the roster nor the daemon registry grants
membership here: a missing or damaged role registry does not expose other sessions as private chats.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .jsonfile import write_json

ROLE_FILE = "roles.json"


class Roles:
    """Remember ownership independently of whether a daemon is running.

    One gateway process owns the directory. These synchronous updates run on its event loop and do not interleave.
    Stop the gateway before editing the registry: changes made under a running gateway are not merged or overwritten.
    The disk check detects prior edits; it is not a cross-process lock.
    """

    def __init__(self, directory: Path) -> None:
        self._path = directory / ROLE_FILE
        self._saved: bytes | None = None
        self._readable = True
        try:
            self._saved = self._read()
            data = json.loads(self._saved) if self._saved and self._saved.strip() else []
        except (OSError, ValueError):
            self._readable = False
            data = None
        if not isinstance(data, list):
            self._readable = False
        self._ids = {item for item in data if isinstance(item, str) and item} if isinstance(data, list) else set()

    def _read(self) -> bytes | None:
        try:
            return self._path.read_bytes()
        except FileNotFoundError:
            return None

    def check_writable(self) -> None:
        """Reject known-invalid or changed state; writing can still fail or race with an edit."""
        if not self._readable:
            raise OSError(f"{ROLE_FILE} was unreadable or invalid when the gateway started")
        try:
            current = self._read()
        except OSError as error:
            # Only derive the reason from errno; raw exception text can include a host path.
            reason = f": {os.strerror(error.errno)}" if error.errno is not None else ""
            raise OSError(f"{ROLE_FILE} could not be read{reason}") from error
        if current != self._saved:
            raise OSError(f"{ROLE_FILE} changed while the gateway was running")

    def _write(self, ids: set[str]) -> None:
        self.check_writable()
        ordered = sorted(ids)
        write_json(self._path, ordered, private=True)
        self._saved = json.dumps(ordered).encode()

    def __contains__(self, session_id: object) -> bool:
        return isinstance(session_id, str) and session_id in self._ids

    def add(self, session_id: str) -> None:
        ids = self._ids | {session_id}
        self._write(ids)
        self._ids = ids

    def discard(self, session_id: str) -> None:
        # A deleted daemon must stop being a private role immediately, even if persistence fails.
        self._ids.discard(session_id)
        self._write(self._ids)
