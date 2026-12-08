"""ZettCode's copy of visible external conversation history, not the vendor's resume state."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from zettcode.harness import Prompt


@dataclass(frozen=True, slots=True)
class HistoryEvent:
    turn: int
    kind: str
    payload: dict[str, object]


class ExternalHistory:
    """A local, append-only journal. A prompt without an end was not confirmed complete."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path.as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True, timeout=1.0)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self, session_id: str, harness: str, model: str | None) -> None:
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        with self._connect(write=True) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("CREATE TABLE IF NOT EXISTS session (id TEXT PRIMARY KEY, harness TEXT, handle TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS event (turn INTEGER, kind TEXT, payload TEXT)")
            identity = db.execute("SELECT id, harness FROM session").fetchone()
            if identity is None:
                db.execute("INSERT INTO session VALUES (?, ?, NULL)", (session_id, harness))
            elif identity != (session_id, harness):
                raise ValueError("external history belongs to another session or harness")
            self._append(db, 0, "open", {"model": model})

    def has_turns(self) -> bool:
        with self._connect() as db:
            return db.execute("SELECT 1 FROM event WHERE turn > 0 LIMIT 1").fetchone() is not None

    def resume_handle(self) -> str | None:
        with self._connect() as db:
            row = db.execute("SELECT handle FROM session").fetchone()
        return str(row[0]) if row and row[0] is not None else None

    def set_resume_handle(self, handle: str | None) -> None:
        with self._connect(write=True) as db:
            db.execute("UPDATE session SET handle = ?", (handle,))

    def begin(self, prompt: Prompt, *, sender: str, via: str, group: str | None) -> int:
        with self._connect(write=True) as db:
            turn = int(db.execute("SELECT coalesce(max(turn), 0) + 1 FROM event").fetchone()[0])
            self._append(db, turn, "user", {**asdict(prompt), "sender": sender, "via": via, "group": group})
        return turn

    def append(self, turn: int, kind: Literal["assistant", "tool", "end"], **payload: object) -> None:
        with self._connect(write=True) as db:
            self._append(db, turn, kind, payload)

    def events(self) -> Iterator[HistoryEvent]:
        with self._connect() as db:
            for turn, kind, payload in db.execute("SELECT turn, kind, payload FROM event ORDER BY rowid"):
                yield HistoryEvent(turn, kind, json.loads(payload))

    @staticmethod
    def _append(db: sqlite3.Connection, turn: int, kind: str, payload: dict[str, object]) -> None:
        db.execute("INSERT INTO event VALUES (?, ?, ?)", (turn, kind, json.dumps(payload, ensure_ascii=False)))
