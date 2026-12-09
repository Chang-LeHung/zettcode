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

from zettcode.harness import Prompt, ToolCall, ToolOutcome

USER = "user"
ASSISTANT = "assistant"
TOOL_CALL = "tool_call"
TOOL_RESULT = "tool_result"
TURN_END = "end"
LEGACY_TOOL = "tool"


@dataclass(frozen=True, slots=True)
class HistoryEvent:
    """A visible journal event. ``payload`` depends on ``kind``:

    * ``user``: ``text``, ``images``, ``sender``, ``via``, ``group``.
    * ``assistant``: ``text``.
    * ``tool_call``: ``call_id``, ``name``, ``arguments``.
    * ``tool_result``: ``call_id``, ``text`` (possibly ``None``), ``error``; pair with a call in the same turn.
    * ``end``: turn outcome (``text``, ``error``, ``interrupted`` when recorded). No end means unconfirmed.
    * ``tool``: legacy entry; only the ``name`` is available.

    Older records can omit fields. Readers should tolerate additional kinds and payload keys.
    """

    turn: int
    kind: str
    payload: dict[str, object]


@dataclass(frozen=True, slots=True)
class HistoryPage:
    """Chronological events; pass ``older`` back for the preceding page if it is not ``None``."""

    events: tuple[HistoryEvent, ...]
    older: int | None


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
            self._append(db, turn, USER, {**asdict(prompt), "sender": sender, "via": via, "group": group})
        return turn

    def append(self, turn: int, kind: Literal["assistant", "end"], **payload: object) -> None:
        with self._connect(write=True) as db:
            self._append(db, turn, kind, payload)

    def append_tool(self, turn: int, event: ToolCall | ToolOutcome) -> None:
        with self._connect(write=True) as db:
            self._append(db, turn, TOOL_CALL if isinstance(event, ToolCall) else TOOL_RESULT, asdict(event))

    def events(self) -> Iterator[HistoryEvent]:
        with self._connect() as db:
            for turn, kind, payload in db.execute("SELECT turn, kind, payload FROM event ORDER BY rowid"):
                yield HistoryEvent(turn, kind, json.loads(payload))

    def page(self, *, session_id: str, harness: str, before: int | None = None, limit: int = 50) -> HistoryPage:
        """Read the newest visible events or the page strictly before its oldest row."""
        if not 1 <= limit <= 200 or (before is not None and before < 1):
            raise ValueError("invalid external history page bounds")
        sql = "SELECT rowid, turn, kind, payload FROM event WHERE turn > 0"
        params: tuple[int, ...] = (limit + 1,)
        if before is not None:
            sql += " AND rowid < ?"
            params = (before, *params)
        with self._connect() as db:
            if db.execute("SELECT id, harness FROM session").fetchone() != (session_id, harness):
                raise ValueError("external history belongs to another session or harness")
            rows = db.execute(sql + " ORDER BY rowid DESC LIMIT ?", params).fetchall()
        selected = rows[:limit]
        events = tuple(HistoryEvent(turn, kind, json.loads(payload)) for _, turn, kind, payload in reversed(selected))
        return HistoryPage(events, selected[-1][0] if len(rows) > limit else None)

    @staticmethod
    def _append(db: sqlite3.Connection, turn: int, kind: str, payload: dict[str, object]) -> None:
        try:
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError(f"Cannot encode external history event {kind!r} for turn {turn}") from error
        db.execute("INSERT INTO event VALUES (?, ?, ?)", (turn, kind, encoded))
